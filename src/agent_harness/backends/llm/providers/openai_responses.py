"""OpenAI Responses 协议适配（1.7 拆分）。"""

from __future__ import annotations

import json
from typing import Any

from ....errors import HarnessTurnFailedError
from ..config import api_key, base_url, max_tokens, model
from .common import (
    DONE_CONTENT_FILTER,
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
    instructions = "\n".join(
        str(m["content"]) for m in messages
        if m.get("role") in ("system", "developer")
    )
    input_messages = [
        {"role": m["role"], "content": m["content"]}
        for m in messages if m.get("role") not in ("system", "developer")
    ]
    body: dict[str, Any] = {"model": mdl, "input": input_messages, "stream": stream}
    if instructions:
        body["instructions"] = instructions
    mt = max_tokens(cfg)
    if mt is not None:
        body["max_output_tokens"] = mt
    return {
        "method": "POST",
        "url": f"{url}/responses",
        "headers": headers,
        "body": json.dumps(body),
        "stream": bool(stream),
        "protocol": "openai-responses",
    }


def usage_responses(usage: Any) -> dict[str, Any] | None:
    if not isinstance(usage, dict) or not usage:
        return None
    return clean_usage({
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "total_tokens": usage.get("total_tokens"),
    })


def _incomplete_kind(resp: dict[str, Any]) -> str:
    details = resp.get("incomplete_details")
    reason = str(
        (details or {}).get("reason") if isinstance(details, dict) else ""
    ).lower()
    if "content_filter" in reason or "safety" in reason:
        return DONE_CONTENT_FILTER
    if "max" in reason or "token" in reason or "length" in reason:
        return DONE_LENGTH
    return DONE_REFUSAL


def _output_kind(resp: dict[str, Any]) -> str | None:
    output = resp.get("output")
    if not isinstance(output, list):
        return None
    for item in output:
        if not isinstance(item, dict):
            continue
        if item.get("type") in ("function_call", "tool_call"):
            return DONE_TOOL_CALL
        if item.get("type") == "message":
            for block in item.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "refusal":
                    return DONE_REFUSAL
    return None


class OpenAIResponsesParser(BaseStreamParser):
    protocol = "openai-responses"

    def _finish(self, resp: dict[str, Any], event_type: str = "") -> ChunkResult:
        usage = usage_responses(resp.get("usage"))
        self.usage = merge_usage(self.usage, usage)
        usage_view = clean_usage(self.usage)
        if self.done_seen:
            # 多次结束标记：保留首个终态，不被后续普通结束覆盖
            return ChunkResult(usage=usage_view)

        def _fail(message: str, error_type: str) -> ChunkResult:
            self.error_seen = True
            return ChunkResult(
                status="error", error=message, error_type=error_type,
                usage=usage_view,
            )

        if resp.get("error"):
            return _fail("LLM 响应失败", "llm_error")
        raw_status = resp.get("status")
        status = str(raw_status).strip().lower() if raw_status is not None else ""

        # 事件类型优先：failed/cancelled 绝不能被缺省状态覆盖为成功
        if event_type == "response.failed" or status == "failed":
            return _fail("LLM 响应失败", "llm_error")
        if (
            event_type in ("response.cancelled", "response.canceled")
            or status in ("cancelled", "canceled")
        ):
            return _fail("LLM 响应被取消", "llm_cancelled")

        out_kind = _output_kind(resp)
        if self.tool_seen or out_kind == DONE_TOOL_CALL:
            result_kind: str | None = DONE_TOOL_CALL
        elif self.refusal_seen or out_kind == DONE_REFUSAL:
            result_kind = DONE_REFUSAL
        else:
            result_kind = None

        # 协议事件与内部状态共同校验：incomplete / 矛盾状态绝不按成功
        if (
            event_type == "response.incomplete"
            or status == "incomplete"
            or (event_type == "response.completed" and resp.get("incomplete_details"))
        ):
            kind = result_kind or _incomplete_kind(resp)
            self.done_seen = True
            self.done_kind = kind
            return ChunkResult(status="done", done_kind=kind, usage=usage_view)

        if event_type == "response.completed":
            if not status:
                return _fail(
                    "LLM 响应缺少 status（无法确认 completed）",
                    "llm_missing_status",
                )
            if status != "completed":
                return _fail(
                    f"LLM 响应状态非完成（status={status}）",
                    "llm_incomplete_status",
                )
            kind = result_kind or DONE_NORMAL
        else:
            return _fail(
                f"LLM 响应终态事件无效（{event_type or 'unknown'}）",
                "llm_invalid_terminal",
            )
        self.done_seen = True
        self.done_kind = kind
        return ChunkResult(
            usage=usage_view, status="done", done_kind=kind,
        )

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
            # 终态之后的迟到正文/重复结束标记一律忽略
            return ChunkResult()
        etype = str(payload.get("type") or event or "")
        if payload.get("error") or etype == "error":
            return self.mark_error("LLM 服务返回错误", "llm_error")

        if etype == "response.output_text.delta":
            try:
                delta = coerce_text(payload.get("delta"), "openai-responses")
            except HarnessTurnFailedError as exc:
                return self.mark_error(str(exc), "llm_invalid_text_type")
            return ChunkResult(delta=delta)
        if etype == "response.output_text.done":
            # 已完成文本，不重复拼接（delta 已发过）
            return ChunkResult()
        if etype in ("response.refusal.delta", "response.refusal.done"):
            self.refusal_seen = True
            return ChunkResult()
        if etype in ("response.output_item.added", "response.output_item.done"):
            item = payload.get("item")
            if isinstance(item, dict):
                if item.get("type") in ("function_call", "tool_call"):
                    self.tool_seen = True
                if item.get("type") == "message":
                    for block in item.get("content") or []:
                        if isinstance(block, dict) and block.get("type") == "refusal":
                            self.refusal_seen = True
            return ChunkResult()
        if etype in (
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
        ):
            self.tool_seen = True
            return ChunkResult()
        if etype == "response.failed":
            return self.mark_error("LLM 响应失败", "llm_error")
        if etype in ("response.cancelled", "response.canceled"):
            return self.mark_error("LLM 响应被取消", "llm_cancelled")
        if etype in ("response.completed", "response.incomplete"):
            resp = payload.get("response")
            if not isinstance(resp, dict):
                return self.mark_error(
                    "LLM 响应缺少 response 对象", "llm_invalid_json",
                )
            return self._finish(resp, etype)
        return ChunkResult()


def parse_nonstream_body(payload: Any) -> tuple[str, dict[str, Any] | None]:
    if not isinstance(payload, dict):
        raise invalid_json_error()
    if not payload:
        # 空对象等同缺失响应体（兼容既有空响应语义：不完整而非协议字段错误）
        raise empty_response_error("openai-responses")
    if payload.get("error"):
        raise HarnessTurnFailedError(
            "LLM 服务返回错误", error="llm_error", error_type="llm_error",
        )
    raw_status = payload.get("status")
    status = str(raw_status).strip().lower() if raw_status is not None else ""
    if status == "failed":
        raise HarnessTurnFailedError(
            "LLM 响应失败", error="llm_error", error_type="llm_error",
        )
    if status in ("cancelled", "canceled"):
        raise HarnessTurnFailedError(
            "LLM 响应被取消", error="llm_cancelled",
            error_type="llm_cancelled",
        )
    if status not in ("", "completed", "incomplete"):
        # queued / in_progress / 未知状态一律不得作为成功
        raise HarnessTurnFailedError(
            f"LLM 响应未完成（status={status}）",
            error="llm_incomplete_status",
            error_type="llm_incomplete_status",
        )
    incomplete_details = payload.get("incomplete_details")
    out_kind = _output_kind(payload)
    if status == "incomplete" or (
        status == "" and not incomplete_details and out_kind is None
    ):
        if status == "incomplete" or incomplete_details:
            kind = out_kind or _incomplete_kind(payload)
            raise HarnessTurnFailedError(
                f"LLM 未完成（{kind}）：首版不支持工具/长度限制/内容过滤",
                error=kind, error_type="LlmUnsupportedCompletion",
            )
        raise HarnessTurnFailedError(
            "LLM 响应缺少 status（无法确认 completed）",
            error="llm_missing_status", error_type="llm_missing_status",
        )
    if status == "" and out_kind is not None:
        raise HarnessTurnFailedError(
            f"LLM 未完成（{out_kind}）：首版不支持工具/长度限制/内容过滤",
            error=out_kind, error_type="LlmUnsupportedCompletion",
        )
    if incomplete_details:
        # 即使 status=completed，带有 incomplete_details 也属于矛盾状态
        kind = out_kind or _incomplete_kind(payload)
        raise HarnessTurnFailedError(
            f"LLM 响应状态矛盾（completed + incomplete_details，{kind}）",
            error=kind, error_type="LlmUnsupportedCompletion",
        )
    if out_kind is not None:
        raise HarnessTurnFailedError(
            f"LLM 未完成（{out_kind}）：首版不支持工具/长度限制/内容过滤",
            error=out_kind, error_type="LlmUnsupportedCompletion",
        )
    text = ""
    for item in payload.get("output") or []:
        if not isinstance(item, dict):
            continue
        for block in item.get("content") or []:
            if not isinstance(block, dict):
                raise invalid_text_type_error("openai-responses", block)
            if block.get("type") in ("refusal",):
                raise HarnessTurnFailedError(
                    "LLM 拒绝回答", error=DONE_REFUSAL,
                    error_type="LlmUnsupportedCompletion",
                )
            text += coerce_text(block.get("text"), "openai-responses")
    if not has_meaningful_text(text):
        raise empty_response_error("openai-responses")
    return text, usage_responses(payload.get("usage") or {})


def parse_chunk(protocol: str, event: str, data: str) -> tuple[str, dict[str, Any] | None, str]:
    res = OpenAIResponsesParser().feed(event, data)
    status = "done" if res.status == "done" else ("error" if res.status == "error" else "streaming")
    return (res.delta, res.usage, status)
