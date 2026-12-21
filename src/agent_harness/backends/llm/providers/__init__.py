"""LLM provider 协议适配入口（1.7 拆分为三协议子模块）。

对外保持原有 API（``build_request`` / ``parse_chunk`` / ``parse_nonstream`` /
``parse_frame`` / ``iter_sse_lines`` / ``DONE_*``），内部按协议隔离：
- openai_chat.py：OpenAI Chat Completions
- openai_responses.py：OpenAI Responses
- anthropic.py：Anthropic Messages
"""

from __future__ import annotations

import json
from typing import Any, Iterator

from ....errors import HarnessIncompleteTurnError, HarnessTurnFailedError
from . import anthropic as _anthropic
from . import openai_chat as _openai_chat
from . import openai_responses as _openai_responses
from .common import (
    DONE_CONTENT_FILTER,
    DONE_LENGTH,
    DONE_NORMAL,
    DONE_REFUSAL,
    DONE_TOOL_CALL,
    BaseStreamParser,
    ChunkResult,
    has_meaningful_text,
)

__all__ = [
    "DONE_NORMAL",
    "DONE_TOOL_CALL",
    "DONE_LENGTH",
    "DONE_CONTENT_FILTER",
    "DONE_REFUSAL",
    "ChunkResult",
    "has_meaningful_text",
    "build_request",
    "create_stream_parser",
    "parse_chunk",
    "parse_frame",
    "parse_nonstream",
    "iter_sse_lines",
]

_MODULES = {
    "openai-chat": _openai_chat,
    "openai-responses": _openai_responses,
    "anthropic": _anthropic,
}

_PARSERS = {
    "openai-chat": _openai_chat.OpenAIChatParser,
    "openai-responses": _openai_responses.OpenAIResponsesParser,
    "anthropic": _anthropic.AnthropicParser,
}


def build_request(
    protocol: str,
    cfg: dict[str, Any] | None,
    messages: list[dict[str, str]],
    *,
    stream: bool = True,
) -> dict[str, Any]:
    """构造 HTTP 请求描述（含显式 ``stream`` 元数据，不靠 body 字符串搜索）。"""
    mod = _MODULES.get(protocol)
    if mod is None:
        raise ValueError(f"未知协议: {protocol}")
    return mod.build_request(cfg, messages, stream=stream)


def create_stream_parser(protocol: str) -> BaseStreamParser:
    """为指定协议创建**有状态**流解析器（跨帧保存 stop_reason/usage/tool）。"""
    cls = _PARSERS.get(protocol)
    if cls is None:
        raise ValueError(f"未知协议: {protocol}")
    return cls()


def parse_chunk(
    protocol: str, event: str, data: str,
) -> tuple[str, dict[str, Any] | None, str]:
    """兼容旧 API：解析单条 SSE data → (delta_text, usage | None, status)。"""
    mod = _MODULES.get(protocol)
    if mod is None:
        return ("", None, "error")
    return mod.parse_chunk(protocol, event, data)


def parse_frame(
    protocol: str, frame: Any,
) -> tuple[str, dict[str, Any] | None, str, str]:
    """兼容旧 API：解析一帧 → (delta, usage, status, done_kind)。"""
    event = getattr(frame, "event", "") or ""
    data = getattr(frame, "data", "") or ""
    parser = create_stream_parser(protocol)
    res = parser.feed(event, data)
    status = "done" if res.status == "done" else ("error" if res.status == "error" else "streaming")
    return (res.delta, res.usage, status, res.done_kind)


def parse_nonstream(protocol: str, body: str) -> tuple[str, dict[str, Any] | None]:
    """解析非流式响应体 → (text, usage)；未正常完成/空响应/无效 JSON 抛错。"""
    if not isinstance(body, str) or not body.strip():
        raise HarnessIncompleteTurnError(f"LLM 返回空响应（{protocol}）")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HarnessTurnFailedError(
            "LLM 响应不是有效 JSON",
            error="llm_invalid_json", error_type="llm_invalid_json",
        ) from exc
    mod = _MODULES.get(protocol)
    if mod is None:
        raise HarnessTurnFailedError(
            f"未知协议: {protocol}", error="llm_unknown_protocol",
            error_type="llm_unknown_protocol",
        )
    return mod.parse_nonstream_body(payload)


def iter_sse_lines(lines: Iterator[str]) -> Iterator[tuple[str, str]]:
    """兼容旧 API：从 SSE 文本行切出 (event, data)（简单场景；会话层用 SseDecoder）。"""
    event = ""
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line:
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[len("event:"):].strip()
            continue
        if line.startswith("data:"):
            data = line[len("data:"):].strip()
            if data == "[DONE]":
                return
            yield (event, data)
            event = ""
