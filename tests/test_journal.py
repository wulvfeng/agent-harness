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


if __name__ == "__main__":
    unittest.main()
