from __future__ import annotations

import unittest

from agent_harness import (
    ExecutionReport,
    HarnessCapabilities,
    SandboxLevel,
    SkillReport,
    StreamChunkSpec,
    UsageRecord,
)


class TestSandboxLevel(unittest.TestCase):
    def test_three_levels(self) -> None:
        self.assertEqual(
            [lv.value for lv in SandboxLevel],
            ["read-only", "workspace-write", "full-access"],
        )

    def test_string_enum_accepts_plain_value(self) -> None:
        # str 枚举可直接与字符串比较（第三方适配器常直接传字符串）
        self.assertEqual(SandboxLevel.FULL_ACCESS, "full-access")


class TestHarnessCapabilities(unittest.TestCase):
    def test_conservative_defaults(self) -> None:
        cap = HarnessCapabilities()
        self.assertEqual(cap.sandbox_levels, ())
        self.assertFalse(cap.interrupt)
        self.assertFalse(cap.user_input)
        self.assertFalse(cap.apply_skills)
        self.assertFalse(cap.stream_items)
        self.assertFalse(cap.structured_output)
        self.assertFalse(cap.steer)

    def test_supports_only_declared_levels(self) -> None:
        cap = HarnessCapabilities(sandbox_levels=(SandboxLevel.READ_ONLY,))
        self.assertTrue(cap.supports(SandboxLevel.READ_ONLY))
        self.assertFalse(cap.supports(SandboxLevel.FULL_ACCESS))

    def test_frozen(self) -> None:
        cap = HarnessCapabilities()
        with self.assertRaises(Exception):
            cap.interrupt = True  # type: ignore[misc]


class TestStreamChunkSpec(unittest.TestCase):
    def test_defaults(self) -> None:
        chunk = StreamChunkSpec(type="delta", text="hi")
        self.assertEqual(chunk.type, "delta")
        self.assertEqual(chunk.text, "hi")
        self.assertIsNone(chunk.item)

    def test_four_types_documented(self) -> None:
        for t in ("delta", "tool", "item", "done"):
            self.assertEqual(StreamChunkSpec(type=t).type, t)  # type: ignore[arg-type]


class TestUsageRecord(unittest.TestCase):
    def test_from_none(self) -> None:
        rec = UsageRecord.from_record(None)
        self.assertIsNone(rec.input_tokens)
        self.assertIsNone(rec.output_tokens)
        self.assertIsNone(rec.total_tokens)

    def test_from_snake_case_object(self) -> None:
        class Rec:
            input_tokens = 3
            output_tokens = 5
            total_tokens = 8

        rec = UsageRecord.from_record(Rec())
        self.assertEqual((rec.input_tokens, rec.output_tokens, rec.total_tokens), (3, 5, 8))

    def test_from_camel_case_object(self) -> None:
        class Rec:
            inputTokens = 4
            outputTokens = 6
            totalTokens = 10

        rec = UsageRecord.from_record(Rec())
        self.assertEqual((rec.input_tokens, rec.output_tokens, rec.total_tokens), (4, 6, 10))

    def test_missing_fields_stay_none(self) -> None:
        class Rec:
            total_tokens = 1

        rec = UsageRecord.from_record(Rec())
        self.assertIsNone(rec.input_tokens)
        self.assertEqual(rec.total_tokens, 1)


class TestExecutionReportAndSkillReport(unittest.TestCase):
    def test_execution_report_from_record(self) -> None:
        class Rec:
            total_tokens = 9

        report = ExecutionReport.from_record(Rec(), sandbox_enforced="hard")
        self.assertEqual(report.usage.total_tokens, 9)
        self.assertEqual(report.sandbox_enforced, "hard")

    def test_skill_report_defaults(self) -> None:
        rep = SkillReport(supported=True)
        self.assertEqual(rep.requested, ())
        self.assertEqual(rep.visible_scope, "all")


if __name__ == "__main__":
    unittest.main()
