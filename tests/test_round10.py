"""第十轮：关闭发生在进入期间，或同步资源返回之前。"""
import asyncio
import os
import threading
import unittest

from agent_harness import HarnessCancelledError, HarnessTimeoutError
from agent_harness.backends.acp.transport import AcpResumeError
from agent_harness.backends.llm import build_llm_agent
from tests.test_round4_acp import AcpRound4Base, _HAS_ACP, _read_log
from tests.test_round9_llm import _cfg


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class EnterCloseTests(AcpRound4Base):
    async def exercise(self, method, direct=False):
        log = os.path.join(self.tmp, "events.log")
        rt, _ = await self._runtime(log, env={"FAKE_ACP_STRICT": "1"})
        chat = rt.session(cwd=self.tmp)
        if method != "new_session":
            async with chat:
                sid = chat.thread_id
        ready, gate = asyncio.Event(), asyncio.Event()
        rpc = getattr(rt.conn, method)

        async def delayed(*args, **kwargs):
            result = await rpc(*args, **kwargs)
            ready.set()
            await gate.wait()
            return result

        setattr(rt.conn, method, delayed)

        async def enter():
            if direct:
                return await getattr(rt, method)(self.tmp, sid)
            async with chat:
                return await chat.ask("must not run", timeout=2)

        task = asyncio.create_task(enter())
        try:
            await asyncio.wait_for(ready.wait(), 4)
            if direct:
                await rt.close_session(sid)
            else:
                await chat.close_native()
        finally:
            gate.set()
            result, = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
        self.assertIsInstance(result, RuntimeError if method == "new_session" else AcpResumeError)
        self.assertFalse(rt._recoveries)
        events = [e["event"] for e in _read_log(log)]
        self.assertNotIn("prompt", events)
        self.assertEqual(events.count("close"), 1)
        self.assertFalse(rt._active_contexts)

    async def test_cancelled_load_releases_guard(self):
        log = os.path.join(self.tmp, "cancel.log")
        rt, _ = await self._runtime(log)
        ready = asyncio.Event()
        original = rt.conn.load_session

        async def wait_for_cancel(**kwargs):
            ready.set()
            await asyncio.Event().wait()

        rt.conn.load_session = wait_for_cancel
        task = asyncio.create_task(rt.load_session(self.tmp, "pending"))
        try:
            await asyncio.wait_for(ready.wait(), 3)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            rt.conn.load_session = original
        self.assertTrue(task.cancelled())
        self.assertFalse(rt._recoveries)
        self.assertEqual(await rt.load_session(self.tmp, "pending"), "ok")

    async def test_close_during_new(self):
        await self.exercise("new_session")

    async def test_close_during_reentry(self):
        await self.exercise("load_session")

    async def test_runtime_close_during_load(self):
        await self.exercise("load_session", True)

    async def test_runtime_close_during_resume(self):
        await self.exercise("resume_session", True)


class LateSyncResourceTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, stage, api, cancel):
        ready, gate, closed = (threading.Event() for _ in range(3))
        calls = []

        class Inner:
            def __next__(self):
                calls.append("next")
                raise StopIteration

            def __iter__(self):
                return self

            def close(self):
                calls.append("inner")

        class Body:
            def __iter__(self):
                ready.set()
                gate.wait(4)
                return Inner()

            def close(self):
                calls.append("body")
                closed.set()

        def transport(req, **kwargs):
            if stage == "factory":
                ready.set()
                gate.wait(4)
            return Body()

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        self.addAsyncCleanup(rt.close)
        async with rt.session() as chat:
            async def request():
                result = getattr(chat, api)("test", timeout=2 if cancel else .2)
                if api == "ask":
                    return await result
                return [e async for e in result]

            task = asyncio.create_task(request())
            try:
                self.assertTrue(await asyncio.to_thread(ready.wait, 1))
                if cancel == "chat":
                    await chat.cancel()
                elif cancel == "task":
                    task.cancel()
                error = {"chat": HarnessCancelledError, "task": asyncio.CancelledError,
                         None: HarnessTimeoutError}[cancel]
                with self.assertRaises(error):
                    await asyncio.wait_for(task, 2)
                self.assertFalse(chat._turn_lock.locked())
            finally:
                gate.set()
            self.assertTrue(await asyncio.to_thread(closed.wait, 1))
            self.assertEqual(calls, ["body"] if stage == "factory" else ["inner", "body"])

    async def test_abandoned_result(self):
        for api, cancel in [("ask", None), ("stream", "chat"), ("stream_events", "task")]:
            for stage in ("factory", "iter"):
                with self.subTest(api=api, stage=stage):
                    await self.exercise(stage, api, cancel)
