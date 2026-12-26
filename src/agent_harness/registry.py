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
        spec = self.get(name)
        instance = spec.build(config=config, logger_=logger_, **kwargs)
        # P1-8：把注册表静态能力注入支持能力协商的实例（不回写全局 spec，
        # 不向第三方工厂强加不兼容参数——只调用可选 setter/写可选属性）。
        cap = spec.capabilities
        if cap is not None:
            setter = getattr(instance, "set_declared_capabilities", None)
            if callable(setter):
                try:
                    setter(cap)
                except Exception:  # noqa: BLE001 - 能力注入失败不影响构建
                    logger.warning("注入静态能力失败: backend=%s", name, exc_info=True)
            elif hasattr(instance, "_declared_capabilities"):
                try:
                    instance._declared_capabilities = cap
                except Exception:  # noqa: BLE001
                    pass
        return instance


def create_default_registry() -> HarnessRegistry:
    """注册内置两家。惰性 import SDK，避免装 codex 时被 dsh 依赖拖累。"""
    reg = HarnessRegistry()

    def _codex(*, config=None, logger=None, **kwargs):
        from .backends.codex import build_codex_agent

        return build_codex_agent(config=config, logger=logger, **kwargs)

    def _dsh(*, config=None, logger=None, **kwargs):
        from .backends.dsh import build_dsh_agent

        return build_dsh_agent(config=config, logger=logger, **kwargs)

    # 标记内置工厂：Scope 仅对内置 DSH 工厂套用真实 DSH 配置合并投影，
    # 第三方自定义注册表即使占用 "dsh" 键也不会被强行按内置语义解释。
    _codex._builtin_backend = "codex"  # type: ignore[attr-defined]
    _dsh._builtin_backend = "dsh"  # type: ignore[attr-defined]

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
            # MCP 凭据承载：codex 原生支持 header/env，不支持 URL query（实测）。
            mcp_carrier_locations=("header", "env"),
            # 1.8.0：native 复用官方 Codex 登录/配置；允许指定原生模型 id。
            # 认证状态可经官方 account/read 查询（不发起模型请求）。
            supported_model_sources=("custom", "native"),
            native_model_override=True,
            auth_status_check=True,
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
            # MCP 凭据承载：dsh 原生支持 header/query/env（实测 0.2.1rc2）。
            mcp_carrier_locations=("header", "query", "env"),
            # 1.8.0：native 复用官方 DSH_HOME / 环境凭据；SDK 无认证状态查询。
            supported_model_sources=("custom", "native"),
            native_model_override=True,
        ),
    ))
    return reg


# ---- 扩展后端（B1，1.4）------------------------------------------------
# codex 的 MCP 承载能力也在此显式声明（与 mcp.placement_supported 的实测一致）。
# 老的 create_default_registry() 语义逐字不变：names() == ("codex", "dsh")。

#: 扩展注册名 → (模块路径, 工厂函数名)。模块在阶段 C/D 才落地，这里延迟 import。
_EXTENDED_FACTORIES: dict[str, tuple[str, str]] = {
    "codex-acp": ("backends.acp", "build_codex_acp_agent"),
    "dsh-acp": ("backends.acp", "build_dsh_acp_agent"),
    "acp": ("backends.acp", "build_acp_agent"),
    "llm": ("backends.llm", "build_llm_agent"),
}


def _lazy_extended_factory(module_path: str, builder: str):
    """延迟 import 扩展后端工厂；模块未安装时给清晰错误（不静默走默认基座）。"""
    import importlib

    def _factory(*, config=None, logger=None, **kwargs):
        try:
            mod = importlib.import_module(f".{module_path}", package="agent_harness")
        except ImportError as exc:
            raise ImportError(
                f"扩展后端 {module_path!r} 不可用：{exc}。"
                "请安装对应 extras（agent-harness[acp] / [llm]）或确认该后端已实现。"
            ) from exc
        build = getattr(mod, builder, None)
        if build is None:
            raise ImportError(f"{module_path} 缺少工厂函数 {builder}")
        return build(config=config, logger=logger, **kwargs)

    return _factory


def create_extended_registry(*, acp: bool = False, llm: bool = False) -> HarnessRegistry:
    """从默认表创建**独立实例**，按需注册扩展后端（codex/dsh 语义不变）。

    老入口 :func:`create_default_registry` 永远只含 codex/dsh；调用方显式开启
    扩展时，本函数才注册 codex-acp / dsh-acp / acp（acp=True）或 llm（llm=True）。
    工厂延迟 import，只有真正 build 时才加载对应模块 —— 未安装SDK的干净环境
    也能安全拿到注册表、查询能力。

    扩展后端的能力声明保守默认（resume=False 等）；真实能力待阶段 C/D 落地后
    在对应模块内细化。重复注册保护与 :class:`HarnessRegistry` 一致。
    """
    reg = create_default_registry()
    from .capabilities import HarnessCapabilities

    names: list[str] = []
    if acp:
        names += ["codex-acp", "dsh-acp", "acp"]
    if llm:
        names += ["llm"]
    for name in names:
        module_path, builder = _EXTENDED_FACTORIES[name]
        if name == "llm":
            # LLM 直连：原生事件通道；会话续接仅限同进程 Runtime 存活期（内存
            # 会话，无磁盘持久化），Runtime 关闭后走新建 + 宿主历史注入。
            cap = HarnessCapabilities(
                event_stream=True,
                resume=True,
                resume_scope="session",
                resume_requires=("session_id", "model"),
                capabilities_negotiated=False,
                supported_model_sources=("custom",),
            )
        else:
            # ACP 协议层静态声明（与 backends.acp.capabilities 保持一致）：
            # 原生事件通道 + cancel + 会话恢复（实例握手后由协商结果收窄）。
            from .backends.acp.capabilities import default_acp_capabilities

            cap = default_acp_capabilities()
        reg.register(HarnessSpec(
            name,
            _lazy_extended_factory(module_path, builder),
            capabilities=cap,
        ))
    return reg
