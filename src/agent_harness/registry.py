"""基座注册表 —— 替代 build_agent() 的硬编码 if/else。

兼容关键：默认注册 codex / dsh 两家，行为与现有 build_agent 完全一致。
第三方基座通过 register() 加入，不改工厂代码。

⚠️ 本模块零 Django 依赖：settings 读取由调用方（平台）注入 config，
本层只认纯 dict。重复注册同名会报错，防止第三方包覆盖内置基座。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HarnessSpec:
    """一个基座的描述：名字 + 构造器 + 能力声明。

    config 是纯 dict（接入点配置），logger 可选。构造器返回未启动的
    AgentRuntime 实例 —— 启动统一由 TaskAgentScope 负责。

    capabilities 是可选的能力声明（Phase 5）：由注册表承载，
    适配器实例无需改动 → 对现有 codex/dsh 零侵入。
    """

    name: str
    factory: Callable[..., Any]
    capabilities: Any = None

    def build(
        self,
        *,
        config: dict[str, Any] | None = None,
        logger_: Any = None,
        **kwargs: Any,
    ) -> Any:
        """调用工厂。**kwargs 透传（如 `user_input_handler=`），默认不传任何额外参数。"""
        if kwargs:
            return self.factory(config=config, logger=logger_, **kwargs)
        return self.factory(config=config, logger=logger_)


class HarnessRegistry:
    """基座注册表（进程级单例由 create_default_registry 提供）。"""

    def __init__(self) -> None:
        self._specs: dict[str, HarnessSpec] = {}

    def register(self, spec: HarnessSpec, *, replace: bool = False) -> None:
        key = spec.name.strip().lower()
        if key in self._specs and not replace:
            raise ValueError(f"基座已注册: {key}（如需覆盖请显式 replace=True）")
        self._specs[key] = spec

    def get(self, name: str) -> HarnessSpec:
        key = (name or "").strip().lower()
        if key not in self._specs:
            supported = ", ".join(sorted(self._specs)) or "(空)"
            raise ValueError(f"未知基座: {name!r}；已注册: {supported}")
        return self._specs[key]

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._specs))

    def capabilities(self, name: str) -> Any:
        """查询基座能力声明。

        ⚠️ 第三方未声明 capabilities 时返回**保守默认值**（全 False、无沙盒档位），
        而不是 None —— 否则调用方 `.supports(...)` 会 AttributeError。
        语义：未声明 = 什么都不支持，调用方据此走安全降级路径。
        """
        declared = self.get(name).capabilities
        if declared is not None:
            return declared
        from .capabilities import HarnessCapabilities

        return HarnessCapabilities()

    def build(
        self,
        name: str,
        *,
        config: dict[str, Any] | None = None,
        logger_: Any = None,
        **kwargs: Any,
    ) -> Any:
        return self.get(name).build(config=config, logger_=logger_, **kwargs)


def create_default_registry() -> HarnessRegistry:
    """注册内置两家。惰性 import SDK，避免装 codex 时被 dsh 依赖拖累。"""
    reg = HarnessRegistry()

    def _codex(*, config=None, logger=None, **kwargs):
        from .backends.codex import build_codex_agent

        return build_codex_agent(config=config, logger=logger, **kwargs)

    def _dsh(*, config=None, logger=None, **kwargs):
        from .backends.dsh import build_dsh_agent

        return build_dsh_agent(config=config, logger=logger, **kwargs)

    # 能力声明（Phase 5）：只声明，不改变任何默认行为。
    # codex 仍默认 Sandbox.full_access；dsh 仍默认 danger-full-access。
    from .capabilities import HarnessCapabilities, SandboxLevel

    reg.register(HarnessSpec(
        "codex", _codex,
        capabilities=HarnessCapabilities(
            sandbox_levels=(
                SandboxLevel.READ_ONLY,
                SandboxLevel.WORKSPACE_WRITE,
                SandboxLevel.FULL_ACCESS,
            ),
            sandbox_scope="per_turn",
            interrupt=True,     # turn_interrupt 原生支持
            steer=True,         # turn_steer 原生支持
            user_input=True,    # 裸 request（仅 Plan 模式），适配器补类型
            apply_skills=True,
            stream_items=True,
            structured_output=True,
            event_stream=True,
            skills_at_session_start=False,
            # 会话恢复：codex 的 thread 归档在 CODEX_HOME，退出即归档，
            # 恢复走 unarchive→resume；恢复时 sandbox/cwd/model 沿用原线程。
            # ⚠️ model 必须进指纹：resume 不透传 model（沿用旧线程设置），
            #   不比对会让「换模型」静默沿用旧模型；也保证平台换模型时重建
            #   会话并走历史回放（与工作流 _reusable_thread_id 规则一致）。
            resume=True,
            resume_scope="thread",
            resume_requires=("session_id", "model"),
            portable_export=True,
        ),
    ))
    reg.register(HarnessSpec(
        "dsh", _dsh,
        capabilities=HarnessCapabilities(
            sandbox_levels=(
                SandboxLevel.READ_ONLY,
                SandboxLevel.WORKSPACE_WRITE,
                SandboxLevel.FULL_ACCESS,
            ),
            sandbox_scope="per_session",   # DSH_PERMISSION_MODE 进程级，换档换进程
            interrupt=False,    # wire 未暴露 cancel（内核有 agent.cancel）
            steer=False,
            # 0.2.2rc2 起 DeepSeekHarnessConfig 提供 on_user_question，
            # 运行时把 `user-question/ask` 交给独立线程应答（不阻塞 reader）。
            # 实际是否启用取决于是否注入 handler（build_dsh_agent(user_input_handler=...)
            # 或 config["user_input_handler"]）；不传则运行时不发问答请求，行为不变。
            user_input=True,
            apply_skills=True,
            stream_items=False,
            structured_output=False,
            event_stream=True,
            skills_at_session_start=True,
            # 会话恢复：dsh 的 session 持久化在 DSH_HOME，resume 与续跑分离；
            # 运行时槽位 key = (cwd, model, skills, permission_mode) 必须一致。
            resume=True,
            resume_scope="session",
            resume_requires=("session_id", "cwd", "model", "skills", "sandbox"),
            portable_export=True,
        ),
    ))
    return reg
