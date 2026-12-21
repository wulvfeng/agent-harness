"""LLM provider 公共定义（1.7 拆分）：结果结构 / 完成原因 / 用量合并。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ....errors import HarnessIncompleteTurnError, HarnessTurnFailedError
from ..config import extra_headers

#: 完成原因枚举：只有 NORMAL 算成功
DONE_NORMAL = "normal"
DONE_TOOL_CALL = "tool_call"
DONE_LENGTH = "length"
DONE_CONTENT_FILTER = "content_filter"
DONE_REFUSAL = "refusal"


def has_meaningful_text(text: Any) -> bool:
    """P1-4：纯文本 LLM 的有效输出判定（空串 / 纯空白均不算有效正文）。"""
    return bool(str(text or "").strip())


def invalid_text_type_error(protocol: str, value: Any) -> HarnessTurnFailedError:
    return HarnessTurnFailedError(
        f"LLM 响应文本字段类型非法（{protocol}: {type(value).__name__}），期望字符串",
        error="llm_invalid_text_type", error_type="llm_invalid_text_type",
    )


def coerce_text(
    value: Any, protocol: str, *, allow_parts: bool = False,
) -> str:
    """按协议校验文本字段：只接受字符串（或缺省 None）；可选合法分块数组。

    绝不使用 ``str(dict)`` 把非字符串对象强转成看起来成功的正文。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if allow_parts and isinstance(value, list):
        parts: list[str] = []
        for block in value:
            if not isinstance(block, dict):
                raise invalid_text_type_error(protocol, block)
            if "text" not in block:
                # 非文本块（如协议定义的图片/拒绝块）不贡献正文；其它字段仍严格校验
                continue
            text = block.get("text")
            if text is None:
                continue
            if not isinstance(text, str):
                raise invalid_text_type_error(protocol, text)
            parts.append(text)
        return "".join(parts)
    raise invalid_text_type_error(protocol, value)


@dataclass
class ChunkResult:
    """一帧 SSE 的解析结果。"""

    delta: str = ""
    usage: dict[str, Any] | None = None
    status: str = "streaming"  # streaming | done | error
    done_kind: str = ""
    error: str = ""
    error_type: str = ""


def common_headers(cfg: dict[str, Any] | None) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    headers.update(extra_headers(cfg))
    return headers


def merge_usage(old: dict[str, Any] | None, new: dict[str, Any] | None) -> dict[str, Any] | None:
    """合并两次 usage（后者非 None 字段覆盖前者），保留未覆盖字段。"""
    if not new:
        return old
    merged = dict(old or {})
    for key, val in new.items():
        if val is not None:
            merged[key] = val
    return merged or None


def clean_usage(usage: dict[str, Any] | None) -> dict[str, Any] | None:
    """去掉全 None 的用量字典（缺失用量不伪造为 0）。"""
    if not usage:
        return None
    cleaned = {k: v for k, v in usage.items() if v is not None}
    return cleaned or None


def finish_kind(finish_reason: Any) -> str:
    """OpenAI 风格 finish_reason → 完成原因分类。"""
    r = str(finish_reason or "").strip().lower()
    if not r or r in ("stop", "end_turn"):
        return DONE_NORMAL
    if r in ("tool_calls", "function_call"):
        return DONE_TOOL_CALL
    if r in ("length", "max_tokens", "max_output_tokens"):
        return DONE_LENGTH
    if r in ("content_filter", "safety"):
        return DONE_CONTENT_FILTER
    if r in ("refusal", "refuse"):
        return DONE_REFUSAL
    return DONE_REFUSAL


def fail(error: str, error_type: str) -> ChunkResult:
    return ChunkResult(status="error", error=error, error_type=error_type)


def invalid_json_result() -> ChunkResult:
    return ChunkResult(
        status="error", error="LLM 流返回无效 JSON", error_type="llm_invalid_json",
    )


def invalid_sse_result(reason: str = "") -> ChunkResult:
    return ChunkResult(
        status="error",
        error=f"LLM 流返回无效 SSE{(': ' + reason) if reason else ''}",
        error_type="llm_invalid_sse",
    )


def invalid_json_error() -> HarnessTurnFailedError:
    return HarnessTurnFailedError(
        "LLM 响应不是有效 JSON",
        error="llm_invalid_json", error_type="llm_invalid_json",
    )


def empty_response_error(protocol: str) -> HarnessIncompleteTurnError:
    return HarnessIncompleteTurnError(f"LLM 返回空响应或缺少正文（{protocol}）")


class BaseStreamParser:
    """有状态流解析器基类：跨帧保存 stop_reason / tool_use / usage。"""

    protocol = ""

    def __init__(self) -> None:
        self.done_seen = False
        self.done_kind = ""
        self.tool_seen = False
        self.refusal_seen = False
        self.error_seen = False
        self.usage: dict[str, Any] | None = None

    def feed(self, event: str, data: str) -> ChunkResult:  # pragma: no cover
        raise NotImplementedError

    def on_stream_marker(self) -> ChunkResult:
        """收到传输级 ``[DONE]`` 标记。

        P1-5：``[DONE]`` 只是 SSE 传输结束，不是所有协议的**业务完成事件**；
        基类默认**不**据此伪造完成。只有明确兼容该标记的协议（OpenAI Chat）
        才覆写本方法。
        """
        return ChunkResult()

    def finish_stream(self) -> ChunkResult | None:
        """连接正常结束但未出现完成信号时，不伪造完成（返回 None）。"""
        return None

    def mark_done(self, kind: str) -> ChunkResult:
        self.done_seen = True
        self.done_kind = kind
        return ChunkResult(status="done", done_kind=kind, usage=self.usage)

    def mark_error(self, error: str, error_type: str) -> ChunkResult:
        self.error_seen = True
        return fail(error, error_type)
