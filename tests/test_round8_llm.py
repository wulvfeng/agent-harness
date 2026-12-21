"""第八轮 LLM 回归测试：非流式异步可迭代对象的外层资源有界关闭。"""

from __future__ import annotations

import asyncio
import json
import unittest

from agent_harness import (
    HarnessCancelledError,
    HarnessTimeoutError,
)
from agent_harness.backends.llm import build_llm_agent
from tests.test_round4_llm import _json_reply


def _cfg(**extra) -> dict:
    return {
        "protocol": "openai-chat",
        "base_url": "http://unused.invalid/v1",
        "model": "m1",
        "api_key": "KEY",
        **extra,
    }


class LlmNonstreamIterableCleanupRound8Tests(unittest.IsolatedAsyncioTestCase):
    async def test_success_closes_iterator_and_outer_iterable_once(self) -> None:
        order: list[str] = []
        gen_closed = asyncio.Event()
        body_closed = asyncio.Event()

        class Body:
            def __init__(self) -> None:
                self.aclose_count = 0
                self.iter_count = 0

            async def __aiter__(self):
                self.iter_count += 1
                try:
                    yield _json_reply("pong")
                finally:
                    order.append("iterator")
                    gen_closed.set()

            async def aclose(self) -> None:
                self.aclose_count += 1
                order.append("body")
                body_closed.set()

        body = Body()

        async def transport(req, **kw):
            return body

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            chat = rt.session(thread_id="iterable-success")
            async with chat:
                self.assertEqual(await chat.ask("hi"), "pong")
                self.assertTrue(
                    body_closed.is_set(),
                    "非流式成功返回后未关闭外层可迭代对象 Body.aclose",
                )
                self.assertTrue(gen_closed.is_set())
                self.assertEqual(
                    order, ["iterator", "body"],
                    f"清理顺序/次数异常: {order}",
                )
                self.assertEqual(body.aclose_count, 1)
            await rt.close()
            self.assertEqual(body.aclose_count, 1, "退出/关闭 Runtime 后重复关闭 Body")
            self.assertEqual(body.iter_count, 1)
        finally:
            await rt.close()

    async def test_same_object_only_closed_once(self) -> None:
        closed = asyncio.Event()

        class SameIterable:
            def __init__(self) -> None:
                self.closes = 0
                self.done = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.done:
                    raise StopAsyncIteration
                self.done = True
                return _json_reply("pong")

            async def aclose(self):
                self.closes += 1
                closed.set()

        obj = SameIterable()

        async def transport(req, **kw):
            return obj

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            async with rt.session(thread_id="same-obj") as chat:
                self.assertEqual(await chat.ask("hi"), "pong")
                self.assertTrue(closed.is_set())
                self.assertEqual(obj.closes, 1)
            self.assertEqual(obj.closes, 1, "iterable 与 iterator 相同时被重复关闭")
        finally:
            await rt.close()

    async def test_error_timeout_cancel_close_outer_and_preserve_original_error(self) -> None:
        # 1) 迭代错误：清理抛出异常也不得覆盖正文错误，且不遗留锁/历史
        closed = asyncio.Event()

        class ErrorBody:
            def __init__(self) -> None:
                self.closes = 0

            async def __aiter__(self):
                if False:  # pragma: no cover - 使其成为异步生成器
                    yield ""
                raise ValueError("body boom")

            async def aclose(self):
                self.closes += 1
                closed.set()
                raise RuntimeError("cleanup boom")

        err_body = ErrorBody()
        calls: list[dict] = []

        async def transport(req, **kw):
            calls.append(json.loads(req["body"]))
            if len(calls) == 1:
                return err_body
            return _json_reply("pong")

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            chat = rt.session(thread_id="err")
            async with chat:
                with self.assertRaises(ValueError) as ctx:
                    await chat.ask("bad", timeout=2.0)
                self.assertIn("body boom", str(ctx.exception))
                self.assertTrue(closed.is_set())
                self.assertEqual(err_body.closes, 1)
                self.assertFalse(chat._turn_lock.locked())
                self.assertEqual(await chat.ask("next"), "pong")
                self.assertEqual(len(calls), 2)
                contents = [m.get("content") for m in calls[1]["messages"]]
                self.assertNotIn("bad", contents)
                self.assertIn("next", contents)
        finally:
            await rt.close()

        # 2) 超时：关闭外层 Body，保留 HarnessTimeoutError，不遗留锁
        timeout_closed = asyncio.Event()
        never = asyncio.Event()

        class TimeoutBody:
            def __init__(self) -> None:
                self.closes = 0

            async def __aiter__(self):
                await never.wait()
                if False:  # pragma: no cover
                    yield ""

            async def aclose(self):
                self.closes += 1
                timeout_closed.set()
                raise RuntimeError("timeout cleanup boom")

        timeout_body = TimeoutBody()

        async def timeout_transport(req, **kw):
            return timeout_body

        rt2 = build_llm_agent(config=_cfg(), transport=timeout_transport)
        await rt2.start()
        try:
            chat = rt2.session(thread_id="timeout")
            async with chat:
                with self.assertRaises(HarnessTimeoutError):
                    await asyncio.wait_for(chat.ask("slow", timeout=0.05), timeout=5.0)
                self.assertTrue(timeout_closed.is_set())
                self.assertEqual(timeout_body.closes, 1)
                self.assertFalse(chat._turn_lock.locked())
        finally:
            await rt2.close()

        # 3) 主动取消：关闭外层 Body，保留 HarnessCancelledError，不遗留锁
        cancel_closed = asyncio.Event()
        started = asyncio.Event()
        gate = asyncio.Event()

        class CancelBody:
            def __init__(self) -> None:
                self.closes = 0

            async def __aiter__(self):
                started.set()
                await gate.wait()
                if False:  # pragma: no cover
                    yield ""

            async def aclose(self):
                self.closes += 1
                cancel_closed.set()

        cancel_body = CancelBody()

        async def cancel_transport(req, **kw):
            return cancel_body

        rt3 = build_llm_agent(config=_cfg(), transport=cancel_transport)
        await rt3.start()
        try:
            chat = rt3.session(thread_id="cancel")
            async with chat:
                task = asyncio.create_task(chat.ask("blocked", timeout=30.0))
                try:
                    await asyncio.wait_for(started.wait(), timeout=5.0)
                    await chat.cancel()
                    with self.assertRaises(HarnessCancelledError):
                        await asyncio.wait_for(task, timeout=5.0)
                    self.assertTrue(cancel_closed.is_set())
                    self.assertEqual(cancel_body.closes, 1)
                    self.assertFalse(chat._turn_lock.locked())
                finally:
                    gate.set()
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
        finally:
            await rt3.close()

    async def test_aiter_raises_still_closes_outer_iterable_and_preserves_error(self) -> None:
        closed = asyncio.Event()

        class RaisingAiterBody:
            def __init__(self) -> None:
                self.closes = 0

            def __aiter__(self):
                raise ValueError("aiter boom")

            async def aclose(self):
                self.closes += 1
                closed.set()

        body = RaisingAiterBody()

        async def transport(req, **kw):
            return body

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            chat = rt.session(thread_id="aiter-raises")
            async with chat:
                with self.assertRaises(ValueError) as ctx:
                    await chat.ask("hi", timeout=2.0)
                self.assertIn("aiter boom", str(ctx.exception))
                self.assertTrue(
                    closed.is_set(),
                    "__aiter__ 抛错后未关闭外层可迭代对象",
                )
                self.assertEqual(body.closes, 1)
                self.assertFalse(chat._turn_lock.locked())
        finally:
            await rt.close()

    async def test_session_nonstream_iterable_branch_closes_outer_resource(self) -> None:
        gen_closed = asyncio.Event()
        body_closed = asyncio.Event()

        class Body:
            def __init__(self) -> None:
                self.closes = 0

            async def __aiter__(self):
                try:
                    yield _json_reply("pong")
                finally:
                    gen_closed.set()

            async def aclose(self):
                self.closes += 1
                body_closed.set()

        body = Body()

        async def transport(req, **kw):
            return "unused"

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()

        async def fake_send_nonstream(req, *, timeout=None, cancel_event=None):
            return body

        rt.send_nonstream = fake_send_nonstream
        try:
            chat = rt.session(thread_id="session-branch")
            async with chat:
                self.assertEqual(await chat.ask("hi"), "pong")
                self.assertTrue(gen_closed.is_set())
                self.assertTrue(
                    body_closed.is_set(),
                    "session._call_nonstream 分支未关闭外层可迭代对象",
                )
                self.assertEqual(body.closes, 1)
                self.assertFalse(chat._turn_lock.locked())
        finally:
            await rt.close()


if __name__ == "__main__":
    unittest.main()
