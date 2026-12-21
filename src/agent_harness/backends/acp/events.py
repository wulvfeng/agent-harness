"""ACP session/update → 统一 AgentEvent 映射（阶段 C）。

零 import 顶层 SDK：acp 只在函数内惰性导入。这样干净环境 import 本模块不报错，
只有真正收到 ACP 更新时才需要装 agent-client-protocol。

映射口径（与 events.py 的事件协议一致）：
- agent_message_chunk → text.delta（正文）
- agent_thought_chunk → reasoning.delta
- tool_call（status=pending/in_progress）→ tool.started
- tool_call_update（completed/failed）→ tool.completed / tool.failed
- usage_update → usage.updated
- 其它（plan / config / commands / session_info 等）→ 忽略（不伪造事件）

终态（turn.completed/failed/cancelled）**不在这里**产生：prompt() 的返回值
PromptResponse.stop_reason 才是权威，由 session 层在流结束后生成终态事件，
交给 TerminalPolicy 统一处理，避免二次终态。
"""

from __future__ import annotations

from typing import Any, Iterator

from ...events import AgentEvent, EventType

#: 唯一正常完成原因（P2-5）：max_tokens 等限制类原因不得当作成功
_SUCCESS_STOP_REASONS = frozenset({"end_turn"})


def _text_of(content: Any) -> str:
    """从 content block 取纯文本；多块拼接，非文本块忽略。"""
    blocks = content if isinstance(content, (list, tuple)) else [content]
    parts: list[str] = []
    for b in blocks:
        if b is None:
            continue
        text = getattr(b, "text", None)
        if text is None and isinstance(b, dict):
            text = b.get("text")
        if text is not None:
            parts.append(str(text))
    return "".join(parts)


def _kind_of(update: Any) -> str:
    """取 sessionUpdate 判别字段（兼容 pydantic 对象与 dict）。"""
    val = getattr(update, "sessionUpdate", None)
    if val is None and isinstance(update, dict):
        val = update.get("sessionUpdate") or update.get("session_update")
    return str(val or "")


def _status_of(update: Any) -> str:
    status = getattr(update, "status", None)
    if status is None and isinstance(update, dict):
        status = update.get("status")
    return str(status or "")


def _field(update: Any, name: str, default: Any = None) -> Any:
    val = getattr(update, name, None)
    if val is None and isinstance(update, dict):
        val = update.get(name)
    return default if val is None else val


def map_session_update(
    update: Any, *, session_id: str, backend: str,
) -> list[AgentEvent]:
    """把一个 ACP session/update 映射成 0~N 条统一事件（不产生终态）。"""
    kind = _kind_of(update)
    base = dict(session_id=session_id, backend=backend)

    if kind == "agent_message_chunk":
        text = _text_of(_field(update, "content"))
        if not text:
            return []
        return [AgentEvent(type=EventType.TEXT_DELTA, data={"text": text}, **base)]

    if kind == "agent_thought_chunk":
        text = _text_of(_field(update, "content"))
        if not text:
            return []
        return [AgentEvent(type=EventType.REASONING_DELTA, data={"text": text}, **base)]

    if kind in ("tool_call", "tool_call_update"):
        status = _status_of(update)
        tool_id = str(_field(update, "toolCallId") or _field(update, "tool_call_id") or "")
        title = str(_field(update, "title") or "")
        name = str(_field(update, "name") or "")
        kind_name = str(_field(update, "kind") or "tool")
        data = {
            "kind": "command" if kind_name == "execute" else "tool",
            "name": name,
            "title": title,
            "summary": title,
            "tool_call_id": tool_id,
            "ok": status != "failed",
        }
        if status in ("completed", "failed"):
            etype = EventType.TOOL_FAILED if status == "failed" else EventType.TOOL_COMPLETED
            return [AgentEvent(type=etype, data=data, **base)]
        # pending/in_progress → tool.started
        return [AgentEvent(type=EventType.TOOL_STARTED, data=data, **base)]

    if kind == "usage_update":
        # ACP usage_update 是**上下文窗口占用快照**（used/size），不是本轮
        # token 计费；作为独立字段 context_window 上报，绝不混进 usage
        # （权威本轮 token 用量取 PromptResponse.usage，见 map_stop_reason）。
        used = _field(update, "used")
        size = _field(update, "size")
        data: dict[str, Any] = {}
        if used is not None:
            try:
                data["used"] = int(used)
            except (TypeError, ValueError):
                pass
        if size is not None:
            try:
                data["size"] = int(size)
            except (TypeError, ValueError):
                pass
        if not data:
            return []
        return [
            AgentEvent(
                type=EventType.USAGE_UPDATED, data={"context_window": data}, **base,
            )
        ]

    # plan / config_option / available_commands / session_info / mode 等：忽略
    return []


def stop_reason_of(response: Any) -> str:
    """从 PromptResponse 取 stop_reason（兼容 SDK 对象 snake/camel 与 dict）。"""
    if response is None:
        return ""
    for name in ("stop_reason", "stopReason"):
        val = getattr(response, name, None)
        if val is not None:
            return str(val)
    if isinstance(response, dict):
        for name in ("stop_reason", "stopReason"):
            val = response.get(name)
            if val is not None:
                return str(val)
    return ""


def map_stop_reason(
    response: Any, *, session_id: str, backend: str,
) -> AgentEvent:
    """把 PromptResponse.stop_reason 映射成**唯一终态事件**（P2-5）。

    - ``end_turn`` → turn.completed（唯一正常成功）；
    - ``cancelled`` → turn.cancelled；
    - ``max_tokens`` → turn.failed（error_type=AcpOutputLimit，保留 stop_reason）；
    - ``max_turn_requests`` → turn.failed（error_type=AcpTurnLimit）；
    - ``refusal`` → turn.failed（error_type=AcpRefusal）；
    - 缺失 / 未知 stop_reason → turn.failed（绝不无条件成功）。
    """
    reason = stop_reason_of(response)
    base = dict(session_id=session_id, backend=backend)
    if reason in _SUCCESS_STOP_REASONS:
        data: dict[str, Any] = {"status": "completed", "stop_reason": reason}
        usage = getattr(response, "usage", None)
        if usage is None and isinstance(response, dict):
            usage = response.get("usage")
        if usage is not None:
            # P2-3：ACP SDK 1.1.0 的 Usage 模型字段是 total_tokens /
            # input_tokens / output_tokens / thought_tokens / cached_* ，
            # 不是 usage_update 的 used/size（那是上下文窗口占用快照）。
            # 权威本轮计量取 PromptResponse.usage。
            def _u(name: str) -> int | None:
                val = getattr(usage, name, None)
                if val is None and isinstance(usage, dict):
                    val = usage.get(name)
                try:
                    return int(val) if val is not None else None
                except (TypeError, ValueError):
                    return None

            total = _u("total_tokens")
            inp = _u("input_tokens")
            out = _u("output_tokens")
            # 没有 total 时用 input+output 兜底（不伪造非零值）
            if total is None and inp is not None and out is not None:
                total = inp + out
            if total is not None or inp is not None or out is not None:
                data["usage"] = {
                    "input_tokens": inp,
                    "output_tokens": out,
                    "total_tokens": total,
                }
        return AgentEvent(type=EventType.TURN_COMPLETED, data=data, **base)

    if reason == "cancelled":
        return AgentEvent(
            type=EventType.TURN_CANCELLED,
            data={"reason": "cancelled", "stop_reason": reason}, **base,
        )
    if not reason:
        return AgentEvent(
            type=EventType.TURN_FAILED,
            data={
                "error": "stop_reason missing",
                "error_type": "AcpMissingStopReason",
                "stop_reason": "",
            },
            **base,
        )
    if reason == "max_tokens":
        return AgentEvent(
            type=EventType.TURN_FAILED,
            data={
                "error": "stop_reason=max_tokens（达到输出长度限制）",
                "error_type": "AcpOutputLimit",
                "stop_reason": reason,
            },
            **base,
        )
    if reason == "max_turn_requests":
        return AgentEvent(
            type=EventType.TURN_FAILED,
            data={
                "error": "stop_reason=max_turn_requests（达到轮次请求上限）",
                "error_type": "AcpTurnLimit",
                "stop_reason": reason,
            },
            **base,
        )
    if reason == "refusal":
        return AgentEvent(
            type=EventType.TURN_FAILED,
            data={
                "error": "stop_reason=refusal（模型拒绝回答）",
                "error_type": "AcpRefusal",
                "stop_reason": reason,
            },
            **base,
        )
    # 未知停止原因：保守按失败处理，保留原始原因供诊断
    return AgentEvent(
        type=EventType.TURN_FAILED,
        data={
            "error": f"stop_reason={reason}",
            "error_type": "AcpStopReason",
            "stop_reason": reason,
        },
        **base,
    )


def iter_events_from_updates(
    updates: Iterator[Any], *, session_id: str, backend: str,
) -> Iterator[AgentEvent]:
    """便捷迭代器：批量映射 updates（调用方负责在末尾追加 map_stop_reason）。"""
    for update in updates:
        yield from map_session_update(update, session_id=session_id, backend=backend)
