"""终态策略（0.9.0）测试 —— 首个终态生效 / 一致异常 / 缺失终态 / 显式关闭。

这些规则由 :class:`TerminalPolicy` 统一保证，``ConversationRunner`` 与
``StepRunner`` 都委托它；这里直接测策略本身，两个 Runner 的接入回归在
``test_fault_matrix`` / ``test_steps``。
"""

from __future__ import annotations

import asyncio
import unittest
from typing import Any

from agent_harness import (
    AgentEvent,
    EventType,
    HarnessCancelledError,
    HarnessIncompleteTurnError,
    HarnessTurnFailedError,
    TERMINAL_EVENT_TYPES,
    TerminalPolicy,
    TerminalStream,
)
from agent_harness import events as _events_mod


def _ev(etype: EventType, **data: Any) -> AgentEvent:
    return AgentEvent(type=etype, backend="fake", data=data)


class _Scripted:
    """可控上游流：按脚本产出事件，可选末尾抛异常 / 阻塞。"""

    def __init__(self, events: list[AgentEvent], *, tail: Any = None) -> None:
        self._events = list(events)
        self._tail = tail
        self.closed = False

    def __aiter__(self) -> "_Scripted":
        return self

    async def __anext__(self) -> AgentEvent:
        if self._events:
            return self._events.pop(0)
        if self._tail is None:
            raise StopAsyncIteration
        if isinstance(self._tail, BaseException):
            raise self._tail
        await asyncio.sleep(3600)
        raise StopAsyncIteration  # pragma: no cover

    async def aclose(self) -> None:
        self.closed = True


class TerminalPolicyTests(unittest.IsolatedAsyncioTestCase):
    def test_terminal_event_types_match_events_module(self) -> None:
        """防漂移：策略认定的终态集合必须与事件层一致。"""
        self.assertEqual(set(TERMINAL_EVENT_TYPES), set(_events_mod._TERMINAL_EVENTS))

    def test_first_terminal_wins_and_later_events_rejected(self) -> None:
        policy = TerminalPolicy()
        self.assertFalse(policy.settled)
        self.assertTrue(policy.accept(_ev(EventType.TEXT_DELTA, text="a")))
        self.assertTrue(policy.accept(_ev(EventType.TURN_FAILED, error="boom")))
        self.assertTrue(policy.settled)
        self.assertEqual(policy.kind, "failed")
        # 终态之后一律拒收
        self.assertFalse(policy.accept(_ev(EventType.TURN_COMPLETED, text="late")))
        self.assertFalse(policy.accept(_ev(EventType.TEXT_DELTA, text="late")))
        self.assertEqual(policy.kind, "failed")

    async def test_missing_terminal_yields_incomplete_error(self) -> None:
        policy = TerminalPolicy(drain_timeout=0.1)
        stream = _Scripted([_ev(EventType.TEXT_DELTA, text="半截")])
        while not policy.settled:
            try:
                policy.accept(await stream.__anext__())
            except StopAsyncIteration:
                break
        err = await policy.resolve(stream)
        assert err is not None
        self.assertIsInstance(err, HarnessIncompleteTurnError)
        self.assertTrue(stream.closed)

    async def test_completed_resolves_to_none_and_closes(self) -> None:
        policy = TerminalPolicy(drain_timeout=0.1)
        stream = _Scripted([_ev(EventType.TURN_COMPLETED, text="ok")])
        policy.accept(await stream.__anext__())
        self.assertTrue(policy.succeeded)
        err = await policy.resolve(stream)
        self.assertIsNone(err)
        self.assertTrue(stream.closed)

    async def test_failed_keeps_matching_upstream_exception(self) -> None:
        """终态与上游异常一致：原样抛出，保留原始分类。"""
        policy = TerminalPolicy(drain_timeout=0.5)
        stream = _Scripted(
            [_ev(EventType.TURN_FAILED, error="boom", error_type="TimeoutError")],
            tail=TimeoutError("provider timeout"),
        )
        policy.accept(await stream.__anext__())
        err = await policy.resolve(stream)
        assert err is not None
        self.assertIsInstance(err, TimeoutError)
        self.assertIsNone(err.__cause__)

    async def test_failed_with_incomplete_upstream_keeps_it(self) -> None:
        policy = TerminalPolicy(drain_timeout=0.5)
        stream = _Scripted(
            [_ev(EventType.TURN_FAILED, error="x", error_type="HarnessIncompleteTurnError")],
            tail=HarnessIncompleteTurnError("no terminal"),
        )
        policy.accept(await stream.__anext__())
        err = await policy.resolve(stream)
        assert err is not None
        self.assertIsInstance(err, HarnessIncompleteTurnError)

    async def test_failed_then_cancelled_keeps_failed_classification(self) -> None:
        """冲突：已提交 failed，上游抛取消 → 抛 failed 并用异常链保留诊断。"""
        policy = TerminalPolicy(drain_timeout=0.5)
        stream = _Scripted(
            [_ev(EventType.TURN_FAILED, error="boom", error_type="RuntimeError")],
            tail=HarnessCancelledError("turn cancelled: sdk"),
        )
        policy.accept(await stream.__anext__())
        err = await policy.resolve(stream)
        assert err is not None
        self.assertIsInstance(err, HarnessTurnFailedError)
        self.assertEqual(err.error, "boom")
        self.assertIsInstance(err.__cause__, HarnessCancelledError)

    async def test_cancelled_then_failed_keeps_cancelled_classification(self) -> None:
        policy = TerminalPolicy(drain_timeout=0.5)
        stream = _Scripted(
            [_ev(EventType.TURN_CANCELLED, reason="sdk")],
            tail=HarnessTurnFailedError("late boom"),
        )
        policy.accept(await stream.__anext__())
        err = await policy.resolve(stream)
        assert err is not None
        self.assertIsInstance(err, HarnessCancelledError)
        self.assertIsInstance(err.__cause__, HarnessTurnFailedError)

    async def test_drain_timeout_falls_back_to_committed_terminal(self) -> None:
        """上游终态后阻塞：宽限超时后按已提交终态兜底，不挂死。"""
        policy = TerminalPolicy(drain_timeout=0.05)
        stream = _Scripted([_ev(EventType.TURN_FAILED, error="boom")], tail="block")
        policy.accept(await stream.__anext__())
        err = await asyncio.wait_for(policy.resolve(stream), timeout=2.0)
        assert err is not None
        self.assertIsInstance(err, HarnessTurnFailedError)
        self.assertEqual(err.error, "boom")
        self.assertTrue(stream.closed)

    async def test_external_cancellation_propagates(self) -> None:
        """外部任务取消必须直接抛出，不能被当成上游终态异常吞掉。"""
        policy = TerminalPolicy(drain_timeout=0.5)
        stream = _Scripted(
            [_ev(EventType.TURN_FAILED, error="boom")],
            tail=asyncio.CancelledError(),
        )
        policy.accept(await stream.__anext__())
        with self.assertRaises(asyncio.CancelledError):
            await policy.resolve(stream)

    async def test_close_is_idempotent(self) -> None:
        policy = TerminalPolicy(drain_timeout=0.1)
        stream = _Scripted([])
        await policy.close(stream)
        await policy.close(stream)
        self.assertTrue(stream.closed)

    async def test_resolve_closes_upstream_on_external_cancellation(self) -> None:
        """外部任务在 drain 期间取消：上游流仍必须被显式关闭。

        回归：_drain 被取消时直接抛 CancelledError，若 close() 不在 finally 里
        就会跳过，上游生成器的 finally（释放锁 / 后台任务 / SDK 资源）只能等 GC。
        """
        policy = TerminalPolicy(drain_timeout=30.0)
        stream = _Scripted([_ev(EventType.TURN_FAILED, error="boom")], tail="block")
        policy.accept(await stream.__anext__())

        task = asyncio.ensure_future(policy.resolve(stream))
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        self.assertTrue(stream.closed, "外部取消后上游流未被显式关闭")


class TerminalStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_stops_at_first_terminal_and_closes(self) -> None:
        stream = _Scripted([
            _ev(EventType.TEXT_DELTA, text="a"),
            _ev(EventType.TURN_COMPLETED, text="ok"),
            _ev(EventType.TEXT_DELTA, text="late"),
        ])
        seen: list[EventType] = []
        async with TerminalStream(stream, drain_timeout=0.1) as events:
            async for event in events:
                seen.append(event.type)
        self.assertEqual(seen, [EventType.TEXT_DELTA, EventType.TURN_COMPLETED])
        self.assertTrue(stream.closed)

    async def test_failed_terminal_raises_from_context_exit(self) -> None:
        stream = _Scripted([
            _ev(EventType.TURN_FAILED, error="boom"),
            _ev(EventType.TURN_COMPLETED, text="late"),
        ])
        with self.assertRaises(HarnessTurnFailedError):
            async with TerminalStream(stream, drain_timeout=0.1) as events:
                async for event in events:
                    pass
        self.assertTrue(stream.closed)

    async def test_missing_terminal_raises_incomplete(self) -> None:
        stream = _Scripted([_ev(EventType.TEXT_DELTA, text="半截")])
        with self.assertRaises(HarnessIncompleteTurnError):
            async with TerminalStream(stream, drain_timeout=0.1) as events:
                async for event in events:
                    pass

    async def test_consumer_exception_is_not_masked(self) -> None:
        stream = _Scripted([_ev(EventType.TURN_COMPLETED, text="ok")])
        with self.assertRaises(ValueError):
            async with TerminalStream(stream, drain_timeout=0.1) as events:
                async for event in events:
                    raise ValueError("consumer boom")
        self.assertTrue(stream.closed)

    async def test_generator_exit_does_not_raise_new_exception(self) -> None:
        """所在异步生成器被关闭时：只关闭上游，不得在 GeneratorExit 期间再抛。"""
        stream = _Scripted([_ev(EventType.TURN_FAILED, error="boom")], tail="block")

        async def gen():
            async with TerminalStream(stream, drain_timeout=30.0) as events:
                async for event in events:
                    yield event

        agen = gen()
        await agen.__anext__()
        await agen.aclose()  # 不得抛 "async generator ignored GeneratorExit"
        self.assertTrue(stream.closed, "GeneratorExit 后上游流未被显式关闭")


if __name__ == "__main__":
    unittest.main()
