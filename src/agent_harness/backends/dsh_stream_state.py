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
5. **无标识旧流兼容策略（明确边界）**：正常 DSH 桥接与持久事件都带
   ``turn/step``；没有 ``turn/step`` 的事件只作为**单段旧流**兜底，消费端所有
   无标识内容都落在同一个 ``None``（前端 ``__plain__``）分段。为此在内部维护
   有序“影子分段” ``_plain_parts``（已认领的 step、无标识完整消息各占一段），
   对外始终只向内联的无标识分段发对账后的合并结果：

   a. 无标识内容（含被带标识消息认领的 step）按出现顺序累计；任一影子分段
      变化（认领、对账修正、重试清空）时，用 ``text_replace``（无 ``turn/step``）
      把**合并后的完整正文**发到无标识分段 —— 不留下空段占位，也不给消费端
      制造额外的键顺序问题；连续「无标识 A → step1 A → 无标识 B → step2 BC」
      最终正文为 ``ABC`` 而不是 ``BC``，所有消费端（TextAccumulator / 前端 /
      简易按 key 拼接器）结果一致。
   b. 无标识分段内某个 step 后续再被修正时，只替换该 step 影子分段并重发合并
      正文，不影响其它无标识 step 已生成的有效正文。
   c. 无标识完整消息到达时若没有无标识流状态、且恰好只有一个带标识 step 仍在
      流式中，视为该 step 的收尾消息（按其 ``(turn, step)`` 结算/修正），不会
      凭空多出一份无标识副本（避免 ``A + A = AA``）。
   d. 无标识连续完整消息的判断顺序**身份优先于内容**：
      1) 两条消息都带可识别的消息身份（``message.id`` / ``messageId`` /
         ``message_id`` / ``data.messageId`` / ``data.attemptId``）且身份不同
         → 按**独立回复**追加为新影子分段（即使正文相同也保留，输出 ``AA``）；
      2) 身份相同且内容相同 → 重复消息丢弃；
      3) 身份相同但内容不同 → 同一影子分段的修正（``text_replace`` 覆盖）；
      4) 缺少身份 → 按内容兼容判断：相同丢弃，不同按同一分段的修正覆盖
         （避免 ``A → AB`` 拼成 ``AAB``）。
      注意所有无标识内容仍共用消费端的同一个无标识键，需要完整多 step 分段
      语义时上游必须携带 ``turn/step``。
   e. **已知兼容性限制**：带标识与无标识分段交替出现时（如「无标识 A →
      step1 完成 → 带标识 step2 B → 无标识 C → step3 完成」），无标识内容
      始终落在同一个无标识键里，消费端可能先看到 ``AC`` 再看到带标识的 ``B``
      而得到 ``ACB``。这是旧流单键语义的固有边界，正常 DSH 事件都带
      ``turn/step``，不会触发；如需修复需消费端协议级改动，暂不处理。
6. **幂等**：重复 ``assistant/message``（同 step 同签名）静默丢弃；无标识流
   被反向认领（唯一在流式 step 的收尾消息）后同样记录消息身份与签名，迟到的
   重复无标识完整消息不会再次输出；同身份内容变化时按该 step 的 ``(turn, step)``
   发 ``text_replace`` 修正。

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


def _nonempty_str(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (str, int)):
        return str(value).strip()
    return ""


def _message_identity(data: Any, message: Any) -> str:
    """尽量从完整消息里取一个身份，用于无标识流的「修正 vs 独立回复」判断。

    只在消息自身或事件 data 上找消息级字段（不取事件/通知 id，那种每次事件都
    不同会把重复消息误判成新回复）。取不到返回空串。
    """
    if isinstance(message, dict):
        for name in ("id", "messageId", "message_id"):
            ident = _nonempty_str(message.get(name))
            if ident:
                return ident
    if isinstance(data, dict):
        for name in ("messageId", "message_id", "attemptId"):
            ident = _nonempty_str(data.get(name))
            if ident:
                return ident
    return ""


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
        # key -> (最终正文, 工具摘要元组, 是否落在无标识分段)
        # 第三项：无标识旧流被带标注消息认领后，后续修正仍作用于无标识分段
        # 的合并正文（该 step 不单独发带标识块，避免消费端键顺序错乱）。
        self._completed: dict[tuple[int, int], tuple[str, tuple[str, ...], bool]] = {}
        # 无标识分段的影子分段（有序）：token -> text
        #   ("step", (turn, step))：被无标识流认领的带标识 step
        #   ("msg", seq)：无标识完整消息 / 无流式增量的旧消息
        self._plain_parts: list[tuple[Any, str]] = []
        self._plain_msg_seq = 0
        # 最近一条无标识完整消息影子分段的元数据（用于重复/修正/身份判断）
        self._plain_last_msg: dict[str, Any] | None = None
        # 观测统计（供日志/测试）
        self.bridge_events = 0
        self.duplicate_chunks = 0
        self.stale_chunks = 0
        self.duplicate_messages = 0
        self.retries = 0
        self.replacements = 0

    # ---- 无标识分段影子状态 ---------------------------------------------

    def _plain_prefix(self) -> str:
        return "".join(text for _token, text in self._plain_parts)

    def _pending_plain_text(self) -> str:
        st = self._active.get(None)
        if st is not None and st.streamed:
            return st.visible
        return ""

    def _plain_combined(self) -> str:
        """无标识分段当前应展示的完整正文（影子分段 + 尚未认领的流式增量）。"""
        return self._plain_prefix() + self._pending_plain_text()

    def _plain_set_part(self, token: Any, text: str) -> None:
        for index, (existing, _old) in enumerate(self._plain_parts):
            if existing == token:
                self._plain_parts[index] = (token, text)
                return
        self._plain_parts.append((token, text))

    def _new_plain_msg_token(self) -> tuple[str, int]:
        self._plain_msg_seq += 1
        return ("msg", self._plain_msg_seq)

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
                    # 无标识流：清掉本段旧尝试时只能恢复到影子分段已确认的正文，
                    # 不能把无标识分段整体清空（否则前面的无标识 step 会被抹掉）
                    chunks.append({
                        "type": "text_replace",
                        "text": self._plain_prefix() if key is None else "",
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

        # 新的增量开始：此前无标识完整消息的修正窗口结束（与旧行为一致）
        self._plain_last_msg = None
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

    def _finalize_plain_stream(
        self,
        st: _StepState,
        content: list[Any],
        full_text: str,
        tool_summaries: list[str],
    ) -> list[dict[str, Any]]:
        """结算落在无标识分段里的流式状态：发「前缀 + 最终正文」合并替换。"""
        chunks: list[dict[str, Any]] = []
        prefix = self._plain_prefix()
        if st.streamed:
            pending: dict[str, Any] | None = None
            if st.visible != full_text:
                self.replacements += 1
                pending = {
                    "type": "text_replace",
                    "text": prefix + full_text,
                    "reason": "reconcile",
                }
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "text":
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
            # 没有流式文本：按块顺序追加 delta（自然接在已有前缀之后）
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "text":
                    text = str(block.get("text") or "")
                    if text:
                        chunks.append({"type": "delta", "text": text})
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
                self._plain_last_msg = None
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
        identity = _message_identity(data, message)

        if key is not None:
            if key in self._completed:
                previous = self._completed[key]
                if previous[:2] == signature:
                    self.duplicate_messages += 1
                    return []
                chunks: list[dict[str, Any]] = []
                if full_text != previous[0]:
                    self.replacements += 1
                    if previous[2]:
                        # 该 step 的正文落在无标识分段：更新对应影子分段并重发
                        # 合并正文，其它无标识 step 的正文保持不变。
                        self._plain_set_part(("step", key), full_text)
                        chunks.append({
                            "type": "text_replace",
                            "text": self._plain_combined(),
                            "reason": "reconcile",
                        })
                    else:
                        chunks.append({
                            "type": "text_replace",
                            "text": full_text,
                            **_key_fields(key),
                            "reason": "reconcile",
                        })
                chunks.extend(self._new_tool_chunks(tool_summaries, previous[1]))
                self._completed[key] = (
                    full_text, tuple(tool_summaries), previous[2],
                )
                return chunks

            st = self._active.pop(key, None)
            if st is not None:
                # 该 step 自己有流式状态：正常按 (turn, step) 对账
                chunks = self._finalize_message(
                    st, _key_fields(key), content, full_text, tool_summaries,
                )
                self._completed[key] = (
                    full_text, tuple(tool_summaries), False,
                )
                self._bound_completed()
                return chunks

            # 无 turn/step 的旧流随后拿到带标识的消息：沿用已流式状态，
            # 整段并入无标识分段（发合并后的完整正文，避免键顺序/重复问题）
            plain = self._active.pop(None, None)
            if plain is not None and plain.streamed:
                chunks = self._finalize_plain_stream(
                    plain, content, full_text, tool_summaries,
                )
                self._plain_set_part(("step", key), full_text)
                self._completed[key] = (
                    full_text, tuple(tool_summaries), True,
                )
                self._plain_last_msg = None
                self._bound_completed()
                return chunks

            # 没有任何流式状态：保持旧行为，按 content 块顺序输出带标识 delta
            chunks = self._finalize_message(
                _StepState(key=key),
                _key_fields(key),
                content,
                full_text,
                tool_summaries,
            )
            self._completed[key] = (
                full_text, tuple(tool_summaries), False,
            )
            self._bound_completed()
            return chunks

        # ---- 无标识消息（旧流） ----
        st = self._active.pop(None, None)
        if st is None and self._plain_last_msg is not None:
            last = self._plain_last_msg
            prev_identity = str(last.get("identity") or "")
            distinct_identity = bool(
                identity and prev_identity and identity != prev_identity
            )
            if distinct_identity:
                # 身份优先于内容：不同消息 ID 即使正文相同也是两条独立回复
                chunks = self._finalize_message(
                    _StepState(key=None),
                    _key_fields(None),
                    content,
                    full_text,
                    tool_summaries,
                )
                token = self._new_plain_msg_token()
                self._plain_parts.append((token, full_text))
                self._plain_last_msg = {
                    "token": token,
                    "key": None,
                    "sig": signature,
                    "identity": identity,
                    "text": full_text,
                    "tools": tuple(tool_summaries),
                }
                return chunks
            if last["sig"] == signature:
                # 同身份同内容，或双方都缺身份时的重复投递
                self.duplicate_messages += 1
                return []
            # 同无标识流再次收到不同完整消息：按同一消息影子分段的修正处理，
            # 重发「前缀 + 新正文」合并替换（不再追加 delta 拼成 AAB）。
            key = last.get("key")
            chunks = []
            if full_text != last["text"]:
                self.replacements += 1
                if key is not None:
                    # 反向认领后被修正：该 step 正文在带标识分段里，按原
                    # (turn, step) 发 text_replace，不触碰其它无标识分段
                    chunks.append({
                        "type": "text_replace",
                        "text": full_text,
                        **_key_fields(key),
                        "reason": "reconcile",
                    })
                else:
                    self._plain_set_part(last["token"], full_text)
                    chunks.append({
                        "type": "text_replace",
                        "text": self._plain_combined(),
                        "reason": "reconcile",
                    })
            chunks.extend(
                self._new_tool_chunks(tool_summaries, tuple(last.get("tools") or ()))
            )
            if key is not None:
                self._completed[key] = (full_text, tuple(tool_summaries), False)
            self._plain_last_msg = {
                **last,
                "sig": signature,
                "identity": identity or prev_identity,
                "text": full_text,
                "tools": tuple(tool_summaries),
            }
            return chunks

        if st is None:
            # 反向兼容：step1 增量后再来一条无标识完整消息（无无标识流状态），
            # 若恰好只有一个带标识 step 正在流式中，视为该 step 的收尾消息。
            keyed_active = [
                (k, state) for k, state in self._active.items()
                if k is not None and state.streamed
            ]
            if len(keyed_active) == 1:
                sole_key, sole_state = keyed_active[0]
                self._active.pop(sole_key, None)
                chunks = self._finalize_message(
                    sole_state,
                    _key_fields(sole_key),
                    content,
                    full_text,
                    tool_summaries,
                )
                self._completed[sole_key] = (
                    full_text, tuple(tool_summaries), False,
                )
                # 记录已消费的无标识完整消息：迟到/重复的同一条消息按身份+
                # 签名去重，不再被当成新的无标识正文（避免 A + A = AA）
                self._plain_last_msg = {
                    "token": None,
                    "key": sole_key,
                    "sig": signature,
                    "identity": identity,
                    "text": full_text,
                    "tools": tuple(tool_summaries),
                }
                self._bound_completed()
                return chunks

            # 无流式状态的无标识完整消息：作为新的无标识影子分段输出并记录
            chunks = self._finalize_message(
                _StepState(key=None),
                _key_fields(None),
                content,
                full_text,
                tool_summaries,
            )
            token = self._new_plain_msg_token()
            self._plain_parts.append((token, full_text))
            self._plain_last_msg = {
                "token": token,
                "key": None,
                "sig": signature,
                "identity": identity,
                "text": full_text,
                "tools": tuple(tool_summaries),
            }
            return chunks

        # 无标识增量流结束后收到无标识完整消息：合并到无标识分段
        chunks = self._finalize_plain_stream(
            st, content, full_text, tool_summaries,
        )
        token = self._new_plain_msg_token()
        self._plain_parts.append((token, full_text))
        self._plain_last_msg = {
            "token": token,
            "sig": signature,
            "identity": identity,
            "text": full_text,
            "tools": tuple(tool_summaries),
        }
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
