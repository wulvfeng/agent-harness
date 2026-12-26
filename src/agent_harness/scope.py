"""任务级 agent 生命周期 —— 从平台 core/agent/__init__.py 原样迁入。

兼容关键：CLOSE_TIMEOUT=30.0、按基座缓存、并发锁、关闭兜底全部逐字保留。
唯一改动：build_agent 走注册表（默认注册 codex/dsh，行为等价），
resolve_backend 支持注入 settings（平台传入），无 Django 时按环境变量回落。
"""

from __future__ import annotations

import asyncio
import logging
import os as _os
from dataclasses import dataclass
from typing import Any

from .config import config_fingerprint
from .errors import HarnessError
from .identity import (
    compute_scope_identities,
    scope_instance_effective_digest,
    scope_native_base_fp,
    scope_request_reuses_cached,
)
from .contracts import AgentBackend
from .model_source import (
    consume_framework_kwargs,
    model_source_from_config,
)
from .registry import HarnessRegistry, create_default_registry

logger = logging.getLogger(__name__)

CLOSE_TIMEOUT = 30.0

def _as_backend(value: Any) -> AgentBackend:
    """仅用于内置两家的严格解析（第三方名字会抛 ValueError）。

    ⚠️ 内部路径不要用它 —— 统一走 `_resolve_target()`，它会把未知名字交给
    注册表，从而支持第三方基座。
    """
    if isinstance(value, AgentBackend):
        return value
    return AgentBackend.parse(value)

def resolve_backend(settings_obj: Any = None) -> AgentBackend:
    """读配置决定默认基座。

    取值优先级（与抽取前逐字一致，再补齐独立使用场景）：
        1. 显式注入的 settings 对象（平台可选调用方式）
        2. Django settings（平台默认路径 —— 与旧实现 `getattr(settings, ...)` 相同）
        3. 环境变量 GEN_AGENT_BACKEND（无 Django 的独立使用）
        4. 默认 codex

    ⚠️ 第 2 步不可省：平台的 GEN_AGENT_BACKEND 虽然是 env_str 读环境变量得到的，
    但 `override_settings(GEN_AGENT_BACKEND=...)`（测试）与 settings 里硬编码的场景
    都只改 settings、不改环境变量 —— 少了这一步这两种配置会静默失效。
    """
    raw = None
    if settings_obj is not None:
        raw = getattr(settings_obj, "GEN_AGENT_BACKEND", None)
    else:
        try:
            from django.conf import settings as _dj_settings

            # 未配置 Django 时 LazySettings 会抛 ImproperlyConfigured → 落到 env 分支
            raw = getattr(_dj_settings, "GEN_AGENT_BACKEND", None)
        except Exception:  # noqa: BLE001 - ImportError / ImproperlyConfigured 都回落
            raw = None
    if raw is None:
        raw = _os.environ.get("GEN_AGENT_BACKEND")
    return AgentBackend.parse(raw)


def _resolve_target(backend: Any) -> str:
    """把 backend 归一成**注册表键**（字符串）。

    内置 codex/dsh 走 AgentBackend 枚举校验（保留「拼错就报错」的严格性）；
    其它名字原样交给注册表 —— 这样第三方基座才能通过标准入口使用。
    """
    if backend is None:
        return resolve_backend().value
    if isinstance(backend, AgentBackend):
        return backend.value
    text = str(backend).strip().lower()
    try:
        return AgentBackend(text).value
    except ValueError:
        return text


#: backend + transport='acp' → 规范注册名。省略/None 的 transport 走原默认基座。
_ACP_BACKENDS: dict[str, str] = {
    "codex": "codex-acp",
    "dsh": "dsh-acp",
}
_KNOWN_TRANSPORTS = frozenset({"sdk", "acp"})


def resolve_target(
    backend: Any,
    *,
    transport: str | None = None,
    registry: HarnessRegistry | None = None,
) -> str:
    """把 backend + transport 解析成**唯一规范注册名**（B1，1.4）。

    - ``transport`` 省略 / ``sdk``：完全走旧的 :func:`_resolve_target` 语义，
      codex/dsh 保持原默认值，未知名透传给注册表。老调用零行为变化。
    - ``transport='acp'``：codex→codex-acp、dsh→dsh-acp；显式 ``acp`` 基座
      原样返回；``llm`` 基座不接受 acp（提前报错，禁止静默改走默认基座）。
    - 直接传规范注册名（``codex-acp`` / ``llm`` 等）时 ``transport`` 必须省略，
      避免双重指定产生歧义。

    解析只产出名字，**不在这里 build**：目标是否启用由传入的 ``registry``
    决定（``registry.get`` 会对未注册项抛清晰错误）。不传 registry 时不校验，
    由后续 build_agent 用默认表报错 —— 保证“未启用提前报错”且不会静默降级。
    """
    target = _resolve_target(backend)
    if transport is None:
        return target

    t = str(transport).strip().lower()
    if t not in _KNOWN_TRANSPORTS:
        raise ValueError(
            f"未知 transport={transport!r}；可选: {', '.join(sorted(_KNOWN_TRANSPORTS))}"
        )

    # 已经是规范注册名（如 codex-acp/llm/acp）时，transport 只能与其一致或省略。
    if target in _ACP_BACKENDS.values() or target in ("acp", "llm"):
        expected = "acp" if target != "llm" else "sdk"
        if t != expected:
            raise ValueError(
                f"backend={target!r} 与 transport={transport!r} 冲突；"
                f"该注册名要求 transport={expected!r} 或省略"
            )
        return target

    if t == "sdk":
        # 显式 sdk：codex/dsh 原样；未知第三方名也原样（transport 不参与）。
        return target

    # transport='acp'：codex/dsh 映射到 ACP 预设；未知名拒绝（禁止静默改基座）。
    mapped = _ACP_BACKENDS.get(target)
    if mapped is None:
        raise ValueError(
            f"backend={target!r} 不支持 transport='acp'；"
            "ACP 仅适用于 codex / dsh / acp"
        )
    if registry is not None:
        registry.get(mapped)  # 未启用时提前抛清晰错误
    return mapped


def build_agent(
    backend: Any,
    *,
    config: dict[str, Any] | None = None,
    logger: logging.Logger | None = None,
    registry: HarnessRegistry | None = None,
    transport: str | None = None,
    **kwargs: Any,
) -> Any:
    """构造（未启动）指定基座的实例。默认注册表含 codex / dsh。

    Args:
        backend: 基座名；None = 按 settings 默认；支持第三方注册名。
        registry: 自定义注册表（含第三方基座时必须传，否则用内置两家）。
        transport: 接入方式（``sdk``/``acp``）；省略 = 原默认。显式 acp 需
            传入含扩展基座的 registry（如 create_extended_registry(acp=True)）。
        **kwargs: 透传给工厂（如 `user_input_handler=`）。
    """
    reg = registry or create_default_registry()
    key = resolve_target(backend, transport=transport, registry=reg)
    # 1.8.0：模型来源在配置校验阶段 fail-closed（非法值 / 不支持 / native 冲突）。
    # 必须先于 reg.build：不让未安装的 SDK 或无效请求把错误拖到构造之后。
    # 统一消费框架拥有的 model_source / Home 参数：校验一致性后合入有效 config，
    # 不把框架参数透传给不接受它们的底层 SDK / Runtime 构造函数。
    effective_config, rest_kwargs = consume_framework_kwargs(
        key, config, kwargs, capabilities=reg.capabilities(key),
    )
    return reg.build(key, config=effective_config, logger_=logger, **rest_kwargs)

@dataclass
class _InitState:
    """一个由 Scope 统一拥有的初始化任务及其等待者状态（第四轮审核）。"""

    backend: str
    identity_key: tuple[str, str, str]
    fp: str
    model_source: str
    task: "asyncio.Task[Any]"
    waiters: int = 0
    abandoned: bool = False


class TaskAgentScope:
    """任务级 agent 持有者：一个生成任务期间的 agent 池。

    用法（推荐 async with，退出自动 close）：

        async with TaskAgentScope() as scope:
            agent = await scope.get("codex", config=cfg)

    也可以手动管理：

        scope = TaskAgentScope()
        try:
            agent = await scope.get("dsh", config=cfg)
        finally:
            await scope.close()

    语义要点：
        - `get(backend, config=...)` 首次调用时 build + start，之后命中缓存；
        - 同一基座只会有一个实例（一个任务 = 一个用户 = 每基座一个激活 key）；
          ⚠️ 因此 config 里的 model 只是**构建默认**——模型是步骤级解析的，
          实际模型由调用方在 `session(model=...)` 按会话传入（codex 线程级生效；
          dsh 由适配层按 (cwd, model) 分槽拉起子进程）；
        - `close()` 关闭**池里实际持有的**所有 agent，各自带超时、失败不向上抛。

    并发安全：每个基座一把 asyncio.Lock，codex 与 dsh 可并行启动、互不等待；
    同一基座的并发首次调用不会各起一个子进程。
    """

    def __init__(
        self,
        logger: logging.Logger | None = None,
        registry: HarnessRegistry | None = None,
    ) -> None:
        self._logger = logger
        # 注册表可在构造时注入（含第三方基座）；None = 内置 codex/dsh
        self._registry = registry
        # key 用字符串：内置是 "codex"/"dsh"，第三方是其注册名
        self._agents: dict[str, Any] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # 每个基座构建时的配置指纹（0.4.0）：get() 收到**不同的显式 config**
        # 时重建实例 —— 修复「config 只在首次构建生效」的静默忽略问题。
        self._config_fps: dict[str, str] = {}
        # 1.8.0：缓存实例对应的 model_source；模式切换必须重建（即使 config=None）。
        self._model_sources: dict[str, str] = {}
        # 1.8.0 第七轮：已缓存实例“创建时的实际有效配置摘要”（只存哈希，不存明文配置/凭据），
        # 与 _agents / _config_fps 同生共死；用于把旧实例身份与当前请求有效配置比较，
        # 绝不重读当前默认配置去推断已创建实例的身份。
        self._effective_digests: dict[str, str] = {}
        # 1.8.0 第八轮：内置 DSH native 缓存实例的完整原生账号身份维度摘要（与配置快照分离），
        # 防止运行配置投影相等时覆盖 runtime_identity / native_identity 切换。
        self._native_base_fps: dict[str, str] = {}
        # 1.8.0 第二轮审核：防止 close() 与进行中的 start() 并发造成实例残留。
        self._closed = False
        # 1.8.0 第四轮审核：每个 backend 最多一个活跃初始化状态，关联有效身份与等待者。
        self._initializing: dict[str, _InitState] = {}
        # 唯一共享关闭任务：调用方取消 close() 不会中断 Scope 自己的整体清理。
        self._close_task: asyncio.Task[None] | None = None
        # 后台清理任务的强引用集合：完成后移除，确保无未消费异常/无管理任务。
        self._bg_tasks: set[asyncio.Future[Any]] = set()

    async def __aenter__(self) -> "TaskAgentScope":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    @property
    def registry(self) -> HarnessRegistry | None:
        """本 scope 使用的注册表（B1）：供 SessionManager 在仅注入 scope 时
        查询同一份能力声明，避免「构建用扩展表、能力查询用默认表」的不一致。"""
        return self._registry

    async def get(
        self,
        backend: AgentBackend | str | None,
        *,
        config: dict[str, Any] | None = None,
        transport: str | None = None,
        runtime_identity: str = "",
        **kwargs: Any,
    ) -> Any:
        """取（必要时构建并启动）指定基座的 agent。

        Args:
            backend: 目标基座；None = 按 settings 默认；支持第三方注册名。
            config: 接入点配置；None = 未指定新配置（已有实例时按方向性规则兼容复用；
                若旧实例是未指定配置创建的默认实例而新请求带显式配置，则重建使新配置生效）。
            transport: 接入方式（``sdk``/``acp``）；省略 = 原默认。缓存 key 用
                解析后的规范注册名，故 codex 与 codex-acp 是两个独立实例。
            runtime_identity: 调用方显式账号/配置身份；仅参与复用判断，不传给
                SDK 工厂。native 与扩展后端会与自动身份幂等合并；custom
                codex/dsh 仍按旧 config_fingerprint 语义（忽略该参数）。
            **kwargs: 透传给工厂（如 `user_input_handler=`）。影响最终运行时配置的
                合法工厂覆盖参数参与身份判断（变化会触发重建或并发冲突）；动态回调
                （如 `user_input_handler`）不触发缓存重建。

        Returns:
            Any: 已启动的 agent（满足 AgentRuntime 契约）。
        """
        target = resolve_target(
            backend, transport=transport, registry=self._registry,
        )
        # Home / model_source 工厂参数先合入有效配置，保证缓存身份与最终 SDK 一致。
        cap = self._registry.capabilities(target) if self._registry is not None else None
        effective_config, rest_kwargs = consume_framework_kwargs(
            target, config, kwargs, capabilities=cap,
        )
        # 第五轮：缓存复用 fp 与并发初始化 init_identity 统一由 compute_scope_identities
        # 计算——DSH 内置工厂按最终 merged 运行时投影（真实合并优先级，config 与 kwargs
        # 同效），其他后端保留 legacy fp 兼容并规范化 model_source / Home 等价形式。
        builtin_dsh = target == "dsh" and (
            self._registry is None
            or getattr(self._registry.get(target).factory, "_builtin_backend", None) == "dsh"
        )
        fp, cfg_digest, new_source = compute_scope_identities(
            target, effective_config, rest_kwargs, runtime_identity,
            builtin_dsh=builtin_dsh,
        )
        init_identity = (new_source, cfg_digest, fp)
        lock = self._locks.get(target)
        if lock is None:
            # 判断与赋值之间无 await，单线程事件循环里天然原子
            lock = asyncio.Lock()
            self._locks[target] = lock
        old_to_close: Any = None
        old_closed = asyncio.Event()
        old_closed.set()
        state: _InitState | None = None
        async with lock:
            if self._closed:
                raise HarnessError("TaskAgentScope 已关闭")
            current = self._agents.get(target)
            if current is not None:
                old_fp = self._config_fps.get(target, "")
                old_source = self._model_sources.get(target, "custom")
                # 方向性复用规则（第六轮）：
                # - 新请求未指定配置（fp 为空，含仅动态回调）→ 沿用已有实例；
                # - 旧实例为无配置默认实例（old_fp 为空），新请求带显式有效配置 → 重建使新配置生效，
                #   除非能证明新请求与默认实例的最终运行时配置完全等价；
                # 1.8.0：custom <-> native 是模式切换，无条件重建。
                new_base_fp = (
                    scope_native_base_fp(
                        target, effective_config, runtime_identity, builtin_dsh=True,
                    )
                    if new_source == "native" and builtin_dsh else ""
                )
                if (
                    new_source == old_source
                    and not getattr(current, "_closed", False)
                    and scope_request_reuses_cached(
                        target, fp, cfg_digest, old_fp,
                        cached_effective_digest=self._effective_digests.get(target, ""),
                        new_source=new_source,
                        cached_base_fp=self._native_base_fps.get(target, ""),
                        new_base_fp=new_base_fp,
                        effective_config=effective_config, rest_kwargs=rest_kwargs,
                        runtime_identity=runtime_identity, builtin_dsh=builtin_dsh,
                    )
                ):
                    return current
                self._agents.pop(target, None)
                self._config_fps.pop(target, None)
                self._model_sources.pop(target, None)
                self._effective_digests.pop(target, None)
                self._native_base_fps.pop(target, None)
                old_to_close = current
                old_closed = asyncio.Event()
            active = self._initializing.get(target)
            if active is not None and (active.task.done() or active.abandoned):
                # 已完成或已废弃的初始化不再占用当前身份槽；旧任务回调按 state 身份
                # 判断，不会误删新登记。
                self._initializing.pop(target, None)
                active = None
            if active is not None:
                if active.identity_key != init_identity:
                    # 同一 Scope / backend 当前 API 无租约语义，不能为了切换身份关闭
                    # 已交付或正在初始化的实例；明确拒绝并发身份冲突，绝不返回错误账号。
                    raise HarnessError(
                        f"backend={target!r} 正在以另一份有效身份初始化；"
                        "同一 TaskAgentScope 不支持不同身份并发初始化，"
                        "请等待当前初始化完成后重试，或为不同账号使用独立 Scope"
                    )
                state = active
            else:
                state = _InitState(
                    backend=target, identity_key=init_identity,
                    fp=fp, model_source=new_source, task=None,  # type: ignore[arg-type]
                )
                state.task = asyncio.ensure_future(
                    self._initialize_agent(
                        target, effective_config, rest_kwargs, fp, new_source,
                        old_closed, state, cfg_digest=cfg_digest, builtin_dsh=builtin_dsh,
                        native_base_fp=(
                            scope_native_base_fp(
                                target, effective_config, runtime_identity, builtin_dsh=True,
                            )
                            if new_source == "native" and builtin_dsh else ""
                        ),
                    )
                )
                self._initializing[target] = state
                state.task.add_done_callback(
                    self._make_init_done_callback(target, state)
                )
            state.waiters += 1
        # 锁外关闭旧实例：close() 无需等待初始化锁，避免长时间 start() 阻塞收尾。
        if old_to_close is not None:
            try:
                await self._close_old_on_rebuild(old_to_close, target)
            except asyncio.CancelledError:
                self._release_waiter(target, state)
                raise
            finally:
                old_closed.set()
        try:
            # 共享初始化任务由 Scope 拥有，单个等待者取消不得传播给其他等待者。
            instance = await asyncio.shield(state.task)
        except BaseException:
            self._release_waiter(target, state)
            raise
        self._release_waiter(target, state)
        # SDK 吞掉取消信号仍返回成功时，不能把已取消的调用伪装成成功（也不回填缓存）。
        current_task = asyncio.current_task()
        if current_task is not None and current_task.cancelling():
            raise asyncio.CancelledError()
        if self._closed or self._agents.get(target) is not instance:
            raise HarnessError("TaskAgentScope 已关闭或初始化结果已失效")
        return instance

    def _make_init_done_callback(self, target: str, state: _InitState):
        """仅当登记仍是本 state 时才移除，避免旧任务回调误删新初始化任务。"""
        def _done(done: "asyncio.Future[Any]") -> None:
            if self._initializing.get(target) is state:
                self._initializing.pop(target, None)
            self._bg_tasks.discard(done)
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                logger.debug(
                    "agent 基座初始化退出: backend=%s: %s",
                    target, type(exc).__name__,
                )
        return _done

    def _release_waiter(self, target: str, state: _InitState) -> None:
        """释放一个等待者；最后一个等待者退出时由 Scope 回收未完成的初始化。"""
        if state.waiters > 0:
            state.waiters -= 1
        if state.waiters == 0 and not state.task.done() and not state.abandoned:
            state.abandoned = True
            state.task.cancel()
            self._track_bg_task(state.task, target)

    def _track_bg_task(self, task: "asyncio.Future[Any]", target: str) -> None:
        """后台清理任务的强引用生命周期管理：完成后移除并安全消费异常。"""
        def _consume(done: "asyncio.Future[Any]") -> None:
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                if isinstance(exc, HarnessError):
                    logger.debug(
                        "后台初始化因 Scope 关闭退出: backend=%s", target,
                    )
                else:
                    logger.warning(
                        "后台关闭 agent 失败: backend=%s: %s",
                        target, type(exc).__name__,
                    )

        if task.done():
            _consume(task)
            return
        self._bg_tasks.add(task)

        def _done(done: "asyncio.Future[Any]") -> None:
            self._bg_tasks.discard(done)
            _consume(done)

        task.add_done_callback(_done)

    def _detach_close_task(self, task: "asyncio.Future[Any]", target: str) -> None:
        self._track_bg_task(task, target)

    async def _initialize_agent(
        self,
        target: str,
        effective_config: dict[str, Any],
        rest_kwargs: dict[str, Any],
        fp: str,
        new_source: str,
        old_closed: asyncio.Event,
        state: _InitState,
        cfg_digest: str = "",
        builtin_dsh: bool = False,
        native_base_fp: str = "",
    ) -> Any:
        """Scope 拥有的初始化任务：仅在自身仍为当前有效登记且仍有等待者时写缓存。"""
        await old_closed.wait()
        instance = build_agent(
            target,
            config=effective_config,
            logger=self._logger,
            registry=self._registry,
            **rest_kwargs,
        )
        try:
            await instance.start()
        except BaseException as exc:
            externally_cancelled = await self._cleanup_failed_start(instance, target)
            if externally_cancelled and not isinstance(exc, asyncio.CancelledError):
                raise asyncio.CancelledError() from exc
            raise
        # 写入缓存前确认任务归属、等待者与 Scope 状态：废弃/过期结果绝不回填缓存。
        if (
            self._closed
            or state.abandoned
            or state.waiters <= 0
            or self._initializing.get(target) is not state
        ):
            await self._cleanup_failed_start(instance, target)
            raise HarnessError("TaskAgentScope 已关闭或初始化结果已失效")
        # 在 start 成功且归属校验通过后，从实际创建的实例配置计算创建时摘要，与实例一并登记。
        eff_digest = scope_instance_effective_digest(
            target, instance, cfg_digest, builtin_dsh=builtin_dsh,
        )
        self._agents[target] = instance
        if fp:
            self._config_fps[target] = fp
        self._model_sources[target] = new_source
        if eff_digest:
            self._effective_digests[target] = eff_digest
        else:
            self._effective_digests.pop(target, None)
        if native_base_fp:
            self._native_base_fps[target] = native_base_fp
        else:
            self._native_base_fps.pop(target, None)
        logger.info("agent 基座已启动: backend=%s", target)
        return instance

    async def _close_old_on_rebuild(self, agent: Any, target: str) -> None:
        """重建前关闭旧实例（带超时 / shield / 后台持有，不覆盖调用方取消）。"""
        close_task = asyncio.ensure_future(agent.close())
        try:
            await asyncio.wait_for(
                asyncio.shield(close_task), timeout=CLOSE_TIMEOUT,
            )
            logger.info("agent 基座配置变更，已重建: backend=%s", target)
        except asyncio.TimeoutError:
            logger.warning(
                "重建前关闭旧 agent 超时（%ss），子进程可能残留: backend=%s",
                CLOSE_TIMEOUT, target,
            )
            self._track_bg_task(close_task, target)
        except asyncio.CancelledError:
            self._track_bg_task(close_task, target)
            raise
        except Exception:  # noqa: BLE001 - 关闭失败不阻断重建
            logger.exception("重建前关闭旧 agent 失败: backend=%s", target)

    async def _cleanup_failed_start(self, instance: Any, target: str) -> bool:
        """构造成功但 start 失败/取消时清理实例，绝不覆盖原始异常。

        严格区分「调用方取消当前任务」（current_task().cancelling() > 0）与
        「清理任务自身抛出 CancelledError」：后者不是外部取消，不得替换原始启动异常。
        返回是否检测到真实的外部取消。
        """
        close_task = asyncio.ensure_future(instance.close())
        try:
            await asyncio.wait_for(
                asyncio.shield(close_task), timeout=CLOSE_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "启动失败后关闭 agent 超时（%ss），后台继续收尾: backend=%s",
                CLOSE_TIMEOUT, target,
            )
            self._track_bg_task(close_task, target)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            externally_cancelled = bool(current is not None and current.cancelling())
            self._track_bg_task(close_task, target)
            return externally_cancelled
        except Exception:  # noqa: BLE001 - 清理失败不得掩盖原始启动异常
            logger.exception("启动失败后关闭 agent 异常: backend=%s", target)
        return False

    async def _close_agent(self, agent: Any, target: str) -> None:
        try:
            await asyncio.wait_for(agent.close(), timeout=CLOSE_TIMEOUT)
            logger.info("agent 基座已关闭: backend=%s", target)
        except asyncio.TimeoutError:
            logger.warning(
                "关闭 agent 基座超时（%ss），放弃等待 —— 子进程可能残留: backend=%s",
                CLOSE_TIMEOUT,
                target,
            )
        except Exception:  # noqa: BLE001
            logger.exception("关闭 agent 基座失败: backend=%s", target)

    async def close(self) -> None:
        """幂等关闭整个 Scope：所有调用方等待同一个 Scope 拥有的关闭任务。

        单个 close() 调用方被取消只取消自己的等待，不中断整体清理；
        后续再次 close() 可以继续等待同一关闭流程，已启动实例不会残留。
        """
        self._closed = True
        if self._close_task is None:
            self._close_task = asyncio.ensure_future(self._do_close())
        await asyncio.shield(self._close_task)

    async def _do_close(self) -> None:
        """唯一实际关闭流程：有界取消初始化任务并关闭所有已缓存实例。"""
        init_tasks = [
            state.task for state in list(self._initializing.values())
            if not state.task.done()
        ]
        for state in self._initializing.values():
            state.abandoned = True
        for task in init_tasks:
            task.cancel()
        if init_tasks:
            _done, pending = await asyncio.wait(
                init_tasks, timeout=CLOSE_TIMEOUT,
            )
            for task in pending:
                self._track_bg_task(task, "init")
            for task in init_tasks:
                if task.done() and not task.cancelled():
                    # done_callback 已消费异常，这里再取一次防止告警
                    task.exception()

        to_close: list[tuple[str, Any]] = []
        for target in list(self._agents):
            agent = self._agents.pop(target, None)
            if agent is not None:
                to_close.append((target, agent))
        self._config_fps.clear()
        self._model_sources.clear()
        self._effective_digests.clear()
        self._native_base_fps.clear()
        if to_close:
            tasks = [
                asyncio.ensure_future(self._close_agent(agent, target))
                for target, agent in to_close
            ]
            _done, pending = await asyncio.wait(tasks, timeout=CLOSE_TIMEOUT)
            for task in pending:
                self._track_bg_task(task, "close")
            for task in tasks:
                if task.done() and not task.cancelled():
                    task.exception()
        self._locks.clear()
