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
2. **多 step 独立状态**：按 ``(turn, step)`` 在 ``_active`` 中各自维护本 step 的
   当前 attempt / 已输出正文 / 已接收 index / 是否已流式；不同 step 的事件
   交错到达也不会互相覆盖或丢失未结算状态。
3. **重试修正 + 失效 attempt 过滤**：同一 step 内 ``attemptId`` 变化（上游重试）
   时把旧 attempt 记入 ``retired_attempts``，先发一条 ``text_replace``
   （``text=""``）清掉已展示的旧尝试文本，再流新尝试的增量；已失效 attempt
   的迟到事件直接忽略 —— 不会再次清空/覆盖当前新尝试。
4. **最终对账**：``assistant/message`` 的完整正文是该 step 的最终真相；若与
   已流式展示的文本不一致（丢中间片段、乱序、改写等），发 ``text_replace``
   以完整文本覆盖该 step；无流式增量时保持旧行为（按块顺序逐个 ``delta``）。
   已结算过的 step 再收到不同内容的完整消息时，用 ``text_replace`` 覆盖正文
   （而不是再追加一段 ``delta`` 拼成 ``AAB``）。
5. **无标识旧流兼容**：桥接增量缺 turn/step 时进入 ``None`` 分段；随后带标识
   的完整消息沿用该已流式状态对账，修正也发到同一（无标识）分段，避免消费端
   在 ``None`` 段与新 step 段各存一份拼成 ``AAB``。
6. **幂等**：重复 ``assistant/message``（同 step 同签名）静默丢弃。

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
    retired_attempts: set[str] = field(default_factory=set)
    streamed: bool = False
    visible: str = ""
    seen_indexes: set[int] = field(default_factory=set)


class DshStreamReconciler:
    """把 dsh 会话事件对账为 delta / text_replace / tool 块。"""

    def __init__(self, *, tool_summary: Callable[[dict[str, Any]], str]) -> None:
        self._tool_summary = tool_summary
        # 每个 (turn, step) 独立状态；无标识旧事件流用 None 作为 key
        self._active: dict[tuple[int, int] | None, _StepState] = {}
        # key -> (最终正文, 工具摘要元组, 是否发在无标识分段)
        # 第三项：无标识旧流被带 step 消息认领后，后续修正必须继续发到无标识分段，
        # 否则消费端在无标识段保留旧文、又在 step 段新增整段 → 拼接重复。
        self._completed: dict[tuple[int, int], tuple[str, tuple[str, ...], bool]] = {}
        self._last_plain_sig: tuple[str, tuple[str, ...]] | None = None
        # 观测统计（供日志/测试）
        self.bridge_events = 0
        self.duplicate_chunks = 0
        self.stale_chunks = 0
        self.duplicate_messages = 0
        self.retries = 0
        self.replacements = 0

    # ---- 桥接增量 ------------------------------------------------------

    def _state_for(self, key: tuple[int, int] | None) -> _StepState:
        st = self._active.get(key)
        if st is None:
            st = _StepState(key=key)
            self._active[key] = st
        return st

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

        st = self._state_for(key)
        attempt = str(data.get("attemptId") or "")
        chunks: list[dict[str, Any]] = []
        if attempt:
            if attempt in st.retired_attempts:
                # 旧 attempt 的迟到事件：直接忽略，不能当成「又发生一次重试」
                self.stale_chunks += 1
                return []
            if st.attempt and st.attempt != attempt:
                # 同一 step 内上游重试：清掉旧尝试已展示的文本，重新累计
                self.retries += 1
                st.retired_attempts.add(st.attempt)
                if st.visible:
                    st.visible = ""
                    chunks.append({
                        "type": "text_replace",
                        "text": "",
                        **_key_fields(key),
                        "reason": "retry",
                    })
                st.attempt = attempt
                st.seen_indexes = set()
                st.streamed = False
            elif not st.attempt:
                st.attempt = attempt

        raw_index = data.get("index")
        if _is_int(raw_index):
            if raw_index in st.seen_indexes:
                self.duplicate_chunks += 1
                return []
            st.seen_indexes.add(raw_index)

        self._last_plain_sig = None
        st.visible += text
        st.streamed = True
        chunks.append({"type": "delta", "text": text, **_key_fields(key)})
        return chunks

    # ---- step 结束的完整消息 -------------------------------------------

    def _new_tool_chunks(
        self,
        tool_summaries: list[str],
        previous: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        """只输出相对上一条完整消息新增的工具摘要（避免同 step 重复工具行）。"""
        remaining = list(previous)
        chunks: list[dict[str, Any]] = []
        for summary in tool_summaries:
            if summary in remaining:
                remaining.remove(summary)
                continue
            chunks.append({"type": "tool", "text": summary})
        return chunks

    def _finalize_message(
        self,
        st: _StepState,
        emit_key_fields: dict[str, int],
        content: list[Any],
        full_text: str,
        tool_summaries: list[str],
    ) -> list[dict[str, Any]]:
        chunks: list[dict[str, Any]] = []
        if st.streamed:
            pending: dict[str, Any] | None = None
            if st.visible != full_text:
                self.replacements += 1
                pending = {
                    "type": "text_replace",
                    "text": full_text,
                    **emit_key_fields,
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
                        chunks.append({
                            "type": "delta",
                            "text": text,
                            **emit_key_fields,
                        })
                elif block_type == "tool-call":
                    summary = self._tool_summary(block)
                    if summary:
                        chunks.append({"type": "tool", "text": summary})
        return chunks

    def _on_message(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        data = event.get("data")
        key = step_key_of(data)
        message = data.get("message") if isinstance(data, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            if key is not None:
                self._active.pop(key, None)
                self._completed[key] = ("", (), False)
                self._bound_completed()
            else:
                self._active.pop(None, None)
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
                previous = self._completed[key]
                if previous[:2] == signature:
                    self.duplicate_messages += 1
                    return []
                # 同 step 不同内容（兼容旧桩数据/异常上游）：该 step 已结算过，
                # 正文用 text_replace 整段覆盖，不能继续追加 delta（否则 AB 变 AAB）。
                chunks: list[dict[str, Any]] = []
                if full_text != previous[0]:
                    self.replacements += 1
                    emit_fields = (
                        _key_fields(None) if previous[2] else _key_fields(key)
                    )
                    chunks.append({
                        "type": "text_replace",
                        "text": full_text,
                        **emit_fields,
                        "reason": "reconcile",
                    })
                chunks.extend(self._new_tool_chunks(tool_summaries, previous[1]))
                self._completed[key] = (
                    full_text, tuple(tool_summaries), previous[2],
                )
                return chunks

            st = self._active.pop(key, None)
            emit_key_fields = _key_fields(key)
            adopted_plain = False
            if st is None:
                # 无 turn/step 的旧流随后拿到带标识的消息：沿用已流式状态，
                # 避免把已展示的增量当成不存在而重复输出整段
                plain = self._active.get(None)
                if plain is not None and plain.streamed:
                    st = self._active.pop(None)
                    adopted_plain = True
                    emit_key_fields = _key_fields(None)
                else:
                    st = _StepState(key=key)
            chunks = self._finalize_message(
                st, emit_key_fields, content, full_text, tool_summaries,
            )
            self._completed[key] = (
                full_text, tuple(tool_summaries), adopted_plain,
            )
            self._bound_completed()
            self._last_plain_sig = None
            return chunks

        # 无标识消息（旧流）
        st = self._active.pop(None, None)
        if st is None and self._last_plain_sig is not None:
            previous_plain = self._last_plain_sig
            if previous_plain == signature:
                self.duplicate_messages += 1
                return []
            # 同无标识流再次收到不同完整消息：已输出过旧正文，改用 text_replace
            # 覆盖该无标识分段（不再追加 delta 拼成 AAB）。
            chunks = []
            if full_text != previous_plain[0]:
                self.replacements += 1
                chunks.append({
                    "type": "text_replace",
                    "text": full_text,
                    "reason": "reconcile",
                })
            chunks.extend(self._new_tool_chunks(tool_summaries, previous_plain[1]))
            self._last_plain_sig = signature
            return chunks
        if st is None:
            st = _StepState(key=None)
        chunks = self._finalize_message(
            st, _key_fields(None), content, full_text, tool_summaries,
        )
        self._last_plain_sig = signature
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
