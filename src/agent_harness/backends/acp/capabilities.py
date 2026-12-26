"""ACP 能力协商解析（P1-8）—— initialize 响应 → 结构化协商能力。

使用官方 SDK 1.1.0 的真实字段名（snake_case，同时兼容 camelCase 别名与 dict）：
- ``InitializeResponse``: protocol_version / agent_capabilities / auth_methods /
  agent_info
- ``AgentCapabilities``: load_session / prompt_capabilities / mcp_capabilities /
  session_capabilities / auth / providers
- ``McpCapabilities``: http / sse / acp
- ``SessionCapabilities``: list / resume / close / delete / fork / ...

只解析协议真实声明的信息，不把未声明项伪造为已支持。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


def default_acp_capabilities() -> Any:
    """ACP 协议层静态能力声明（实例握手后由协商结果收窄）。

    - event_stream：原生统一事件通道；
    - interrupt：协议 session/cancel 支持；
    - user_input：协议 session/request_permission 支持；
    - resume：协议 session/load / session/resume 能力（是否真正可用由
      initialize 响应的 agentCapabilities.loadSession / sessionCapabilities.resume
      决定）；
    - mcp_carrier_locations 保守留空：ACP 的 mcpCapabilities 描述传输类型
      （http/sse/acp），不是 header/query/env 凭据承载位置，不在此伪造。
    """
    from ...capabilities import HarnessCapabilities

    return HarnessCapabilities(
        interrupt=True,
        user_input=True,
        event_stream=True,
        resume=True,
        resume_scope="session",
        resume_requires=("session_id", "cwd", "model", "sandbox"),
        capabilities_negotiated=True,
        # 1.8.0：ACP 外部 Agent 自己管理模型认证；native 不注入 custom 凭据。
        # 标准 ACP 没有可验证的模型选择接口，故 native 模式不允许指定 model。
        supported_model_sources=("custom", "native"),
        native_model_override=False,
    )


def _get(obj: Any, *names: str) -> Any:
    if obj is None:
        return None
    for name in names:
        if isinstance(obj, dict):
            if name in obj:
                return obj[name]
        else:
            val = getattr(obj, name, None)
            if val is not None:
                return val
    return None


@dataclass(frozen=True)
class AcpNegotiatedCapabilities:
    """单个 ACP 运行时实例的握手协商结果（实例独立，不写回全局注册表）。"""

    protocol_version: int | None = None
    load_session: bool = False
    resume_session: bool = False
    list_sessions: bool = False
    close_session: bool = False
    mcp_transports: tuple[str, ...] = ()
    auth_methods: tuple[str, ...] = ()
    prompt_image: bool = False
    prompt_audio: bool = False
    prompt_embedded_context: bool = False
    agent_info: dict[str, Any] = field(default_factory=dict)

    def supports(self, method: str) -> bool:
        """session/load、session/resume、session/list、session/close 支持判定。"""
        key = str(method or "").strip().lower().replace("-", "_")
        return {
            "load": self.load_session,
            "load_session": self.load_session,
            "resume": self.resume_session,
            "resume_session": self.resume_session,
            "list": self.list_sessions,
            "list_sessions": self.list_sessions,
            "close": self.close_session,
            "close_session": self.close_session,
        }.get(key, False)


def parse_initialize_response(resp: Any) -> AcpNegotiatedCapabilities:
    """解析 InitializeResponse（真实 SDK 对象 / dict / None）。"""
    if resp is None:
        return AcpNegotiatedCapabilities()

    agent_caps = _get(resp, "agent_capabilities", "agentCapabilities")
    load_session = bool(_get(agent_caps, "load_session", "loadSession"))

    session_caps = _get(agent_caps, "session_capabilities", "sessionCapabilities")
    resume_session = bool(_get(session_caps, "resume")) if session_caps is not None else False
    list_sessions = bool(_get(session_caps, "list")) if session_caps is not None else False
    close_session = bool(_get(session_caps, "close")) if session_caps is not None else False

    mcp_caps = _get(agent_caps, "mcp_capabilities", "mcpCapabilities")
    transports: list[str] = []
    if mcp_caps is not None:
        for name in ("http", "sse", "acp"):
            if _get(mcp_caps, name):
                transports.append(name)

    prompt_caps = _get(agent_caps, "prompt_capabilities", "promptCapabilities")
    auths_raw = _get(resp, "auth_methods", "authMethods")
    auth_methods: list[str] = []
    if auths_raw is not None:
        for item in auths_raw:
            aid = _get(item, "id", "method_id", "methodId")
            if aid:
                auth_methods.append(str(aid))

    info_raw = _get(resp, "agent_info", "agentInfo")
    agent_info: dict[str, Any] = {}
    if info_raw is not None:
        for key in ("name", "title", "version"):
            val = _get(info_raw, key)
            if val is not None:
                agent_info[key] = str(val)

    proto = _get(resp, "protocol_version", "protocolVersion")
    try:
        proto_int = int(proto) if proto is not None else None
    except (TypeError, ValueError):
        proto_int = None

    return AcpNegotiatedCapabilities(
        protocol_version=proto_int,
        load_session=load_session,
        resume_session=resume_session,
        list_sessions=list_sessions,
        close_session=close_session,
        mcp_transports=tuple(transports),
        auth_methods=tuple(auth_methods),
        prompt_image=bool(_get(prompt_caps, "image")) if prompt_caps is not None else False,
        prompt_audio=bool(_get(prompt_caps, "audio")) if prompt_caps is not None else False,
        prompt_embedded_context=bool(
            _get(prompt_caps, "embedded_context", "embeddedContext")
        ) if prompt_caps is not None else False,
        agent_info=agent_info,
    )
