"""第七轮 ACP 回归测试。

- P1-1：关停期间禁止新业务对象，且旧本地句柄绝不能跨重启复活；
- P1-2：切换原生 sessionId 时正确初始化新 ID 状态、不迁移旧轮次持有的锁；
- P2-3：最后持有者退出清理不依赖退出顺序与缓存归属，共享会话显式关闭语义；
- P1-3：最外层上下文退出后等待锁的请求不得借用/重入新上下文执行。

全部使用假 ACP 子进程与独立临时目录，不发起真实网络请求。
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
from agent_harness.backends.acp.session import AcpSessionConflictError
from tests.test_round4_acp import AcpRound4Base, _read_log, _HAS_ACP


def _events(log: str, name: str) -> list[str]:
    return [e["detail"] for e in _read_log(log) if e["event"] == name]


async def _wait_condition(predicate, timeout: float = 2.0, label: str = "") -> None:
    """不依赖固定延时：轮询条件直到满足（仅让出事件循环）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError(f"等待条件超时: {label}")
        await asyncio.sleep(0)


async def _wait_lock_waiters(lock, count: int, timeout: float = 2.0) -> None:
    await _wait_condition(
        lambda: len(getattr(lock, "_waiters", None) or []) >= count,
        timeout=timeout,
        label=f"lock waiters >= {count}",
    )


class _PausedCloseSession:
    """包装 runtime.close_session：通知已进入并等待放行后再调用原方法。"""

    def __init__(self, rt) -> None:
        self.rt = rt
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.calls: list[str] = []
        self._orig = rt.close_session

    async def __call__(self, session_id: str) -> None:
        self.calls.append(session_id)
        self.entered.set()
        await self.release.wait()
        await self._orig(session_id)


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpClosingGateRound7Tests(AcpRound4Base):
    async def test_closing_rejects_new_session_and_stale_handle_after_restart(self) -> None:
        log = os.path.join(self.tmp, "closing_gate.log")
        state = os.path.join(self.tmp, "closing_gate_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        try:
            active = rt.session(cwd=cwd)
            await active.__aenter__()
            sid = active.thread_id
            rt.mark_unsafe(sid)
            # 关停前获取但未进入的本地句柄：关停/重启后必须永久失效
            pre = rt.session(cwd=cwd)

            paused = _PausedCloseSession(rt)
            rt.close_session = paused
            close_task = asyncio.create_task(rt.close())
            try:
                await asyncio.wait_for(paused.entered.wait(), timeout=3.0)

                # 关停窗口：任何新业务对象创建都必须被拒绝
                with self.assertRaises(RuntimeError):
                    rt.session(cwd=cwd)
                with self.assertRaises((RuntimeError, AcpSessionConflictError)):
                    await asyncio.wait_for(rt.session(cwd=cwd).__aenter__(), timeout=1.0)
                # 原活动句柄在关停期间也不能发 prompt
                with self.assertRaises(RuntimeError):
                    await active.ask("during-close")
                self.assertNotIn("during-close", _events(log, "prompt"))

                paused.release.set()
                await asyncio.wait_for(close_task, timeout=5.0)
            finally:
                paused.release.set()
                if not close_task.done():
                    close_task.cancel()
                    await asyncio.gather(close_task, return_exceptions=True)
                rt.close_session = paused._orig

            # 关停清理使用原连接执行了必需的远端 close，且仅一次
            self.assertEqual(paused.calls, [sid])
            self.assertEqual(_events(log, "close").count(sid), 1)
            self.assertFalse(rt._started)
            self.assertFalse(getattr(rt, "_closing", False))
            self.assertIsNone(rt._spawned)

            # 重启后旧句柄（含关停前获取未进入的 pre）仍永久失效
            await rt.start()
            with self.assertRaises(RuntimeError):
                async with pre:
                    pass
            with self.assertRaises(RuntimeError):
                await active.ask("after-restart")

            async with rt.session(cwd=cwd) as fresh:
                self.assertEqual(await fresh.ask("fresh"), "echo:fresh")
            self.assertNotIn("after-restart", _events(log, "prompt"))
        finally:
            await rt.close()

    async def test_close_without_wrapper_gate_rejects_session_after_one_yield(self) -> None:
        log = os.path.join(self.tmp, "closing_nowrap.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(log))
        await rt.start()
        try:
            active = rt.session(cwd=cwd)
            await active.__aenter__()
            rt.mark_unsafe(active.thread_id)
            close_task = asyncio.create_task(rt.close())
            try:
                await asyncio.sleep(0)
                with self.assertRaises(RuntimeError):
                    rt.session(cwd=cwd)
                await asyncio.wait_for(close_task, timeout=5.0)
            finally:
                if not close_task.done():
                    close_task.cancel()
                    await asyncio.gather(close_task, return_exceptions=True)
            self.assertFalse(rt._started)
            self.assertEqual(len(_events(log, "new")), 1)
            self.assertNotIn("unexpected", _events(log, "prompt"))
        finally:
            await rt.close()

    async def test_cancelled_close_finishes_teardown_and_allows_restart(self) -> None:
        log = os.path.join(self.tmp, "closing_cancel.log")
        state = os.path.join(self.tmp, "closing_cancel_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        try:
            active = rt.session(cwd=cwd)
            await active.__aenter__()
            sid = active.thread_id
            rt.mark_unsafe(sid)
            paused = _PausedCloseSession(rt)
            rt.close_session = paused
            close_task = asyncio.create_task(rt.close())
            release_done = False
            try:
                await asyncio.wait_for(paused.entered.wait(), timeout=3.0)
                close_task.cancel()
                for _ in range(4):
                    await asyncio.sleep(0)
                # 取消调用方不得中断正在进行的关停清理
                self.assertFalse(close_task.done(), "close 被取消后提前退出，留下半关停状态")

                paused.release.set()
                release_done = True
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(close_task, timeout=5.0)
            finally:
                if not release_done:
                    paused.release.set()
                if not close_task.done():
                    close_task.cancel()
                    await asyncio.gather(close_task, return_exceptions=True)
                rt.close_session = paused._orig

            self.assertEqual(paused.calls, [sid])
            self.assertEqual(_events(log, "close").count(sid), 1)
            self.assertFalse(rt._started)
            self.assertIsNone(rt._spawned)
            self.assertFalse(getattr(rt, "_closing", False))

            await rt.start()
            with self.assertRaises(RuntimeError):
                await active.ask("stale")
            async with rt.session(cwd=cwd) as fresh:
                self.assertEqual(await fresh.ask("restarted"), "echo:restarted")
            self.assertNotIn("stale", _events(log, "prompt"))
        finally:
            await rt.close()

    async def test_concurrent_close_and_start_serialized(self) -> None:
        log = os.path.join(self.tmp, "closing_start.log")
        state = os.path.join(self.tmp, "closing_start_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        try:
            active = rt.session(cwd=cwd)
            await active.__aenter__()
            sid = active.thread_id
            rt.mark_unsafe(sid)
            paused = _PausedCloseSession(rt)
            rt.close_session = paused
            close_task = asyncio.create_task(rt.close())
            start_task = None
            release_done = False
            try:
                await asyncio.wait_for(paused.entered.wait(), timeout=3.0)
                start_task = asyncio.create_task(rt.start())
                for _ in range(4):
                    await asyncio.sleep(0)
                self.assertFalse(start_task.done(), "start 未等待关停完成")
                with self.assertRaises(RuntimeError):
                    rt.session(cwd=cwd)
                paused.release.set()
                release_done = True
                await asyncio.wait_for(close_task, timeout=5.0)
                await asyncio.wait_for(start_task, timeout=5.0)
            finally:
                if not release_done:
                    paused.release.set()
                for task in (close_task, start_task):
                    if task is not None and not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                rt.close_session = paused._orig

            self.assertTrue(rt._started, "串行顺序应为 close 完成后 start")
            self.assertIsNotNone(rt._spawned)
            self.assertFalse(getattr(rt, "_closing", False))
            with self.assertRaises(RuntimeError):
                await active.ask("stale-after-close")
            async with rt.session(cwd=cwd) as fresh:
                self.assertEqual(await fresh.ask("after-start"), "echo:after-start")
            self.assertEqual(_events(log, "initialize").count("1"), 2)
            self.assertEqual(_events(log, "close").count(sid), 1)
        finally:
            rt.close_session = getattr(rt.close_session, "_orig", rt.close_session)
            await rt.close()

    async def test_repeated_concurrent_close_sends_remote_close_once(self) -> None:
        log = os.path.join(self.tmp, "closing_repeat.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(log))
        await rt.start()
        try:
            active = rt.session(cwd=cwd)
            await active.__aenter__()
            sid = active.thread_id
            rt.mark_unsafe(sid)
            paused = _PausedCloseSession(rt)
            rt.close_session = paused
            try:
                t1 = asyncio.create_task(rt.close())
                await asyncio.wait_for(paused.entered.wait(), timeout=3.0)
                t2 = asyncio.create_task(rt.close())
                paused.release.set()
                await asyncio.wait_for(
                    asyncio.gather(t1, t2), timeout=5.0,
                )
                await asyncio.wait_for(rt.close(), timeout=5.0)
            finally:
                paused.release.set()
                rt.close_session = paused._orig
            self.assertEqual(paused.calls, [sid])
            self.assertEqual(_events(log, "close").count(sid), 1)
            self.assertFalse(rt._started)
            self.assertIsNone(rt._spawned)
        finally:
            await rt.close()


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpNativeIdSwitchRound7Tests(AcpRound4Base):
    async def test_sequential_reenter_without_resume_resets_state(self) -> None:
        log = os.path.join(self.tmp, "switch_seq.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_NO_RESUME": "1"},
        ))
        await rt.start()
        try:
            a = rt.session(cwd=cwd)
            async with a:
                sid1 = a.thread_id
                self.assertEqual(await a.ask("one"), "echo:one")
            async with a:
                sid2 = a.thread_id
                self.assertNotEqual(sid2, sid1)
                self.assertFalse(a._native_closed, "切换新原生 ID 后仍继承旧 closed 状态")
                self.assertEqual(await a.ask("two"), "echo:two")
            self.assertEqual(_events(log, "close"), [sid1, sid2])
            self.assertEqual(_events(log, "prompt"), ["one", "two"])
        finally:
            await rt.close()

    async def test_switch_with_active_turn_rejected_and_lock_not_migrated(self) -> None:
        log = os.path.join(self.tmp, "switch_lock.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_NO_RESUME": "1"},
        ))
        await rt.start()
        try:
            a = rt.session(cwd=cwd)
            await a.__aenter__()
            sid1 = a.thread_id
            it = a.stream_events("partial")
            first = await asyncio.wait_for(anext(it), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)
            lock1 = rt.session_lock(sid1)
            self.assertTrue(lock1.locked())
            await a.__aexit__(None, None, None)

            new_before = len(_events(log, "new"))
            with self.assertRaises((AcpSessionConflictError, RuntimeError)):
                await asyncio.wait_for(a.__aenter__(), timeout=2.0)
            self.assertFalse(a._entered)
            self.assertEqual(a.thread_id, sid1)
            self.assertEqual(
                len(_events(log, "new")), new_before,
                "旧轮次仍持锁时不得发出新建会话 RPC",
            )

            rest = [ev async for ev in it]
            self.assertEqual(rest[-1].type, EventType.TURN_COMPLETED)
            self.assertEqual(rest[-1].data["text"], "echo:partial")
            # 旧轮次收尾按原 sid 关闭并清理
            self.assertEqual(_events(log, "close"), [sid1])
            self.assertNotIn(sid1, rt._sessions)
            self.assertTrue(rt.session_is_idle(sid1))

            async with a:
                sid2 = a.thread_id
                self.assertNotEqual(sid2, sid1)
                self.assertFalse(a._native_closed)
                lock2 = rt.session_lock(sid2)
                self.assertIsNot(lock2, lock1, "仍被旧轮次持有的锁被迁移到新 ID")
                self.assertEqual(await a.ask("hi"), "echo:hi")
            self.assertEqual(_events(log, "close"), [sid1, sid2])
            self.assertEqual(_events(log, "prompt"), ["partial", "hi"])
            self.assertNotIn("cancel", [e["event"] for e in _read_log(log)])
        finally:
            await rt.close()

    async def test_old_turn_abort_marks_old_id_only_and_new_id_usable(self) -> None:
        log = os.path.join(self.tmp, "switch_abort.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_NO_RESUME": "1"},
        ))
        await rt.start()
        try:
            a = rt.session(cwd=cwd)
            await a.__aenter__()
            sid1 = a.thread_id
            it = a.stream_events("slow")
            first = await asyncio.wait_for(anext(it), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)
            await a.__aexit__(None, None, None)
            with self.assertRaises((AcpSessionConflictError, RuntimeError)):
                await asyncio.wait_for(a.__aenter__(), timeout=2.0)
            await asyncio.wait_for(it.aclose(), timeout=3.0)
            self.assertTrue(rt.is_unsafe(sid1))
            self.assertEqual(_events(log, "close"), [sid1])
            self.assertEqual(_events(log, "cancel"), [sid1])

            async with a:
                sid2 = a.thread_id
                self.assertNotEqual(sid2, sid1)
                self.assertFalse(a._native_closed)
                self.assertEqual(await a.ask("ok"), "echo:ok")
            # 旧 ID 的隔离标记不能被洗掉
            self.assertTrue(rt.is_unsafe(sid1), "切换新 ID 洗掉了旧 ID 的安全标记")
            self.assertFalse(rt.is_unsafe(sid2))
            self.assertEqual(_events(log, "close"), [sid1, sid2])
            self.assertEqual(_events(log, "cancel"), [sid1])
            self.assertEqual(_events(log, "prompt"), ["slow", "ok"])
        finally:
            await rt.close()

    async def test_permanently_closed_wrapper_rejected_before_new_rpc(self) -> None:
        log = os.path.join(self.tmp, "switch_closed.log")
        state = os.path.join(self.tmp, "switch_closed_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        try:
            a = rt.session(cwd=cwd)
            async with a:
                sid = a.thread_id
                self.assertEqual(await a.ask("one"), "echo:one")
            await a.close_native()
            self.assertEqual(_events(log, "close"), [sid])
            new_before = len(_events(log, "new"))
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(a.__aenter__(), timeout=2.0)
            self.assertFalse(a._entered)
            self.assertEqual(len(_events(log, "new")), new_before)
        finally:
            await rt.close()

    async def test_recoverable_same_id_reentry_still_delivers_buffered_events(self) -> None:
        log = os.path.join(self.tmp, "switch_same.log")
        state = os.path.join(self.tmp, "switch_same_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        try:
            a = rt.session(cwd=cwd)
            await a.__aenter__()
            sid = a.thread_id
            it = a.stream_events("partial")
            first = await asyncio.wait_for(anext(it), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)
            await a.__aexit__(None, None, None)
            # 可恢复且同一原生 ID：允许重入，旧轮次缓冲事件照常交付
            await asyncio.wait_for(a.__aenter__(), timeout=2.0)
            self.assertEqual(a.thread_id, sid)
            self.assertTrue(a.resumed)
            rest = [ev async for ev in it]
            self.assertEqual(rest[-1].type, EventType.TURN_COMPLETED)
            self.assertEqual(rest[-1].data["text"], "echo:partial")
            self.assertEqual(await a.ask("hi"), "echo:hi")
            await a.__aexit__(None, None, None)
            self.assertEqual(_events(log, "new").count(sid), 1)
        finally:
            await rt.close()


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpFinalHolderCleanupRound7Tests(AcpRound4Base):
    async def _prepare_two_wrappers(self, safe: bool):
        tag = "safe" if safe else "unsafe"
        log = os.path.join(self.tmp, f"final_{tag}.log")
        state = os.path.join(self.tmp, f"final_{tag}_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        a = rt.session(cwd=cwd)
        await a.__aenter__()
        sid = a.thread_id
        await a.ask("one")
        await a.__aexit__(None, None, None)
        b = rt.session(thread_id=sid, cwd=cwd)
        await b.__aenter__()
        await a.__aenter__()
        return rt, log, sid, a, b

    async def test_last_holder_cleanup_both_exit_orders(self) -> None:
        for safe in (True, False):
            for order in ("b_then_a", "a_then_b"):
                with self.subTest(safe=safe, order=order):
                    rt, log, sid, a, b = await self._prepare_two_wrappers(safe)
                    try:
                        self.assertEqual(await a.ask("test"), "echo:test")
                        if not safe:
                            rt.mark_unsafe(sid)
                        if order == "b_then_a":
                            await b.__aexit__(None, None, None)
                            await a.__aexit__(None, None, None)
                        else:
                            await a.__aexit__(None, None, None)
                            await b.__aexit__(None, None, None)
                        self.assertTrue(rt.session_is_idle(sid))
                        self.assertNotIn(
                            sid, rt._sessions,
                            f"最后持有者退出后缓存残留（safe={safe} order={order}）",
                        )
                        self.assertNotIn(
                            sid, rt._session_locks,
                            f"最后持有者退出后锁残留（safe={safe} order={order}）",
                        )
                        closes = _events(log, "close")
                        if safe:
                            self.assertEqual(closes, [], "安全可恢复会话不应被远端关闭")
                        else:
                            self.assertEqual(
                                closes.count(sid), 1,
                                f"不安全会话远端关闭次数异常: {closes}",
                            )
                    finally:
                        await rt.close()

    async def test_deferred_turn_end_triggers_last_holder_cleanup(self) -> None:
        for safe in (True, False):
            with self.subTest(safe=safe):
                rt, log, sid, a, b = await self._prepare_two_wrappers(safe)
                try:
                    it = a.stream_events("partial")
                    first = await asyncio.wait_for(anext(it), timeout=2.0)
                    self.assertIs(first.type, EventType.TEXT_DELTA)
                    if not safe:
                        rt.mark_unsafe(sid)
                    # 两个包装都在活动轮次未结束时退出上下文
                    await a.__aexit__(None, None, None)
                    await b.__aexit__(None, None, None)
                    self.assertFalse(rt.session_is_idle(sid))
                    rest = [ev async for ev in it]
                    self.assertEqual(rest[-1].type, EventType.TURN_COMPLETED)
                    self.assertTrue(rt.session_is_idle(sid))
                    self.assertNotIn(sid, rt._sessions)
                    self.assertNotIn(sid, rt._session_locks)
                    if safe:
                        self.assertEqual(_events(log, "close"), [])
                    else:
                        self.assertEqual(_events(log, "close").count(sid), 1)
                finally:
                    await rt.close()

    async def test_final_cleanup_does_not_delete_new_takeover_wrapper(self) -> None:
        log = os.path.join(self.tmp, "final_takeover.log")
        state = os.path.join(self.tmp, "final_takeover_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        try:
            a = rt.session(cwd=cwd)
            await a.__aenter__()
            sid = a.thread_id
            await a.ask("one")
            rt.mark_unsafe(sid)

            paused = _PausedCloseSession(rt)
            rt.close_session = paused
            exit_task = asyncio.create_task(a.__aexit__(None, None, None))
            try:
                await asyncio.wait_for(paused.entered.wait(), timeout=3.0)
                # 清理进行中同一 ID 的新对象不得进入（由关停中的 native close 保护）
                blocked = rt.session(thread_id=sid, cwd=cwd)
                with self.assertRaises((RuntimeError, AcpSessionConflictError)):
                    await asyncio.wait_for(blocked.__aenter__(), timeout=1.0)
                # 再获取并缓存一个新对象：旧清理结束后不得误删它
                newcomer = rt.session(thread_id=sid, cwd=cwd)
                self.assertIsNot(newcomer, a)
                paused.release.set()
                await asyncio.wait_for(exit_task, timeout=5.0)
            finally:
                paused.release.set()
                if not exit_task.done():
                    exit_task.cancel()
                    await asyncio.gather(exit_task, return_exceptions=True)
                rt.close_session = paused._orig

            self.assertIs(
                rt._sessions.get(sid), newcomer,
                "旧对象最后清理时误删了刚接管缓存的新对象",
            )
            self.assertEqual(_events(log, "close").count(sid), 1)
            # 新对象随后可正常进入（严格 Agent 已被 close 掉旧 ID → 新建）
            async with newcomer:
                self.assertEqual(await newcomer.ask("fresh"), "echo:fresh")
        finally:
            await rt.close()

    async def test_shared_close_native_rejected_while_other_active(self) -> None:
        rt, log, sid, a, b = await self._prepare_two_wrappers(True)
        try:
            with self.assertRaises(RuntimeError):
                await a.close_native()
            self.assertFalse(b._native_closed)
            self.assertEqual(_events(log, "close"), [])
            # 两个持有者都仍可用（未误关远端或污染状态）
            self.assertEqual(await a.ask("still-a"), "echo:still-a")
            self.assertEqual(await b.ask("still-b"), "echo:still-b")
            await a.__aexit__(None, None, None)
            await b.__aexit__(None, None, None)
            # 无其它活动持有者后显式关闭仍允许
            await a.close_native()
            self.assertEqual(_events(log, "close").count(sid), 1)
        finally:
            await rt.close()


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpOuterExitQueuedRound7Tests(AcpRound4Base):
    async def test_queued_requests_do_not_run_after_outer_context_exit(self) -> None:
        log = os.path.join(self.tmp, "outer_exit.log")
        state = os.path.join(self.tmp, "outer_exit_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        try:
            a = rt.session(cwd=cwd)
            await a.__aenter__()

            async def run_ask():
                return await a.ask("queued")

            async def run_stream():
                return [ev async for ev in a.stream("queued")]

            async def run_events():
                return [ev async for ev in a.stream_events("queued")]

            it = a.stream_events("partial")
            first = await asyncio.wait_for(anext(it), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)
            lock = rt.session_lock(a.thread_id)
            tasks = [
                asyncio.create_task(run_ask()),
                asyncio.create_task(run_stream()),
                asyncio.create_task(run_events()),
            ]
            try:
                await _wait_lock_waiters(lock, 3)
                await a.__aexit__(None, None, None)
                rest = [ev async for ev in it]
                self.assertEqual(rest[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(rest[-1].data["text"], "echo:partial")

                results = await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=2.0,
                )
                for res in results:
                    self.assertIsInstance(
                        res, (HarnessCancelledError, RuntimeError),
                        f"上下文退出后旧等待请求仍执行: {res!r}",
                    )
                prompts = _events(log, "prompt")
                self.assertEqual(prompts, ["partial"])
            finally:
                await a.__aexit__(None, None, None)
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await rt.close()

    async def test_immediate_reenter_cannot_let_old_waiters_use_new_context(self) -> None:
        log = os.path.join(self.tmp, "outer_reenter.log")
        state = os.path.join(self.tmp, "outer_reenter_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        try:
            a = rt.session(cwd=cwd)
            await a.__aenter__()
            sid = a.thread_id
            it = a.stream_events("partial")
            first = await asyncio.wait_for(anext(it), timeout=2.0)
            self.assertIs(first.type, EventType.TEXT_DELTA)
            lock = rt.session_lock(sid)
            queued = asyncio.create_task(a.ask("queued-old"))
            try:
                await _wait_lock_waiters(lock, 1)
                await a.__aexit__(None, None, None)
                await a.__aenter__()
                # 旧流仍交付旧轮次缓冲事件与终态（不是新 RPC）
                rest = [ev async for ev in it]
                self.assertEqual(rest[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(rest[-1].data["text"], "echo:partial")
                with self.assertRaises((HarnessCancelledError, RuntimeError)):
                    await asyncio.wait_for(queued, timeout=2.0)
                # 新上下文正常发新请求
                self.assertEqual(await a.ask("fresh"), "echo:fresh")
                prompts = _events(log, "prompt")
                self.assertEqual(prompts, ["partial", "fresh"])
            finally:
                await a.__aexit__(None, None, None)
                if not queued.done():
                    queued.cancel()
                    await asyncio.gather(queued, return_exceptions=True)
        finally:
            await rt.close()


if __name__ == "__main__":
    unittest.main()
