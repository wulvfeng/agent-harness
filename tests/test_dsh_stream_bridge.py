"""dsh 实时文本增量桥接测试（P1/P2/P3 回归）。

覆盖：增量/工具映射、重试清空与最终对账、中间片缺失修复、重复 index/message、
迟到事件丢弃、step 隔离、插件并发安全安装、流式模式、合并窗口与旧接口兼容。
"""

from __future__ import annotations

import asyncio
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_harness.backends import dsh as dsh_mod
from agent_harness.backends import dsh_stream_bridge as bridge_mod
from agent_harness.backends.dsh import (
    DshRuntime,
    DshSession,
    _map_events,
    _read_settings,
    _Slot,
    _stream_coalesce_ms,
    _tool_summary,
)
from agent_harness.backends.dsh_stream_bridge import (
    STREAM_BRIDGE_EVENT_TYPE,
    install_stream_bridge,
    normalize_stream_mode,
    render_stream_bridge_patch,
    render_stream_bridge_plugin,
)
from agent_harness.backends.dsh_stream_state import (
    DshStreamReconciler,
    merge_delta_chunks,
)
from agent_harness import TextAccumulator
from agent_harness.events import EventType, _events_for_chunk


def _reconciler() -> DshStreamReconciler:
    return DshStreamReconciler(tool_summary=_tool_summary)


def _chunk(text: str, *, turn=1, step=1, attempt="s:1", index=0) -> dict:
    data: dict = {"text": text}
    if turn is not None:
        data["turn"] = turn
    if step is not None:
        data["step"] = step
    if attempt is not None:
        data["attemptId"] = attempt
    if index is not None:
        data["index"] = index
    return {"type": STREAM_BRIDGE_EVENT_TYPE, "data": data}


def _message(
    blocks: list[dict], *, turn=1, step=1, with_meta=True, msg_id: str | None = None,
) -> dict:
    message: dict = {"role": "assistant", "content": list(blocks)}
    if msg_id is not None:
        message["id"] = msg_id
    data: dict = {"message": message}
    if with_meta and turn is not None:
        data["turn"] = turn
    if with_meta and step is not None:
        data["step"] = step
    return {"type": "assistant/message", "data": data}


class ReconcilerTests(unittest.TestCase):
    def test_stream_chunk_maps_to_delta_with_step_meta(self):
        r = _reconciler()
        chunks = r.feed(_chunk("你", turn=2, step=3, index=0))
        self.assertEqual(
            chunks, [{"type": "delta", "text": "你", "turn": 2, "step": 3}]
        )

    def test_keyless_chunks_then_keyed_message_does_not_duplicate(self):
        r = _reconciler()
        self.assertEqual(
            r.feed(_chunk("你好", turn=None, step=None, attempt="s:1", index=0))[0]["text"],
            "你好",
        )
        # 完整消息带 turn/step：沿用已流式的可见文本，不重复发 delta
        self.assertEqual(
            r.feed(_message([{"type": "text", "text": "你好"}], turn=1, step=1)), []
        )

    def test_retry_clears_old_attempt_text(self):
        r = _reconciler()
        self.assertEqual(r.feed(_chunk("Hel", attempt="s:1", index=0))[0]["text"], "Hel")
        chunks = r.feed(_chunk("Hello", attempt="s:2", index=0))
        self.assertEqual(chunks[0]["type"], "text_replace")
        self.assertEqual(chunks[0]["text"], "")
        self.assertEqual(chunks[0].get("reason"), "retry")
        self.assertEqual((chunks[0]["turn"], chunks[0]["step"]), (1, 1))
        self.assertEqual(chunks[1], {"type": "delta", "text": "Hello", "turn": 1, "step": 1})
        # 最终完整消息与当前 attempt 文本一致：不再补发任何文本
        self.assertEqual(
            r.feed(_message([{"type": "text", "text": "Hello"}])), []
        )
        self.assertEqual(r.retries, 1)

    def test_retry_with_missing_chunks_final_message_replaces(self):
        r = _reconciler()
        r.feed(_chunk("Hel", attempt="s:1", index=0))
        out = r.feed(_chunk("H", attempt="s:2", index=0))
        self.assertEqual(out[0]["type"], "text_replace")
        self.assertEqual(out[0]["text"], "")
        chunks = r.feed(_message([{"type": "text", "text": "Hello"}]))
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]["type"], "text_replace")
        self.assertEqual(chunks[0]["text"], "Hello")
        self.assertEqual(chunks[0].get("reason"), "reconcile")

    def test_duplicate_chunk_index_is_dropped(self):
        r = _reconciler()
        self.assertEqual(len(r.feed(_chunk("A", index=0))), 1)
        self.assertEqual(r.feed(_chunk("A", index=0)), [])
        # 缺了 index=1 的 B、又收到 index=2 的 C：最终消息把整段纠正成 ABC
        self.assertEqual(r.feed(_chunk("C", index=2))[0]["text"], "C")
        chunks = r.feed(_message([{"type": "text", "text": "ABC"}]))
        self.assertEqual(chunks, [{
            "type": "text_replace", "text": "ABC", "turn": 1, "step": 1, "reason": "reconcile",
        }])
        self.assertEqual(r.duplicate_chunks, 1)

    def test_missing_middle_chunk_reconciled(self):
        r = _reconciler()
        r.feed(_chunk("A", index=0))
        r.feed(_chunk("C", index=2))
        chunks = r.feed(_message([{"type": "text", "text": "ABC"}]))
        self.assertEqual(chunks[0]["type"], "text_replace")
        self.assertEqual(chunks[0]["text"], "ABC")

    def test_streamed_text_mismatch_replaced_with_final_message(self):
        r = _reconciler()
        r.feed(_chunk("ABX", index=0))
        chunks = r.feed(_message([{"type": "text", "text": "ABC"}]))
        self.assertEqual(chunks, [{
            "type": "text_replace", "text": "ABC", "turn": 1, "step": 1, "reason": "reconcile",
        }])

    def test_duplicate_message_is_ignored(self):
        r = _reconciler()
        r.feed(_chunk("A", index=0))
        msg = _message([
            {"type": "text", "text": "A"},
            {"type": "tool-call", "name": "read", "arguments": {"path": "a.txt"}},
        ])
        first = r.feed(msg)
        self.assertEqual([c["type"] for c in first], ["tool"])
        self.assertEqual(first[0]["text"], "read · a.txt")
        # 重复完整消息（同 step 同内容）：正文与工具都不重复
        self.assertEqual(r.feed(msg), [])
        self.assertEqual(r.duplicate_messages, 1)

    def test_late_chunk_after_message_is_dropped(self):
        r = _reconciler()
        r.feed(_chunk("A", index=0))
        r.feed(_message([{"type": "text", "text": "A"}]))
        self.assertEqual(r.feed(_chunk("B", step=1, index=1)), [])
        # 下一步的增量正常
        out = r.feed(_chunk("C", step=2, attempt="s:2", index=0))
        self.assertEqual(out, [{"type": "delta", "text": "C", "turn": 1, "step": 2}])
        self.assertEqual(r.duplicate_chunks, 1)

    def test_message_tools_kept_and_text_skipped(self):
        r = _reconciler()
        r.feed(_chunk("你", index=0))
        r.feed(_chunk("好", index=1))
        chunks = r.feed(_message([
            {"type": "text", "text": "你好"},
            {"type": "tool-call", "name": "read", "arguments": {"path": "a.txt"}},
        ]))
        self.assertEqual(chunks, [{"type": "tool", "text": "read · a.txt"}])
        # 下一步没有流式增量：完整消息按旧行为回退输出
        fallback = r.feed(
            _message([{"type": "text", "text": "下一段"}], turn=1, step=2)
        )
        self.assertEqual(fallback, [{"type": "delta", "text": "下一段", "turn": 1, "step": 2}])

    def test_unfinished_step_does_not_suppress_next_step_message(self):
        r = _reconciler()
        r.feed(_chunk("半截", step=1, index=0))
        self.assertEqual(
            r.feed({"type": "assistant/attempt", "data": {"turn": 1, "step": 1}}), []
        )
        chunks = r.feed(_message([{"type": "text", "text": "完整回复"}], turn=1, step=2))
        self.assertEqual(chunks, [{"type": "delta", "text": "完整回复", "turn": 1, "step": 2}])

    def test_retry_replacement_is_scoped_to_that_step(self):
        r = _reconciler()
        r.feed(_chunk("第一段", step=1, index=0))
        r.feed(_message([{"type": "text", "text": "第一段"}], step=1))
        r.feed(_chunk("旧", step=2, attempt="s:2", index=0))
        out = r.feed(_chunk("新", step=2, attempt="s:3", index=0))
        self.assertEqual(out[0]["type"], "text_replace")
        self.assertEqual((out[0]["turn"], out[0]["step"]), (1, 2))
        self.assertEqual(out[0]["text"], "")
        self.assertEqual(out[1], {"type": "delta", "text": "新", "turn": 1, "step": 2})

    def test_interleaved_steps_keep_independent_state(self):
        """不同 step 事件交错：各自维护 attempt/正文/index，不能串成 AA/BB。"""
        r = _reconciler()
        chunks = []
        chunks += r.feed(_chunk("A", step=1, attempt="s:1", index=0))
        chunks += r.feed(_chunk("B", step=2, attempt="s:2", index=0))
        chunks += r.feed(_message([{"type": "text", "text": "A"}], step=1))
        chunks += r.feed(_message([{"type": "text", "text": "B"}], step=2))
        visible = {}
        for chunk in chunks:
            key = chunk.get("step")
            if chunk["type"] == "delta":
                visible[key] = visible.get(key, "") + chunk["text"]
            elif chunk["type"] == "text_replace":
                visible[key] = chunk["text"]
        self.assertEqual(visible, {1: "A", 2: "B"})
        # 两个 step 均已结算：迟到的后续增量都丢弃
        self.assertEqual(r.feed(_chunk("A", step=1, attempt="s:1", index=1)), [])
        self.assertEqual(r.feed(_chunk("B", step=2, attempt="s:2", index=1)), [])
        self.assertEqual(r.duplicate_chunks, 2)

    def test_retired_attempt_late_chunk_is_ignored(self):
        """旧 attempt 迟到事件不能再次清空/覆盖新 attempt 的正文。"""
        r = _reconciler()
        chunks = []
        chunks += r.feed(_chunk("旧回答", attempt="A", index=0))
        chunks += r.feed(_chunk("新回答", attempt="B", index=0))
        late = r.feed(_chunk("旧回答", attempt="A", index=1))
        self.assertEqual(late, [])
        self.assertEqual(r.stale_chunks, 1)
        self.assertEqual(r.retries, 1)
        # 当前 attempt 继续正常追加
        chunks += r.feed(_chunk("！", attempt="B", index=1))
        visible = ""
        for chunk in chunks:
            if chunk["type"] == "delta":
                visible += chunk["text"]
            elif chunk["type"] == "text_replace":
                visible = chunk["text"]
        self.assertEqual(visible, "新回答！")

    def test_keyless_delta_then_keyed_message_replaces_same_plain_segment(self):
        """无 step 增量 A 后带 step 完整消息 AB：替换发到同一（无标识）分段。"""
        r = _reconciler()
        first = r.feed(_chunk("A", turn=None, step=None, attempt="s:1", index=0))
        second = r.feed(_message([{"type": "text", "text": "AB"}], turn=1, step=1))
        self.assertEqual(first, [{"type": "delta", "text": "A"}])
        self.assertEqual(second, [
            {"type": "text_replace", "text": "AB", "reason": "reconcile"},
        ])
        # 模拟按键分段的消费端：两段都落在 __plain__ → AB（不是 A + AB）
        segments = {}
        for chunk in first + second:
            key = (
                f"{chunk['turn']}:{chunk['step']}"
                if isinstance(chunk.get("turn"), int) and isinstance(chunk.get("step"), int)
                else "__plain__"
            )
            if chunk["type"] == "delta":
                segments[key] = segments.get(key, "") + chunk["text"]
            elif chunk["type"] == "text_replace":
                segments[key] = chunk["text"]
        self.assertEqual("".join(segments.values()), "AB")

    def test_keyless_second_message_replaces_plain_segment(self):
        """无标识旧流先 A 后 AB：第二次用无标识 text_replace 覆盖，不拼成 AAB。"""
        r = _reconciler()
        first = r.feed(_message([{"type": "text", "text": "A"}], with_meta=False))
        second = r.feed(_message([{"type": "text", "text": "AB"}], with_meta=False))
        self.assertEqual(first, [{"type": "delta", "text": "A"}])
        self.assertEqual(second, [
            {"type": "text_replace", "text": "AB", "reason": "reconcile"},
        ])
        self.assertEqual(
            r.feed(_message([{"type": "text", "text": "AB"}], with_meta=False)), []
        )

    def test_adopted_plain_step_keeps_replacing_plain_segment(self):
        """认领无标识增量后，同一 step 的后续修正仍发到无标识分段。"""
        r = _reconciler()
        chunks = []
        chunks += r.feed(_chunk("A", turn=None, step=None, index=0))
        chunks += r.feed(_message([{"type": "text", "text": "AB"}], turn=1, step=1))
        chunks += r.feed(_message([{"type": "text", "text": "ABC"}], turn=1, step=1))
        replaces = [c for c in chunks if c["type"] == "text_replace"]
        self.assertEqual(len(replaces), 2)
        for chunk in replaces:
            self.assertNotIn("turn", chunk)
            self.assertNotIn("step", chunk)
        self.assertEqual([c["text"] for c in replaces], ["AB", "ABC"])
        segments = {"__plain__": ""}
        for chunk in chunks:
            if chunk["type"] == "delta":
                segments["__plain__"] += chunk["text"]
            elif chunk["type"] == "text_replace":
                segments["__plain__"] = chunk["text"]
        self.assertEqual(segments["__plain__"], "ABC")

    def test_multiple_keyless_steps_do_not_overwrite_each_other(self):
        """无标识 step 连续出现：合并到同一无标识分段，各段正文都保留且顺序正确。"""
        r = _reconciler()
        acc = TextAccumulator()
        chunks: list[dict] = []
        chunks += r.feed(_chunk("A", turn=None, step=None, attempt="s:1", index=0))
        chunks += r.feed(_message([{"type": "text", "text": "A"}], turn=1, step=1))
        chunks += r.feed(_chunk("B", turn=None, step=None, attempt="s:2", index=0))
        chunks += r.feed(_message([{"type": "text", "text": "BC"}], turn=2, step=2))
        for chunk in chunks:
            acc.apply(chunk)
        self.assertEqual(acc.text(), "ABC")
        # 简易按 key 拼接器（保留空段、不删键）也必须得到 ABC，不能是 BCA/BC
        segments: dict[str, str] = {}
        for chunk in chunks:
            key = (
                f"{chunk['turn']}:{chunk['step']}"
                if isinstance(chunk.get("turn"), int) and isinstance(chunk.get("step"), int)
                else "__plain__"
            )
            if chunk["type"] == "delta":
                segments[key] = segments.get(key, "") + chunk["text"]
            elif chunk["type"] == "text_replace":
                segments[key] = chunk["text"]
        self.assertEqual("".join(segments.values()), "ABC")
        self.assertEqual(acc.segments(), [{"text": "ABC"}])
        # 第三段无标识 step：继续累计为 ABCD
        more = r.feed(_chunk("D", turn=None, step=None, attempt="s:3", index=0))
        more += r.feed(_message([{"type": "text", "text": "D"}], turn=3, step=3))
        for chunk in more:
            acc.apply(chunk)
        self.assertEqual(acc.text(), "ABCD")
        self.assertEqual(acc.segments(), [{"text": "ABCD"}])

    def test_bound_plain_step_correction_preserves_other_plain_parts(self):
        """无标识分段内某个 step 后续修正只替换自己的影子分段，其它 step 不受影响。"""
        r = _reconciler()
        chunks: list[dict] = []
        chunks += r.feed(_chunk("A", turn=None, step=None, index=0))
        chunks += r.feed(_message([{"type": "text", "text": "A"}], turn=1, step=1))
        chunks += r.feed(_chunk("B", turn=None, step=None, attempt="s:2", index=0))
        chunks += r.feed(_message([{"type": "text", "text": "BC"}], turn=2, step=2))
        fix1 = r.feed(_message([{"type": "text", "text": "AX"}], turn=1, step=1))
        self.assertEqual(fix1, [{
            "type": "text_replace", "text": "AXBC", "reason": "reconcile",
        }])
        fix2 = r.feed(_message([{"type": "text", "text": "BZ"}], turn=2, step=2))
        self.assertEqual(fix2, [{
            "type": "text_replace", "text": "AXBZ", "reason": "reconcile",
        }])
        acc = TextAccumulator()
        for chunk in chunks + fix1 + fix2:
            acc.apply(chunk)
        self.assertEqual(acc.text(), "AXBZ")
        self.assertEqual(acc.segments(), [{"text": "AXBZ"}])

    def test_keyless_message_after_adopted_plain_appends_to_same_segment(self):
        """已认领的无标识分段后又来无标识完整消息：追加到同一无标识分段。"""
        r = _reconciler()
        acc = TextAccumulator()
        chunks: list[dict] = []
        chunks += r.feed(_chunk("A", turn=None, step=None, index=0))
        chunks += r.feed(_message([{"type": "text", "text": "A"}], turn=1, step=1))
        chunks += r.feed(_message([{"type": "text", "text": "B"}], with_meta=False))
        for chunk in chunks:
            acc.apply(chunk)
        self.assertEqual(acc.text(), "AB")
        self.assertEqual(acc.segments(), [{"text": "AB"}])

    def test_keyed_delta_then_keyless_message_finalizes_sole_step(self):
        """step1 增量后收到无标识完整消息：归属唯一在流的 step，不再多出无标识副本。"""
        r = _reconciler()
        first = r.feed(_chunk("A", step=1, index=0))
        second = r.feed(_message([{"type": "text", "text": "A"}], with_meta=False))
        self.assertEqual(first, [{"type": "delta", "text": "A", "turn": 1, "step": 1}])
        self.assertEqual(second, [])
        acc = TextAccumulator()
        for chunk in first + second:
            acc.apply(chunk)
        self.assertEqual(acc.text(), "A")

    def test_keyed_delta_then_keyless_message_reconciles_with_step_key(self):
        r = _reconciler()
        r.feed(_chunk("A", step=1, index=0))
        out = r.feed(_message([{"type": "text", "text": "AB"}], with_meta=False))
        self.assertEqual(out, [{
            "type": "text_replace", "text": "AB", "turn": 1, "step": 1,
            "reason": "reconcile",
        }])

    def test_keyless_messages_distinct_identity_same_text_both_kept(self):
        """不同消息 ID 但正文相同：身份优先于内容，视为两条独立回复（AA）。"""
        r = _reconciler()
        acc = TextAccumulator()
        chunks: list[dict] = []
        chunks += r.feed(
            _message([{"type": "text", "text": "A"}], with_meta=False, msg_id="msg-1")
        )
        chunks += r.feed(
            _message([{"type": "text", "text": "A"}], with_meta=False, msg_id="msg-2")
        )
        for chunk in chunks:
            acc.apply(chunk)
        self.assertEqual(acc.text(), "AA")

    def test_reverse_adopted_keyless_message_duplicate_is_ignored(self):
        """反向认领后重复投递同一条无标识完整消息不得再追加一份正文。"""
        r = _reconciler()
        acc = TextAccumulator()
        chunks: list[dict] = []
        chunks += r.feed(_chunk("A", step=1, index=0))
        chunks += r.feed(
            _message([{"type": "text", "text": "A"}], with_meta=False, msg_id="m1")
        )
        chunks += r.feed(
            _message([{"type": "text", "text": "A"}], with_meta=False, msg_id="m1")
        )
        for chunk in chunks:
            acc.apply(chunk)
        self.assertEqual(acc.text(), "A")
        self.assertEqual(r.duplicate_messages, 1)

    def test_reverse_adopted_keyless_message_revision_uses_step_key(self):
        """反向认领后同身份内容变化：按原 (turn, step) 发 text_replace 修正。"""
        r = _reconciler()
        r.feed(_chunk("A", step=1, index=0))
        first = r.feed(
            _message([{"type": "text", "text": "A"}], with_meta=False, msg_id="m1")
        )
        self.assertEqual(first, [])
        fix = r.feed(
            _message([{"type": "text", "text": "AB"}], with_meta=False, msg_id="m1")
        )
        self.assertEqual(fix, [{
            "type": "text_replace", "text": "AB", "turn": 1, "step": 1,
            "reason": "reconcile",
        }])
        self.assertEqual(r.feed(
            _message([{"type": "text", "text": "AB"}], with_meta=False, msg_id="m1")
        ), [])
        self.assertEqual(r.duplicate_messages, 1)

    def test_reverse_adopted_keyless_message_distinct_identity_appends(self):
        """反向认领后另一条不同身份的无标识消息：独立回复追加，不覆盖已认领段。"""
        r = _reconciler()
        acc = TextAccumulator()
        chunks: list[dict] = []
        chunks += r.feed(_chunk("A", step=1, index=0))
        chunks += r.feed(
            _message([{"type": "text", "text": "A"}], with_meta=False, msg_id="m1")
        )
        chunks += r.feed(
            _message([{"type": "text", "text": "A"}], with_meta=False, msg_id="m2")
        )
        for chunk in chunks:
            acc.apply(chunk)
        self.assertEqual(acc.text(), "AA")

    def test_keyless_messages_with_distinct_identity_append(self):
        """无标识连续完整消息身份不同：视为两个独立回复追加，不丢掉第一段。"""
        r = _reconciler()
        acc = TextAccumulator()
        chunks: list[dict] = []
        chunks += r.feed(_message([{"type": "text", "text": "A"}], with_meta=False, msg_id="m1"))
        chunks += r.feed(_message([{"type": "text", "text": "B"}], with_meta=False, msg_id="m2"))
        for chunk in chunks:
            acc.apply(chunk)
        self.assertEqual(acc.text(), "AB")
        # 同身份内容变化 → 仍按同一分段修正（text_replace 覆盖）
        r2 = _reconciler()
        r2.feed(_message([{"type": "text", "text": "A"}], with_meta=False, msg_id="m1"))
        fix = r2.feed(_message([{"type": "text", "text": "AC"}], with_meta=False, msg_id="m1"))
        self.assertEqual(fix[0]["type"], "text_replace")
        self.assertEqual(fix[0]["text"], "AC")

    def test_keyless_messages_without_identity_replace_and_document(self):
        """无可靠身份时的兼容策略：同一无标识分段按修正覆盖（不拼成 AAB）。"""
        r = _reconciler()
        first = r.feed(_message([{"type": "text", "text": "A"}], with_meta=False))
        second = r.feed(_message([{"type": "text", "text": "B"}], with_meta=False))
        self.assertEqual(first, [{"type": "delta", "text": "A"}])
        self.assertEqual(second, [
            {"type": "text_replace", "text": "B", "reason": "reconcile"},
        ])

    def test_second_message_same_step_replaces_instead_of_appending(self):
        """同 step 完整消息先 A 后 AB：第二次用 text_replace 覆盖，不拼成 AAB。"""
        r = _reconciler()
        first = r.feed(_message([{"type": "text", "text": "A"}]))
        second = r.feed(_message([{"type": "text", "text": "AB"}]))
        self.assertEqual(first, [{"type": "delta", "text": "A", "turn": 1, "step": 1}])
        self.assertEqual(second, [{
            "type": "text_replace", "text": "AB", "turn": 1, "step": 1,
            "reason": "reconcile",
        }])
        self.assertEqual(r.feed(_message([{"type": "text", "text": "AB"}])), [])
        self.assertEqual(r.duplicate_messages, 1)

    def test_message_without_bridge_falls_back_to_text_delta_in_block_order(self):
        r = _reconciler()
        chunks = r.feed(_message([
            {"type": "text", "text": "A"},
            {"type": "tool-call", "name": "pwsh", "arguments": "{}"},
            {"type": "text", "text": "B"},
        ]))
        self.assertEqual([c["type"] for c in chunks], ["delta", "tool", "delta"])
        self.assertEqual(chunks[0]["text"], "A")
        self.assertEqual(chunks[2]["text"], "B")

    def test_empty_stream_text_is_ignored(self):
        r = _reconciler()
        self.assertEqual(r.feed(_chunk("")), [])

    def test_stateless_compat_map_events(self):
        chunks = _map_events(_message([{"type": "text", "text": "整段"}]))
        self.assertEqual(chunks[0]["text"], "整段")
        self.assertEqual(_map_events(None), [])
        self.assertEqual(_map_events({"type": "assistant/message"}), [])
        ordered = _map_events(_message([
            {"type": "text", "text": "A"},
            {"type": "tool-call", "name": "pwsh", "arguments": "{}"},
            {"type": "text", "text": "B"},
        ]))
        self.assertEqual([c["type"] for c in ordered], ["delta", "tool", "delta"])


class StreamIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _session(self, coalesce_ms: int = 0) -> DshSession:
        runtime = SimpleNamespace(_config={"stream_coalesce_ms": coalesce_ms})
        return DshSession(runtime=runtime, thread_id="dsh-1", cwd="/tmp")  # type: ignore[arg-type]

    async def test_stream_retry_emits_replacement_then_final(self):
        session = self._session()
        events = [
            _chunk("Hel", attempt="s:1", index=0),
            _chunk("Hello", attempt="s:2", index=0),
            _message([{"type": "text", "text": "Hello"}]),
        ]

        async def fake_ask(prompt, *, timeout=None, skills=None, _on_event=None):
            for ev in events:
                if _on_event is not None:
                    _on_event(ev)
            return "Hello"

        session.ask = fake_ask  # type: ignore[method-assign]
        chunks = [c async for c in session.stream("hi")]
        self.assertEqual(chunks[-1], {"type": "done", "text": "Hello"})
        deltas = [c for c in chunks if c.get("type") == "delta"]
        replaces = [c for c in chunks if c.get("type") == "text_replace"]
        self.assertEqual([c["text"] for c in deltas], ["Hel", "Hello"])
        self.assertEqual(replaces[0]["text"], "")
        # 模拟消费端：delta 追加、text_replace 整段替换 → 最终显示 Hello（非 HelHello）
        visible = ""
        for chunk in chunks:
            if chunk.get("type") == "delta":
                visible += chunk["text"]
            elif chunk.get("type") == "text_replace":
                visible = chunk["text"]
        self.assertEqual(visible, "Hello")

    async def test_stream_normal_dedup_and_tool_keep(self):
        session = self._session()
        events = [
            _chunk("你", index=0),
            _chunk("你", index=0),  # 重复 index
            _chunk("好", index=1),
            _message([
                {"type": "text", "text": "你好"},
                {"type": "tool-call", "name": "read", "arguments": {"path": "a.txt"}},
            ]),
            _chunk("世界", step=2, attempt="s:2", index=0),
            _message([{"type": "text", "text": "世界"}], step=2),
        ]

        async def fake_ask(prompt, *, timeout=None, skills=None, _on_event=None):
            for ev in events:
                if _on_event is not None:
                    _on_event(ev)
            return "你好世界"

        session.ask = fake_ask  # type: ignore[method-assign]
        chunks = [c async for c in session.stream("hi")]
        deltas = [c["text"] for c in chunks if c.get("type") == "delta"]
        self.assertEqual("".join(deltas), "你好世界")
        self.assertNotIn("text_replace", [c["type"] for c in chunks])
        tools = [c for c in chunks if c.get("type") == "tool"]
        self.assertEqual(tools, [{"type": "tool", "text": "read · a.txt"}])

    async def test_coalesce_window_merges_followup_deltas(self):
        # 窗口取大一些（500ms）避免慢机抖动导致断言不稳定；实际在 run_task
        # 结束时 drain 会立即 flush，测试不等待整个窗口。
        session = self._session(coalesce_ms=500)

        async def fake_ask(prompt, *, timeout=None, skills=None, _on_event=None):
            for idx, part in enumerate(["A", "B", "C"]):
                if _on_event is not None:
                    _on_event(_chunk(part, index=idx))
                await asyncio.sleep(0.008)
            return "ABC"

        session.ask = fake_ask  # type: ignore[method-assign]
        chunks = [c async for c in session.stream("hi")]
        deltas = [c["text"] for c in chunks if c.get("type") == "delta"]
        self.assertEqual("".join(deltas), "ABC")
        self.assertLess(len(deltas), 3)  # 首个立即发送，后续窗口内合并
        self.assertEqual(chunks[-1], {"type": "done", "text": "ABC"})

    async def test_coalesce_disabled_keeps_every_chunk(self):
        session = self._session(coalesce_ms=0)

        async def fake_ask(prompt, *, timeout=None, skills=None, _on_event=None):
            for idx, part in enumerate(["A", "B", "C"]):
                if _on_event is not None:
                    _on_event(_chunk(part, index=idx))
                await asyncio.sleep(0.008)
            return "ABC"

        session.ask = fake_ask  # type: ignore[method-assign]
        chunks = [c async for c in session.stream("hi")]
        deltas = [c["text"] for c in chunks if c.get("type") == "delta"]
        self.assertEqual(deltas, ["A", "B", "C"])


class BridgeInstallTests(unittest.TestCase):
    def test_coalesce_ms_parsing(self):
        self.assertEqual(_stream_coalesce_ms({"stream_coalesce_ms": 0}), 0)
        self.assertEqual(_stream_coalesce_ms({"stream_coalesce_ms": 25}), 25)
        self.assertEqual(_stream_coalesce_ms({"stream_coalesce_ms": 9999}), 1000)
        self.assertEqual(_stream_coalesce_ms({}), 30)
        self.assertEqual(_stream_coalesce_ms(None), 30)
        self.assertEqual(_stream_coalesce_ms({"stream_coalesce_ms": "bad"}), 30)

    def test_read_settings_numeric_zero_disables_coalesce(self):
        """数字 0（不是字符串 "0"）也必须被识别为「关闭合并窗口」。"""
        with tempfile.TemporaryDirectory() as tmp:
            cases = [
                (0, 0),
                ("0", 0),
                (30, 30),
                (None, 30),
                ("" , 30),
                ("bad", 30),
                (2000, 1000),
            ]
            for raw, expected in cases:
                settings = SimpleNamespace(BASE_DIR=tmp, GEN_DSH_STREAM_COALESCE_MS=raw)
                cfg = _read_settings(settings)
                self.assertEqual(cfg["stream_coalesce_ms"], expected, f"raw={raw!r}")
            omitted = SimpleNamespace(BASE_DIR=tmp)
            self.assertEqual(_read_settings(omitted)["stream_coalesce_ms"], 30)

    def test_stream_mode_normalization(self):
        self.assertEqual(normalize_stream_mode("auto"), "auto")
        self.assertEqual(normalize_stream_mode("BRIDGE"), "bridge")
        self.assertEqual(normalize_stream_mode("off"), "off")
        self.assertEqual(normalize_stream_mode("wat"), "auto")
        self.assertEqual(normalize_stream_mode(None), "auto")

    def test_install_writes_content_addressed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            patch_path = install_stream_bridge(tmp, log=mock.MagicMock())
            self.assertIsNotNone(patch_path)
            patch_file = Path(patch_path)
            self.assertTrue(patch_file.exists())
            patch_text = patch_file.read_text("utf-8")
            match = re.search(r"name: \./(\S+\.mjs)", patch_text)
            self.assertIsNotNone(match)
            plugin_file = patch_file.parent / match.group(1)
            self.assertTrue(plugin_file.exists())
            self.assertRegex(plugin_file.name, r"-[0-9a-f]{12}\.mjs$")
            self.assertRegex(patch_file.name, r"-[0-9a-f]{12}\.yml$")
            self.assertIn(f"id: {bridge_mod.STREAM_BRIDGE_PLUGIN_NAME}", patch_text)
            plugin_text = plugin_file.read_text("utf-8")
            self.assertIn("agent/assistant-stream", plugin_text)
            self.assertIn("text-delta", plugin_text)
            self.assertIn(STREAM_BRIDGE_EVENT_TYPE, plugin_text)
            self.assertIn("process.stdout.write", plugin_text)
            self.assertNotIn("import ", plugin_text)
            self.assertEqual(list(patch_file.parent.glob("*.tmp")), [])

    def test_same_content_is_reused_without_rewrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = install_stream_bridge(tmp, log=mock.MagicMock())
            with mock.patch.object(bridge_mod.os, "replace", side_effect=AssertionError("no rewrite")):
                second = install_stream_bridge(tmp, log=mock.MagicMock())
            self.assertEqual(first, second)

    def test_install_retries_transient_replace_error(self):
        real_replace = bridge_mod.os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError("file busy")
            return real_replace(src, dst)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(bridge_mod.os, "replace", side_effect=flaky):
                patch_path = install_stream_bridge(tmp, log=mock.MagicMock())
            self.assertIsNotNone(patch_path)
            self.assertTrue(Path(patch_path).exists())
            self.assertGreaterEqual(calls["n"], 3)
            self.assertEqual(list(Path(patch_path).parent.glob("*.tmp")), [])

    def test_install_accepts_same_content_when_replace_busy(self):
        # 模拟 Windows 占用：目标文件已被竞争方写好同内容，os.replace 仍抛错 → 复用成功
        with tempfile.TemporaryDirectory() as tmp:
            def busy(src, dst):
                Path(dst).write_bytes(Path(src).read_bytes())
                raise PermissionError("file busy")

            with mock.patch.object(bridge_mod.os, "replace", side_effect=busy):
                patch_path = install_stream_bridge(tmp, log=mock.MagicMock())
            self.assertIsNotNone(patch_path)
            self.assertTrue(Path(patch_path).exists())
            self.assertEqual(list(Path(tmp).joinpath("patches").glob("*.tmp")), [])

    def test_corrupt_legacy_fixed_name_does_not_break_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            patch_dir = Path(tmp) / "patches"
            patch_dir.mkdir(parents=True)
            (patch_dir / "codeforge-stream-bridge.mjs").write_bytes(b"\xff\xfe\x00bad")
            patch_path = install_stream_bridge(tmp, log=mock.MagicMock())
            self.assertIsNotNone(patch_path)
            self.assertTrue(Path(patch_path).exists())

    def test_concurrent_installs_never_fail_or_leak_tmp(self):
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as tmp:
            with ThreadPoolExecutor(max_workers=12) as pool:
                futures = [
                    pool.submit(install_stream_bridge, tmp, log=mock.MagicMock())
                    for _ in range(12 * 24)
                ]
                results = [f.result() for f in futures]
            self.assertTrue(all(r is not None for r in results))
            self.assertEqual(len(set(results)), 1)
            self.assertEqual(list((Path(tmp) / "patches").glob("*.tmp")), [])

    def test_render_helpers_are_stable(self):
        plugin = render_stream_bridge_plugin()
        self.assertIn(STREAM_BRIDGE_EVENT_TYPE, plugin)
        patch = render_stream_bridge_patch("x-abc.mjs")
        self.assertIn("./x-abc.mjs", patch)
        self.assertIn(bridge_mod.STREAM_BRIDGE_PLUGIN_NAME, patch)


class RuntimeBridgeModeTests(unittest.TestCase):
    def test_stream_mode_off_skips_bridge(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = DshRuntime(
                {"dsh_home": tmp, "stream_mode": "off"}, logger_=mock.MagicMock()
            )
            self.assertIsNone(runtime._stream_bridge_patch_path())
            self.assertFalse(runtime._stream_bridge_installed)
            self.assertFalse((Path(tmp) / "patches").exists())

    def test_spawn_blocking_includes_stream_patch(self):
        captured: dict = {}

        class FakeConfig:
            def __init__(self, **kwargs):
                captured["config"] = kwargs

        class FakeHarness:
            def __init__(self, config):
                captured["harness_config"] = config

            def start(self):
                captured["started"] = True

        fake_module = types.SimpleNamespace(
            DeepSeekHarness=FakeHarness,
            DeepSeekHarnessConfig=FakeConfig,
        )
        with tempfile.TemporaryDirectory() as tmp:
            runtime = DshRuntime(
                {
                    "provider": dsh_mod.BUILTIN_PROVIDER,
                    "model": "deepseek-v4-flash",
                    "dsh_home": tmp,
                    "profile": "sdk",
                    "stream_mode": "auto",
                    "initialize_timeout": 5,
                    "shutdown_timeout": 1,
                },
                logger_=mock.MagicMock(),
            )
            slot = _Slot(cwd=tmp)
            with mock.patch.dict(sys.modules, {"deepseek_harness": fake_module}):
                runtime._spawn_blocking(slot)
            self.assertTrue(captured.get("started"))
            patches = captured["config"]["patches"]
            stream_patches = [p for p in patches if Path(p).name.startswith("stream-bridge-")]
            self.assertEqual(len(stream_patches), 1)
            self.assertTrue(Path(stream_patches[0]).exists())

    def test_spawn_blocking_off_omits_stream_patch(self):
        captured: dict = {}

        class FakeConfig:
            def __init__(self, **kwargs):
                captured["config"] = kwargs

        class FakeHarness:
            def __init__(self, config):
                captured["harness_config"] = config

            def start(self):
                captured["started"] = True

        fake_module = types.SimpleNamespace(
            DeepSeekHarness=FakeHarness,
            DeepSeekHarnessConfig=FakeConfig,
        )
        with tempfile.TemporaryDirectory() as tmp:
            runtime = DshRuntime(
                {
                    "provider": dsh_mod.BUILTIN_PROVIDER,
                    "model": "deepseek-v4-flash",
                    "dsh_home": tmp,
                    "profile": "sdk",
                    "stream_mode": "off",
                    "initialize_timeout": 5,
                    "shutdown_timeout": 1,
                },
                logger_=mock.MagicMock(),
            )
            slot = _Slot(cwd=tmp)
            with mock.patch.dict(sys.modules, {"deepseek_harness": fake_module}):
                runtime._spawn_blocking(slot)
            self.assertTrue(captured.get("started"))
            self.assertEqual(
                [p for p in captured["config"]["patches"] if "stream-bridge" in Path(p).name],
                [],
            )


class EventProtocolTests(unittest.TestCase):
    def test_chunk_mapping_delta_meta_and_text_replace(self):
        events = _events_for_chunk(
            {"type": "delta", "text": "hi", "turn": 2, "step": 3}, None
        )
        self.assertEqual(events[0][0], EventType.TEXT_DELTA)
        self.assertEqual(events[0][1], {"text": "hi", "turn": 2, "step": 3})

        rep = _events_for_chunk(
            {"type": "text_replace", "text": "", "turn": 2, "step": 3, "reason": "retry"},
            None,
        )
        self.assertEqual(rep[0][0], EventType.TEXT_REPLACE)
        self.assertEqual(rep[0][1]["text"], "")
        self.assertEqual(rep[0][1]["reason"], "retry")
        self.assertEqual((rep[0][1]["turn"], rep[0][1]["step"]), (2, 3))

    def test_merge_delta_chunks_respects_step_boundaries(self):
        merged = merge_delta_chunks([
            {"type": "delta", "text": "A", "turn": 1, "step": 1},
            {"type": "delta", "text": "B", "turn": 1, "step": 1},
            {"type": "text_replace", "text": "", "turn": 1, "step": 1},
            {"type": "delta", "text": "C", "turn": 1, "step": 2},
            {"type": "delta", "text": "D", "turn": 1, "step": 2},
        ])
        self.assertEqual(
            [(c["type"], c.get("text")) for c in merged],
            [("delta", "AB"), ("text_replace", ""), ("delta", "CD")],
        )


if __name__ == "__main__":
    unittest.main()
