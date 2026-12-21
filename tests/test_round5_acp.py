"""第五轮 ACP 回归测试（P1-1 旧句柄跨进程复活 / P1-2 重复进入）。

全部使用假 ACP 子进程与临时文件，不发起真实网络请求。
"""

from __future__ import annotations

import asyncio
import os
import unittest

from agent_harness import HarnessError, HarnessTurnFailedError
from agent_harness.backends.acp import build_acp_agent
from tests.test_round4_acp import AcpRound4Base, _read_log, _HAS_ACP


async def _consume_stream(chat, prompt: str, **kwargs):
    return [ev async for ev in chat.stream(prompt, **kwargs)]


async def _consume_stream_events(chat, prompt: str, **kwargs):
    return [ev async for ev in chat.stream_events(prompt, **kwargs)]


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpHandleGenerationRound5Tests(AcpRound4Base):
    async def test_old_handle_invalid_across_close_restart_and_new_session_resumes(self) -> None:
        log = os.path.join(self.tmp, "gen_restart.log")
        state = os.path.join(self.tmp, "gen_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        try:
            old = rt.session(cwd=cwd)
            await old.__aenter__()
            sid = old.thread_id
            self.assertEqual(await old.ask("hi"), "echo:hi")
            # 在上下文中关闭并重启 Runtime（同一实例，新子进程/新连接）
            await rt.close()
            await rt.start()

            for label, call in (
                ("ask", lambda: old.ask("stale-ask")),
                ("stream", lambda: _consume_stream(old, "stale-stream")),
                ("stream_events", lambda: _consume_stream_events(old, "stale-events")),
            ):
                with self.subTest(method=label):
                    with self.assertRaises(RuntimeError):
                        await call()
            with self.assertRaises(RuntimeError):
                await old.cancel()
            with self.assertRaises(RuntimeError):
                await old.close_native()

            # 新对象按正常 load/resume 恢复同一个远端 ID
            async with rt.session(thread_id=sid, cwd=cwd) as fresh:
                self.assertTrue(fresh.resumed, fresh.resume_reason)
                self.assertEqual(fresh.thread_id, sid)
                self.assertEqual(await fresh.ask("fresh"), "echo:fresh")
                # 旧对象延迟退出不得清掉新连接的缓存、队列或锁
                await old.__aexit__(None, None, None)
                self.assertIs(rt._sessions.get(sid), fresh)
                self.assertEqual(await fresh.ask("fresh2"), "echo:fresh2")

            logs = _read_log(log)
            prompts = [e["detail"] for e in logs if e["event"] == "prompt"]
            self.assertNotIn("stale-ask", prompts)
            self.assertNotIn("stale-stream", prompts)
            self.assertNotIn("stale-events", prompts)
            self.assertNotIn("cancel", [e["event"] for e in logs])
            self.assertEqual(prompts, ["hi", "fresh", "fresh2"])
        finally:
            await rt.close()

    async def test_old_queued_request_and_delayed_exit_do_not_touch_new_runtime(self) -> None:
        log = os.path.join(self.tmp, "gen_queued.log")
        state = os.path.join(self.tmp, "gen_queued_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        try:
            old = rt.session(cwd=cwd)
            await old.__aenter__()
            sid = old.thread_id

            first_events: list = []

            async def consume_first() -> None:
                async for ev in old.stream("stubborn"):
                    first_events.append(ev)

            t1 = asyncio.create_task(consume_first())
            await self._wait_log(
                log,
                lambda es: any(
                    e["event"] == "prompt" and e["detail"] == "stubborn" for e in es
                ),
            )
            t2 = asyncio.create_task(old.ask("queued-before-close"))
            await asyncio.sleep(0.05)

            await rt.close()
            await rt.start()

            async with rt.session(thread_id=sid, cwd=cwd) as fresh:
                self.assertTrue(fresh.resumed, fresh.resume_reason)
                self.assertEqual(await fresh.ask("fresh"), "echo:fresh")
                await old.__aexit__(None, None, None)
                self.assertIs(rt._sessions.get(sid), fresh)
                self.assertEqual(await fresh.ask("fresh2"), "echo:fresh2")

            for task in (t1, t2):
                with self.assertRaises((HarnessError, RuntimeError, asyncio.CancelledError)):
                    await asyncio.wait_for(task, timeout=2.0)

            logs = _read_log(log)
            prompts = [e["detail"] for e in logs if e["event"] == "prompt"]
            self.assertNotIn("queued-before-close", prompts)
            self.assertNotIn("cancel", [e["event"] for e in logs])
            self.assertEqual(prompts, ["stubborn", "fresh", "fresh2"])
        finally:
            await rt.close()


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpDuplicateEnterRound5Tests(AcpRound4Base):
    async def test_duplicate_enter_rejected_without_mutating_outer_resumable(self) -> None:
        log = os.path.join(self.tmp, "dup_resume.log")
        rt = build_acp_agent(config=self._cfg(log))
        await rt.start()
        try:
            outer = rt.session(cwd=".")
            await outer.__aenter__()
            sid = outer.thread_id
            same = rt.session(thread_id=sid, cwd=".")
            self.assertIs(same, outer)
            with self.assertRaises(RuntimeError):
                await same.__aenter__()
            self.assertTrue(outer._entered)
            self.assertEqual(outer.thread_id, sid)
            self.assertEqual(await outer.ask("ok"), "echo:ok")

            other_cwd = os.path.join(self.tmp, "other-cwd")
            os.makedirs(other_cwd, exist_ok=True)
            with self.assertRaises((RuntimeError, ValueError)):
                rt.session(thread_id=sid, cwd=other_cwd)
            self.assertEqual(outer.thread_id, sid)
            await outer.__aexit__(None, None, None)
            self.assertFalse(outer._entered)

            logs = _read_log(log)
            self.assertEqual([e["event"] for e in logs].count("new"), 1)
            self.assertNotIn("load", [e["event"] for e in logs])
        finally:
            await rt.close()

    async def test_duplicate_enter_rejected_without_mutating_outer_no_resume(self) -> None:
        log = os.path.join(self.tmp, "dup_noresume.log")
        rt = build_acp_agent(config=self._cfg(log, env={"FAKE_ACP_NO_RESUME": "1"}))
        await rt.start()
        try:
            outer = rt.session(cwd=".")
            await outer.__aenter__()
            sid = outer.thread_id
            same = rt.session(thread_id=sid, cwd=".")
            self.assertIs(same, outer)
            with self.assertRaises(RuntimeError):
                await same.__aenter__()
            self.assertTrue(outer._entered)
            self.assertEqual(outer.thread_id, sid)
            self.assertEqual(await outer.ask("ok"), "echo:ok")
            await outer.__aexit__(None, None, None)

            logs = _read_log(log)
            self.assertEqual([e["event"] for e in logs].count("new"), 1)
            self.assertEqual(
                [e["detail"] for e in logs if e["event"] == "close"], [sid],
            )
        finally:
            await rt.close()

    async def test_parallel_enter_exit_does_not_corrupt_session(self) -> None:
        log = os.path.join(self.tmp, "dup_parallel.log")
        rt = build_acp_agent(config=self._cfg(log))
        await rt.start()
        try:
            session = rt.session(cwd=".")
            entered = asyncio.Event()

            async def first() -> str:
                async with session:
                    entered.set()
                    await asyncio.sleep(0.15)
                    return await session.ask("first")

            t1 = asyncio.create_task(first())
            await asyncio.wait_for(entered.wait(), timeout=2.0)

            async def second() -> str:
                async with session:
                    return await session.ask("second")

            with self.assertRaises(RuntimeError):
                await second()
            self.assertTrue(session._entered)
            self.assertEqual(await asyncio.wait_for(t1, timeout=3.0), "echo:first")
            self.assertFalse(session._entered)

            # 退出后同一句柄仍可按正常流程重新进入并恢复
            async with session:
                self.assertEqual(await session.ask("again"), "echo:again")

            prompts = [
                e["detail"] for e in _read_log(log) if e["event"] == "prompt"
            ]
            self.assertEqual(prompts, ["first", "again"])
        finally:
            await rt.close()

    async def test_duplicate_new_session_id_rejected_without_overwriting_active(self) -> None:
        log = os.path.join(self.tmp, "dup_id.log")
        rt = build_acp_agent(config=self._cfg(log, env={"FAKE_ACP_NEW_ID": "same-id"}))
        await rt.start()
        try:
            first = rt.session(cwd=".")
            await first.__aenter__()
            self.assertEqual(first.thread_id, "same-id")
            second = rt.session(cwd=".")
            self.assertIsNot(second, first)
            with self.assertRaises((RuntimeError, HarnessTurnFailedError)):
                await second.__aenter__()
            self.assertFalse(second._entered)
            # 原对象与缓存未被覆盖，仍可正常使用
            self.assertIs(rt._sessions.get("same-id"), first)
            self.assertNotIn(second, rt._sessions.values())
            self.assertEqual(await first.ask("a1"), "echo:a1")
            await first.__aexit__(None, None, None)

            logs = _read_log(log)
            events = [e["event"] for e in logs]
            self.assertEqual(events.count("new"), 2)
            self.assertNotIn("close", events)
            self.assertEqual(
                [e["detail"] for e in logs if e["event"] == "prompt"], ["a1"],
            )
        finally:
            await rt.close()


if __name__ == "__main__":
    unittest.main()
