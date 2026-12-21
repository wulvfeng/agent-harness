"""第六轮 LLM 回归测试（P1-3 上下文退出等待者 / P2-5 提前关闭流先清理后放锁）。"""

from __future__ import annotations

import asyncio
import json
import unittest

from agent_harness import (
    EventType,
    HarnessCancelledError,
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


async def _wait_lock_waiters(lock, count: int, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while len(getattr(lock, "_waiters", None) or []) < count:
        if loop.time() >= deadline:
            raise AssertionError(
                f"等待锁任务未就绪: want>={count}, got={len(getattr(lock, '_waiters', None) or [])}"
            )
        await asyncio.sleep(0)


class LlmContextExitRound6Tests(unittest.IsolatedAsyncioTestCase):
    async def test_queued_requests_aborted_on_outer_exit_and_reenter_isolated(self) -> None:
        calls: list[dict] = []
        never = asyncio.Event()

        async def transport(req, *, cancel_event=None, timeout=None):
            body = json.loads(req["body"])
            calls.append(body)
            if body.get("stream"):
                async def gen():
                    try:
                        lines = _stream_lines("first")
                        # 首包：先产出可解析的 TEXT_DELTA 后挂起等待（由 aclose 取消）
                        for line in lines[:2]:
                            yield line
                        await never.wait()
                    except asyncio.CancelledError:
                        raise
                return gen()
            return _json_reply("pong")

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            chat = rt.session(thread_id="ctx")
            await chat.__aenter__()
            gen = chat.stream("first-stream")
            first = await asyncio.wait_for(anext(gen), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)
            self.assertEqual(first.data["text"], "first")

            async def run_ask():
                return await chat.ask("queued-ask")

            async def run_stream():
                return [ev async for ev in chat.stream("queued-stream")]

            async def run_stream_events():
                return [ev async for ev in chat.stream_events("queued-events")]

            tasks = [
                asyncio.create_task(run_ask()),
                asyncio.create_task(run_stream()),
                asyncio.create_task(run_stream_events()),
            ]
            try:
                await _wait_lock_waiters(chat._turn_lock, 3)

                # 退出最外层上下文，立即重进同一对象
                await chat.__aexit__(None, None, None)
                await chat.__aenter__()
                self.assertTrue(chat._entered)

                # 关闭旧流：旧等待者不得借用新上下文发请求
                await asyncio.wait_for(gen.aclose(), timeout=2.0)
                results = await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=2.0,
                )
                for res in results:
                    self.assertIsInstance(
                        res, (HarnessCancelledError, RuntimeError),
                        f"旧等待请求未被撤销: {res!r}",
                    )
                self.assertEqual(
                    len(calls), 1,
                    f"旧等待请求在上下文退出后发出了新 transport 调用: {calls}",
                )

                # 新上下文可正常继续，且不携带失败/撤销轮次的历史
                self.assertEqual(await chat.ask("after-reenter"), "pong")
                self.assertEqual(len(calls), 2)
                contents = [m.get("content") for m in calls[1]["messages"]]
                self.assertNotIn("queued-ask", contents)
                self.assertNotIn("queued-stream", contents)
                self.assertNotIn("queued-events", contents)
                self.assertIn("after-reenter", contents)
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                try:
                    await gen.aclose()
                except Exception:  # noqa: BLE001
                    pass
                await chat.__aexit__(None, None, None)
        finally:
            await rt.close()

    async def test_nested_exit_does_not_invalidate_outer_waiters(self) -> None:
        calls: list[dict] = []

        async def transport(req, *, cancel_event=None, timeout=None):
            body = json.loads(req["body"])
            calls.append(body)
            if body.get("stream"):
                async def gen():
                    try:
                        for line in _stream_lines("first"):
                            yield line
                    except asyncio.CancelledError:
                        raise
                return gen()
            return _json_reply("pong")

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            chat = rt.session(thread_id="nested")
            await chat.__aenter__()
            await chat.__aenter__()  # 内层进入
            gen = chat.stream("first-stream")
            first = await asyncio.wait_for(anext(gen), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)
            queued = asyncio.create_task(chat.ask("queued-after-inner-exit"))
            try:
                await _wait_lock_waiters(chat._turn_lock, 1)
                # 内层退出不得撤销等待者/取消外层
                await chat.__aexit__(None, None, None)
                self.assertTrue(chat._entered)
                await asyncio.wait_for(gen.aclose(), timeout=2.0)
                self.assertEqual(
                    await asyncio.wait_for(queued, timeout=2.0), "pong",
                )
                self.assertEqual(len(calls), 2)
                self.assertEqual(
                    calls[1]["messages"][-1]["content"],
                    "queued-after-inner-exit",
                )
            finally:
                if not queued.done():
                    queued.cancel()
                    await asyncio.gather(queued, return_exceptions=True)
            await chat.__aexit__(None, None, None)  # 最外层退出
        finally:
            await rt.close()

    async def test_completed_turn_not_replayed_after_reenter(self) -> None:
        calls: list[dict] = []

        async def transport(req, *, cancel_event=None, timeout=None):
            body = json.loads(req["body"])
            calls.append(body)
            if body.get("stream"):
                async def gen():
                    for line in _stream_lines("done"):
                        yield line
                return gen()
            return _json_reply("pong")

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            chat = rt.session(thread_id="done")
            await chat.__aenter__()
            events = [ev async for ev in chat.stream("first")]
            self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
            self.assertEqual(events[-1].data["text"], "done")
            await chat.__aexit__(None, None, None)

            replies = len(calls)
            await chat.__aenter__()
            try:
                # 已完成轮次不因重进/上下文关闭而被误当新 RPC
                self.assertEqual(len(calls), replies)
                self.assertEqual(await chat.ask("second"), "pong")
                self.assertEqual(len(calls), replies + 1)
                contents = [m.get("content") for m in calls[-1]["messages"]]
                self.assertIn("first", contents)
                self.assertIn("done", contents)
            finally:
                await chat.__aexit__(None, None, None)
        finally:
            await rt.close()


class LlmEarlyCloseRound6Tests(unittest.IsolatedAsyncioTestCase):
    async def test_early_aclose_closes_stream_before_next_request_opens(self) -> None:
        closed = False
        next_open_saw_closed: bool | None = None
        next_opened = asyncio.Event()

        async def transport(req, *, cancel_event=None, timeout=None):
            nonlocal closed, next_open_saw_closed
            body = json.loads(req["body"])
            if body.get("stream"):
                async def gen():
                    nonlocal closed
                    try:
                        for line in _stream_lines("first"):
                            yield line
                    finally:
                        closed = True
                return gen()
            next_open_saw_closed = closed
            next_opened.set()
            return _json_reply("pong")

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            chat = rt.session(thread_id="early")
            await chat.__aenter__()
            gen = chat.stream("first-stream")
            first = await asyncio.wait_for(anext(gen), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)

            next_task = asyncio.create_task(chat.ask("next"))
            try:
                await _wait_lock_waiters(chat._turn_lock, 1)
                await asyncio.wait_for(gen.aclose(), timeout=2.0)
                self.assertTrue(
                    closed,
                    "aclose 返回时内部流尚未清理（锁可能已提前释放）",
                )
                self.assertEqual(
                    await asyncio.wait_for(next_task, timeout=2.0), "pong",
                )
                self.assertTrue(next_opened.is_set())
                self.assertTrue(
                    next_open_saw_closed,
                    "下一请求在上一流清理完成前已打开",
                )
            finally:
                if not next_task.done():
                    next_task.cancel()
                    await asyncio.gather(next_task, return_exceptions=True)
            await chat.__aexit__(None, None, None)
        finally:
            await rt.close()

    async def test_stream_closed_once_for_normal_error_early_cancel_paths(self) -> None:
        class CountingIter:
            def __init__(
                self,
                lines: list[str],
                *,
                block: asyncio.Event | None = None,
                block_started: asyncio.Event | None = None,
            ):
                self._lines = list(lines)
                self._idx = 0
                self.closes = 0
                self._block = block
                self._block_started = block_started

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._idx >= len(self._lines):
                    raise StopAsyncIteration
                if self._block is not None and self._idx == len(self._lines) - 1:
                    if self._block_started is not None:
                        self._block_started.set()
                    await self._block.wait()
                line = self._lines[self._idx]
                self._idx += 1
                return line

            async def aclose(self):
                self.closes += 1

        async def run_case(mode: str):
            iters: list[CountingIter] = []
            block = asyncio.Event()
            block_started = asyncio.Event()

            async def transport(req, *, cancel_event=None, timeout=None):
                body = json.loads(req["body"])
                if body.get("stream"):
                    if mode == "normal":
                        it = CountingIter(_stream_lines("ok"))
                    elif mode == "error":
                        it = CountingIter(["data: {bad-json", ""])
                    elif mode == "early":
                        it = CountingIter(_stream_lines("first"))
                    else:
                        it = CountingIter(
                            _stream_lines("first"),
                            block=block,
                            block_started=block_started,
                        )
                    iters.append(it)
                    return it
                return _json_reply("pong")

            rt = build_llm_agent(config=_cfg(), transport=transport)
            await rt.start()
            try:
                chat = rt.session(thread_id=f"case-{mode}")
                await chat.__aenter__()
                if mode == "normal":
                    events = [ev async for ev in chat.stream("hi")]
                    self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
                elif mode == "error":
                    with self.assertRaises(HarnessTurnFailedError):
                        [ev async for ev in chat.stream("hi")]
                elif mode == "early":
                    gen = chat.stream("hi")
                    first = await asyncio.wait_for(anext(gen), timeout=2.0)
                    self.assertIs(first.type, EventType.TEXT_DELTA)
                    await asyncio.wait_for(gen.aclose(), timeout=2.0)
                else:
                    gen = chat.stream("hi")
                    first = await asyncio.wait_for(anext(gen), timeout=2.0)
                    self.assertIs(first.type, EventType.TEXT_DELTA)
                    task = asyncio.create_task(
                        (lambda g: _consume_rest(g))(gen)
                    )
                    await asyncio.wait_for(block_started.wait(), timeout=2.0)
                    await chat.cancel()
                    with self.assertRaises(HarnessCancelledError):
                        await asyncio.wait_for(task, timeout=2.0)
                self.assertEqual(len(iters), 1)
                self.assertEqual(iters[0].closes, 1, f"{mode} 流被重复/未关闭")
                await chat.__aexit__(None, None, None)
            finally:
                block.set()
                await rt.close()

        for mode in ("normal", "error", "early", "cancel"):
            with self.subTest(mode=mode):
                await run_case(mode)

    async def test_blocked_stream_cleanup_is_bounded_and_releases_lock(self) -> None:
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()
        cleanup_finished = asyncio.Event()

        async def transport(req, *, cancel_event=None, timeout=None):
            body = json.loads(req["body"])
            if body.get("stream"):
                async def gen():
                    try:
                        for line in _stream_lines("first"):
                            yield line
                    finally:
                        cleanup_started.set()
                        try:
                            # 恶意清理：持续阻塞（吞掉取消直到外部释放）
                            while not release_cleanup.is_set():
                                try:
                                    await release_cleanup.wait()
                                except asyncio.CancelledError:
                                    continue
                        finally:
                            cleanup_finished.set()
                return gen()
            return _json_reply("pong")

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            chat = rt.session(thread_id="blocked")
            await chat.__aenter__()
            gen = chat.stream("first-stream")
            first = await asyncio.wait_for(anext(gen), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)
            loop = asyncio.get_running_loop()
            started = loop.time()
            try:
                await asyncio.wait_for(gen.aclose(), timeout=3.0)
            finally:
                elapsed = loop.time() - started
            self.assertLess(elapsed, 2.5, f"流清理未在边界内返回: {elapsed:.2f}s")
            self.assertGreaterEqual(elapsed, 0.5, "恶意清理用例未真正阻塞到上界")
            self.assertTrue(cleanup_started.is_set())
            # 清理被恶意阻塞时锁仍应在边界后释放，下一请求不被卡死
            self.assertEqual(
                await asyncio.wait_for(chat.ask("next"), timeout=2.0), "pong",
            )
            await chat.__aexit__(None, None, None)
        finally:
            release_cleanup.set()
            try:
                await asyncio.wait_for(cleanup_finished.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            await rt.close()


async def _consume_rest(gen) -> list:
    out = []
    async for ev in gen:
        out.append(ev)
    return out


if __name__ == "__main__":
    unittest.main()
