"""DSH 流式增量状态机（P3 从 ``dsh.py`` 拆分）。

职责
-------------------------------------------------------------------
把 dsh 侧事件（桥接增量 ``codeforge/assistant-chunk`` 与 step 结束时的
``assistant/message``）对账成稳定的 legacy 流式块：

    delta          文本增量（带 turn/step，便于下游按步骤分段）
    text_replace   用完整文本替换指定 step 的正文（重试清空 / 最终对账修正）
    tool           工具调用摘要

关键规则
-------------------------------------------------------------------
1. **事件身份去重**：桥接增量按 ``(turn, step, attemptId, index)`` 去重；同一
   step 已结算后的迟到增量、重复的 ``assistant/message`` 一律丢弃。
2. **step 隔离**：按 ``(turn, step)`` 维护可见文本与 attempt；进入新 step
   自动切换状态，上一步未结算的残留不会影响下一步。
3. **重试修正**：同一 step 内 ``attemptId`` 变化（上游重试）时，先发一条
   ``text_replace``（``text=""``）清掉已展示的旧尝试文本，再流新尝试的增量；
   不再出现 ``Hel`` + ``Hello`` 拼成 ``HelHello``。
4. **最终对账**：``assistant/message`` 的完整正文是该 step 的最终真相；若与
   已流式展示的文本不一致（丢中间片段、乱序、改写等），发 ``text_replace``
   以完整文本覆盖该 step；无流式增量时保持旧行为（按块顺序逐个 ``delta``）。
5. **幂等**：重复 ``assistant/message``（同 step 同签名）静默丢弃；同 step
   出现不同签名的消息（兼容历史桩数据/异常上游）按新消息回退输出。

合并窗口
-------------------------------------------------------------------
``merge_delta_chunks`` 把相邻且 turn/step 相同的 delta 合并为一个，配合
``dsh.py`` 里的时间窗口降低 SSE 帧数与前端重绘次数。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .dsh_stream_bridge import STREAM_BRIDGE_EVENT_TYPE

_COMPLETED_LIMIT = 512


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def step_key_of(data: Any) -> tuple[int, int] | None:
    """从事件 data 取 (turn, step)；缺失或类型不对返回 None（无标识旧事件流）。"""
    if not isinstance(data, dict):
        return None
    turn = data.get("turn")
    step = data.get("step")
    if _is_int(turn) and _is_int(step):
        return (turn, step)
    return None


def _key_fields(key: tuple[int, int] | None) -> dict[str, int]:
    if key is None:
        return {}
    return {"turn": key[0], "step": key[1]}


@dataclass
class _StepState:
    key: tuple[int, int] | None
    attempt: str = ""
    streamed: bool = False
    visible: str = ""
    seen_indexes: set[int] = field(default_factory=set)


class DshStreamReconciler:
    """把 dsh 会话事件对账为 delta / text_replace / tool 块。"""

    def __init__(self, *, tool_summary: Callable[[dict[str, Any]], str]) -> None:
        self._tool_summary = tool_summary
        self._current: _StepState | None = None
        self._completed: dict[tuple[int, int], tuple[str, tuple[str, ...]]] = {}
        self._last_plain_sig: tuple[str, tuple[str, ...]] | None = None
        # 观测统计（供日志/测试）
        self.bridge_events = 0
        self.duplicate_chunks = 0
        self.duplicate_messages = 0
        self.retries = 0
        self.replacements = 0

    # ---- 桥接增量 ------------------------------------------------------

    def _on_chunk(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        self.bridge_events += 1
        data = event.get("data")
        if not isinstance(data, dict):
            return []
        text = str(data.get("text") or "")
        if not text:
            return []
        key = step_key_of(data)
        if key is not None and key in self._completed:
            # 该 step 已按完整消息结算：迟到/重复增量丢弃，避免正文重复
            self.duplicate_chunks += 1
            return []

        if key is not None:
            if self._current is None or self._current.key != key:
                self._current = _StepState(key=key)
            st = self._current
        else:
            if self._current is None or self._current.key is not None:
                self._current = _StepState(key=None)
            st = self._current
        self._last_plain_sig = None

        attempt = str(data.get("attemptId") or "")
        if attempt:
            if st.attempt and st.attempt != attempt:
                # 同一 step 内上游重试：清掉旧尝试已展示的文本，重新累计
                self.retries += 1
                outputs: list[dict[str, Any]] = []
                if st.visible:
                    st.visible = ""
                    outputs.append({
                        "type": "text_replace",
                        "text": "",
                        **_key_fields(key),
                        "reason": "retry",
                    })
                st.attempt = attempt
                st.seen_indexes = set()
                st.streamed = False
                chunks = outputs
            elif not st.attempt:
                st.attempt = attempt
                chunks = []
            else:
                chunks = []
        else:
            chunks = []

        raw_index = data.get("index")
        if _is_int(raw_index):
            if raw_index in st.seen_indexes:
                self.duplicate_chunks += 1
                return []
            st.seen_indexes.add(raw_index)

        st.visible += text
        st.streamed = True
        chunks.append({"type": "delta", "text": text, **_key_fields(key)})
        return chunks

    # ---- step 结束的完整消息 -------------------------------------------

    def _on_message(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        data = event.get("data")
        key = step_key_of(data)
        message = data.get("message") if isinstance(data, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            if key is not None:
                self._completed[key] = ("", ())
                self._bound_completed()
            self._current = None
            self._last_plain_sig = None
            return []

        full_text_parts: list[str] = []
        tool_summaries: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                full_text_parts.append(str(block.get("text") or ""))
            elif block_type == "tool-call":
                summary = self._tool_summary(block)
                if summary:
                    tool_summaries.append(summary)
        full_text = "".join(full_text_parts)
        signature = (full_text, tuple(tool_summaries))

        if key is not None:
            if key in self._completed:
                if self._completed[key] == signature:
                    self.duplicate_messages += 1
                    return []
                # 同 step 不同内容（兼容旧桩数据/异常上游）：按新消息回退输出
            if self._current is None or self._current.key != key:
                # 无 turn/step 的旧流随后拿到带标识的消息：沿用已流式状态，
                # 避免把已展示的增量当成不存在而重复输出整段
                if (
                    self._current is not None
                    and self._current.key is None
                    and self._current.streamed
                ):
                    self._current.key = key
                else:
                    self._current = _StepState(key=key)
            st = self._current
        else:
            if self._current is None or self._current.key is not None:
                if (
                    self._current is None
                    and self._last_plain_sig is not None
                    and self._last_plain_sig == signature
                ):
                    self.duplicate_messages += 1
                    return []
                self._current = _StepState(key=None)
            st = self._current

        chunks: list[dict[str, Any]] = []
        if st.streamed:
            pending: dict[str, Any] | None = None
            if st.visible != full_text:
                self.replacements += 1
                pending = {
                    "type": "text_replace",
                    "text": full_text,
                    **_key_fields(key),
                    "reason": "reconcile",
                }
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "text":
                    # 在首个非空 text 块位置输出补齐/修正文本，保持与工具的先后顺序
                    if pending is not None and str(block.get("text") or ""):
                        chunks.append(pending)
                        pending = None
                elif block_type == "tool-call":
                    summary = self._tool_summary(block)
                    if summary:
                        chunks.append({"type": "tool", "text": summary})
            if pending is not None:
                chunks.append(pending)
        else:
            # 没有流式增量（桥接未启用/未生效）：保持旧行为，按 content 块顺序输出
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "text":
                    text = str(block.get("text") or "")
                    if text:
                        chunks.append({"type": "delta", "text": text, **_key_fields(key)})
                elif block_type == "tool-call":
                    summary = self._tool_summary(block)
                    if summary:
                        chunks.append({"type": "tool", "text": summary})

        st.visible = full_text
        if key is not None:
            self._completed[key] = signature
            self._bound_completed()
            self._current = None
            self._last_plain_sig = None
        else:
            self._last_plain_sig = signature
            self._current = None
        return chunks

    def _bound_completed(self) -> None:
        while len(self._completed) > _COMPLETED_LIMIT:
            oldest = next(iter(self._completed))
            self._completed.pop(oldest, None)

    # ---- 入口 ----------------------------------------------------------

    def feed(self, event: Any) -> list[dict[str, Any]]:
        """消费一条 dsh 会话事件，返回要下发的 legacy 块（可能为空）。"""
        if not isinstance(event, dict):
            return []
        event_type = event.get("type")
        if event_type == STREAM_BRIDGE_EVENT_TYPE:
            return self._on_chunk(event)
        if event_type == "assistant/message":
            return self._on_message(event)
        return []


def merge_delta_chunks(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """合并相邻且 turn/step 相同的 delta 块（其余块作为边界原样保留）。"""
    merged: list[dict[str, Any]] = []
    for chunk in chunks:
        if (
            chunk.get("type") == "delta"
            and merged
            and merged[-1].get("type") == "delta"
            and merged[-1].get("turn") == chunk.get("turn")
            and merged[-1].get("step") == chunk.get("step")
        ):
            prev = dict(merged[-1])
            prev["text"] = str(prev.get("text") or "") + str(chunk.get("text") or "")
            merged[-1] = prev
        else:
            merged.append(dict(chunk))
    return merged


__all__ = [
    "DshStreamReconciler",
    "merge_delta_chunks",
    "step_key_of",
]
