"""通用 ACP 后端（阶段 C，1.7 整理）。

对外暴露三个 build 工厂，签名与注册表延迟工厂一致（config / logger / **kwargs）：
- build_codex_acp_agent：Codex ACP（Zed codex-acp 适配器）
- build_dsh_acp_agent：DSH ACP（dsh --profile acp）
- build_acp_agent：自定义 ACP（命令由可信宿主配置，默认关闭）

模块划分：
- transport.py：官方 SDK 启动/关闭/进程树清理/异常分类（SDK 依赖隔离层）
- capabilities.py：initialize 响应解析 → 结构化协商能力
- permissions.py：权限审批适配（超时 + 真实 RequestPermissionResponse）
- runtime.py / session.py / events.py / client.py / config.py / presets.py

顶层零 SDK import：只有真正构建/启动 runtime 时才需要 agent-client-protocol。
"""

from __future__ import annotations

from typing import Any

from .capabilities import AcpNegotiatedCapabilities, parse_initialize_response
from .runtime import AcpRuntime
from .transport import AcpResumeError

__all__ = [
    "AcpRuntime",
    "AcpResumeError",
    "AcpNegotiatedCapabilities",
    "parse_initialize_response",
    "build_codex_acp_agent",
    "build_dsh_acp_agent",
    "build_acp_agent",
]


def _build(backend: str, config: dict[str, Any] | None, logger: Any, **kwargs: Any) -> AcpRuntime:
    from ...model_source import consume_framework_kwargs

    effective_config, rest_kwargs = consume_framework_kwargs(backend, config, kwargs)
    return AcpRuntime(backend, config=effective_config, logger_=logger, **rest_kwargs)


def build_codex_acp_agent(*, config=None, logger=None, **kwargs) -> AcpRuntime:
    return _build("codex-acp", config, logger, **kwargs)


def build_dsh_acp_agent(*, config=None, logger=None, **kwargs) -> AcpRuntime:
    return _build("dsh-acp", config, logger, **kwargs)


def build_acp_agent(*, config=None, logger=None, **kwargs) -> AcpRuntime:
    return _build("acp", config, logger, **kwargs)
