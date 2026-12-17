"""公共 API 稳定性守卫（1.0.0）。

README 的「公共 API 稳定性（1.0 起）」表格是**兼容性承诺**；这里把它变成可执行
断言：承诺的导出必须存在、异常层级与 ``kind`` 不得漂移、事件 wire 往返必须无损、
终态语义必须成立。破坏其中任何一条都会让本测试变红。

新增 API 不算破坏性变更；删除 / 改签名 / 改语义才算。
"""

from __future__ import annotations

import asyncio
import inspect
import unittest

import agent_harness as ah
from agent_harness import errors as errors_mod


#: README 稳定性表里标为 Stable 的顶层导出。
STABLE_EXPORTS = (
    "AgentRuntime", "AgentSession", "AgentEvent", "EventType",
    "ConversationRunner", "TurnRequest",
    "StepRunner", "StepRequest", "StepOutcome",
    "TurnJournal", "RuntimePool", "ExecutionPhase",
    "TerminalPolicy", "TerminalStream",
    "HarnessError",
)

#: 异常层级与 kind（1.0 承诺：子类归属与 kind 取值不得漂移）。
ERROR_KINDS = {
    "HarnessError": "harness",
    "HarnessConfigError": "config",
    "HarnessNotStartedError": "not_started",
    "HarnessTimeoutError": "timeout",
    "HarnessCancelledError": "cancelled",
    "HarnessTurnFailedError": "failed",
    "HarnessIncompleteTurnError": "incomplete",
    "DuplicateTurnError": "duplicate",
}

#: classify_error 的返回值集合（1.0 承诺）。
CLASSIFY_VALUES = {
    "cancelled", "timeout", "not_started", "config", "parse",
    "harness", "failed", "incomplete", "duplicate", "fatal",
}

#: TurnJournal 回放结果的承诺字段。
JOURNAL_FIELDS = {
    "turn_id", "status", "active", "error", "truncated", "event_count",
    "first_sequence", "last_sequence", "created_at", "updated_at",
    "result", "events", "reset_required",
}

#: 回放结果里的内部字段（不纳入承诺；传输层通常会剥离）。
JOURNAL_INTERNAL_FIELDS = {"owner", "key"}

#: ExecutionPhase 的承诺枚举值。
PHASES = {
    "acquire", "startup", "resume", "skills",
    "streaming", "checkpoint", "cleanup",
}


class StableExportTests(unittest.TestCase):
    def test_stable_exports_exist(self) -> None:
        missing = [n for n in STABLE_EXPORTS if not hasattr(ah, n)]
        self.assertEqual(missing, [], f"Stable 导出缺失: {missing}")

    def test_stable_exports_are_in_dunder_all(self) -> None:
        not_listed = [n for n in STABLE_EXPORTS if n not in ah.__all__]
        self.assertEqual(not_listed, [], f"Stable 导出未列入 __all__: {not_listed}")

    def test_testing_module_exposes_backend_contract(self) -> None:
        from agent_harness.testing import BackendContract

        cases = [m for m in dir(BackendContract) if m.startswith("test_")]
        self.assertGreater(len(cases), 0, "契约基类应至少带一个用例")


class ErrorHierarchyTests(unittest.TestCase):
    def test_error_kinds_are_stable(self) -> None:
        for name, kind in ERROR_KINDS.items():
            cls = getattr(errors_mod, name, None)
            self.assertIsNotNone(cls, f"异常类缺失: {name}")
            self.assertEqual(getattr(cls, "kind", None), kind, f"{name}.kind 漂移")

    def test_all_errors_derive_from_harness_error(self) -> None:
        for name in ERROR_KINDS:
            if name == "HarnessError":
                continue
            cls = getattr(errors_mod, name)
            self.assertTrue(
                issubclass(cls, errors_mod.HarnessError),
                f"{name} 必须继承 HarnessError",
            )

    def test_harness_error_is_runtime_error(self) -> None:
        """基类继承 RuntimeError 是历史兼容点（老代码 except RuntimeError）。"""
        self.assertTrue(issubclass(errors_mod.HarnessError, RuntimeError))

    def test_classify_error_values_are_within_promised_set(self) -> None:
        samples = [
            errors_mod.HarnessCancelledError("x"),
            errors_mod.HarnessTimeoutError("x"),
            errors_mod.HarnessIncompleteTurnError("x"),
            errors_mod.HarnessTurnFailedError("x"),
            errors_mod.DuplicateTurnError("x"),
            errors_mod.HarnessConfigError("x"),
            errors_mod.HarnessNotStartedError("x"),
            errors_mod.HarnessError("x"),
            TimeoutError("x"),
            asyncio.CancelledError(),
            ValueError("x"),
        ]
        for exc in samples:
            value = errors_mod.classify_error(exc)
            self.assertIn(
                value, CLASSIFY_VALUES,
                f"{type(exc).__name__} → {value!r} 超出承诺集合",
            )


class EventProtocolTests(unittest.TestCase):
    def test_wire_round_trip_is_lossless(self) -> None:
        ev = ah.AgentEvent(
            type=ah.EventType.TURN_COMPLETED, session_id="s", turn_id="t",
            sequence=3, backend="codex",
            data={"text": "hi", "usage": {"total_tokens": 3}},
        )
        back = ah.AgentEvent.from_wire(ev.to_wire())
        self.assertEqual(back.type, ev.type)
        self.assertEqual(back.session_id, ev.session_id)
        self.assertEqual(back.turn_id, ev.turn_id)
        self.assertEqual(back.sequence, ev.sequence)
        self.assertEqual(back.backend, ev.backend)
        self.assertEqual(back.data, ev.data)

    def test_event_type_values_are_stable(self) -> None:
        """事件类型的 wire 值是对外协议，改名即破坏性变更。"""
        self.assertEqual(ah.EventType.TURN_STARTED.value, "turn.started")
        self.assertEqual(ah.EventType.TEXT_DELTA.value, "text.delta")
        self.assertEqual(ah.EventType.TOOL_COMPLETED.value, "tool.completed")
        self.assertEqual(ah.EventType.TOOL_FAILED.value, "tool.failed")
        self.assertEqual(ah.EventType.USAGE_UPDATED.value, "usage.updated")
        self.assertEqual(ah.EventType.TURN_COMPLETED.value, "turn.completed")
        self.assertEqual(ah.EventType.TURN_FAILED.value, "turn.failed")
        self.assertEqual(ah.EventType.TURN_CANCELLED.value, "turn.cancelled")
        self.assertEqual(
            ah.EventType.SESSION_CHECKPOINTED.value, "session.checkpointed",
        )

    def test_protocol_version_is_pinned(self) -> None:
        self.assertEqual(ah.EVENT_PROTOCOL_VERSION, 1)


class TerminalSemanticsTests(unittest.TestCase):
    def test_execution_phase_values_are_stable(self) -> None:
        self.assertEqual({p.value for p in ah.ExecutionPhase}, PHASES)

    def test_terminal_event_types_cover_three_terminals(self) -> None:
        self.assertEqual(
            {t.value for t in ah.TERMINAL_EVENT_TYPES},
            {"turn.completed", "turn.failed", "turn.cancelled"},
        )

    def test_first_terminal_wins(self) -> None:
        policy = ah.TerminalPolicy()
        self.assertTrue(policy.accept(
            ah.AgentEvent(type=ah.EventType.TURN_FAILED, data={"error": "x"}),
        ))
        self.assertTrue(policy.settled)
        self.assertFalse(policy.accept(
            ah.AgentEvent(type=ah.EventType.TURN_COMPLETED, data={"text": "late"}),
        ))
        self.assertEqual(policy.kind, "failed")

    def test_failed_terminal_never_resolves_to_success(self) -> None:
        policy = ah.TerminalPolicy()
        policy.accept(
            ah.AgentEvent(type=ah.EventType.TURN_FAILED, data={"error": "x"}),
        )
        self.assertFalse(policy.succeeded)
        self.assertIsNotNone(policy.expected_exception())


class JournalContractTests(unittest.TestCase):
    def test_replay_payload_fields_are_stable(self) -> None:
        journal = ah.TurnJournal()
        journal.start("t", owner="u", key="k")
        journal.append("t", "u", "k", ah.AgentEvent(
            type=ah.EventType.TEXT_DELTA, sequence=1, data={"text": "hi"},
        ))
        journal.finish("t", "completed", result={"reply": "hi"})
        payload = journal.get("t")
        assert payload is not None
        keys = set(payload.keys())
        # 承诺字段必须齐全
        self.assertTrue(
            JOURNAL_FIELDS <= keys,
            f"承诺字段缺失: {JOURNAL_FIELDS - keys}",
        )
        # 承诺字段之外只允许已文档化的内部字段
        self.assertEqual(
            keys - JOURNAL_FIELDS, JOURNAL_INTERNAL_FIELDS,
            "回放结果出现了未文档化的字段",
        )

    def test_full_snapshot_never_requires_reset(self) -> None:
        journal = ah.TurnJournal(max_events_per_turn=10)
        journal.start("t")
        for seq in range(1, 20):
            journal.append("t", "", "", ah.AgentEvent(
                type=ah.EventType.TEXT_DELTA, sequence=seq, data={"text": "x"},
            ))
        full = journal.get("t", after_seq=0)
        assert full is not None
        self.assertFalse(full["reset_required"])
        self.assertTrue(full["truncated"])


class RunnerSignatureTests(unittest.TestCase):
    def test_conversation_runner_stream_signature(self) -> None:
        sig = inspect.signature(ah.ConversationRunner.stream)
        for name in ("owner", "key", "backend", "config", "cwd", "model",
                     "sandbox", "request", "config_fp"):
            self.assertIn(name, sig.parameters, f"stream() 缺少参数 {name}")

    def test_conversation_runner_public_methods(self) -> None:
        for name in ("stream", "cancel", "active_turns", "turn_events", "stats"):
            self.assertTrue(
                callable(getattr(ah.ConversationRunner, name, None)),
                f"ConversationRunner.{name} 缺失",
            )

    def test_step_runner_public_methods(self) -> None:
        for name in ("run", "run_chat"):
            self.assertTrue(
                callable(getattr(ah.StepRunner, name, None)),
                f"StepRunner.{name} 缺失",
            )

    def test_step_outcome_fields(self) -> None:
        outcome = ah.StepOutcome()
        for name in ("reply", "status", "text_chars", "usage", "thread_id",
                     "tool_events", "content"):
            self.assertTrue(hasattr(outcome, name), f"StepOutcome.{name} 缺失")


if __name__ == "__main__":
    unittest.main()
