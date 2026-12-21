"""第九轮 ACP 回归测试。

- P1：取消显式关闭/上下文退出的等待者后，共享关闭任务仍 inflight，期间同 ID
  不允许恢复或接管；关闭标记覆盖到共享任务（含队列清理）真正结束。
- P2：长期运行 Runtime 不在 `_close_records` 持有已完成的关闭 Task/conn/spawned，
  终态去重信息有界且不误跳新会话的必要关闭。
"""

from __future__ import annotations

import asyncio
import gc
import os
import unittest
import weakref

from agent_harness.backends.acp import build_acp_agent
from agent_harness.backends.acp.session import AcpSessionConflictError
from agent_harness.backends.acp.transport import AcpResumeError
from tests.test_round4_acp import AcpRound4Base, _read_log, _HAS_ACP


def _events(log: str, name: str) -> list[str]:
    return [e["detail"] for e in _read_log(log) if e["event"] == name]


async def _wait_until(predicate, timeout: float = 5.0, label: str = "") -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError(f"等待条件超时: {label}")
        await asyncio.sleep(0)


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpClosingOwnershipRound9Tests(AcpRound4Base):
    async def _prepare_resumable(self, log: str, state: str, cwd: str, **extra):
        rt = build_acp_agent(config=self._cfg(
            log,
            extra={"session_timeout": 30.0, "close_timeout": 30.0, **extra},
            env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        a = rt.session(cwd=cwd)
        await a.__aenter__()
        sid = a.thread_id
        self.assertEqual(await a.ask("ok"), "echo:ok")
        await a.__aexit__(None, None, None)
        return rt, a, sid

    def _pause_close_before_rpc(self, rt, ready: asyncio.Event, gate: asyncio.Event):
        old_conn = rt.conn
        orig = old_conn.close_session
        calls: list[str] = []

        async def delayed(*args, **kwargs):
            calls.append(kwargs.get("session_id") or (args[0] if args else ""))
            ready.set()
            await gate.wait()
            return await orig(*args, **kwargs)

        old_conn.close_session = delayed
        return old_conn, orig, calls

    async def test_cancel_explicit_close_waiter_blocks_same_id_until_shared_task_done(
        self,
    ) -> None:
        log = os.path.join(self.tmp, "cancel_close_waiter.log")
        state = os.path.join(self.tmp, "cancel_close_waiter_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt, a, sid = await self._prepare_resumable(log, state, cwd)
        ready = asyncio.Event()
        gate = asyncio.Event()
        old_conn, orig, calls = self._pause_close_before_rpc(rt, ready, gate)
        close_task = None
        try:
            close_task = asyncio.create_task(a.close_native())
            await asyncio.wait_for(ready.wait(), timeout=5.0)

            close_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(close_task, timeout=5.0)

            # 共享关闭任务仍 inflight：标记必须保持，不能因等待者被取消而撤销
            self.assertIn(sid, rt._close_records)
            self.assertEqual(rt._close_records[sid].get("status"), "inflight")
            self.assertTrue(
                rt.is_session_closing(sid),
                "取消关闭等待者后关闭标记提前消失，允许同 ID 被恢复",
            )

            # 共享关闭实际完成前，同 ID 不得 load/resume 或进入
            b = rt.session(thread_id=sid, cwd=cwd)
            with self.assertRaises(
                (RuntimeError, AcpResumeError, AcpSessionConflictError)
            ):
                await asyncio.wait_for(b.__aenter__(), timeout=2.0)
            with self.assertRaises((RuntimeError, AcpResumeError)):
                await rt.load_session(cwd, sid)

            # 其他 ID 不受阻
            async with rt.session(cwd=cwd) as other:
                other_sid = other.thread_id
                self.assertNotEqual(other_sid, sid)
                self.assertFalse(rt.is_session_closing(other_sid))
                self.assertEqual(await other.ask("other-ok"), "echo:other-ok")
            self.assertEqual(self._count_close(log, sid), 0)

            # 放行共享任务：完成远端关闭与队列清理后标记才释放，且只发送一次
            gate.set()
            await _wait_until(
                lambda: not rt.is_session_closing(sid)
                and sid not in rt._close_records,
                timeout=5.0,
                label="shared close done",
            )
            await _wait_until(
                lambda: self._count_close(log, sid) == 1,
                timeout=5.0,
                label="single remote close",
            )
            self.assertEqual(self._count_close(log, sid), 1)
            self.assertEqual(calls, [sid])

            # 关闭完成后，严格 Agent 已移除旧 ID：新对象按正常流程恢复/新建
            async with rt.session(thread_id=sid, cwd=cwd) as after:
                self.assertFalse(after.resumed)
                self.assertEqual(await after.ask("fresh"), "echo:fresh")
        finally:
            gate.set()
            if close_task is not None and not close_task.done():
                close_task.cancel()
                await asyncio.gather(close_task, return_exceptions=True)
            old_conn.close_session = orig
            await rt.close()

    def _count_close(self, log: str, sid: str) -> int:
        return _events(log, "close").count(sid)

    async def test_cancel_context_exit_waiter_keeps_shared_close_marker(self) -> None:
        log = os.path.join(self.tmp, "cancel_exit_waiter.log")
        state = os.path.join(self.tmp, "cancel_exit_waiter_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log,
            extra={"session_timeout": 30.0, "close_timeout": 30.0},
            env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        ready = asyncio.Event()
        gate = asyncio.Event()
        exit_task = None
        old_conn = None
        orig = None
        try:
            a = rt.session(cwd=cwd)
            await a.__aenter__()
            sid = a.thread_id
            await a.ask("ok")
            # 强制退出上下文时执行远端 close，同时保留其他活动会话不被误关
            rt.mark_unsafe(sid)
            old_conn, orig, calls = self._pause_close_before_rpc(rt, ready, gate)
            exit_task = asyncio.create_task(a.__aexit__(None, None, None))
            await asyncio.wait_for(ready.wait(), timeout=5.0)
            exit_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(exit_task, timeout=5.0)

            self.assertTrue(
                rt.is_session_closing(sid),
                "取消上下文退出等待者后关闭标记提前消失",
            )
            self.assertIn(sid, rt._close_records)

            blocked = rt.session(thread_id=sid, cwd=cwd)
            with self.assertRaises(
                (RuntimeError, AcpResumeError, AcpSessionConflictError)
            ):
                await asyncio.wait_for(blocked.__aenter__(), timeout=2.0)

            gate.set()
            await _wait_until(
                lambda: not rt.is_session_closing(sid)
                and sid not in rt._close_records,
                timeout=5.0,
                label="shared close done after cancelled exit",
            )
            await _wait_until(
                lambda: self._count_close(log, sid) == 1,
                timeout=5.0,
                label="single close after cancel exit",
            )
            self.assertEqual(self._count_close(log, sid), 1)
            self.assertEqual(calls, [sid])
        finally:
            gate.set()
            if exit_task is not None and not exit_task.done():
                exit_task.cancel()
                await asyncio.gather(exit_task, return_exceptions=True)
            if old_conn is not None and orig is not None:
                old_conn.close_session = orig
            await rt.close()

    async def test_multiple_waiters_cancel_one_keeps_shared_close_and_single_rpc(
        self,
    ) -> None:
        log = os.path.join(self.tmp, "multi_waiter.log")
        state = os.path.join(self.tmp, "multi_waiter_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt, a, sid = await self._prepare_resumable(log, state, cwd)
        ready = asyncio.Event()
        gate = asyncio.Event()
        old_conn, orig, calls = self._pause_close_before_rpc(rt, ready, gate)
        t1 = t2 = None
        try:
            t1 = asyncio.create_task(rt.close_session(sid))
            await asyncio.wait_for(ready.wait(), timeout=5.0)
            t2 = asyncio.create_task(rt.close_session(sid))
            await asyncio.sleep(0)
            t1.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(t1, timeout=5.0)
            self.assertFalse(t2.done(), "其余等待者不应被取消或提前返回")
            self.assertTrue(rt.is_session_closing(sid))
            self.assertIn(sid, rt._close_records)
            gate.set()
            await asyncio.wait_for(t2, timeout=5.0)
            await _wait_until(lambda: not rt.is_session_closing(sid), timeout=5.0)
            self.assertEqual(self._count_close(log, sid), 1)
            self.assertEqual(calls, [sid])
        finally:
            gate.set()
            for t in (t1, t2):
                if t is not None and not t.done():
                    t.cancel()
                    await asyncio.gather(t, return_exceptions=True)
            old_conn.close_session = orig
            await rt.close()

    async def test_failed_remote_close_clears_marker_and_is_not_retried(self) -> None:
        log = os.path.join(self.tmp, "fail_close.log")
        state = os.path.join(self.tmp, "fail_close_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log,
            extra={"close_timeout": 5.0},
            env={
                "FAKE_ACP_STRICT": "1",
                "FAKE_ACP_STATE": state,
                "FAKE_ACP_CLOSE_FAIL": "1",
            },
        ))
        await rt.start()
        try:
            a = rt.session(cwd=cwd)
            await a.__aenter__()
            sid = a.thread_id
            await a.ask("ok")
            await a.__aexit__(None, None, None)
            await asyncio.wait_for(rt.close_session(sid), timeout=5.0)
            await _wait_until(
                lambda: sid not in rt._close_records and not rt.is_session_closing(sid),
                timeout=5.0,
                label="failed close settled",
            )
            self.assertEqual(self._count_close(log, sid), 1)
            # 重复关闭不自动重试已失败的尝试
            await asyncio.wait_for(rt.close_session(sid), timeout=5.0)
            self.assertEqual(self._count_close(log, sid), 1)
            self.assertFalse(rt.is_session_closing(sid))
        finally:
            await rt.close()

    async def test_close_timeout_is_bounded_clears_marker_and_not_retried(self) -> None:
        log = os.path.join(self.tmp, "timeout_close.log")
        dur = os.path.join(self.tmp, "timeout_close_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt, a, sid = await self._prepare_resumable(
            log, dur, cwd, close_timeout=0.15,
        )
        old_conn = rt.conn
        orig = old_conn.close_session
        ready = asyncio.Event()
        never = asyncio.Event()
        calls = 0

        async def stuck(*args, **kwargs):
            nonlocal calls
            calls += 1
            ready.set()
            await never.wait()

        old_conn.close_session = stuck
        task = None
        try:
            task = asyncio.create_task(a.close_native())
            await asyncio.wait_for(ready.wait(), timeout=5.0)
            loop = asyncio.get_running_loop()
            started = loop.time()
            await asyncio.wait_for(task, timeout=5.0)
            elapsed = loop.time() - started
            self.assertLess(elapsed, 3.0, f"关闭超时等待无界: {elapsed:.2f}s")
            await _wait_until(
                lambda: sid not in rt._close_records and not rt.is_session_closing(sid),
                timeout=5.0,
                label="timeout close settled",
            )
            self.assertEqual(calls, 1)
            # 超时失败已记录，不重试
            await asyncio.wait_for(rt.close_session(sid), timeout=5.0)
            self.assertEqual(calls, 1)
        finally:
            never.set()
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            old_conn.close_session = orig
            if isinstance(rt.config.get("acp"), dict):
                rt.config["acp"]["close_timeout"] = 5.0
            await rt.close()

    async def test_runtime_close_after_inactive_close_is_bounded_and_isolated(
        self,
    ) -> None:
        """退出上下文后的旧句柄显式关闭暂停时，rt.close 有界返回且不污染新连接。"""
        log = os.path.join(self.tmp, "inactive_close_runtime_close.log")
        state = os.path.join(self.tmp, "inactive_close_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt, a, sid = await self._prepare_resumable(log, state, cwd)
        ready = asyncio.Event()
        gate = asyncio.Event()
        old_conn, orig, calls = self._pause_close_before_rpc(rt, ready, gate)
        t = None
        try:
            t = asyncio.create_task(a.close_native())
            await asyncio.wait_for(ready.wait(), timeout=5.0)
            loop = asyncio.get_running_loop()
            started = loop.time()
            await asyncio.wait_for(rt.close(), timeout=5.0)
            self.assertLess(loop.time() - started, 3.0, "Runtime.close 被旧句柄关闭无限阻塞")
            await asyncio.wait_for(rt.start(), timeout=5.0)
            # 新连接上的同 ID 不被旧任务视为关闭中
            self.assertFalse(rt.is_session_closing(sid))
            gate.set()
            await _wait_until(lambda: t.done(), timeout=5.0, label="old close task done")
            # 迟到旧请求不能清除新连接的关闭标记/队列
            marker = rt.begin_session_close(sid)
            try:
                q = await rt.router.ensure(sid)
                await rt.router.push(sid, {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"text": "NEW-CONN-SENTINEL"},
                })
                await asyncio.sleep(0.05)
                self.assertIs(await rt.router.ensure(sid), q)
                self.assertTrue(rt.is_session_closing(sid))
                drained = await rt.router.drain(sid)
                self.assertTrue(
                    any(
                        isinstance(u, dict)
                        and ((u.get("content") or {}).get("text") == "NEW-CONN-SENTINEL")
                        for u in drained
                    )
                )
            finally:
                rt.end_session_close(sid, marker)
        finally:
            gate.set()
            if t is not None and not t.done():
                t.cancel()
                await asyncio.gather(t, return_exceptions=True)
            old_conn.close_session = orig
            await rt.close()


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpCloseRecordLifecycleRound9Tests(AcpRound4Base):
    async def test_many_short_sessions_do_not_retain_finished_tasks(self) -> None:
        log = os.path.join(self.tmp, "many_short.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log,
            extra={"max_sessions": 4},
            env={"FAKE_ACP_NO_RESUME": "1"},
        ))
        await rt.start()
        try:
            first_sid = ""
            for i in range(200):
                async with rt.session(cwd=cwd) as chat:
                    if i == 0:
                        first_sid = chat.thread_id
            await _wait_until(
                lambda: len(rt._close_records) == 0,
                timeout=5.0,
                label="inflight records cleared",
            )
            await asyncio.sleep(0)
            self.assertEqual(len(rt._sessions), 0)
            self.assertEqual(len(rt._session_locks), 0)
            # 仅保留有界的终态紧凑记录（绝不保留 200 个完成 Task/conn/spawned）
            self.assertEqual(len(rt._close_records), 0)
            done = getattr(rt, "_close_done", {})
            self.assertLessEqual(len(done), getattr(rt, "_close_done_max", 64))
            self.assertLess(len(done), 200)
            for rec in done.values():
                self.assertNotIn("task", rec)
                self.assertNotIn("conn", rec)
                self.assertNotIn("spawned", rec)
            # 已完成 Task 不应被 Runtime 强引用（GC 后可回收）
            gc.collect()
            self.assertEqual(self._count(log, first_sid), 1)
            # 早期被淘汰的旧 ID 再次显式关闭：不得无条件重发旧 close
            await asyncio.wait_for(rt.close_session(first_sid), timeout=5.0)
            self.assertEqual(
                self._count(log, first_sid), 1,
                "终态记录淘汰后旧 ID 再次关闭不应无条件重发远端 close",
            )
            # 新会话的必要关闭不受有限终态表影响
            async with rt.session(cwd=cwd) as fresh:
                fresh_sid = fresh.thread_id
            await _wait_until(
                lambda: self._count(log, fresh_sid) == 1,
                timeout=5.0,
                label="fresh session close",
            )
            self.assertEqual(self._count(log, fresh_sid), 1)
        finally:
            await rt.close()

    def _count(self, log: str, sid: str) -> int:
        return _events(log, "close").count(sid)

    async def test_reused_id_after_new_connection_closes_again(self) -> None:
        log = os.path.join(self.tmp, "reuse_id.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_NO_RESUME": "1", "FAKE_ACP_NEW_ID": "fixed-reuse-id"},
        ))
        await rt.start()
        try:
            async with rt.session(cwd=cwd) as a:
                self.assertEqual(a.thread_id, "fixed-reuse-id")
            await _wait_until(lambda: self._count(log, "fixed-reuse-id") == 1, timeout=5.0)
            # 同一连接内新会话复用同 ID：terminal 记录应被新生命周期清除，必须再关闭
            async with rt.session(cwd=cwd) as b:
                self.assertEqual(b.thread_id, "fixed-reuse-id")
            await _wait_until(lambda: self._count(log, "fixed-reuse-id") == 2, timeout=5.0)
            self.assertEqual(self._count(log, "fixed-reuse-id"), 2)
            # 不同连接（重启）复用 ID：新连接生命周期独立，仍会关闭
            await rt.close()
            await rt.start()
            async with rt.session(cwd=cwd) as c:
                self.assertEqual(c.thread_id, "fixed-reuse-id")
            await _wait_until(lambda: self._count(log, "fixed-reuse-id") == 3, timeout=5.0)
            self.assertEqual(self._count(log, "fixed-reuse-id"), 3)
        finally:
            await rt.close()


if __name__ == "__main__":
    unittest.main()
