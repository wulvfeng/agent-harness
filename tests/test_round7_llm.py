"""第七轮 LLM 回归测试。

- P2-4：自定义非流式异步迭代器的清理有界（超时/取消/关闭/释放不长时间占锁）；
- P1-3：最外层上下文退出后等待锁的请求不得借用/重入新上下文执行。

全部使用注入 transport（同步或异步生成器），不发起真实网络请求。
"""

from __future__ import annotations

import asyncio
import json
import unittest

from agent_harness import (
    EventType,
    HarnessCancelledError,
    HarnessTimeoutError,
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


class _BlockingNonstreamIter:
    """自定义异步迭代器：__anext__ 阻塞；aclose 通知 entered 后等待 gate。"""

    def __init__(self, *, never: asyncio.Event, started: asyncio.Event,
                 entered: asyncio.Event, gate: asyncio.Event) -> None:
        self.never = never
        self.started = started
        self.entered = entered
        self.gate = gate
        self.closes = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        self.started.set()
        await self.never.wait()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closes += 1
        self.entered.set()
        await self.gate.wait()


class LlmNonstreamBoundedCleanupRound7Tests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_cleanup_is_bounded_and_releases_lock(self) -> None:
        never = asyncio.Event()
        started = asyncio.Event()
        entered = asyncio.Event()
        gate = asyncio.Event()
        iters: list[_BlockingNonstreamIter] = []

        async def transport(req, **kw):
            it = _BlockingNonstreamIter(
                never=never, started=started, entered=entered, gate=gate,
            )
            iters.append(it)
            return it

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            chat = rt.session(thread_id="nonstream-timeout")
            await chat.__aenter__()
            task = asyncio.create_task(chat.ask("q", timeout=0.05))
            try:
                await asyncio.wait_for(entered.wait(), timeout=3.0)
                self.assertEqual(len(iters), 1)
                # 清理被 gate 阻塞：不应无限挂起（有界宽限后释放锁并失败）
                loop = asyncio.get_running_loop()
                started_at = loop.time()
                try:
                    with self.assertRaises(HarnessTimeoutError):
                        await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
                finally:
                    elapsed = loop.time() - started_at
                self.assertLess(elapsed, 2.5, f"非流式清理未在有界时间内返回: {elapsed:.2f}s")
                self.assertTrue(task.done())
                self.assertFalse(chat._turn_lock.locked(), "清理结束后会话锁仍被占用")
                self.assertEqual(iters[0].closes, 1, "迭代器被重复/未关闭")
                # 失败不写历史且下一轮仍可正常拿锁发起请求
                gate.set()
                calls: list[dict] = []

                async def recording(req, **kw):
                    calls.append(json.loads(req["body"]))
                    return _json_reply("pong")

                rt._transport = recording
                rt._transport_info = rt._inspect_transport(recording)
                self.assertEqual(await chat.ask("next"), "pong")
                self.assertEqual(len(calls), 1)
                contents = [m.get("content") for m in calls[0]["messages"]]
                self.assertNotIn("q", contents)
                self.assertIn("next", contents)
                await chat.__aexit__(None, None, None)
            finally:
                gate.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            await rt.close()

    async def test_cancel_and_release_close_bounded_without_overwriting_error(self) -> None:
        for mode in ("cancel", "release", "runtime_close"):
            with self.subTest(mode=mode):
                never = asyncio.Event()
                started = asyncio.Event()
                entered = asyncio.Event()
                gate = asyncio.Event()
                iters: list[_BlockingNonstreamIter] = []

                async def transport(req, **kw):
                    it = _BlockingNonstreamIter(
                        never=never, started=started, entered=entered, gate=gate,
                    )
                    iters.append(it)
                    return it

                rt = build_llm_agent(config=_cfg(), transport=transport)
                await rt.start()
                try:
                    chat = rt.session(thread_id=f"nonstream-{mode}")
                    await chat.__aenter__()
                    task = asyncio.create_task(chat.ask("q", timeout=30.0))
                    try:
                        await asyncio.wait_for(started.wait(), timeout=3.0)
                        loop = asyncio.get_running_loop()
                        started_at = loop.time()
                        if mode == "cancel":
                            await chat.cancel()
                        elif mode == "release":
                            self.assertTrue(rt.release_session(chat.thread_id))
                        else:
                            await rt.close()
                        # 清理被 gate 阻塞，但有界后任务应以取消/失效失败而非挂起
                        with self.assertRaises(
                            (HarnessCancelledError, RuntimeError)
                        ):
                            await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
                        elapsed = loop.time() - started_at
                        self.assertLess(
                            elapsed, 2.5,
                            f"{mode} 非流式清理未在有界时间内返回: {elapsed:.2f}s",
                        )
                        self.assertTrue(task.done())
                        self.assertEqual(
                            iters[0].closes, 1,
                            f"{mode} 迭代器被重复/未关闭",
                        )
                        self.assertTrue(entered.is_set())
                        if mode != "runtime_close":
                            self.assertFalse(chat._turn_lock.locked())
                    finally:
                        gate.set()
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                        try:
                            await chat.__aexit__(None, None, None)
                        except Exception:  # noqa: BLE001
                            pass
                finally:
                    gate.set()
                    await rt.close()

    async def test_normal_completion_and_outer_task_cancel_close_once(self) -> None:
        # 1) 正常结束：返回拼接文本，关闭一次
        class SimpleIter:
            def __init__(self, items: list[str]) -> None:
                self._items = list(items)
                self._idx = 0
                self.closes = 0

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._idx >= len(self._items):
                    raise StopAsyncIteration
                item = self._items[self._idx]
                self._idx += 1
                return item

            async def aclose(self):
                self.closes += 1

        iters: list[SimpleIter] = []

        async def normal_transport(req, **kw):
            it = SimpleIter([_json_reply("pong")])
            iters.append(it)
            return it

        rt = build_llm_agent(config=_cfg(), transport=normal_transport)
        await rt.start()
        try:
            chat = rt.session(thread_id="normal")
            async with chat:
                self.assertEqual(await chat.ask("hi"), "pong")
            self.assertEqual(len(iters), 1)
            self.assertEqual(iters[0].closes, 1)
        finally:
            await rt.close()

        # 2) 外层任务取消：取消传递到迭代器，清理有界，关闭一次且原取消不被覆盖
        never = asyncio.Event()
        started = asyncio.Event()
        entered = asyncio.Event()
        gate = asyncio.Event()
        cancel_iters: list[_BlockingNonstreamIter] = []

        async def blocking_transport(req, **kw):
            it = _BlockingNonstreamIter(
                never=never, started=started, entered=entered, gate=gate,
            )
            cancel_iters.append(it)
            return it

        rt2 = build_llm_agent(config=_cfg(), transport=blocking_transport)
        await rt2.start()
        try:
            chat = rt2.session(thread_id="outer-cancel")
            async with chat:
                task = asyncio.create_task(chat.ask("q", timeout=30.0))
                try:
                    await asyncio.wait_for(started.wait(), timeout=3.0)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(task, timeout=3.0)
                    self.assertEqual(len(cancel_iters), 1)
                    self.assertEqual(cancel_iters[0].closes, 1)
                    self.assertFalse(chat._turn_lock.locked())
                finally:
                    gate.set()
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
        finally:
            gate.set()
            await rt2.close()


class LlmOuterExitQueuedRound7Tests(unittest.IsolatedAsyncioTestCase):
    async def test_queued_requests_do_not_run_after_outer_context_exit(self) -> None:
        calls: list[dict] = []

        async def transport(req, *, cancel_event=None, timeout=None):
            body = json.loads(req["body"])
            calls.append(body)
            if body.get("stream"):
                async def gen():
                    for line in _stream_lines("first"):
                        yield line
                return gen()
            return _json_reply("pong")

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            chat = rt.session(thread_id="outer-exit")
            await chat.__aenter__()
            it = chat.stream("first")
            first = await asyncio.wait_for(anext(it), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)
            self.assertEqual(first.data["text"], "first")

            async def run_ask():
                return await chat.ask("queued")

            async def run_stream():
                return [ev async for ev in chat.stream("queued")]

            async def run_events():
                return [ev async for ev in chat.stream_events("queued")]

            tasks = [
                asyncio.create_task(run_ask()),
                asyncio.create_task(run_stream()),
                asyncio.create_task(run_events()),
            ]
            try:
                await _wait_lock_waiters(chat._turn_lock, 3)
                await chat.__aexit__(None, None, None)
                await asyncio.wait_for(it.aclose(), timeout=2.0)
                results = await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=2.0,
                )
                for res in results:
                    self.assertIsInstance(
                        res, (HarnessCancelledError, RuntimeError),
                        f"上下文退出后旧等待请求仍执行: {res!r}",
                    )
                self.assertEqual(len(calls), 1, f"退出后发出了新 transport 调用: {calls}")
            finally:
                await chat.__aexit__(None, None, None)
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await rt.close()

    async def test_immediate_reenter_isolated_from_old_waiters_and_completed_turn(self) -> None:
        calls: list[dict] = []

        async def transport(req, *, cancel_event=None, timeout=None):
            body = json.loads(req["body"])
            calls.append(body)
            if body.get("stream"):
                async def gen():
                    for line in _stream_lines("first"):
                        yield line
                return gen()
            return _json_reply("pong")

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            chat = rt.session(thread_id="reenter")
            await chat.__aenter__()
            it = chat.stream("first")
            first = await asyncio.wait_for(anext(it), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)
            queued = asyncio.create_task(chat.ask("queued-old"))
            try:
                await _wait_lock_waiters(chat._turn_lock, 1)
                await chat.__aexit__(None, None, None)
                await chat.__aenter__()
                await asyncio.wait_for(it.aclose(), timeout=2.0)
                with self.assertRaises((HarnessCancelledError, RuntimeError)):
                    await asyncio.wait_for(queued, timeout=2.0)
                self.assertEqual(len(calls), 1)
                self.assertEqual(await chat.ask("fresh"), "pong")
                self.assertEqual(len(calls), 2)
                contents = [m.get("content") for m in calls[1]["messages"]]
                self.assertIn("fresh", contents)
                self.assertNotIn("queued-old", contents)
            finally:
                await chat.__aexit__(None, None, None)
                if not queued.done():
                    queued.cancel()
                    await asyncio.gather(queued, return_exceptions=True)
        finally:
            await rt.close()


if __name__ == "__main__":
    unittest.main()
