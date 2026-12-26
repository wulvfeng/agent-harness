"""RuntimePool（0.5.0）—— 多会话并发的运行时池（一会话一运行时）。

为什么需要它
-------------------------------------------------------------------
0.4.0 之前业务侧按 **用户** 持有 ``SessionManager`` + 一把 ``asyncio.Lock``：
同一用户同时开多个会话窗口（各自独立 cwd / 独立会话 key）也会排成一条队。
更关键的是 **不能简单把用户锁换成会话锁** —— 同一个 runtime 里有进程级共享状态：

- codex：``skills/extraRoots/set`` 作用在**整个 app-server 进程**上（覆盖式），
  不同技能集的会话共用 runtime 会互相顶掉；
- dsh：``customSkillDirs`` / 权限档位是子进程**启动参数**（进槽位 key），
  但技能根不同的会话仍会各自拉起槽位，共享 runtime 收益有限。

因此本模块把池化粒度下沉到 **(owner, session key)**：每个会话一个独立
``SessionManager``（→ 独立 ``TaskAgentScope`` → 独立基座进程），
进程级状态天然隔离，于是不同会话可以真正并行。

语义
-------------------------------------------------------------------
- **同一会话串行**：一个会话同时只允许一轮（``busy`` 占用），后来者等待；
- **不同会话并行**：不同 key（即使用户相同）互不阻塞；
- **容量**：``max_per_owner``（同 owner 上限）/ ``max_entries``（全局上限）；
  满了先淘汰**空闲**的 LRU 槽位（关掉其 runtime、保留磁盘会话状态），
  没有空闲可淘汰就等待，绝不抽掉正在跑的会话；
- **空闲回收**：``release_idle()`` 关闭超时未活动的空闲槽位；
- **配置变更重建**：同一会话 ``config_fp`` 变化 → 关闭旧 manager 并重建
  （磁盘 ``SessionState`` 与原生上下文保留，下次 ``resume`` 走快路径）；
- **异常重建**：``invalidate()`` 显式失效；或 lease 体内抛出基座崩溃类异常
  （如 ``TransportClosedError`` / ``HarnessNotStartedError``）→ 自动标 stale，
  释放时回收，下次请求重建基座；
- **健康检查**：可选 ``health_check(manager) -> bool``，复用空闲槽位前校验，
  返回 False（或抛异常）按失效处理。

⚠️ 共享 home 的已知边界：本池隔离的是**进程级**状态；``CODEX_HOME`` /
``DSH_HOME`` 仍是卷/环境级的共享目录（codex 的线程归档按 thread_id 分文件、
skills 开关按技能路径写 config，各会话技能根目录彼此独立）。dsh 侧的多个
运行时并发启动共享 ``DSH_HOME`` 的竞态已在 ``backends.dsh`` 用「按 home 的
进程级启动锁」收敛。
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable

from .errors import HarnessError, HarnessTimeoutError
from .session import SessionManager

logger = logging.getLogger(__name__)

__all__ = ["RuntimePool", "SessionLease", "DEFAULT_CLOSE_TIMEOUT"]

DEFAULT_CLOSE_TIMEOUT = 30.0

ManagerFactory = Callable[[str, str], SessionManager]
HealthCheck = Callable[[SessionManager], bool]

# 基座进程崩溃类异常名特征（小写子串匹配）—— 命中即在释放时判 stale，
# 下次请求重建 runtime。刻意保守：只认明确的传输/进程断裂名，不误伤业务错误。
_CRASH_HINTS: tuple[str, ...] = (
    "transportclosed",
    "processclosed",
    "brokenpipe",
    "connectionreset",
    "connectionclosed",
    "unexpectedeof",
    "eof",
)


def _should_invalidate(exc: BaseException) -> bool:
    """lease 体内抛出的异常是否意味着底层基座已不可用。"""
    if isinstance(exc, asyncio.CancelledError):
        return False
    if isinstance(exc, HarnessError) and getattr(exc, "kind", "") == "not_started":
        return True
    name = type(exc).__name__.lower()
    return any(hint in name for hint in _CRASH_HINTS)


@dataclass
class SessionLease:
    """一次会话租约：``manager`` 在该 lease 期间归调用方独占。"""

    owner: str
    key: str
    manager: SessionManager
    config_fp: str = ""
    rebuilt: bool = False
    _entry: Any = field(default=None, repr=False, compare=False)


@dataclass(eq=False)
class _Entry:
    owner: str
    key: str
    manager: SessionManager
    config_fp: str
    last_active: float
    busy: bool = False
    stale: bool = False
    # 1.8.0：该槽位创建时的 model_source（None = 旧调用未提供，不参与判定）。
    model_source: str | None = None


class RuntimePool:
    """按 (owner, session) 粒度池化 ``SessionManager`` 的并发运行时池。"""

    def __init__(
        self,
        manager_factory: ManagerFactory,
        *,
        max_per_owner: int = 4,
        max_entries: int = 32,
        idle_timeout: float = 1800.0,
        close_timeout: float = DEFAULT_CLOSE_TIMEOUT,
        health_check: HealthCheck | None = None,
    ) -> None:
        if not callable(manager_factory):
            raise TypeError("manager_factory 必须可调用: (owner, key) -> SessionManager")
        if max_per_owner < 0 or max_entries < 0:
            raise ValueError("max_per_owner / max_entries 必须 >= 0（0 = 不限）")
        self._factory = manager_factory
        self._max_per_owner = int(max_per_owner)
        self._max_entries = int(max_entries)
        self._idle_timeout = float(idle_timeout)
        self._close_timeout = float(close_timeout)
        self._health_check = health_check
        self._entries: dict[tuple[str, str], _Entry] = {}
        self._conds: dict[int, asyncio.Condition] = {}
        self._closed = False
        # ---- 可观测指标（0.7.0）：累计值，stats() 返回快照 ----
        self._counters: dict[str, int] = {
            "attempts": 0,
            "acquires": 0,
            "acquire_timeouts": 0,
            "rebuilds": 0,
            "evictions": 0,
            "idle_releases": 0,
            "unhealthy": 0,
            "stale_releases": 0,
            "created": 0,
            "factory_calls": 0,
            "factory_failures": 0,
        }
        self._wait_total_s = 0.0
        self._wait_max_s = 0.0
        self._factory_total_s = 0.0
        self._factory_max_s = 0.0
        self._waiters = 0
        self._rebuild_reasons: dict[str, int] = {}

    # ---- 内部：按事件循环惰性取 Condition（避免跨 loop 复用绑定报错）----

    def _cond(self) -> asyncio.Condition:
        loop_id = id(asyncio.get_running_loop())
        cond = self._conds.get(loop_id)
        if cond is None:
            cond = asyncio.Condition()
            self._conds[loop_id] = cond
        return cond

    async def _wait(self, cond: asyncio.Condition, deadline: float | None) -> None:
        """在 Condition 上等待（可带截止时间）；超时抛 HarnessTimeoutError。"""
        self._waiters += 1
        try:
            if deadline is None:
                await cond.wait()
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._counters["acquire_timeouts"] += 1
                raise HarnessTimeoutError("获取运行时租约超时（排队等待时间过长）")
            try:
                await asyncio.wait_for(cond.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                self._counters["acquire_timeouts"] += 1
                raise HarnessTimeoutError("获取运行时租约超时（排队等待时间过长）") from None
        finally:
            self._waiters -= 1

    def _build_manager(self, owner: str, key: str) -> SessionManager:
        """调用工厂并记录创建耗时（失败也计数，便于排查冷启动过慢/失败率）。"""
        started = time.monotonic()
        self._counters["factory_calls"] += 1
        try:
            return self._factory(owner, key)
        except BaseException:
            self._counters["factory_failures"] += 1
            raise
        finally:
            elapsed = time.monotonic() - started
            self._factory_total_s += elapsed
            if elapsed > self._factory_max_s:
                self._factory_max_s = elapsed

    def _note_rebuild_reason(self, reason: str) -> None:
        label = str(reason or "unknown")
        self._rebuild_reasons[label] = self._rebuild_reasons.get(label, 0) + 1

    def _record_acquire(self, started: float) -> None:
        waited = max(0.0, time.monotonic() - started)
        self._counters["acquires"] += 1
        self._wait_total_s += waited
        if waited > self._wait_max_s:
            self._wait_max_s = waited

    def _unhealthy(self, manager: SessionManager) -> bool:
        if self._health_check is None:
            return False
        unhealthy = False
        try:
            result = self._health_check(manager)
            if hasattr(result, "__await__"):  # 只接受同步健康检查；协程不可在此 await
                close = getattr(result, "close", None)
                if callable(close):
                    close()
                logger.warning("health_check 必须是同步函数，已忽略")
                return False
            unhealthy = not bool(result)
        except Exception:  # noqa: BLE001 - 健康检查本身失败按不健康处理
            logger.warning("运行时健康检查异常，按失效处理", exc_info=True)
            unhealthy = True
        if unhealthy:
            self._counters["unhealthy"] += 1
        return unhealthy

    def _pick_victims_locked(self, owner: str, key: str) -> list[_Entry] | None:
        """为新建槽位挑选可淘汰的空闲 LRU 槽位；腾不出名额返回 None（需等待）。"""
        entries = list(self._entries.values())
        total = len(entries)
        need_global = 0
        if self._max_entries > 0 and total + 1 > self._max_entries:
            need_global = total + 1 - self._max_entries
        owner_entries = [e for e in entries if e.owner == owner]
        need_owner = 0
        if self._max_per_owner > 0 and len(owner_entries) + 1 > self._max_per_owner:
            need_owner = len(owner_entries) + 1 - self._max_per_owner
        if need_owner == 0 and need_global == 0:
            return []
        # 只淘汰空闲（未在跑、未 stale 的也在候选中；stale 空闲同样可以回收）
        idle = sorted(
            (e for e in entries if not e.busy and (e.owner, e.key) != (owner, key)),
            key=lambda e: e.last_active,
        )
        owner_idle = [e for e in idle if e.owner == owner]
        chosen = owner_idle[:need_owner]
        if len(chosen) < need_owner:
            return None
        chosen_ids = {id(e) for e in chosen}
        need_total = max(need_owner, need_global)
        for e in idle:
            if len(chosen) >= need_total:
                break
            if id(e) in chosen_ids:
                continue
            chosen.append(e)
            chosen_ids.add(id(e))
        if len(chosen) < need_total:
            return None
        return chosen

    async def _safe_close_all(self, managers: list[SessionManager]) -> None:
        for manager in managers:
            try:
                await asyncio.wait_for(manager.close_all(), timeout=self._close_timeout)
            except asyncio.TimeoutError:
                logger.warning("关闭会话基座超时（%ss），子进程可能残留", self._close_timeout)
            except Exception:  # noqa: BLE001 - 收尾/淘汰路径不向上抛
                logger.exception("关闭会话基座失败")

    # ---- 内部：获取 / 释放 --------------------------------------------

    async def _acquire(
        self, owner: str, key: str, config_fp: str,
        timeout: float | None = None,
        model_source: str | None = None,
    ) -> SessionLease:
        started = time.monotonic()
        deadline = (started + timeout) if (timeout is not None and timeout > 0) else None
        self._counters["attempts"] += 1
        while True:
            cond = self._cond()
            to_close: list[SessionManager] = []
            retry = False
            entry: _Entry | None = None
            rebuilt = False
            async with cond:
                if self._closed:
                    raise HarnessError("RuntimePool 已关闭")
                existing = self._entries.get((owner, key))
                if existing is not None:
                    if existing.busy:
                        await self._wait(cond, deadline)
                        continue
                    if existing.stale or self._unhealthy(existing.manager):
                        self._note_rebuild_reason("stale" if existing.stale else "unhealthy")
                        self._entries.pop((owner, key), None)
                        existing.busy = True  # 已出表，防止被其他等待者再拿到
                        to_close.append(existing.manager)
                        cond.notify_all()
                        retry = True
                    elif (
                        (config_fp and existing.config_fp != config_fp)
                        or (
                            model_source is not None
                            and existing.model_source is not None
                            and existing.model_source != model_source
                        )
                    ):
                        existing.busy = True
                        existing.last_active = time.monotonic()
                        entry = existing
                        rebuilt = True
                    else:
                        existing.busy = True
                        existing.last_active = time.monotonic()
                        entry = existing
                else:
                    victims = self._pick_victims_locked(owner, key)
                    if victims is None:
                        await self._wait(cond, deadline)
                        continue
                    if victims:
                        for victim in victims:
                            self._entries.pop((victim.owner, victim.key), None)
                            victim.busy = True  # 已出表
                            to_close.append(victim.manager)
                        self._counters["evictions"] += len(victims)
                        cond.notify_all()
                        retry = True
                    else:
                        manager = self._build_manager(owner, key)
                        self._counters["created"] += 1
                        entry = _Entry(
                            owner=owner,
                            key=key,
                            manager=manager,
                            config_fp=config_fp,
                            model_source=model_source,
                            last_active=time.monotonic(),
                            busy=True,
                        )
                        self._entries[(owner, key)] = entry

            if retry:
                if to_close:
                    await self._safe_close_all(to_close)
                continue

            assert entry is not None
            if rebuilt:
                old_manager = entry.manager
                new_manager: SessionManager | None = None
                installed = False
                try:
                    await self._safe_close_all([old_manager])
                    new_manager = self._build_manager(owner, key)
                    leaked: SessionManager | None = None
                    async with cond:
                        if self._closed:
                            # 关闭旧基座 / 建新 manager 期间池被 close_all()：
                            # 槽位已被摘除，新 manager 不在池里，必须自己关掉防泄漏
                            entry.busy = False
                            leaked = new_manager
                        else:
                            entry.manager = new_manager
                            entry.config_fp = config_fp
                            entry.model_source = model_source
                            entry.last_active = time.monotonic()
                            installed = True
                    if leaked is not None:
                        new_manager = None  # 交给 leaked 分支关闭，except 不再重复关
                        await self._safe_close_all([leaked])
                        raise HarnessError("RuntimePool 已关闭")
                    self._counters["rebuilds"] += 1
                    self._note_rebuild_reason("config_changed")
                    self._record_acquire(started)
                    return SessionLease(
                        owner=owner, key=key, manager=new_manager,
                        config_fp=config_fp, rebuilt=True, _entry=entry,
                    )
                except BaseException:
                    # ⚠️ 重建期间任何失败 / 取消（**包括 await close 旧 runtime
                    # 时被 cancel**）：槽位绝不能停在 busy=True，也不能继续
                    # 引用已关闭的旧 manager —— 否则等待者永远醒不来、该会话
                    # 永久卡死（idle 回收也跳过 busy 槽位）。
                    # 摘除槽位（下次请求重建）+ 复位 busy + 唤醒等待者。
                    async with cond:
                        current = self._entries.get((owner, key))
                        if current is entry and not installed:
                            self._entries.pop((owner, key), None)
                        if current is entry:
                            entry.busy = False
                        cond.notify_all()
                    if new_manager is not None and not installed:
                        await self._safe_close_all([new_manager])
                    raise
            self._record_acquire(started)
            return SessionLease(
                owner=owner, key=key, manager=entry.manager,
                config_fp=entry.config_fp, rebuilt=False, _entry=entry,
            )

    async def _release(self, lease: SessionLease, *, stale: bool = False) -> None:
        cond = self._cond()
        victim: SessionManager | None = None
        async with cond:
            entry = self._entries.get((lease.owner, lease.key))
            if entry is None or entry.manager is not lease.manager:
                # 期间被 close_all()/invalidate 摘除：已不归池管
                return
            if stale or entry.stale:
                self._entries.pop((lease.owner, lease.key), None)
                victim = entry.manager
                self._counters["stale_releases"] += 1
            else:
                entry.busy = False
                entry.last_active = time.monotonic()
            cond.notify_all()
        if victim is not None:
            await self._safe_close_all([victim])

    # ---- 对外 API ------------------------------------------------------

    @asynccontextmanager
    async def session(
        self,
        *,
        owner: str,
        key: str,
        config_fp: str = "",
        timeout: float | None = None,
        backend: str | None = None,
        config: dict[str, Any] | None = None,
        model_source: str | None = None,
        runtime_identity: str = "",
    ) -> AsyncIterator[SessionLease]:
        """租一个会话的独占运行时。

        用法::

            async with pool.session(owner=owner, key=session_key, config_fp=fp) as lease:
                chat = await lease.manager.resume(session_key, ...)

        同一 ``(owner, key)`` 串行；不同 key 并行；``config_fp`` 变化会重建
        manager（``lease.rebuilt=True``）。lease 体内抛基座崩溃类异常时，
        释放阶段会回收该 runtime，下次请求自动重建。

        ``backend`` / ``config``（1.7，可选）：未传 ``config_fp`` 时由包自动
        计算运行时身份（扩展后端覆盖完整有效配置）；外部传入旧 ``config_fp``
        且指定扩展后端时二者合并，保证相同外部指纹下换程序/账号仍能隔离。
        ``runtime_identity``（1.8.0 审核修复）：显式账号身份参与 native / 扩展
        后端的池指纹，身份变化时重建 manager；custom codex/dsh 保持旧口径。

        ``timeout``：可选等待上限（秒，<=0/None = 不限）。同一会话前一轮未结束、
        或池容量耗尽等待空闲槽位超过上限时，抛 :class:`HarnessTimeoutError`。
        """
        from .identity import ResolvedIdentity, resolve_pool_fingerprint

        if backend is not None:
            from .model_source import model_source_from_config

            config_fp = resolve_pool_fingerprint(
                str(backend), config, config_fp, runtime_identity=runtime_identity,
            )
            # 1.8.0：把模型来源作为槽位维度；custom<->native 即使 config_fp
            # 为空（custom 默认配置）也必须重建，不能复用另一模式的运行时。
            computed_source = model_source_from_config(config).value
            # 调用方显式给了 model_source 时不能静默覆盖（内部只传其一）。
            if model_source is not None and model_source != computed_source:
                raise ValueError(
                    f"model_source={model_source!r} 与 config 的 model_source="
                    f"{computed_source!r} 冲突"
                )
            model_source = computed_source
        elif isinstance(runtime_identity, ResolvedIdentity):
            # 已计算完成的内部身份：直接使用其结构化池指纹，不重复叠加。
            if not config_fp:
                config_fp = runtime_identity.pool_fingerprint()
            if model_source is None:
                model_source = runtime_identity.model_source
        elif runtime_identity:
            # 未给 backend/config 的兼容入口：结构化区分两个字段，不拆分字符串去重。
            from .identity import _structured_pool_identity

            config_fp = _structured_pool_identity(
                "", "", config_fp, str(runtime_identity or ""),
            )
        lease = await self._acquire(
            str(owner), str(key), config_fp, timeout=timeout, model_source=model_source,
        )
        invalidate = False
        try:
            yield lease
        except BaseException as exc:
            invalidate = _should_invalidate(exc)
            raise
        finally:
            await self._release(lease, stale=invalidate)

    async def release_idle(self) -> list[tuple[str, str]]:
        """关闭空闲超时的槽位（只关 runtime，会话状态/原生上下文保留在磁盘）。"""
        if self._idle_timeout <= 0:
            return []
        cond = self._cond()
        now = time.monotonic()
        victims: list[_Entry] = []
        async with cond:
            for (owner, key), entry in list(self._entries.items()):
                if entry.busy:
                    continue  # 正在跑：绝不能关
                if now - entry.last_active < self._idle_timeout:
                    continue
                self._entries.pop((owner, key), None)
                victims.append(entry)
            if victims:
                cond.notify_all()
        for entry in victims:
            await self._safe_close_all([entry.manager])
        if victims:
            self._counters["idle_releases"] += len(victims)
        return [(e.owner, e.key) for e in victims]

    async def invalidate(self, owner: str, key: str | None = None) -> int:
        """显式失效槽位：空闲的立即摘除并关闭；在跑的标 stale，释放时回收。

        Returns: 命中的槽位数。
        """
        cond = self._cond()
        count = 0
        victims: list[SessionManager] = []
        async with cond:
            for (o, k), entry in list(self._entries.items()):
                if o != owner or (key is not None and k != key):
                    continue
                count += 1
                if entry.busy:
                    entry.stale = True
                else:
                    self._entries.pop((o, k), None)
                    victims.append(entry.manager)
            if count:
                cond.notify_all()
        if victims:
            await self._safe_close_all(victims)
        return count

    def touch(self, owner: str, key: str | None = None) -> int:
        """刷新活跃时间（推迟 idle 回收）；返回命中的槽位数。"""
        owner = str(owner)
        now = time.monotonic()
        hit = 0
        for entry in self._entries.values():
            if entry.owner != owner or (key is not None and entry.key != key):
                continue
            entry.last_active = now
            hit += 1
        return hit

    async def close_all(self) -> None:
        """关闭并清空全部槽位（进程退出/测试收尾）；之后池不可再用。"""
        cond = self._cond()
        async with cond:
            self._closed = True
            entries = list(self._entries.values())
            self._entries.clear()
            for entry in entries:
                entry.busy = True
            cond.notify_all()
        await self._safe_close_all([e.manager for e in entries])

    def stats(self, *, include_owners: bool = True) -> dict[str, Any]:
        """可观测快照（供日志 / 监控 / 测试）。

        ``include_owners=False`` 时不返回 owner 明细（健康接口等非授权上下文用）。
        指标口径：
        - ``acquires`` 成功租约数；``avg_acquire_wait_ms`` 含排队等待（同会话串行 /
          容量满等待）的平均耗时；``acquire_timeouts`` 超时次数；
        - ``rebuilds`` 配置变更重建次数；``evictions`` LRU 淘汰次数；
          ``idle_releases`` 空闲回收次数；``unhealthy`` 健康检查判失效次数；
        - ``avg_factory_ms`` SessionManager 创建平均耗时（冷启动参考）。
        """
        owners: dict[str, int] = {}
        busy = 0
        for entry in self._entries.values():
            owners[entry.owner] = owners.get(entry.owner, 0) + 1
            if entry.busy:
                busy += 1
        acquires = self._counters["acquires"]
        factory_calls = self._counters["factory_calls"]
        snapshot: dict[str, Any] = {
            "entries": len(self._entries),
            "busy": busy,
            "idle": len(self._entries) - busy,
            "waiting": self._waiters,
            "closed": self._closed,
            "max_entries": self._max_entries,
            "max_per_owner": self._max_per_owner,
            "metrics": {
                **self._counters,
                "avg_acquire_wait_ms": round(
                    (self._wait_total_s / acquires) * 1000.0, 2
                ) if acquires else 0.0,
                "max_acquire_wait_ms": round(self._wait_max_s * 1000.0, 2),
                "avg_factory_ms": round(
                    (self._factory_total_s / factory_calls) * 1000.0, 2
                ) if factory_calls else 0.0,
                "max_factory_ms": round(self._factory_max_s * 1000.0, 2),
                "rebuild_reasons": dict(self._rebuild_reasons),
            },
        }
        if include_owners:
            snapshot["owners"] = owners
        return snapshot
