"""TextAccumulator 公共分段累计组件测试。"""

from __future__ import annotations

import unittest

from agent_harness import AgentEvent, EventType, TextAccumulator


class TextAccumulatorTests(unittest.TestCase):
    def test_delta_append_and_replace_per_step(self):
        acc = TextAccumulator()
        acc.apply(AgentEvent(type=EventType.TEXT_DELTA, data={"text": "第一段", "turn": 1, "step": 1}))
        acc.apply(AgentEvent(type=EventType.TEXT_DELTA, data={"text": "Hel", "turn": 1, "step": 2}))
        acc.apply(AgentEvent(type=EventType.TEXT_REPLACE, data={"text": "", "turn": 1, "step": 2}))
        acc.apply(AgentEvent(type=EventType.TEXT_DELTA, data={"text": "Hello", "turn": 1, "step": 2}))
        acc.apply(AgentEvent(type=EventType.TEXT_REPLACE, data={"text": "Hello!", "turn": 1, "step": 2}))
        self.assertEqual(acc.text(), "第一段Hello!")
        self.assertEqual(acc.segments(), [
            {"text": "第一段", "turn": 1, "step": 1},
            {"text": "Hello!", "turn": 1, "step": 2},
        ])
        # 收到 3 + 3 + 5 = 11 字；有效正文「第一段Hello!」9 字
        self.assertEqual(acc.received_chars, 11)
        self.assertEqual(acc.content_chars, 9)

    def test_apply_wire_and_legacy_dicts(self):
        acc = TextAccumulator()
        self.assertTrue(acc.apply({"type": "text.delta", "data": {"text": "A"}}))
        self.assertTrue(acc.apply({"type": "text_replace", "data": {"text": "AB"}}))
        self.assertTrue(acc.apply({"type": "delta", "text": "C", "turn": 2, "step": 3}))
        self.assertFalse(acc.apply({"type": "tool.completed", "data": {"text": "x"}}))
        self.assertFalse(acc.apply(None))
        self.assertEqual(acc.text(), "ABC")

    def test_replace_empty_drops_segment_and_reorders(self):
        """text_replace 空串（重试清空/迁移释放）移除分段，后续同键增量重新起段。"""
        acc = TextAccumulator()
        acc.append("A", {"turn": 1, "step": 1})
        acc.append("B", {"turn": 1, "step": 2})
        acc.replace("", {"turn": 1, "step": 1})
        self.assertEqual(acc.segments(), [{"text": "B", "turn": 1, "step": 2}])
        acc.append("C", None)
        self.assertEqual(acc.text(), "BC")
        self.assertEqual(acc.segments(), [
            {"text": "B", "turn": 1, "step": 2},
            {"text": "C"},
        ])
        # replace 空串作用于不存在的分段是空操作
        acc.replace("", {"turn": 9, "step": 9})
        self.assertEqual(acc.text(), "BC")

    def test_keyless_and_plain_order(self):
        acc = TextAccumulator()
        acc.append("A")
        acc.append("B", {"turn": 1, "step": 1})
        acc.replace("AB", None)
        self.assertEqual(acc.segments(), [
            {"text": "AB"},
            {"text": "B", "turn": 1, "step": 1},
        ])
        self.assertEqual(acc.key_of({"turn": 1, "step": 2}), (1, 2))
        self.assertIsNone(acc.key_of({"turn": True, "step": 2}))
        self.assertEqual(len(acc), 2)
        acc.clear()
        self.assertEqual(acc.text(), "")
        self.assertEqual(acc.received_chars, 0)


if __name__ == "__main__":
    unittest.main()
