"""第六轮 ACP 回归测试（P1-1 / P1-2 / P1-3 / P2-4）。

全部使用假 ACP 子进程与临时文件，不发起真实网络请求。
"""

from __future__ import annotations

import asyncio
import os
import unittest

from agent_harness import (
    EventType,
    HarnessCancelledError,
)
from agent_harness.backends.acp import build_acp_agent
from agent_harness.backends.acp.transport import AcpResumeError
from tests.test_round4_acp import AcpRound4Base, _read_log, _HAS_ACP


async def _wait_lock_waiters(lock, count: int, timeout: float = 2.0) -> None:
    """不依赖固定 sleep：轮询 asyncio.Lock 的等待者数量直到达到预期。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while len(getattr(lock, "_waiters", None) or []) < count:
        if loop.time() >= deadline:
            raise AssertionError(
                f"等待锁的任务未就绪: want>={count}, got={len(getattr(lock, '_waiters', None) or [])}"
            )
        await asyncio.sleep(0)


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpWrapperOwnershipRound6Tests(AcpRound4Base):
    def _strict_cfg(self, log: str, state: str, **extra) -> dict:
        return self._cfg(
            log,
            extra=extra or None,
            env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        )

    async def test_old_exited_wrapper_cannot_drop_queue_or_close_transferred_session(self) -> None:
        log = os.path.join(self.tmp, "own.log")
        state = os.path.join(self.tmp, "own_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._strict_cfg(log, state))
        await rt.start()
        self.addAsyncCleanup(rt.close)
        try:
            old = rt.session(cwd=cwd)
            await old.__aenter__()
            sid = old.thread_id
            self.assertEqual(await old.ask("one"), "echo:one")
            await old.__aexit__(None, None, None)

            holder = rt.session(thread_id=sid, cwd=cwd)
            await holder.__aenter__()
            self.assertTrue(holder.resumed, holder.resume_reason)
            q = await rt.router.ensure(sid)
            lock = rt.session_lock(sid)

            # 旧对象（已退出、未重入）直接 cancel / close_native 不得影响当前持有者
            with self.assertRaises(RuntimeError):
                await old.cancel()
            with self.assertRaises(RuntimeError):
                await old.close_native()
            self.assertFalse(holder._native_closed)
            logs = _read_log(log)
            self.assertNotIn("cancel", [e["event"] for e in logs])
            self.assertNotIn("close", [e["event"] for e in logs])

            # 新持有者与队列/锁正常
            self.assertEqual(await holder.ask("two"), "echo:two")
            self.assertIs(await rt.router.ensure(sid), q)
            self.assertIs(rt.session_lock(sid), lock)

            # 合法重入旧包装对象（稳定性契约允许），两对象同时 entered
            await old.__aenter__()
            self.assertTrue(old._entered and holder._entered)
            self.assertTrue(old.resumed)
            self.assertEqual(await old.ask("three"), "echo:three")

            # 退出旧对象不得删除新对象队列/锁/缓存
            await old.__aexit__(None, None, None)
            self.assertTrue(holder._entered)
            self.assertIs(await rt.router.ensure(sid), q)
            self.assertIs(rt.session_lock(sid), lock)
            self.assertIs(rt._sessions.get(sid), holder)
            self.assertEqual(await holder.ask("four"), "echo:four")

            # 旧对象再次退出后仍不得 cancel/close 当前持有者
            with self.assertRaises(RuntimeError):
                await old.cancel()
            with self.assertRaises(RuntimeError):
                await old.close_native()
            self.assertFalse(holder._native_closed)
            self.assertEqual(await holder.ask("five"), "echo:five")

            # 最后一个持有者退出后资源才清理
            await holder.__aexit__(None, None, None)
            self.assertNotIn(sid, rt._session_locks)
            self.assertIsNot(await rt.router.ensure(sid), q)

            logs = _read_log(log)
            prompts = [e["detail"] for e in logs if e["event"] == "prompt"]
            self.assertEqual(prompts, ["one", "two", "three", "four", "five"])
            self.assertNotIn("cancel", [e["event"] for e in logs])
            self.assertNotIn("close", [e["event"] for e in logs])
        finally:
            await rt.close()

    async def test_failed_reenter_cleanup_does_not_delete_other_holder_resources(self) -> None:
        log = os.path.join(self.tmp, "failclean.log")
        state = os.path.join(self.tmp, "failclean_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._strict_cfg(log, state))
        await rt.start()
        self.addAsyncCleanup(rt.close)
        try:
            old = rt.session(cwd=cwd)
            await old.__aenter__()
            sid = old.thread_id
            await old.__aexit__(None, None, None)

            holder = rt.session(thread_id=sid, cwd=cwd)
            await holder.__aenter__()
            self.assertTrue(holder.resumed)
            q = await rt.router.ensure(sid)
            lock = rt.session_lock(sid)

            original_load = rt.load_session

            async def failing_load(cwd_arg, session_id):
                raise AcpResumeError("auth", "forced auth failure")

            rt.load_session = failing_load
            try:
                with self.assertRaises(AcpResumeError):
                    await old.__aenter__()
            finally:
                rt.load_session = original_load
            self.assertFalse(old._entered)
            self.assertIs(await rt.router.ensure(sid), q)
            self.assertIs(rt.session_lock(sid), lock)
            self.assertIs(rt._sessions.get(sid), holder)
            self.assertEqual(await holder.ask("still"), "echo:still")
        finally:
            await rt.close()


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpCancelRestartRound6Tests(AcpRound4Base):
    async def test_old_cancel_cleanup_across_restart_preserves_new_sentinel(self) -> None:
        log = os.path.join(self.tmp, "cancel_restart.log")
        state = os.path.join(self.tmp, "cancel_restart_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        cfg = self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        )
        rt = build_acp_agent(config=cfg)
        await rt.start()
        self.addAsyncCleanup(rt.close)
        try:
            old = rt.session(cwd=cwd)
            await old.__aenter__()
            sid = old.thread_id
            it = old.stream("slow")
            first = await asyncio.wait_for(anext(it), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)

            original = old._send_cancel_once
            entered = asyncio.Event()
            release = asyncio.Event()

            async def paused(session_id, *args, **kwargs):
                entered.set()
                await release.wait()
                return await original(session_id, *args, **kwargs)

            old._send_cancel_once = paused
            close_task = asyncio.create_task(it.aclose())
            try:
                await asyncio.wait_for(entered.wait(), timeout=2.0)
                await rt.close()
                await rt.start()

                q = await rt.router.ensure(sid)
                sentinel = {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"text": "SENTINEL-NEW-CONN"},
                }
                await rt.router.push(sid, sentinel)
                self.assertFalse(rt.is_unsafe(sid))
                self.assertIs(await rt.router.ensure(sid), q)

                release.set()
                await asyncio.wait_for(close_task, timeout=2.0)

                self.assertFalse(
                    rt.is_unsafe(sid),
                    "旧请求取消清理污染了新连接的隔离标记",
                )
                drained = await rt.router.drain(sid)
                self.assertTrue(
                    any(
                        ((u.get("content") or {}).get("text") == "SENTINEL-NEW-CONN")
                        for u in drained
                        if isinstance(u, dict)
                    ),
                    f"旧请求取消清理清空了新连接哨兵: {drained}",
                )
                # 新连接新会话继续可用
                async with rt.session(cwd=cwd) as fresh:
                    self.assertEqual(await fresh.ask("ok"), "echo:ok")
            finally:
                release.set()
                if not close_task.done():
                    close_task.cancel()
                    await asyncio.gather(close_task, return_exceptions=True)
                await old.__aexit__(None, None, None)
        finally:
            await rt.close()

    async def test_same_generation_cancel_still_marks_unsafe(self) -> None:
        log = os.path.join(self.tmp, "samegen.log")
        rt = build_acp_agent(config=self._cfg(log))
        await rt.start()
        self.addAsyncCleanup(rt.close)
        try:
            old = rt.session(cwd=".")
            await old.__aenter__()
            sid = old.thread_id
            it = old.stream("slow")
            await asyncio.wait_for(anext(it), timeout=2.0)
            await asyncio.wait_for(it.aclose(), timeout=2.0)
            self.assertTrue(rt.is_unsafe(sid))
            await old.__aexit__(None, None, None)
        finally:
            await rt.close()


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpContextExitRound6Tests(AcpRound4Base):
    async def test_queued_waiters_invalidated_on_context_exit_and_reentry(self) -> None:
        log = os.path.join(self.tmp, "ctxexit.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(log, env={"FAKE_ACP_STRICT": "1"}))
        await rt.start()
        self.addAsyncCleanup(rt.close)
        try:
            chat = rt.session(cwd=cwd)
            await chat.__aenter__()
            sid = chat.thread_id

            it = chat.stream_events("partial")
            first = await asyncio.wait_for(anext(it), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)
            lock = rt.session_lock(sid)
            self.assertTrue(lock.locked())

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
                await _wait_lock_waiters(lock, 3)

                # 退出最外层上下文，立即重进同一对象
                await chat.__aexit__(None, None, None)
                await chat.__aenter__()
                self.assertTrue(chat._entered)

                # 已完成远端 prompt 的旧流仍可交付后续缓冲事件与终态
                rest = [ev async for ev in it]
                self.assertEqual(rest[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(rest[-1].data["text"], "echo:partial")

                results = await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=2.0,
                )
                for res in results:
                    self.assertIsInstance(
                        res, (HarnessCancelledError, RuntimeError),
                        f"旧等待请求未被撤销: {res!r}",
                    )

                # 新上下文可正常发起请求
                self.assertEqual(await chat.ask("newturn"), "echo:newturn")
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await chat.__aexit__(None, None, None)

            logs = _read_log(log)
            prompts = [e["detail"] for e in logs if e["event"] == "prompt"]
            self.assertEqual(prompts, ["partial", "newturn"])
            self.assertFalse(any(p.startswith("queued-") for p in prompts))
        finally:
            await rt.close()


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpRuntimeCloseCleanupRound6Tests(AcpRound4Base):
    async def test_close_performs_remote_cleanup_for_required_policies(self) -> None:
        # 1) 不安全（可恢复 Agent）：必须远端 close
        log = os.path.join(self.tmp, "close_unsafe.log")
        state = os.path.join(self.tmp, "close_unsafe_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        chat = rt.session(cwd=cwd)
        await chat.__aenter__()
        sid = chat.thread_id
        rt.mark_unsafe(sid)
        await rt.close()
        await chat.__aexit__(None, None, None)
        logs = _read_log(log)
        self.assertIn(
            ("close", sid),
            [(e["event"], e["detail"]) for e in logs],
            f"不安全会话关闭时未执行远端 close: {logs}",
        )

        # 2) 显式 close 策略（可恢复 Agent）
        log = os.path.join(self.tmp, "close_policy.log")
        state = os.path.join(self.tmp, "close_policy_state.json")
        rt = build_acp_agent(config=self._cfg(
            log,
            extra={"session_close_policy": "close"},
            env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        chat = rt.session(cwd=cwd)
        await chat.__aenter__()
        sid = chat.thread_id
        await rt.close()
        await chat.__aexit__(None, None, None)
        logs = _read_log(log)
        self.assertIn(("close", sid), [(e["event"], e["detail"]) for e in logs])

        # 3) 不可恢复 Agent
        log = os.path.join(self.tmp, "close_noresume.log")
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_NO_RESUME": "1"},
        ))
        await rt.start()
        chat = rt.session(cwd=cwd)
        await chat.__aenter__()
        sid = chat.thread_id
        await rt.close()
        await chat.__aexit__(None, None, None)
        logs = _read_log(log)
        self.assertIn(("close", sid), [(e["event"], e["detail"]) for e in logs])

    async def test_close_preserves_safe_resumable_and_restart_can_load(self) -> None:
        log = os.path.join(self.tmp, "close_safe.log")
        state = os.path.join(self.tmp, "close_safe_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        cfg = self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        )
        rt = build_acp_agent(config=cfg)
        await rt.start()
        chat = rt.session(cwd=cwd)
        await chat.__aenter__()
        sid = chat.thread_id
        await rt.close()
        await chat.__aexit__(None, None, None)
        logs = _read_log(log)
        self.assertNotIn("close", [e["event"] for e in logs], "误关可恢复安全会话")

        rt2 = build_acp_agent(config=cfg)
        await rt2.start()
        self.addAsyncCleanup(rt2.close)
        try:
            async with rt2.session(thread_id=sid, cwd=cwd) as resumed:
                self.assertTrue(resumed.resumed, resumed.resume_reason)
                self.assertEqual(await resumed.ask("again"), "echo:again")
        finally:
            await rt2.close()

    async def test_close_remote_failure_is_bounded_and_idempotent(self) -> None:
        log = os.path.join(self.tmp, "close_fail.log")
        state = os.path.join(self.tmp, "close_fail_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log,
            env={
                "FAKE_ACP_STRICT": "1",
                "FAKE_ACP_STATE": state,
                "FAKE_ACP_CLOSE_FAIL": "1",
            },
        ))
        await rt.start()
        chat = rt.session(cwd=cwd)
        await chat.__aenter__()
        sid = chat.thread_id
        rt.mark_unsafe(sid)
        await asyncio.wait_for(rt.close(), timeout=5.0)
        logs = _read_log(log)
        close_attempts = [
            e for e in logs if e["event"] == "close" and e["detail"] == sid
        ]
        self.assertGreaterEqual(len(close_attempts), 1)
        self.assertIsNone(rt._spawned)
        self.assertFalse(rt._started)
        await rt.close()  # 幂等
        logs2 = _read_log(log)
        self.assertEqual(
            len([e for e in logs2 if e["event"] == "close" and e["detail"] == sid]),
            len(close_attempts),
        )
        await chat.__aexit__(None, None, None)


if __name__ == "__main__":
    unittest.main()
