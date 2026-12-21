"""第八轮 ACP 回归测试。

- P1-1：旧连接迟到 RPC（new/load/resume/close_session 及错误/超时）不得写新代状态、
  丢弃新队列或清除新一代关闭标记；
- P1-2：观察到大关停开始后调用 start 必须等待关停完成，不能提前返回；
- P2-3：显式关闭与 Runtime.close 共享同一物理连接的一次远端关闭，不重复发送。

全部使用假 ACP 子进程与独立临时目录，不发起真实网络请求。
"""

from __future__ import annotations

import asyncio
import os
import unittest

from agent_harness.backends.acp import build_acp_agent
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
class AcpLateRpcOwnershipRound8Tests(AcpRound4Base):
    async def test_late_new_session_response_cannot_mark_old_id_safe(self) -> None:
        log = os.path.join(self.tmp, "late_new.log")
        state = os.path.join(self.tmp, "late_new_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log,
            extra={"session_timeout": 30.0},
            env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        enter_task = None
        try:
            old_conn = rt.conn
            orig_new = old_conn.new_session
            ready = asyncio.Event()
            gate = asyncio.Event()
            captured: dict = {}

            async def delayed_new(*args, **kwargs):
                resp = await orig_new(*args, **kwargs)
                captured["sid"] = str(
                    getattr(resp, "session_id", None)
                    or getattr(resp, "sessionId", None)
                    or ""
                )
                ready.set()
                await gate.wait()
                return resp

            old_conn.new_session = delayed_new
            a = rt.session(cwd=cwd)
            enter_task = asyncio.create_task(a.__aenter__())
            await asyncio.wait_for(ready.wait(), timeout=5.0)
            old_sid = captured["sid"]
            self.assertTrue(old_sid)

            rt.mark_unsafe("another")
            await asyncio.wait_for(rt.close(), timeout=5.0)
            await asyncio.wait_for(rt.start(), timeout=5.0)
            self.assertTrue(
                rt.is_unsafe(old_sid),
                "关停后缺少本代安全记录的旧 ID 应保守隔离",
            )

            gate.set()
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(enter_task, timeout=5.0)
            self.assertTrue(
                rt.is_unsafe(old_sid),
                "旧 new_session 迟到响应把过期 ID 记录成了新代安全会话",
            )
            async with rt.session(cwd=cwd) as fresh:
                self.assertEqual(await fresh.ask("ok"), "echo:ok")
        finally:
            if "gate" in locals():
                gate.set()
            if enter_task is not None and not enter_task.done():
                enter_task.cancel()
                await asyncio.gather(enter_task, return_exceptions=True)
            await rt.close()

    async def test_late_load_and_resume_success_cannot_mark_old_id_safe(self) -> None:
        for method in ("load_session", "resume_session"):
            with self.subTest(method=method):
                log = os.path.join(self.tmp, f"late_{method}.log")
                state = os.path.join(self.tmp, f"late_{method}_state.json")
                cwd = os.path.join(self.tmp, "work")
                os.makedirs(cwd, exist_ok=True)
                rt = build_acp_agent(config=self._cfg(
                    log,
                    extra={"session_timeout": 30.0},
                    env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
                ))
                await rt.start()
                task = None
                gate = asyncio.Event()
                try:
                    sid = await asyncio.wait_for(
                        rt.new_session(cwd), timeout=5.0,
                    )
                    old_conn = rt.conn
                    orig = getattr(old_conn, method)
                    ready = asyncio.Event()

                    async def delayed(*args, _orig=orig, **kwargs):
                        result = await _orig(*args, **kwargs)
                        ready.set()
                        await gate.wait()
                        return result

                    setattr(old_conn, method, delayed)
                    if method == "load_session":
                        task = asyncio.create_task(rt.load_session(cwd, sid))
                    else:
                        task = asyncio.create_task(rt.resume_session(cwd, sid))
                    await asyncio.wait_for(ready.wait(), timeout=5.0)

                    rt.mark_unsafe("another")
                    await asyncio.wait_for(rt.close(), timeout=5.0)
                    await asyncio.wait_for(rt.start(), timeout=5.0)
                    self.assertTrue(rt.is_unsafe(sid))

                    gate.set()
                    with self.assertRaises(RuntimeError) as ctx:
                        await asyncio.wait_for(task, timeout=5.0)
                    self.assertIn("失效", str(ctx.exception))
                    self.assertTrue(
                        rt.is_unsafe(sid),
                        f"旧 {method} 迟到成功响应清除了新代隔离状态",
                    )
                    async with rt.session(cwd=cwd) as fresh:
                        self.assertEqual(await fresh.ask("ok"), "echo:ok")
                finally:
                    gate.set()
                    if task is not None and not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    await rt.close()

    async def test_late_error_and_timeout_paths_are_stale_without_state_mutation(self) -> None:
        for method in ("new_session", "load_session"):
            for failure in ("error", "timeout"):
                with self.subTest(method=method, failure=failure):
                    log = os.path.join(self.tmp, f"late_{method}_{failure}.log")
                    state = os.path.join(self.tmp, f"late_{method}_{failure}_state.json")
                    cwd = os.path.join(self.tmp, "work")
                    os.makedirs(cwd, exist_ok=True)
                    rt = build_acp_agent(config=self._cfg(
                        log,
                        extra={"session_timeout": 30.0},
                        env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
                    ))
                    await rt.start()
                    task = None
                    gate = asyncio.Event()
                    try:
                        sid = await asyncio.wait_for(
                            rt.new_session(cwd), timeout=5.0,
                        )
                        old_conn = rt.conn
                        orig = getattr(old_conn, method)
                        ready = asyncio.Event()

                        async def delayed_fail(*args, _orig=orig, **kwargs):
                            if failure == "error":
                                ready.set()
                                await gate.wait()
                                raise RuntimeError("injected rpc failure")
                            ready.set()
                            await gate.wait()
                            raise asyncio.TimeoutError()

                        setattr(old_conn, method, delayed_fail)
                        if method == "new_session":
                            task = asyncio.create_task(rt.new_session(cwd))
                        else:
                            task = asyncio.create_task(rt.load_session(cwd, sid))
                        await asyncio.wait_for(ready.wait(), timeout=5.0)
                        rt.mark_unsafe("another")
                        await asyncio.wait_for(rt.close(), timeout=5.0)
                        await asyncio.wait_for(rt.start(), timeout=5.0)
                        self.assertTrue(rt.is_unsafe(sid))

                        gate.set()
                        with self.assertRaises(RuntimeError) as ctx:
                            await asyncio.wait_for(task, timeout=5.0)
                        self.assertIn(
                            "失效", str(ctx.exception),
                            f"旧 {method} {failure} 未按句柄失效报错",
                        )
                        self.assertTrue(rt.is_unsafe(sid))
                        async with rt.session(cwd=cwd) as fresh:
                            self.assertEqual(await fresh.ask("ok"), "echo:ok")
                    finally:
                        gate.set()
                        if task is not None and not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                        await rt.close()

    async def test_late_close_session_cannot_drop_new_queue_or_clear_marker(self) -> None:
        log = os.path.join(self.tmp, "late_close.log")
        state = os.path.join(self.tmp, "late_close_state.json")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log,
            extra={"session_timeout": 30.0, "close_timeout": 30.0},
            env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        ))
        await rt.start()
        close_task = None
        marker = None
        gate = asyncio.Event()
        try:
            a = rt.session(cwd=cwd)
            async with a:
                sid = a.thread_id
                self.assertEqual(await a.ask("ok"), "echo:ok")

            old_conn = rt.conn
            orig_close = old_conn.close_session
            ready = asyncio.Event()

            async def delayed_close(*args, **kwargs):
                result = await orig_close(*args, **kwargs)
                ready.set()
                await gate.wait()
                return result

            old_conn.close_session = delayed_close
            close_task = asyncio.create_task(a.close_native())
            await asyncio.wait_for(ready.wait(), timeout=5.0)

            await asyncio.wait_for(rt.close(), timeout=5.0)
            await asyncio.wait_for(rt.start(), timeout=5.0)

            q = await rt.router.ensure(sid)
            await rt.router.push(sid, {
                "sessionUpdate": "agent_message_chunk",
                "content": {"text": "SENTINEL-NEW-CONN"},
            })
            marker = rt.begin_session_close(sid)
            self.assertTrue(rt.is_session_closing(sid))

            gate.set()
            await asyncio.wait_for(close_task, timeout=5.0)

            self.assertIs(
                await rt.router.ensure(sid), q,
                "旧 close_session 的 router.drop 越代清除了新连接队列",
            )
            drained = await rt.router.drain(sid)
            self.assertTrue(
                any(
                    isinstance(u, dict)
                    and ((u.get("content") or {}).get("text") == "SENTINEL-NEW-CONN")
                    for u in drained
                ),
                f"旧 close_session 清除了新连接哨兵: {drained}",
            )
            self.assertTrue(
                rt.is_session_closing(sid),
                "旧 finally 的 end_session_close 清除了新一代同 ID 的关闭标记",
            )
            # 新连接新会话仍可正常使用
            async with rt.session(cwd=cwd) as fresh:
                self.assertEqual(await fresh.ask("ok"), "echo:ok")
        finally:
            gate.set()
            if close_task is not None and not close_task.done():
                close_task.cancel()
                await asyncio.gather(close_task, return_exceptions=True)
            if marker is not None:
                try:
                    rt.end_session_close(sid, marker)
                except TypeError:
                    rt.end_session_close(sid)
            await rt.close()


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpCloseStartRaceRound8Tests(AcpRound4Base):
    async def test_start_after_observed_close_waits_and_can_ask(self) -> None:
        log = os.path.join(self.tmp, "race_simple.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(log))
        await rt.start()
        close_task = None
        start_task = None
        try:
            close_task = asyncio.create_task(rt.close())
            await asyncio.sleep(0)
            self.assertTrue(rt._closing)
            start_task = asyncio.create_task(rt.start())
            await asyncio.wait_for(start_task, timeout=10.0)
            self.assertTrue(rt._started)
            self.assertFalse(rt._closing)
            await asyncio.wait_for(close_task, timeout=5.0)
            self.assertTrue(rt._started, "start 返回后又被关停任务关闭")
            async with rt.session(cwd=cwd) as chat:
                self.assertEqual(await chat.ask("ok"), "echo:ok")
        finally:
            for task in (close_task, start_task):
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            await rt.close()

    async def test_start_waits_when_close_paused_before_lifecycle_lock(self) -> None:
        log = os.path.join(self.tmp, "race_paused.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(log))
        await rt.start()
        entered = asyncio.Event()
        gate = asyncio.Event()
        orig = rt._close_serialized

        async def paused_serialized():
            entered.set()
            await gate.wait()
            await orig()

        rt._close_serialized = paused_serialized
        close_task = None
        start_task = None
        try:
            close_task = asyncio.create_task(rt.close())
            await asyncio.wait_for(entered.wait(), timeout=5.0)
            self.assertTrue(rt._closing)
            start_task = asyncio.create_task(rt.start())
            for _ in range(4):
                await asyncio.sleep(0)
            self.assertFalse(
                start_task.done(),
                "start 在关停任务尚未获得生命周期锁时提前返回",
            )
            gate.set()
            await asyncio.wait_for(close_task, timeout=10.0)
            await asyncio.wait_for(start_task, timeout=10.0)
            self.assertTrue(rt._started)
            self.assertFalse(rt._closing)
            async with rt.session(cwd=cwd) as chat:
                self.assertEqual(await chat.ask("ok"), "echo:ok")
        finally:
            rt._close_serialized = orig
            gate.set()
            for task in (close_task, start_task):
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            await rt.close()

    async def test_multiple_concurrent_close_and_start_waits_all(self) -> None:
        log = os.path.join(self.tmp, "race_many.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(log))
        await rt.start()
        entered_count = 0
        both_entered = asyncio.Event()
        gate = asyncio.Event()
        orig = rt._close_serialized

        async def paused_serialized():
            nonlocal entered_count
            entered_count += 1
            if entered_count >= 2:
                both_entered.set()
            await gate.wait()
            await orig()

        rt._close_serialized = paused_serialized
        close_tasks: list[asyncio.Task] = []
        start_task = None
        try:
            close_tasks = [
                asyncio.create_task(rt.close()),
                asyncio.create_task(rt.close()),
            ]
            await asyncio.wait_for(both_entered.wait(), timeout=5.0)
            self.assertTrue(rt._closing)
            start_task = asyncio.create_task(rt.start())
            for _ in range(4):
                await asyncio.sleep(0)
            self.assertFalse(start_task.done(), "并发多次 close 时 start 提前返回")
            gate.set()
            await asyncio.wait_for(
                asyncio.gather(*close_tasks), timeout=10.0,
            )
            await asyncio.wait_for(start_task, timeout=10.0)
            self.assertTrue(rt._started)
            self.assertFalse(rt._closing)
            async with rt.session(cwd=cwd) as chat:
                self.assertEqual(await chat.ask("ok"), "echo:ok")
        finally:
            rt._close_serialized = orig
            gate.set()
            for task in [*close_tasks, start_task]:
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            await rt.close()

    async def test_cancelled_close_caller_and_failed_close_allow_restart(self) -> None:
        # 1) 关闭调用方被取消：清理任务继续，start 等待清理完成后成功启动
        log = os.path.join(self.tmp, "race_cancel.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(log))
        await rt.start()
        entered = asyncio.Event()
        gate = asyncio.Event()
        orig = rt._close_serialized

        async def paused_serialized():
            entered.set()
            await gate.wait()
            await orig()

        rt._close_serialized = paused_serialized
        close_task = None
        start_task = None
        try:
            close_task = asyncio.create_task(rt.close())
            await asyncio.wait_for(entered.wait(), timeout=5.0)
            close_task.cancel()
            for _ in range(4):
                await asyncio.sleep(0)
            self.assertFalse(close_task.done(), "取消调用方不得中断正在进行的关停清理")
            start_task = asyncio.create_task(rt.start())
            for _ in range(4):
                await asyncio.sleep(0)
            self.assertFalse(start_task.done())
            gate.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(close_task, timeout=10.0)
            await asyncio.wait_for(start_task, timeout=10.0)
            self.assertTrue(rt._started)
            self.assertFalse(rt._closing)
            async with rt.session(cwd=cwd) as chat:
                self.assertEqual(await chat.ask("ok"), "echo:ok")
        finally:
            rt._close_serialized = orig
            gate.set()
            for task in (close_task, start_task):
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            await rt.close()

        # 2) 关停内部任务失败：闸门/计数清理干净，之后 start 可正常启动
        log2 = os.path.join(self.tmp, "race_fail.log")
        rt2 = build_acp_agent(config=self._cfg(log2))
        await rt2.start()
        orig2 = rt2._close_serialized

        async def failing_serialized():
            raise RuntimeError("injected close failure")

        rt2._close_serialized = failing_serialized
        try:
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(rt2.close(), timeout=5.0)
            self.assertFalse(rt2._closing, "关停失败后 _closing 闸门未清理")
            self.assertEqual(rt2._closing_count, 0)
            await asyncio.wait_for(rt2.start(), timeout=10.0)
            self.assertTrue(rt2._started)
            async with rt2.session(cwd=cwd) as chat:
                self.assertEqual(await chat.ask("after-fail"), "echo:after-fail")
        finally:
            rt2._close_serialized = orig2
            await rt2.close()


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpCloseDedupeRound8Tests(AcpRound4Base):
    async def test_explicit_close_then_runtime_close_single_remote_close(self) -> None:
        log = os.path.join(self.tmp, "dedupe_seq.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(log))
        await rt.start()
        sid = ""
        try:
            async with rt.session(cwd=cwd) as a:
                sid = a.thread_id
                self.assertEqual(await a.ask("ok"), "echo:ok")
                await a.close_native()
                self.assertEqual(_events(log, "close").count(sid), 1)
                await asyncio.wait_for(rt.close(), timeout=5.0)
            self.assertEqual(
                _events(log, "close").count(sid), 1,
                f"显式关闭后 Runtime.close 重复发送远端 close: {_events(log, 'close')}",
            )
        finally:
            await rt.close()

    async def test_inflight_explicit_close_and_runtime_close_share_single_attempt(self) -> None:
        log = os.path.join(self.tmp, "dedupe_inflight.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, extra={"close_timeout": 30.0},
        ))
        await rt.start()
        gap = asyncio.Event()
        close_task = None
        runtime_close_task = None
        try:
            a = rt.session(cwd=cwd)
            await a.__aenter__()
            sid = a.thread_id
            old_conn = rt.conn
            orig_close = old_conn.close_session
            ready = asyncio.Event()
            call_count = 0

            async def delayed_close(*args, **kwargs):
                nonlocal call_count
                call_count += 1
                result = await orig_close(*args, **kwargs)
                if call_count == 1:
                    ready.set()
                    await gap.wait()
                return result

            old_conn.close_session = delayed_close
            close_task = asyncio.create_task(a.close_native())
            await asyncio.wait_for(ready.wait(), timeout=5.0)
            runtime_close_task = asyncio.create_task(rt.close())
            for _ in range(4):
                await asyncio.sleep(0)
            self.assertFalse(
                runtime_close_task.done(),
                "Runtime.close 未等待显式关闭的在途远端 close",
            )
            gap.set()
            await asyncio.wait_for(close_task, timeout=10.0)
            await asyncio.wait_for(runtime_close_task, timeout=10.0)
            self.assertEqual(
                _events(log, "close").count(sid), 1,
                f"在途显式关闭与 Runtime.close 并发时重复远端 close: {_events(log, 'close')}",
            )
            self.assertEqual(call_count, 1)
        finally:
            gap.set()
            for task in (close_task, runtime_close_task):
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            await rt.close()

    async def test_failed_explicit_close_not_retried_by_runtime_close(self) -> None:
        log = os.path.join(self.tmp, "dedupe_fail.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, env={"FAKE_ACP_CLOSE_FAIL": "1"},
        ))
        await rt.start()
        try:
            async with rt.session(cwd=cwd) as a:
                sid = a.thread_id
                await a.close_native()
                self.assertEqual(_events(log, "close").count(sid), 1)
                await asyncio.wait_for(rt.close(), timeout=5.0)
            self.assertEqual(
                _events(log, "close").count(sid), 1,
                "远端 close 已失败尝试，Runtime.close 不应在同一连接生命周期重试",
            )
        finally:
            await rt.close()

    async def test_cancelled_explicit_close_keeps_shared_attempt_and_single_close(self) -> None:
        log = os.path.join(self.tmp, "dedupe_cancel.log")
        cwd = os.path.join(self.tmp, "work")
        os.makedirs(cwd, exist_ok=True)
        rt = build_acp_agent(config=self._cfg(
            log, extra={"close_timeout": 30.0},
        ))
        await rt.start()
        gap = asyncio.Event()
        close_task = None
        try:
            a = rt.session(cwd=cwd)
            await a.__aenter__()
            sid = a.thread_id
            old_conn = rt.conn
            orig_close = old_conn.close_session
            ready = asyncio.Event()
            calls = 0

            async def delayed_close(*args, **kwargs):
                nonlocal calls
                calls += 1
                result = await orig_close(*args, **kwargs)
                if calls == 1:
                    ready.set()
                    await gap.wait()
                return result

            old_conn.close_session = delayed_close
            close_task = asyncio.create_task(a.close_native())
            await asyncio.wait_for(ready.wait(), timeout=5.0)
            close_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(close_task, timeout=5.0)
            # 共享的在途远端 close 仍在继续；Runtime.close 复用该尝试而非重发
            gap.set()
            await asyncio.wait_for(rt.close(), timeout=10.0)
            self.assertEqual(
                _events(log, "close").count(sid), 1,
                f"取消显式关闭后 Runtime.close 重复远端 close: {_events(log, 'close')}",
            )
            self.assertEqual(calls, 1)
        finally:
            gap.set()
            if close_task is not None and not close_task.done():
                close_task.cancel()
                await asyncio.gather(close_task, return_exceptions=True)
            await rt.close()


if __name__ == "__main__":
    unittest.main()
