"""统一事件协议（v1）测试：黄金样本 + codex/dsh 形状坑 + 异常/取消语义。

零 SDK 依赖：用 dict / SimpleNamespace 模拟 codex 的 StreamChunk +
RootModel ThreadItem 与 dsh 的 dict 块，可在任何环境跑。
"""

from __future__ import annotations

import ast
import asyncio
import json
import pathlib
import types
import unittest
from typing import Any

from agent_harness import (
    EVENT_PROTOCOL_VERSION,
    AgentEvent,
    EventType,
    HarnessCancelledError,
    HarnessIncompleteTurnError,
    HarnessTurnFailedError,
    iter_agent_events,
    iter_session_events,
    item_to_dict,
    normalize_usage,
)

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "events_golden.json"


async def _aiter(items: list[Any]):
    for item in items:
        yield item


def _subset(expected: Any, actual: Any, path: str = "data") -> None:
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            raise AssertionError(f"{path}: 期望 dict，实际 {type(actual).__name__}")
        for key, value in expected.items():
            if key not in actual:
                raise AssertionError(f"{path}.{key} 缺失；实际键={sorted(actual)}")
            _subset(value, actual[key], f"{path}.{key}")
    elif isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            raise AssertionError(f"{path}: 列表不一致 expected={expected!r} actual={actual!r}")
        for idx, (exp, act) in enumerate(zip(expected, actual)):
            _subset(exp, act, f"{path}[{idx}]")
    elif expected != actual:
        raise AssertionError(f"{path}: expected={expected!r} actual={actual!r}")


class _FakeRootModel:
    """模拟 pydantic RootModel：.root 持真实字段，model_dump 出来是扁平 dict。"""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.root = payload

    def model_dump(self, mode: str = "json", warnings: bool = True) -> dict[str, Any]:
        if mode != "json":
            raise ValueError("only json")
        return dict(self.root)


class _OldModelNoKwargs:
    """模拟老版 pydantic：model_dump 不认 warnings 关键字（应回落再调一次）。"""

    def model_dump(self, mode: str = "json") -> dict[str, Any]:
        return {"type": "commandExecution", "command": "pwd", "exit_code": 0}


class _RaisingChunks:
    """先给一个可选块，然后抛指定异常。"""

    def __init__(self, exc: BaseException, first: Any = None) -> None:
        self._exc = exc
        self._first = first
        self._i = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._i == 0 and self._first is not None:
            self._i += 1
            return self._first
        raise self._exc


class TestGoldenFixtures(unittest.IsolatedAsyncioTestCase):
    async def test_golden_cases(self) -> None:
        doc = json.loads(_FIXTURES.read_text(encoding="utf-8"))
        self.assertEqual(doc["protocol_version"], EVENT_PROTOCOL_VERSION)
        cases = doc["cases"]
        self.assertGreaterEqual(len(cases), 4)
        for case in cases:
            with self.subTest(case=case["name"]):
                provider_value = case.get("usage_provider")
                provider = (lambda v=provider_value: v) if provider_value is not None else None
                events: list[AgentEvent] = []
                async for ev in iter_agent_events(
                    _aiter(case["chunks"]),
                    backend=case["backend"],
                    session_id=case.get("session_id", ""),
                    turn_id=case.get("turn_id", ""),
                    usage_provider=provider,
                ):
                    events.append(ev)

                expected = case["expected"]
                self.assertEqual(
                    [ev.type.value for ev in events],
                    [item["type"] for item in expected],
                    f"{case['name']} 事件序列不符",
                )
                for idx, (ev, exp) in enumerate(zip(events, expected), start=1):
                    self.assertEqual(ev.sequence, idx)
                    self.assertEqual(ev.backend, case["backend"])
                    self.assertEqual(ev.session_id, case.get("session_id", ""))
                    self.assertEqual(ev.turn_id, case.get("turn_id", ""))
                    self.assertEqual(ev.protocol_version, EVENT_PROTOCOL_VERSION)
                    if "data" in exp:
                        _subset(exp["data"], ev.data)
                    # wire 必须可 JSON 序列化（不能带 Pydantic / 自定义对象）
                    wire = ev.to_wire()
                    self.assertEqual(json.loads(json.dumps(wire, ensure_ascii=False)), wire)
                    back = AgentEvent.from_wire(wire)
                    self.assertIs(back.type, ev.type)
                    self.assertEqual(back.sequence, ev.sequence)
                    self.assertEqual(back.data, wire["data"])
                    self.assertNotIn("raw", wire)


class TestCodexShapes(unittest.IsolatedAsyncioTestCase):
    async def test_root_model_item_and_nested_usage_object(self) -> None:
        usage_obj = types.SimpleNamespace(
            last=types.SimpleNamespace(
                input_tokens=100, output_tokens=20, cached_input_tokens=10
            ),
            total=types.SimpleNamespace(total_tokens=120),
            model_context_window=200000,
        )
        chunks = [
            types.SimpleNamespace(
                type="delta", text="跑一下", item=None, usage=None, status=None,
                duration_ms=None, result=None,
            ),
            types.SimpleNamespace(
                type="item",
                text="",
                item=_FakeRootModel(
                    {"type": "commandExecution", "command": "pytest", "exit_code": 0,
                     "aggregated_output": "all ok"}
                ),
                usage=None, status=None, duration_ms=None, result=None,
            ),
            types.SimpleNamespace(
                type="done", text="跑一下", item=None, usage=usage_obj,
                status="completed", duration_ms=9, result="跑一下",
            ),
        ]
        events: list[AgentEvent] = []
        async for ev in iter_agent_events(
            _aiter(chunks), backend="codex", session_id="t1", turn_id="t1:turn-1"
        ):
            events.append(ev)

        self.assertEqual(
            [e.type for e in events],
            [
                EventType.TURN_STARTED,
                EventType.TEXT_DELTA,
                EventType.TOOL_COMPLETED,
                EventType.USAGE_UPDATED,
                EventType.TURN_COMPLETED,
            ],
        )
        tool = events[2]
        self.assertEqual(tool.data["summary"], "pytest")
        self.assertEqual(tool.data["detail"], "all ok")
        self.assertTrue(tool.data["ok"])
        # raw 保留归一化前的条目（仅进程内）；默认不上 wire，显式要求才带
        self.assertEqual(tool.raw["type"], "commandExecution")
        self.assertNotIn("raw", tool.to_wire())
        self.assertEqual(tool.to_wire(include_raw=True)["raw"]["command"], "pytest")

        usage = events[3].data["usage"]
        self.assertEqual(
            usage,
            {
                "input_tokens": 100,
                "output_tokens": 20,
                "cached_input_tokens": 10,
                "total_tokens": 120,
                "model_context_window": 200000,
            },
        )
        self.assertEqual(events[4].data["usage"], usage)
        self.assertEqual(events[4].data["result"], "跑一下")

    async def test_old_pydantic_without_warnings_kwarg(self) -> None:
        chunks = [
            {"type": "item", "item": _OldModelNoKwargs()},
            {"type": "done", "text": ""},
        ]
        types_seen: list[str] = []
        async for ev in iter_agent_events(_aiter(chunks), backend="codex"):
            types_seen.append(ev.type.value)
        self.assertEqual(types_seen, ["turn.started", "tool.completed", "turn.completed"])

    def test_item_to_dict_root_wrapped_dict_and_unknown(self) -> None:
        self.assertEqual(item_to_dict({"root": {"type": "x"}}), {"type": "x"})
        self.assertEqual(item_to_dict(None), {})
        self.assertEqual(item_to_dict(object()), {})


class TestUsageNormalization(unittest.TestCase):
    def test_flat_and_zero_values_dropped(self) -> None:
        self.assertEqual(
            normalize_usage({"input_tokens": 10, "output_tokens": 0, "total_tokens": 10}),
            {"input_tokens": 10, "total_tokens": 10},
        )

    def test_total_as_number(self) -> None:
        self.assertEqual(
            normalize_usage({"last": {"input_tokens": 3}, "total": 7}),
            {"input_tokens": 3, "total_tokens": 7},
        )

    def test_unusable_shapes(self) -> None:
        self.assertEqual(normalize_usage(None), {})
        self.assertEqual(normalize_usage(42), {})
        self.assertEqual(normalize_usage({"input_tokens": True}), {})


class TestFailureAndCancel(unittest.IsolatedAsyncioTestCase):
    async def test_upstream_error_emits_turn_failed_then_raises(self) -> None:
        chunks = _RaisingChunks(RuntimeError("boom"), {"type": "delta", "text": "hi"})
        seen: list[AgentEvent] = []
        with self.assertRaises(RuntimeError):
            async for ev in iter_agent_events(chunks, backend="dsh", session_id="s"):
                seen.append(ev)
        self.assertEqual(
            [e.type for e in seen],
            [EventType.TURN_STARTED, EventType.TEXT_DELTA, EventType.TURN_FAILED],
        )
        self.assertEqual(seen[-1].data["error_type"], "RuntimeError")
        self.assertIn("boom", seen[-1].data["error"])

    async def test_cancel_emits_turn_cancelled_then_raises(self) -> None:
        chunks = _RaisingChunks(asyncio.CancelledError())
        seen: list[AgentEvent] = []
        with self.assertRaises(asyncio.CancelledError):
            async for ev in iter_agent_events(chunks, backend="codex", session_id="s"):
                seen.append(ev)
        self.assertEqual(
            [e.type for e in seen],
            [EventType.TURN_STARTED, EventType.TURN_CANCELLED],
        )

    async def test_done_with_failure_status_maps_to_turn_failed(self) -> None:
        seen: list[EventType] = []
        with self.assertRaises(HarnessTurnFailedError) as ctx:
            async for ev in iter_agent_events(
                _aiter([{"type": "done", "text": "", "status": "failed", "error": "nope"}]),
                backend="codex",
            ):
                seen.append(ev.type)
        self.assertEqual(seen, [EventType.TURN_STARTED, EventType.TURN_FAILED])
        self.assertEqual(ctx.exception.kind, "failed")
        self.assertIn("nope", str(ctx.exception))

    async def test_unknown_done_status_fails_closed(self) -> None:
        """未知终态状态不能默认成功：严格模式抛错并保留原始状态。"""
        for bad in ("unknown", "incomplete", "aborted", "expired", "rejected"):
            with self.subTest(status=bad):
                seen: list[EventType] = []
                with self.assertRaises(HarnessTurnFailedError) as ctx:
                    async for ev in iter_agent_events(
                        _aiter([{"type": "done", "text": "x", "status": bad}]),
                        backend="codex",
                    ):
                        seen.append(ev.type)
                self.assertEqual(seen, [EventType.TURN_STARTED, EventType.TURN_FAILED])
                self.assertEqual(ctx.exception.error_type, f"unknown_status:{bad}")
                self.assertIn(bad, str(ctx.exception))

    async def test_unknown_status_observable_in_non_strict(self) -> None:
        seen: list[AgentEvent] = []
        async for ev in iter_agent_events(
            _aiter([{"type": "done", "text": "x", "status": "mystery"}]),
            backend="codex", strict=False,
        ):
            seen.append(ev)
        self.assertEqual([e.type for e in seen], [EventType.TURN_STARTED, EventType.TURN_FAILED])
        self.assertEqual(seen[-1].data["status"], "mystery")

    async def test_success_statuses_and_missing_status(self) -> None:
        for status in ("completed", "success", "succeeded", "", None):
            with self.subTest(status=status):
                chunk = {"type": "done", "text": "ok"}
                if status is not None:
                    chunk["status"] = status
                seen: list[EventType] = []
                async for ev in iter_agent_events(_aiter([chunk]), backend="dsh"):
                    seen.append(ev.type)
                self.assertEqual(seen, [EventType.TURN_STARTED, EventType.TURN_COMPLETED])

    async def test_done_with_cancelled_status_raises_cancelled(self) -> None:
        seen: list[EventType] = []
        with self.assertRaises(HarnessCancelledError) as ctx:
            async for ev in iter_agent_events(
                _aiter([{"type": "done", "text": "", "status": "cancelled"}]),
                backend="dsh",
            ):
                seen.append(ev.type)
        self.assertEqual(seen, [EventType.TURN_STARTED, EventType.TURN_CANCELLED])
        self.assertEqual(ctx.exception.kind, "cancelled")

    async def test_stream_without_terminal_event_is_failure(self) -> None:
        """只有 turn.completed 算成功；没有终态 = 中断失败（补发 turn.failed 并抛）。"""
        seen: list[EventType] = []
        with self.assertRaises(HarnessIncompleteTurnError) as ctx:
            async for ev in iter_agent_events(
                _aiter([{"type": "delta", "text": "半截"}]),
                backend="dsh",
            ):
                seen.append(ev.type)
        self.assertEqual(
            seen, [EventType.TURN_STARTED, EventType.TEXT_DELTA, EventType.TURN_FAILED],
        )
        self.assertEqual(ctx.exception.kind, "incomplete")

    async def test_strict_false_keeps_old_observational_behavior(self) -> None:
        seen: list[EventType] = []
        async for ev in iter_agent_events(
            _aiter([{"type": "done", "text": "", "status": "failed"}]),
            backend="codex",
            strict=False,
        ):
            seen.append(ev.type)
        self.assertEqual(seen, [EventType.TURN_STARTED, EventType.TURN_FAILED])

    async def test_iter_session_events_enforces_terminal_for_native_stream(self) -> None:
        class IncompleteChat:
            thread_id = "t-1"

            async def stream_events(self, prompt, **kwargs):
                yield AgentEvent(type=EventType.TEXT_DELTA, backend="x", data={"text": "hi"})

        with self.assertRaises(HarnessIncompleteTurnError):
            async for _ev in iter_session_events(IncompleteChat(), "p"):
                pass

        class FailedChat:
            thread_id = "t-2"

            async def stream_events(self, prompt, **kwargs):
                yield AgentEvent(type=EventType.TURN_FAILED, backend="x", data={"error": "x"})

        with self.assertRaises(HarnessTurnFailedError):
            async for _ev in iter_session_events(FailedChat(), "p"):
                pass

    async def test_early_break_closes_upstream(self) -> None:
        closed = {"flag": False}

        async def source():
            try:
                yield {"type": "delta", "text": "a"}
                yield {"type": "delta", "text": "b"}
            finally:
                closed["flag"] = True

        agen = iter_agent_events(source(), backend="dsh")
        first = await anext(agen)
        second = await anext(agen)
        self.assertEqual((first.type, second.type), (EventType.TURN_STARTED, EventType.TEXT_DELTA))
        await agen.aclose()
        self.assertTrue(closed["flag"], "提前退出时应把上游流一起关闭（触发中断/清理）")


class TestProtocolExtras(unittest.IsolatedAsyncioTestCase):
    async def test_sequence_origin_and_turn_started_toggle(self) -> None:
        events: list[AgentEvent] = []
        async for ev in iter_agent_events(
            _aiter([{"type": "delta", "text": "x"}]),
            backend="dsh",
            start_sequence=41,
            emit_turn_started=False,
            strict=False,
        ):
            events.append(ev)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].sequence, 42)
        self.assertIs(events[0].type, EventType.TEXT_DELTA)

    def test_from_wire_validation(self) -> None:
        with self.assertRaises(ValueError):
            AgentEvent.from_wire({"type": "no.such.event"})
        with self.assertRaises(ValueError):
            AgentEvent.from_wire(["not", "a", "dict"])

    def test_event_type_vocabulary(self) -> None:
        self.assertEqual(
            {e.value for e in EventType},
            {
                "turn.started",
                "text.delta",
                "text.replace",
                "reasoning.delta",
                "tool.started",
                "tool.completed",
                "tool.failed",
                "usage.updated",
                "turn.completed",
                "turn.failed",
                "turn.cancelled",
                "user.input.request",
                "user.input.resolved",
                "session.checkpointed",
            },
        )

    def test_stream_events_methods_exist_on_both_sessions(self) -> None:
        """不 import SDK（codex service 顶层依赖 openai_codex）→ 用 AST 查方法存在。"""
        targets = {
            "backends/dsh.py": "DshSession",
            "codex/service.py": "CodexSession",
        }
        for rel, cls_name in targets.items():
            path = _ROOT / "src" / "agent_harness" / rel
            tree = ast.parse(path.read_text(encoding="utf-8"))
            classes = {
                node.name: node for node in tree.body if isinstance(node, ast.ClassDef)
            }
            self.assertIn(cls_name, classes, f"{rel} 缺少类 {cls_name}")
            methods = {
                node.name
                for node in classes[cls_name].body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            self.assertIn("stream_events", methods, f"{cls_name} 未定义 stream_events")
            self.assertIn("stream", methods, f"{cls_name} 丢失原 stream（回归）")


class TestDshSessionWiring(unittest.IsolatedAsyncioTestCase):
    async def test_stream_events_turn_id_and_usage_provider(self) -> None:
        """真实 DshSession.stream_events（无需 SDK / 子进程）：轮次号与 usage 补齐时机。"""
        from agent_harness.backends.dsh import DshCallRecord, DshSession

        session = DshSession(runtime=None, thread_id="dsh-1", cwd="/tmp")  # type: ignore[arg-type]

        async def fake_stream(prompt, *, timeout=None, skills=None, yield_items=False):
            yield {"type": "delta", "text": "hi"}
            # 模拟 ask() 收尾落账：done 块之前 last_record 已可读
            session.last_record = DshCallRecord(
                input_tokens=2, output_tokens=1, total_tokens=3
            )
            yield {"type": "done", "text": "hi"}

        session.stream = fake_stream  # type: ignore[method-assign]

        first = [ev async for ev in session.stream_events("p")]
        self.assertEqual(
            [e.type.value for e in first],
            ["turn.started", "text.delta", "usage.updated", "turn.completed"],
        )
        self.assertEqual(first[0].session_id, "dsh-1")
        self.assertEqual(first[0].turn_id, "dsh-1:turn-1")
        self.assertEqual(first[0].backend, "dsh")
        self.assertEqual(
            first[2].data["usage"],
            {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
        )

        second = [ev async for ev in session.stream_events("p")]
        self.assertEqual(second[0].turn_id, "dsh-1:turn-2")


class TestDshUsageContextWindow(unittest.TestCase):
    """dsh usage 补上 model_context_window（与 codex 同口径）。

    dsh 运行时的 usage 事件不带窗口字段；DshBackend 在 ask() 里按路由声明
    口径（目录条目优先，回落顶层键）写入 DshCallRecord，归一到 usage 后
    前端「上下文占用」才能用真实窗口而不是回落档位。
    """

    def test_resolve_context_window_prefers_catalog_then_top_level(self) -> None:
        from agent_harness.backends.dsh import _resolve_context_window

        cfg = {
            "model_catalog": [
                {"id": "qwen4", "context_window": 521000, "max_output_tokens": 128000},
                {"id": "no-window"},
            ],
            "model_context_window": 258400,
        }
        # 目录条目优先（与 _render_route_patch 写进 contextWindow 的口径一致）
        self.assertEqual(_resolve_context_window(cfg, "qwen4"), 521000)
        # 目录无该条目次之 / 条目存在但没填 → 回落顶层键
        self.assertEqual(_resolve_context_window(cfg, "no-window"), 258400)
        self.assertEqual(_resolve_context_window(cfg, "unknown"), 258400)
        # 两者都没有 → None（不猜数字）
        self.assertIsNone(_resolve_context_window({"model_catalog": []}, "qwen4"))
        self.assertIsNone(_resolve_context_window({}, ""))

    def test_record_window_reaches_normalize_usage(self) -> None:
        from agent_harness.backends.dsh import DshCallRecord

        usage = normalize_usage(DshCallRecord(
            input_tokens=10, output_tokens=5, total_tokens=15,
            model_context_window=521000,
        ))
        self.assertEqual(usage, {
            "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
            "model_context_window": 521000,
        })
        # 没有窗口时不出现该键（不伪造 0）
        self.assertNotIn("model_context_window", normalize_usage(DshCallRecord(input_tokens=1)))


class TestDshUsageContextWindowAsync(unittest.IsolatedAsyncioTestCase):
    async def test_stream_events_usage_provider_includes_window(self) -> None:
        from agent_harness.backends.dsh import DshCallRecord, DshSession

        session = DshSession(runtime=None, thread_id="dsh-2", cwd="/tmp")  # type: ignore[arg-type]

        async def fake_stream(prompt, *, timeout=None, skills=None, yield_items=False):
            session.last_record = DshCallRecord(
                input_tokens=2, output_tokens=1, total_tokens=3,
                model_context_window=258400,
            )
            yield {"type": "done", "text": "hi"}

        session.stream = fake_stream  # type: ignore[method-assign]
        events = [ev async for ev in session.stream_events("p")]
        usage_ev = next(e for e in events if e.type is EventType.USAGE_UPDATED)
        self.assertEqual(usage_ev.data["usage"]["model_context_window"], 258400)


if __name__ == "__main__":
    unittest.main()
