"""兼容性矩阵（0.8.0）—— 原生 stream_events / 旧 stream 归一化 × 终态状态。

覆盖新增后端 / SDK 升级最容易踩的公共契约：
普通完成、缺省状态、未知状态、失败、取消、缺失终态。
"""

from __future__ import annotations

import unittest
from typing import Any

from agent_harness import (
    AgentEvent,
    EventType,
    HarnessCancelledError,
    HarnessIncompleteTurnError,
    HarnessTurnFailedError,
    iter_session_events,
)


async def _aiter(items: list[Any]):
    for item in items:
        yield item


class NativeChat:
    thread_id = "native-1"

    def __init__(self, events: list[AgentEvent]) -> None:
        self.events = events

    async def stream_events(self, prompt: str, **kwargs: Any):
        for ev in self.events:
            yield ev


class LegacyChat:
    thread_id = "legacy-1"

    def __init__(self, chunks: list[dict[str, Any]]) -> None:
        self.chunks = chunks

    def stream(self, prompt: str, **kwargs: Any):
        return _aiter(self.chunks)


class RaisingNativeChat:
    """原生 stream_events 自身抛错且不产出终态（第三方适配器可能如此）。"""

    thread_id = "native-boom"

    async def stream_events(self, prompt: str, **kwargs: Any):
        yield AgentEvent(
            type=EventType.TEXT_DELTA, session_id="native-boom",
            sequence=1, backend="native", data={"text": "半截"},
        )
        raise RuntimeError("boom")


def _native(etype: EventType, **data: Any) -> AgentEvent:
    return AgentEvent(type=etype, backend="native", data=data)


class CompatibilityMatrixTests(unittest.IsolatedAsyncioTestCase):
    async def _collect(self, chat: Any, *, strict: bool = True) -> tuple[list[EventType], BaseException | None]:
        seen: list[EventType] = []
        error: BaseException | None = None
        try:
            async for ev in iter_session_events(chat, "hi", strict=strict):
                seen.append(ev.type)
        except BaseException as exc:  # noqa: BLE001
            error = exc
        return seen, error

    async def test_success_matrix(self) -> None:
        cases = [
            ("native_completed", NativeChat([_native(EventType.TURN_COMPLETED, text="ok")])),
            ("legacy_completed", LegacyChat([{"type": "done", "text": "ok", "status": "completed"}])),
            ("legacy_success", LegacyChat([{"type": "done", "text": "ok", "status": "success"}])),
            ("dsh_no_status", LegacyChat([{"type": "done", "text": "ok"}])),
        ]
        for name, chat in cases:
            with self.subTest(name=name):
                seen, error = await self._collect(chat)
                self.assertIsNone(error)
                self.assertEqual(seen[-1], EventType.TURN_COMPLETED)

    async def test_failure_matrix(self) -> None:
        cases = [
            ("native_failed", NativeChat([_native(EventType.TURN_FAILED, error="x")]), HarnessTurnFailedError),
            ("legacy_failed", LegacyChat([{"type": "done", "status": "failed"}]), HarnessTurnFailedError),
            ("legacy_unknown", LegacyChat([{"type": "done", "status": "unknown"}]), HarnessTurnFailedError),
            ("legacy_aborted", LegacyChat([{"type": "done", "status": "aborted"}]), HarnessTurnFailedError),
            ("native_incomplete", NativeChat([_native(EventType.TEXT_DELTA, text="x")]), HarnessIncompleteTurnError),
            ("legacy_incomplete", LegacyChat([{"type": "delta", "text": "x"}]), HarnessIncompleteTurnError),
        ]
        for name, chat, expected in cases:
            with self.subTest(name=name):
                seen, error = await self._collect(chat)
                self.assertIsInstance(error, expected)
                self.assertEqual(seen[-1], EventType.TURN_FAILED)

    async def test_native_exception_emits_single_failed_terminal(self) -> None:
        seen: list[AgentEvent] = []
        error: BaseException | None = None
        try:
            async for ev in iter_session_events(RaisingNativeChat(), "hi"):
                seen.append(ev)
        except BaseException as exc:  # noqa: BLE001
            error = exc
        self.assertIsInstance(error, RuntimeError)
        failed = [ev for ev in seen if ev.type is EventType.TURN_FAILED]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].data.get("error_type"), "RuntimeError")
        self.assertEqual(seen[-1].type, EventType.TURN_FAILED)

    async def test_cancel_matrix(self) -> None:
        cases = [
            ("native_cancelled", NativeChat([_native(EventType.TURN_CANCELLED, reason="stop")])),
            ("legacy_cancelled", LegacyChat([{"type": "done", "status": "cancelled"}])),
            ("legacy_interrupted", LegacyChat([{"type": "done", "status": "interrupted"}])),
        ]
        for name, chat in cases:
            with self.subTest(name=name):
                seen, error = await self._collect(chat)
                self.assertIsInstance(error, HarnessCancelledError)
                self.assertEqual(seen[-1], EventType.TURN_CANCELLED)


if __name__ == "__main__":
    unittest.main()
