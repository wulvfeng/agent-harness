"""LLM 直连配置口径（阶段 D）。

config dict 字段（沿用 README 快速开始里已有的键名，不另造协议名）：
- protocol: openai-chat | openai-responses | anthropic（缺省 openai-chat）
- base_url: API 根地址（如 https://api.example.com/v1）
- api_key: 密钥（只进请求头，不落日志/事件/状态）
- model: 模型名
- timeout: 单次请求超时（秒）
- max_tokens: 输出上限
- context_window: 上下文窗口（信息）
- llm.extra_headers: 额外请求头（可选）
- llm.anthropic_version: Anthropic API 版本（默认 2023-06-01）

注意：base_url 不做版本路径自动拼接（plan D："避免重复拼接版本路径"）——
调用方给什么就用什么，provider 只按协议在正确路径发请求。
"""

from __future__ import annotations

from typing import Any, Mapping

PROTOCOLS = ("openai-chat", "openai-responses", "anthropic")
DEFAULT_PROTOCOL = "openai-chat"


def llm_section(config: Mapping[str, Any] | None) -> dict[str, Any]:
    cfg = dict(config or {})
    section = cfg.get("llm")
    return dict(section) if isinstance(section, dict) else cfg


def normalize_protocol(config: Mapping[str, Any] | None) -> str:
    raw = str((config or {}).get("protocol") or DEFAULT_PROTOCOL).strip().lower()
    if raw not in PROTOCOLS:
        raise ValueError(
            f"未知 LLM protocol={raw!r}；可选: {', '.join(PROTOCOLS)}"
        )
    return raw


def api_key(config: Mapping[str, Any] | None) -> str:
    return str((config or {}).get("api_key") or "")


def base_url(config: Mapping[str, Any] | None) -> str:
    return str((config or {}).get("base_url") or "").rstrip("/")


def model(config: Mapping[str, Any] | None) -> str:
    return str((config or {}).get("model") or "")


def request_timeout(config: Mapping[str, Any] | None, default: float = 120.0) -> float:
    raw = llm_section(config).get("timeout", default)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


def max_tokens(config: Mapping[str, Any] | None) -> int | None:
    raw = llm_section(config).get("max_tokens")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def extra_headers(config: Mapping[str, Any] | None) -> dict[str, str]:
    raw = llm_section(config).get("extra_headers") or {}
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def anthropic_version(config: Mapping[str, Any] | None) -> str:
    return str(llm_section(config).get("anthropic_version") or "2023-06-01")


def max_history_turns(config: Mapping[str, Any] | None, default: int = 50) -> int:
    """历史预算：最多保留最近 N 轮（user+assistant 对），防止无限增长。"""
    raw = llm_section(config).get("max_history_turns", default)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


def max_history_chars(config: Mapping[str, Any] | None, default: int = 200_000) -> int:
    """历史预算：最多保留 N 字符（从最旧轮次开始裁剪）。"""
    raw = llm_section(config).get("max_history_chars", default)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


def max_sessions(config: Mapping[str, Any] | None, default: int = 128) -> int:
    """LLM 会话缓存上限（P2-1：有界 LRU，正在执行的会话不淘汰）。"""
    raw = llm_section(config).get("max_sessions", default)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


def session_idle_seconds(config: Mapping[str, Any] | None, default: float = 1800.0) -> float:
    """LLM 空闲会话回收阈值（秒，<=0 = 不按空闲回收，仅按容量 LRU）。"""
    raw = llm_section(config).get("session_idle_seconds", default)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val
