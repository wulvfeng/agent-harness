"""任务级 agent 生命周期 —— 从平台 core/agent/__init__.py 原样迁入。

兼容关键：CLOSE_TIMEOUT=30.0、按基座缓存、并发锁、关闭兜底全部逐字保留。
唯一改动：build_agent 走注册表（默认注册 codex/dsh，行为等价），
resolve_backend 支持注入 settings（平台传入），无 Django 时按环境变量回落。
"""

from __future__ import annotations

import asyncio
import logging
import os as _os
from typing import Any

from .config import config_fingerprint
from .identity import resolve_runtime_identity
from .contracts import AgentBackend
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
    return reg.build(key, config=config, logger_=logger, **kwargs)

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
        **kwargs: Any,
    ) -> Any:
        """取（必要时构建并启动）指定基座的 agent。

        Args:
            backend: 目标基座；None = 按 settings 默认；支持第三方注册名。
            config: 接入点配置；None = 系统默认。仅在**首次**构建该基座时生效，
                之后命中缓存（一个任务内同一基座只有一个实例）。
            transport: 接入方式（``sdk``/``acp``）；省略 = 原默认。缓存 key 用
                解析后的规范注册名，故 codex 与 codex-acp 是两个独立实例。
            **kwargs: 透传给工厂（如 `user_input_handler=`），同样只在首次构建生效。

        Returns:
            Any: 已启动的 agent（满足 AgentRuntime 契约）。
        """
        target = resolve_target(
            backend, transport=transport, registry=self._registry,
        )
        lock = self._locks.get(target)
        if lock is None:
            # 判断与赋值之间无 await，单线程事件循环里天然原子
            lock = asyncio.Lock()
            self._locks[target] = lock
        async with lock:
            current = self._agents.get(target)
            # P1-2：扩展后端用自动身份解析（含 command/凭据值），原生后端
            # 仍走 config_fingerprint（逐字不变）。
            fp = resolve_runtime_identity(target, config)
            if current is not None:
                old_fp = self._config_fps.get(target, "")
                # 两边都有显式配置且不同 → 重建；config=None / 初次无配置 →
                # 沿用已有实例（不让不传 config 的调用把已建实例顶掉）。
                if not (fp and old_fp and fp != old_fp):
                    return current
                self._agents.pop(target, None)
                self._config_fps.pop(target, None)
                try:
                    await asyncio.wait_for(current.close(), timeout=CLOSE_TIMEOUT)
                    logger.info("agent 基座配置变更，已重建: backend=%s", target)
                except asyncio.TimeoutError:
                    logger.warning(
                        "重建前关闭旧 agent 超时（%ss），子进程可能残留: backend=%s",
                        CLOSE_TIMEOUT, target,
                    )
                except Exception:  # noqa: BLE001 - 关闭失败不阻断重建
                    logger.exception("重建前关闭旧 agent 失败: backend=%s", target)
                current = None
            if current is None:
                instance = build_agent(
                    target,
                    config=config,
                    logger=self._logger,
                    registry=self._registry,
                    **kwargs,
                )
                await instance.start()
                self._agents[target] = instance
                if fp:
                    self._config_fps[target] = fp
                logger.info("agent 基座已启动: backend=%s", target)
        return self._agents[target]

    async def close(self) -> None:
        """关闭池中所有 agent 并释放资源（幂等）。

        关闭失败 / 超时都**不向上抛**：这是收尾路径，抛异常会让「优雅退出」变成
        「带错误退出」，而调用方此时已无事可做（只能记日志）。超时只警告子进程
        可能残留，便于排查。
        """
        targets = list(self._agents)
        for target in targets:
            agent = self._agents.pop(target, None)
            if agent is None:
                continue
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
        self._locks.clear()
        self._config_fps.clear()
