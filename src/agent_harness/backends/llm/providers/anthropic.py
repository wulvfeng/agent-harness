"""Anthropic Messages 协议适配（1.7 拆分 + P1-7 完成原因修复）。"""

from __future__ import annotations

import json
from typing import Any

from ....errors import HarnessIncompleteTurnError, HarnessTurnFailedError
from ..config import anthropic_version, api_key, base_url, max_tokens, model
from .common import (
    DONE_LENGTH,
    DONE_NORMAL,
    DONE_REFUSAL,
    DONE_TOOL_CALL,
    BaseStreamParser,
    ChunkResult,
    clean_usage,
    coerce_text,
    common_headers,
    empty_response_error,
    fail,
    has_meaningful_text,
    invalid_json_error,
    invalid_json_result,
    invalid_text_type_error,
)


def build_request(
    cfg: dict[str, Any] | None,
    messages: list[dict[str, str]],
    *,
    stream: bool = True,
) -> dict[str, Any]:
    cfg = cfg or {}
    url = base_url(cfg)
    mdl = model(cfg)
    if not url:
        raise ValueError("LLM 直连缺少 base_url")
    if not mdl:
        raise ValueError("LLM 直连缺少 model")
    headers = common_headers(cfg)
    headers["x-api-key"] = api_key(cfg)
    headers["anthropic-version"] = anthropic_version(cfg)
    system = "\n".join(
        str(m["content"]) for m in messages
        if m.get("role") in ("system", "developer")
    )
    input_messages = [
        {"role": m["role"], "content": m["content"]}
        for m in messages if m.get("role") not in ("system", "developer")
    ]
    body: dict[str, Any] = {"model": mdl, "messages": input_messages, "stream": stream}
    if system:
        body["system"] = system
    mt = max_tokens(cfg)
    if mt is not None:
        body["max_tokens"] = mt
    return {
        "method": "POST",
        "url": f"{url}/messages",
        "headers": headers,
        "body": json.dumps(body),
        "stream": bool(stream),
        "protocol": "anthropic",
    }


def anthropic_usage(usage: Any) -> dict[str, Any] | None:
    if not isinstance(usage, dict) or not usage:
        return None
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    total = None
    if inp is not None or out is not None:
        total = int(inp or 0) + int(out or 0)
    cached_read = usage.get("cache_read_input_tokens")
    cached_write = usage.get("cache_creation_input_tokens")
    data = {
        "input_tokens": inp,
        "output_tokens": out,
        "total_tokens": total,
    }
    if cached_read is not None:
        data["cached_read_tokens"] = cached_read
    if cached_write is not None:
        data["cached_write_tokens"] = cached_write
    return clean_usage(data)


def anthropic_stop_kind(reason: Any, *, tool_seen: bool = False, refusal_seen: bool = False) -> str:
    r = str(reason or "").strip().lower()
    if tool_seen or r == "tool_use":
        return DONE_TOOL_CALL
    if r in ("end_turn", "stop_sequence"):
        return DONE_REFUSAL if refusal_seen else DONE_NORMAL
    if r in ("max_tokens", "model_context_window_exceeded"):
        return DONE_LENGTH
    if r in ("refusal",):
        return DONE_REFUSAL
    # 缺失 / pause_turn / 未知停止原因：非正常完成，绝不伪造成功
    return DONE_REFUSAL


class AnthropicParser(BaseStreamParser):
    protocol = "anthropic"

    def __init__(self) -> None:
        super().__init__()
        self.stop_reason = ""
        self._raw_usage: dict[str, Any] = {}

    def _merge_usage(self, usage: Any) -> dict[str, Any] | None:
        if not isinstance(usage, dict):
            return None
        for key in (
            "input_tokens", "output_tokens",
            "cache_read_input_tokens", "cache_creation_input_tokens",
        ):
            val = usage.get(key)
            if val is not None:
                self._raw_usage[key] = val
        self.usage = anthropic_usage(self._raw_usage)
        return self.usage

    def feed(self, event: str, data: str) -> ChunkResult:
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            return self.mark_error("LLM 流返回无效 JSON", "llm_invalid_json")
        if not isinstance(payload, dict):
            return self.mark_error("LLM 流返回非对象 JSON", "llm_invalid_json")
        if self.error_seen:
            return ChunkResult()
        if self.done_seen:
            # 终态之后的迟到正文 / 重复结束标记一律忽略
            return ChunkResult(usage=clean_usage(self.usage))
        etype = str(payload.get("type") or event or "")

        if etype == "error" or payload.get("error"):
            return self.mark_error("LLM 服务返回错误", "llm_error")
        if etype == "ping":
            return ChunkResult()
        if etype == "message_start":
            message = payload.get("message")
            if isinstance(message, dict):
                usage = self._merge_usage(message.get("usage"))
                return ChunkResult(usage=usage)
            return ChunkResult()
        if etype == "content_block_start":
            block = payload.get("content_block")
            if isinstance(block, dict):
                btype = str(block.get("type") or "")
                if btype in ("tool_use", "server_tool_use"):
                    self.tool_seen = True
                elif btype == "refusal":
                    self.refusal_seen = True
                elif btype == "text":
                    try:
                        text = coerce_text(block.get("text"), "anthropic")
                    except HarnessTurnFailedError as exc:
                        return self.mark_error(str(exc), "llm_invalid_text_type")
                    if text:
                        return ChunkResult(delta=text)
            return ChunkResult()
        if etype == "content_block_delta":
            delta = payload.get("delta")
            if not isinstance(delta, dict):
                return ChunkResult()
            dtype = str(delta.get("type") or "text_delta")
            if dtype == "text_delta":
                try:
                    text = coerce_text(delta.get("text"), "anthropic")
                except HarnessTurnFailedError as exc:
                    return self.mark_error(str(exc), "llm_invalid_text_type")
                return ChunkResult(delta=text)
            if dtype in ("input_json_delta", "tool_use_delta"):
                self.tool_seen = True
            return ChunkResult()
        if etype == "content_block_stop":
            return ChunkResult()
        if etype == "message_delta":
            delta = payload.get("delta")
            if isinstance(delta, dict) and delta.get("stop_reason") is not None:
                new_reason = str(delta.get("stop_reason") or "")
                normal = new_reason in ("", "end_turn", "stop_sequence")
                # 非正常停止原因一旦出现，不被后续普通结束原因覆盖
                if not self.stop_reason or (
                    not normal and self.stop_reason in ("", "end_turn", "stop_sequence")
                ):
                    self.stop_reason = new_reason
            usage = self._merge_usage(payload.get("usage"))
            return ChunkResult(usage=usage)
        if etype == "message_stop":
            # P1-5：message_stop 只是消息流结束；必须已有有效 stop_reason
            if not self.stop_reason:
                return ChunkResult()
            kind = anthropic_stop_kind(
                self.stop_reason, tool_seen=self.tool_seen,
                refusal_seen=self.refusal_seen,
            )
            self.done_seen = True
            self.done_kind = kind
            return ChunkResult(
                status="done", done_kind=kind, usage=clean_usage(self.usage),
            )
        return ChunkResult()


def parse_nonstream_body(payload: Any) -> tuple[str, dict[str, Any] | None]:
    if not isinstance(payload, dict):
        raise invalid_json_error()
    if payload.get("type") == "error" or payload.get("error"):
        raise HarnessTurnFailedError(
            "LLM 服务返回错误", error="llm_error", error_type="llm_error",
        )
    stop_reason = payload.get("stop_reason")
    if not stop_reason:
        raise HarnessIncompleteTurnError("Anthropic 响应缺少 stop_reason（无效终态）")
    tool_seen = False
    refusal_seen = False
    text_parts: list[str] = []
    for block in payload.get("content") or []:
        if not isinstance(block, dict):
            raise invalid_text_type_error("anthropic", block)
        btype = str(block.get("type") or "")
        if btype in ("tool_use", "server_tool_use"):
            tool_seen = True
        elif btype == "refusal":
            refusal_seen = True
        elif btype == "text":
            text_parts.append(coerce_text(block.get("text"), "anthropic"))
    kind = anthropic_stop_kind(
        stop_reason, tool_seen=tool_seen, refusal_seen=refusal_seen,
    )
    if kind != DONE_NORMAL:
        raise HarnessTurnFailedError(
            f"LLM 未完成（{kind}）：首版不支持工具/长度限制/内容过滤",
            error=kind, error_type="LlmUnsupportedCompletion",
        )
    text = "".join(text_parts)
    if not has_meaningful_text(text):
        raise empty_response_error("anthropic")
    return text, anthropic_usage(payload.get("usage") or {})


def parse_chunk(protocol: str, event: str, data: str) -> tuple[str, dict[str, Any] | None, str]:
    res = AnthropicParser().feed(event, data)
    status = "done" if res.status == "done" else ("error" if res.status == "error" else "streaming")
    return (res.delta, res.usage, status)
