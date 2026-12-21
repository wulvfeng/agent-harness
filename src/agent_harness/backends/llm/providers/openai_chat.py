"""OpenAI Chat Completions 协议适配（1.7 拆分）。"""

from __future__ import annotations

import json
from typing import Any

from ....errors import HarnessTurnFailedError
from ..config import api_key, base_url, max_tokens, model
from .common import (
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
    finish_kind,
    has_meaningful_text,
    invalid_json_error,
    invalid_json_result,
    invalid_text_type_error,
    merge_usage,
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
    key = api_key(cfg)
    if key:
        headers["Authorization"] = f"Bearer {key}"
    body: dict[str, Any] = {"model": mdl, "messages": messages, "stream": stream}
    mt = max_tokens(cfg)
    if mt is not None:
        body["max_tokens"] = mt
    return {
        "method": "POST",
        "url": f"{url}/chat/completions",
        "headers": headers,
        "body": json.dumps(body),
        "stream": bool(stream),
        "protocol": "openai-chat",
    }


def usage_openai(payload: dict[str, Any]) -> dict[str, Any] | None:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None
    return clean_usage({
        "input_tokens": usage.get("prompt_tokens"),
        "output_tokens": usage.get("completion_tokens"),
        "total_tokens": usage.get("total_tokens"),
    })


class OpenAIChatParser(BaseStreamParser):
    protocol = "openai-chat"

    def feed(self, event: str, data: str) -> ChunkResult:
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            return self.mark_error("LLM 流返回无效 JSON", "llm_invalid_json")
        if not isinstance(payload, dict):
            return self.mark_error("LLM 流返回非对象 JSON", "llm_invalid_json")
        if payload.get("error"):
            return self.mark_error("LLM 服务返回错误", "llm_error")

        choices = payload.get("choices")
        usage = usage_openai(payload)
        self.usage = merge_usage(self.usage, usage)
        if self.done_seen:
            # 终态之后只接受 usage 元数据，迟到正文/二次终态一律忽略
            if usage:
                return ChunkResult(usage=clean_usage(self.usage))
            return ChunkResult()

        if isinstance(choices, list) and choices:
            choice = choices[0] if isinstance(choices[0], dict) else {}
            delta_obj = choice.get("delta")
            if not isinstance(delta_obj, dict):
                delta_obj = {}
            if delta_obj.get("tool_calls") or delta_obj.get("function_call"):
                self.tool_seen = True
            if delta_obj.get("refusal"):
                self.refusal_seen = True
            raw_text = delta_obj.get("content")
            try:
                text = coerce_text(raw_text, "openai-chat", allow_parts=True)
            except HarnessTurnFailedError as exc:
                return self.mark_error(str(exc), "llm_invalid_text_type")
            finish = choice.get("finish_reason")
            if finish:
                kind = DONE_TOOL_CALL if self.tool_seen else finish_kind(finish)
                if kind == DONE_NORMAL and self.refusal_seen:
                    kind = DONE_REFUSAL
                self.done_seen = True
                self.done_kind = kind
                return ChunkResult(
                    delta=text,
                    usage=clean_usage(self.usage),
                    status="done",
                    done_kind=kind,
                )
            return ChunkResult(delta=text, usage=clean_usage(usage))

        if usage:
            return ChunkResult(usage=clean_usage(usage))
        return ChunkResult()


def parse_nonstream_body(payload: Any) -> tuple[str, dict[str, Any] | None]:
    if not isinstance(payload, dict):
        raise invalid_json_error()
    if payload.get("error"):
        raise HarnessTurnFailedError(
            "LLM 服务返回错误", error="llm_error", error_type="llm_error",
        )
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise empty_response_error("openai-chat")
    choice = choices[0] if isinstance(choices[0], dict) else {}
    message = choice.get("message")
    if not isinstance(message, dict):
        message = {}
    finish = choice.get("finish_reason")
    tool = bool(message.get("tool_calls") or message.get("function_call"))
    kind = DONE_TOOL_CALL if tool else finish_kind(finish)
    if kind != DONE_NORMAL:
        raise HarnessTurnFailedError(
            f"LLM 未完成（{kind}）：首版不支持工具/长度限制/内容过滤",
            error=kind, error_type="LlmUnsupportedCompletion",
        )
    content = message.get("content")
    text = coerce_text(content, "openai-chat", allow_parts=True)
    if not has_meaningful_text(text):
        raise empty_response_error("openai-chat")
    return text, usage_openai(payload)


def parse_chunk(protocol: str, event: str, data: str) -> tuple[str, dict[str, Any] | None, str]:
    res = OpenAIChatParser().feed(event, data)
    status = "done" if res.status == "done" else ("error" if res.status == "error" else "streaming")
    return (res.delta, res.usage, status)
