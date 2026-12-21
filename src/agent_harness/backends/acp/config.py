"""ACP 配置解析 + 安全边界（阶段 C，1.7 扩展超时/认证/容量配置）。

config dict 约定（全部可选，老调用零改动）：
- acp.command / acp.args / acp.env：自定义 acp 的启动参数（仅 backend='acp' 生效）
- acp.codex_acp_command / acp.codex_acp_args：codex-acp 适配器命令与参数
  （默认 codex-acp，无参数）
- acp.dsh_command：dsh 可执行文件路径（默认 dsh；Windows Scripts 目录不在
  PATH 时显式指定）
- acp.dsh_acp_args：dsh-acp 启动参数（默认 ["--profile", "acp"]，测试/特殊启动用）
- acp.dsh_home：dsh-acp 的 DSH_HOME（显式注入子进程环境）
- acp.env_allowlist：子进程继承的环境变量白名单（缺省最小白名单）
- acp.timeout：单次 prompt 超时（秒，整体 deadline）
- acp.start_timeout：启动 + initialize 握手超时（秒）
- acp.session_timeout：new_session / load_session 等调用超时（秒）
- acp.close_timeout：关闭会话 / 子进程超时（秒）
- acp.stop_grace：取消后等待远端确认停止的宽限（秒）
- acp.permission_handler：权限回调（代码对象，不序列化）
- acp.permission_timeout：权限回调超时（秒）
- acp.auth_method_id：Agent 声明认证方式时显式选择的认证方法 id
- acp.max_sessions：运行时内缓存会话上限（防止长期运行无限增长）
- acp.session_close_policy：退出上下文时关闭/保留远端会话（auto/close/keep）
- acp.mcp_servers：显式传给 Agent 的 MCP 服务器清单（按协商能力校验传输）
- acp.cwd / acp.skills：透传给 session 的默认工作目录 / 技能根
"""

from __future__ import annotations

from typing import Any, Mapping


def acp_section(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """取 acp 配置段；兼容扁平写法（键直接在顶层）。"""
    cfg = dict(config or {})
    section = cfg.get("acp")
    return dict(section) if isinstance(section, dict) else cfg


def _positive_float(value: Any, default: float) -> float:
    try:
        val = float(value)
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


def prompt_timeout(config: Mapping[str, Any] | None, default: float = 120.0) -> float:
    return _positive_float(acp_section(config).get("timeout", default), default)


def start_timeout(config: Mapping[str, Any] | None, default: float = 30.0) -> float:
    return _positive_float(acp_section(config).get("start_timeout", default), default)


def session_timeout(config: Mapping[str, Any] | None, default: float = 30.0) -> float:
    return _positive_float(acp_section(config).get("session_timeout", default), default)


def close_timeout(config: Mapping[str, Any] | None, default: float = 10.0) -> float:
    return _positive_float(acp_section(config).get("close_timeout", default), default)


def stop_grace(config: Mapping[str, Any] | None, default: float = 2.0) -> float:
    return _positive_float(acp_section(config).get("stop_grace", default), default)


def permission_timeout(config: Mapping[str, Any] | None, default: float = 30.0) -> float:
    return _positive_float(acp_section(config).get("permission_timeout", default), default)


def permission_handler(config: Mapping[str, Any] | None):
    return acp_section(config).get("permission_handler")


def auth_method_id(config: Mapping[str, Any] | None) -> str:
    return str(acp_section(config).get("auth_method_id") or "").strip()


def max_sessions(config: Mapping[str, Any] | None, default: int = 128) -> int:
    raw = acp_section(config).get("max_sessions", default)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


def env_overrides(config: Mapping[str, Any] | None) -> dict[str, str]:
    """显式注入子进程的凭据环境变量（只按变量名引用，值由调用方注入）。"""
    raw = acp_section(config).get("env") or {}
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def session_close_policy(config: Mapping[str, Any] | None, default: str = "auto") -> str:
    """会话退出时是否关闭远端原生会话（P2-4）。

    - ``auto``（默认）：支持原生恢复（load/resume）且会话安全时保留原生会话，
      只释放本地包装；不可复用或不支持恢复时关闭；
    - ``close``：总是关闭远端原生会话；
    - ``keep``：安全时总是保留原生会话（仅释放本地包装）。
    """
    raw = str(acp_section(config).get("session_close_policy") or default).strip().lower()
    return raw if raw in ("auto", "close", "keep") else default


def mcp_servers_config(config: Mapping[str, Any] | None) -> list[Any]:
    """显式配置的 ACP MCP 服务器清单（缺省空列表）。"""
    raw = acp_section(config).get("mcp_servers")
    if not isinstance(raw, (list, tuple)):
        return []
    return list(raw)


def queue_maxsize(config: Mapping[str, Any] | None, default: int = 10000) -> int:
    """单会话 update 队列上限（P1-3：有界 + 保真合并/溢出失败）。"""
    raw = acp_section(config).get("update_queue_maxsize", default)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


def queue_max_bytes(config: Mapping[str, Any] | None, default: int = 1024 * 1024) -> int:
    """单会话文本/思考合并字节预算（P2-8：超限显式溢出失败）。"""
    raw = acp_section(config).get("update_queue_max_bytes", default)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default
