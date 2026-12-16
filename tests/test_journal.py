"""TurnJournal（0.8.0）测试 —— 有界留存、owner 校验、after_seq 回放。"""

from __future__ import annotations

import unittest

from agent_harness import AgentEvent, EventType, TurnJournal


def _ev(seq: int, text: str = "x") -> AgentEvent:
    return AgentEvent(
        type=EventType.TEXT_DELTA, backend="codex", sequence=seq,
        data={"text": text},
    )


class TurnJournalTests(unittest.TestCase):
    def test_append_get_after_seq_and_owner_check(self) -> None:
        journal = TurnJournal()
        journal.start("t1", owner="u1", key="k1")
        journal.append("t1", "u1", "k1", _ev(1, "a"))
        journal.append("t1", "u1", "k1", _ev(2, "b"))
        journal.finish("t1", "completed", result={"reply": "ab"})

        info = journal.get("t1", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "completed")
        self.assertTrue(info["result"]["reply"] == "ab")
        self.assertEqual([e["sequence"] for e in info["events"]], [1, 2])

        filtered = journal.get("t1", after_seq=1)
        assert filtered is not None
        self.assertEqual([e["sequence"] for e in filtered["events"]], [2])
        self.assertEqual(filtered["first_sequence"], 1)
        self.assertEqual(filtered["last_sequence"], 2)
        self.assertFalse(filtered["reset_required"])
        self.assertIsNone(journal.get("t1", owner="u2"))
        self.assertIsNone(journal.get("t1", key="other"))
        self.assertIsNone(journal.get("missing"))
        # 归属校验必须严格：记录没留 owner/key 也不能被带过滤条件的查询命中
        journal.start("t2")
        journal.finish("t2", "failed", error="x")
        self.assertIsNone(journal.get("t2", owner="u1"))
        self.assertIsNone(journal.get("t2", key="k1"))

    def test_event_truncation_marks_flag_and_keeps_tail(self) -> None:
        journal = TurnJournal(max_events_per_turn=10)
        journal.start("t1")
        for seq in range(1, 16):
            journal.append("t1", "", "", _ev(seq))
        info = journal.get("t1")
        assert info is not None
        self.assertTrue(info["truncated"])
        self.assertEqual(len(info["events"]), 10)
        self.assertEqual(info["events"][0]["sequence"], 6)
        self.assertEqual(info["first_sequence"], 6)
        self.assertEqual(info["last_sequence"], 15)
        # 客户端已经拿到 1..4：5 已被截断，必须重置为完整快照
        stale = journal.get("t1", after_seq=4)
        assert stale is not None
        self.assertTrue(stale["reset_required"])
        self.assertEqual(stale["events"][0]["sequence"], 6)
        # 客户端已经拿到 1..6：后续增量仍连续，不需要重置
        fresh = journal.get("t1", after_seq=6)
        assert fresh is not None
        self.assertFalse(fresh["reset_required"])
        self.assertEqual(fresh["events"][0]["sequence"], 7)
        # 首次完整快照即使截断也不要求 reset（由调用方按 truncated 处理）
        full = journal.get("t1", after_seq=0)
        assert full is not None
        self.assertFalse(full["reset_required"])

    def test_turn_eviction_keeps_running_turns(self) -> None:
        journal = TurnJournal(max_turns=2)
        journal.start("old")
        journal.finish("old", "completed")
        journal.start("running")
        journal.start("new")
        journal.finish("new", "completed")
        self.assertIsNone(journal.get("old"))
        self.assertIsNotNone(journal.get("running"))
        self.assertIsNotNone(journal.get("new"))
        self.assertEqual(journal.stats()["active"], 1)

    def test_stats_and_active_turns(self) -> None:
        journal = TurnJournal()
        journal.start("a", owner="u", key="k")
        journal.start("b")
        journal.finish("b", "failed", error="boom")
        stats = journal.stats()
        self.assertEqual(stats["turns"], 2)
        self.assertEqual(stats["active"], 1)
        self.assertEqual(stats["by_status"].get("running"), 1)
        active = journal.active_turns()
        self.assertEqual([x["turn_id"] for x in active], ["a"])
        self.assertEqual(active[0]["owner"], "u")

    def test_journal_snapshot_isolation(self) -> None:
        journal = TurnJournal()
        journal.start("x", owner="u", key="k")
        payload = {"sequence": 1, "type": "text.delta", "data": {"text": "hello"}}
        journal.append("x", "u", "k", payload)
        # 写入后修改调用方原对象，不影响内部
        payload["data"]["text"] = "caller-mutated"
        result = {"reply": "ok", "nested": {"usage": {"total_tokens": 1}}}
        journal.finish("x", "completed", result=result)
        result["nested"]["usage"]["total_tokens"] = 999

        snapshot = journal.get("x", owner="u")
        assert snapshot is not None
        snapshot["events"][0]["data"]["text"] = "changed"
        snapshot["result"]["nested"]["usage"]["total_tokens"] = 888

        again = journal.get("x", owner="u")
        assert again is not None
        self.assertEqual(again["events"][0]["data"]["text"], "hello")
        self.assertEqual(again["result"]["nested"]["usage"]["total_tokens"], 1)

        # summary()/include_events 同样隔离
        summary = journal.get("x", owner="u", include_events=True)
        assert summary is not None
        summary["events"][0]["data"]["text"] = "changed-2"
        self.assertEqual(
            journal.get("x", owner="u")["events"][0]["data"]["text"], "hello",
        )

    def test_journal_sequence_gap_sets_reset_required(self) -> None:
        journal = TurnJournal()
        journal.start("gap", owner="u", key="k")
        for seq in (1, 2, 4):
            journal.append(
                "gap", "u", "k",
                {"sequence": seq, "type": "text.delta", "data": {"text": str(seq)}},
            )
        # 客户端已拿到 1..2，下一条应是 3，实际是 4 → 必须要求重新拉完整快照
        stale = journal.get("gap", owner="u", after_seq=2)
        assert stale is not None
        self.assertTrue(stale["reset_required"])
        self.assertEqual([e["sequence"] for e in stale["events"]], [4])
        # 客户端已拿到 1..3（包含缺失 3 的情况不成立；从 3 之后要 4 连续）
        fresh = journal.get("gap", owner="u", after_seq=3)
        assert fresh is not None
        self.assertFalse(fresh["reset_required"])
        self.assertEqual([e["sequence"] for e in fresh["events"]], [4])
        # 有记录后重复 start 不得覆盖已有记录
        self.assertTrue(journal.has("gap"))
        self.assertFalse(journal.has("missing"))
        journal.finish("gap", "completed", result={"reply": "keep"})
        journal.start("gap", owner="other", key="other")
        kept = journal.get("gap", owner="u")
        assert kept is not None
        self.assertEqual(kept["status"], "completed")
        self.assertEqual(kept["result"]["reply"], "keep")

    def test_cursor_ahead_of_journal_requires_reset(self) -> None:
        journal = TurnJournal()
        journal.start("ahead", owner="u", key="k")
        for seq in (1, 2, 3):
            journal.append("ahead", "u", "k", _ev(seq))
        # 游标比日志已知最大序号还超前：增量续传无法校验，必须重拉完整快照
        stale = journal.get("ahead", owner="u", after_seq=10)
        assert stale is not None
        self.assertEqual(stale["events"], [])
        self.assertTrue(stale["reset_required"])
        # 游标恰好等于最大序号：没有新事件，不需要重置
        fresh = journal.get("ahead", owner="u", after_seq=3)
        assert fresh is not None
        self.assertEqual(fresh["events"], [])
        self.assertFalse(fresh["reset_required"])
        # 没有任何事件的记录同样按「游标超前」处理
        journal.start("empty", owner="u", key="k")
        empty = journal.get("empty", owner="u", after_seq=1)
        assert empty is not None
        self.assertTrue(empty["reset_required"])

    def test_uncopyable_payload_never_breaks_journal(self) -> None:
        """旁路日志不能因为字段不可 deepcopy 而打断主流程 / 让回放 500。"""

        class NoCopy:
            def __deepcopy__(self, memo: dict) -> "NoCopy":
                raise TypeError("cannot deepcopy")

        journal = TurnJournal()
        journal.start("t", owner="u", key="k")
        journal.append("t", "u", "k", {"type": "x", "sequence": 1, "data": {"o": NoCopy()}})
        journal.finish("t", "completed", result={"o": NoCopy()})
        info = journal.get("t", owner="u")
        assert info is not None
        self.assertEqual(info["status"], "completed")
        self.assertEqual(len(info["events"]), 1)

    def test_finish_on_evicted_record_does_not_raise(self) -> None:
        journal = TurnJournal(max_turns=1)
        journal.start("a")
        journal.finish("a", "completed")
        journal.start("b")  # 触发淘汰 a
        # 记录不存在时 finish() 也不得抛 TypeError（旁路日志不能打断主流程）
        journal.finish("ghost", "failed", error="x")
        self.assertEqual(journal.stats()["turns"], 1)

        # 容量充足时补建的记录可读，归属为空（不带 owner/key 的严格校验）
        roomy = TurnJournal()
        roomy.finish("ghost2", "failed", error="y")
        ghost = roomy.get("ghost2")
        assert ghost is not None
        self.assertEqual(ghost["status"], "failed")
        self.assertEqual(ghost["error"], "y")
        self.assertIsNone(roomy.get("ghost2", owner="u1"))


if __name__ == "__main__":
    unittest.main()
