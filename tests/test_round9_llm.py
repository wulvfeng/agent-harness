"""第九轮 LLM 回归测试：自定义同步 transport 返回可关闭对象的资源清理。"""

from __future__ import annotations

import asyncio
import json
import threading
import unittest

from agent_harness import (
    EventType,
    HarnessCancelledError,
    HarnessIncompleteTurnError,
    HarnessTimeoutError,
    HarnessTurnFailedError,
)
from agent_harness.backends.llm import build_llm_agent
from tests.test_round4_llm import _stream_lines, _json_reply


def _cfg(**extra) -> dict:
    return {
        "protocol": "openai-chat",
        "base_url": "http://unused.invalid/v1",
        "model": "m1",
        "api_key": "KEY",
        **extra,
    }


async def _wait_until(predicate, timeout: float = 3.0, label: str = "") -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError(f"等待条件超时: {label}")
        await asyncio.sleep(0.005)


class _CloseableBody:
    def __init__(self, items: list[str]) -> None:
        self.items = list(items)
        self.closes = 0
        self.iter_calls = 0
        self.close_threads: list[int] = []

    def __iter__(self):
        self.iter_calls += 1
        return iter(self.items)

    def close(self) -> None:
        self.closes += 1
        self.close_threads.append(threading.get_ident())


class LlmSyncTransportCleanupRound9Tests(unittest.IsolatedAsyncioTestCase):
    async def test_ask_stream_early_close_full_stream_close_bodies(self) -> None:
        bodies: list[_CloseableBody] = []
        stream_seq = 0

        def transport(req, **kw):
            nonlocal stream_seq
            body = json.loads(req["body"])
            if body.get("stream"):
                stream_seq += 1
                if stream_seq == 1:
                    b = _CloseableBody(_stream_lines("first"))
                else:
                    b = _CloseableBody(_stream_lines("second"))
            else:
                b = _CloseableBody([_json_reply("pong")])
            bodies.append(b)
            return b

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            async with rt.session(thread_id="sync-body") as chat:
                self.assertEqual(await chat.ask("hi"), "pong")
                self.assertEqual(bodies[0].closes, 1, "非流式同步 Body 未关闭")
                self.assertNotEqual(
                    bodies[0].close_threads[0], threading.get_ident(),
                    "同步 close 不应在事件循环线程直接执行",
                )

                it = chat.stream("early")
                first = await asyncio.wait_for(anext(it), timeout=2.0)
                self.assertIs(first.type, EventType.TEXT_DELTA)
                self.assertEqual(first.data["text"], "first")
                await asyncio.wait_for(it.aclose(), timeout=2.0)
                self.assertEqual(bodies[1].closes, 1, "提前关闭的流同步 Body 未关闭")

                evs = [ev async for ev in chat.stream("full")]
                self.assertIs(evs[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(evs[-1].data["text"], "second")
                self.assertEqual(bodies[2].closes, 1, "完整消费的流同步 Body 未关闭")
        finally:
            await rt.close()
        self.assertEqual([b.closes for b in bodies], [1, 1, 1])

    async def test_distinct_iterable_and_iterator_both_closed_same_only_once(self) -> None:
        class Iterator:
            def __init__(self, items: list[str]) -> None:
                self._it = iter(items)
                self.closes = 0

            def __iter__(self):
                return self

            def __next__(self):
                return next(self._it)

            def close(self) -> None:
                self.closes += 1

        class Body:
            def __init__(self, items: list[str]) -> None:
                self._iter = Iterator(items)
                self.closes = 0

            def __iter__(self):
                return self._iter

            def close(self) -> None:
                self.closes += 1

        class SameBody:
            def __init__(self, items: list[str]) -> None:
                self._items = list(items)
                self._idx = 0
                self.closes = 0

            def __iter__(self):
                return self

            def __next__(self):
                if self._idx >= len(self._items):
                    raise StopIteration
                item = self._items[self._idx]
                self._idx += 1
                return item

            def close(self) -> None:
                self.closes += 1

        distinct = Body(_stream_lines("second"))
        same = SameBody([_json_reply("pong")])

        async def transport(req, **kw):
            body = json.loads(req["body"])
            if body.get("stream"):
                return distinct
            return same

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            async with rt.session(thread_id="distinct") as chat:
                self.assertEqual(await chat.ask("nonstream"), "pong")
                self.assertEqual(same.closes, 1, "iterable 与 iterator 相同应只关闭一次")
                evs = [ev async for ev in chat.stream("stream")]
                self.assertIs(evs[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(evs[-1].data["text"], "second")
                self.assertEqual(distinct.closes, 1)
                self.assertEqual(distinct._iter.closes, 1, "独立 iterator 未关闭")
        finally:
            await rt.close()
        self.assertEqual(same.closes, 1)
        self.assertEqual(distinct.closes, 1)
        self.assertEqual(distinct._iter.closes, 1)

    async def test_iter_raises_closes_outer_and_preserves_error(self) -> None:
        class RaisingBody:
            def __init__(self) -> None:
                self.closes = 0

            def __iter__(self):
                raise ValueError("iter boom")

            def close(self) -> None:
                self.closes += 1

            def __del__(self):  # pragma: no cover - 不应依赖析构清理
                pass

        body = RaisingBody()
        calls = 0

        async def transport(req, **kw):
            nonlocal calls
            calls += 1
            if calls == 1:
                return body
            return _json_reply("pong")

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            async with rt.session(thread_id="iter-raise") as chat:
                with self.assertRaises(ValueError) as ctx:
                    await asyncio.wait_for(chat.ask("bad"), timeout=2.0)
                self.assertIn("iter boom", str(ctx.exception))
                self.assertEqual(body.closes, 1, "__iter__ 抛错后未关闭外层 Body")
                self.assertFalse(chat._turn_lock.locked())
                self.assertEqual(await chat.ask("next"), "pong")
        finally:
            await rt.close()

    async def test_parse_failure_closes_body_and_does_not_write_history(self) -> None:
        bodies: list[_CloseableBody] = []
        calls = 0

        async def transport(req, **kw):
            nonlocal calls
            calls += 1
            if calls == 1:
                b = _CloseableBody(["not-json"])
            else:
                b = _CloseableBody([_json_reply("pong")])
            bodies.append(b)
            return b

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            async with rt.session(thread_id="parse-fail") as chat:
                with self.assertRaises((HarnessTurnFailedError, HarnessIncompleteTurnError)):
                    await asyncio.wait_for(chat.ask("bad"), timeout=2.0)
                self.assertEqual(bodies[0].closes, 1)
                self.assertFalse(chat._turn_lock.locked())
                self.assertEqual(await chat.ask("next"), "pong")
                self.assertEqual(bodies[1].closes, 1)
        finally:
            await rt.close()

    async def _blocking_transport_case(self, mode: str) -> None:
        started = threading.Event()
        gate = threading.Event()
        concurrent_close = False
        closed_event = asyncio.Event()
        bodies: list = []

        class BlockingIterator:
            def __init__(self) -> None:
                self.closes = 0

            def __iter__(self):
                return self

            def __next__(self):
                nonlocal concurrent_close
                started.set()
                gate.wait(timeout=5.0)
                if gate.is_set() and self.closes:
                    concurrent_close = True
                raise StopIteration

            def close(self) -> None:
                self.closes += 1

        class BlockingBody:
            def __init__(self) -> None:
                self._it = BlockingIterator()
                self.closes = 0

            def __iter__(self):
                return self._it

            def close(self) -> None:
                nonlocal concurrent_close
                if not gate.is_set():
                    concurrent_close = True
                self.closes += 1
                loop.call_soon_threadsafe(closed_event.set)

        loop = asyncio.get_running_loop()
        body = BlockingBody()
        bodies.append(body)

        def transport(req, **kw):
            return body

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            chat = rt.session(thread_id=f"blocking-{mode}")
            await chat.__aenter__()
            task = asyncio.create_task(chat.ask("q", timeout=0.05 if mode == "timeout" else 30.0))
            try:
                await _wait_until(started.is_set, timeout=3.0, label="next started")
                if mode == "cancel":
                    await chat.cancel()
                    with self.assertRaises(HarnessCancelledError):
                        await asyncio.wait_for(task, timeout=1.0)
                else:
                    with self.assertRaises(HarnessTimeoutError):
                        await asyncio.wait_for(task, timeout=1.0)
                # 超时/取消必须及时返回并释放锁；阻塞的同步 next 仍在执行
                self.assertTrue(task.done())
                self.assertFalse(chat._turn_lock.locked())
                self.assertEqual(body.closes, 0, "next 尚未返回时不应并发关闭")
                # 放行线程中的 next：之后才在安全时机执行 close
                gate.set()
                await asyncio.wait_for(closed_event.wait(), timeout=3.0)
                self.assertFalse(concurrent_close, "close 与尚在执行的 next 并发")
                self.assertEqual(body.closes, 1)
                self.assertEqual(body._it.closes, 1)
                await chat.__aexit__(None, None, None)
            finally:
                gate.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            await rt.close()

    async def test_timeout_returns_promptly_and_defers_close_until_next_returns(self) -> None:
        await self._blocking_transport_case("timeout")

    async def test_cancel_returns_promptly_and_defers_close_until_next_returns(self) -> None:
        await self._blocking_transport_case("cancel")


if __name__ == "__main__":
    unittest.main()
