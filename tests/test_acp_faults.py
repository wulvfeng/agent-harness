"""ACP 故障注入与生命周期测试（P1-4/5/8/9 + P2 生命周期/事件/权限）。

使用真实假 ACP agent 子进程（tests/_fake_acp_agent.py）走官方 SDK 全链路，
并通过 FAKE_ACP_LOG 记录远端事件（cancel/load/new/close/perm/prompt）做断言。
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

try:
    import acp  # noqa: F401

    _HAS_ACP = True
except ImportError:  # pragma: no cover
    _HAS_ACP = False

from agent_harness import (
    EventType,
    HarnessCancelledError,
    HarnessIncompleteTurnError,
    HarnessTurnFailedError,
)

_FAKE_AGENT = str(pathlib.Path(__file__).with_name("_fake_acp_agent.py").resolve())


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFO
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return True
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpFaultBase(unittest.IsolatedAsyncioTestCase):
    async def _runtime(self, *, env=None, timeout=5.0, extra=None, log=None):
        log_path = log or tempfile.mktemp(prefix="acp_fault_", suffix=".log")
        if log is None:
            self.addCleanup(self._remove, log_path)
        cfg = {
            "acp": {
                "command": sys.executable,
                "args": [_FAKE_AGENT],
                "timeout": timeout,
                "env": {"FAKE_ACP_LOG": log_path, **(env or {})},
            }
        }
        if extra:
            cfg["acp"].update(extra)
        from agent_harness.backends.acp import build_acp_agent

        rt = build_acp_agent(config=cfg)
        await rt.start()
        self.addAsyncCleanup(rt.close)
        return rt, log_path

    @staticmethod
    def _remove(path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    @staticmethod
    def _read_log(path: str) -> list[dict]:
        if not os.path.exists(path):
            return []
        out = []
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return out

    async def _wait_log(self, path: str, pred, timeout: float = 2.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        evs = self._read_log(path)
        while time.monotonic() < deadline:
            evs = self._read_log(path)
            if pred(evs):
                return evs
            await asyncio.sleep(0.02)
        return self._read_log(path)

    async def _collect(self, chat, prompt: str, **kwargs) -> list:
        return [ev async for ev in chat.stream(prompt, **kwargs)]


class AcpPureSimFaults(unittest.IsolatedAsyncioTestCase):
    """纯模拟 runtime 的 ACP 会话测试（不依赖官方 SDK，无 SDK 环境也运行）。"""

    async def test_prompt_returns_with_remaining_queued_updates(self) -> None:
        """prompt 返回时队列仍有剩余事件：必须全部 drain 再发终态。"""
        from agent_harness.backends.acp.session import AcpSession

        class _Conn:
            async def prompt(self, **kw):
                # 先推两条 update 再立即返回
                await rt.router.push("s1", {"sessionUpdate": "agent_message_chunk", "content": {"text": "a"}})
                await rt.router.push("s1", {"sessionUpdate": "agent_message_chunk", "content": {"text": "b"}})
                return type("R", (), {"stop_reason": "end_turn", "usage": None})()

            async def cancel(self, **kw):
                pass

        class _RT:
            backend = "acp"
            config = {}
            def __init__(self):
                from agent_harness.backends.acp.client import UpdateRouter
                self.router = UpdateRouter()
                self.conn = _Conn()
                self._locks = {}
            def session_lock(self, sid):
                return self._locks.setdefault(sid, asyncio.Lock())
            async def new_session(self, cwd):
                return "s1"
            async def load_session(self, cwd, sid):
                return "ok"
            async def close_session(self, sid):
                pass

        rt = _RT()
        chat = AcpSession(rt, thread_id="s1")
        await chat.__aenter__()
        events = [ev async for ev in chat.stream("hi")]
        texts = [e.data["text"] for e in events if e.type is EventType.TEXT_DELTA]
        self.assertEqual(texts, ["a", "b"])
        self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
        self.assertEqual(events[-1].data["text"], "ab")



class AcpPromptFlowFaults(AcpFaultBase):
    async def test_prompt_immediate_without_update_returns_fast(self) -> None:
        rt, log = await self._runtime(timeout=3.0)
        async with rt.session(thread_id="", cwd=".") as chat:
            t0 = time.monotonic()
            reply = await chat.ask("no-update")
            self.assertLess(time.monotonic() - t0, 1.5)
            self.assertEqual(reply, "")

    async def test_last_update_before_prompt_completion(self) -> None:
        rt, log = await self._runtime(timeout=3.0)
        async with rt.session(thread_id="", cwd=".") as chat:
            t0 = time.monotonic()
            events = await self._collect(chat, "partial")
            elapsed = time.monotonic() - t0
            self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
            self.assertEqual(events[-1].data["text"], "echo:partial")
            self.assertLess(elapsed, 2.5)
            self.assertGreaterEqual(elapsed, 0.1)

    async def test_timeout_notifies_remote_cancel_and_marks_unsafe(self) -> None:
        rt, log = await self._runtime(timeout=0.25)
        async with rt.session(thread_id="", cwd=".") as chat:
            t0 = time.monotonic()
            with self.assertRaises(HarnessIncompleteTurnError):
                await self._collect(chat, "hang")
            self.assertLess(time.monotonic() - t0, 1.5)
            evs = await self._wait_log(log, lambda es: any(e["event"] == "cancel" for e in es))
            self.assertTrue(any(e["event"] == "cancel" for e in evs), "超时未通知远端取消")
            self.assertTrue(chat._unsafe_to_reuse)
            self.assertTrue(chat.last_abort_notified)
            self.assertTrue(chat.last_abort_confirmed)
            # 旧会话禁止续用
            with self.assertRaises(RuntimeError):
                await self._collect(chat, "again")

    async def test_timeout_unconfirmed_marks_unsafe(self) -> None:
        rt, log = await self._runtime(timeout=0.25, extra={"stop_grace": 0.1})
        async with rt.session(thread_id="", cwd=".") as chat:
            t0 = time.monotonic()
            with self.assertRaises(HarnessIncompleteTurnError):
                await self._collect(chat, "stubborn")
            self.assertLess(time.monotonic() - t0, 1.5)
            self.assertTrue(chat._unsafe_to_reuse)
            self.assertFalse(chat.last_abort_confirmed)
            self.assertTrue(any(e["event"] == "cancel" for e in self._read_log(log)))

    async def test_active_cancel_notifies_remote_no_completed(self) -> None:
        rt, log = await self._runtime(timeout=5.0)
        async with rt.session(thread_id="", cwd=".") as chat:
            seen: list = []

            async def consume():
                async for ev in chat.stream("hang"):
                    seen.append(ev.type)

            task = asyncio.create_task(consume())
            await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
            await chat.cancel()
            with self.assertRaises(HarnessCancelledError):
                await asyncio.wait_for(task, timeout=2.0)
            self.assertNotIn(EventType.TURN_COMPLETED, seen)
            evs = await self._wait_log(log, lambda es: any(e["event"] == "cancel" for e in es))
            self.assertTrue(any(e["event"] == "cancel" for e in evs))
            self.assertTrue(chat._unsafe_to_reuse)

    async def test_early_aclose_sends_cancel_and_cleans_up(self) -> None:
        rt, log = await self._runtime(timeout=5.0)
        async with rt.session(thread_id="", cwd=".") as chat:
            gen = chat.stream("slow")
            got = []
            async for ev in gen:
                got.append(ev.type)
                break
            await gen.aclose()
            self.assertIn(EventType.TEXT_DELTA, got)
            evs = await self._wait_log(log, lambda es: any(e["event"] == "cancel" for e in es))
            self.assertTrue(any(e["event"] == "cancel" for e in evs), "提前关闭未通知远端取消")
            self.assertTrue(chat._unsafe_to_reuse)
        # 新会话仍可正常工作
        async with rt.session(thread_id="", cwd=".") as chat2:
            events = await self._collect(chat2, "ok")
            self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)

    async def test_external_task_cancel_cleans_up(self) -> None:
        rt, log = await self._runtime(timeout=5.0)
        async with rt.session(thread_id="", cwd=".") as chat:
            task = asyncio.create_task(self._collect(chat, "hang"))
            await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            evs = await self._wait_log(log, lambda es: any(e["event"] == "cancel" for e in es))
            self.assertTrue(any(e["event"] == "cancel" for e in evs))
            self.assertTrue(chat._unsafe_to_reuse)

    async def test_process_crash_during_prompt(self) -> None:
        rt, log = await self._runtime(timeout=3.0)
        async with rt.session(thread_id="", cwd=".") as chat:
            t0 = time.monotonic()
            with self.assertRaises(HarnessTurnFailedError):
                await self._collect(chat, "crash")
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertTrue(chat._unsafe_to_reuse)

    async def test_context_window_usage_is_separate_from_token_usage(self) -> None:
        from agent_harness.backends.acp.events import map_session_update, map_stop_reason

        class _U:
            sessionUpdate = "usage_update"
            used = 12
            size = 100

        evs = map_session_update(_U(), session_id="s", backend="acp")
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].type, EventType.USAGE_UPDATED)
        self.assertEqual(evs[0].data, {"context_window": {"used": 12, "size": 100}})
        self.assertNotIn("usage", evs[0].data)

        class _Usage:
            total_tokens = 5
            input_tokens = 2
            output_tokens = 3

        class _Resp:
            stop_reason = "end_turn"
            usage = _Usage()

        term = map_stop_reason(_Resp(), session_id="s", backend="acp")
        self.assertEqual(term.data["usage"]["total_tokens"], 5)

    async def test_unknown_update_ignored_and_router_backpressure(self) -> None:
        from agent_harness.backends.acp.client import UpdateRouter
        from agent_harness.backends.acp.events import map_session_update

        self.assertEqual(
            map_session_update({"sessionUpdate": "some_future_event"}, session_id="s", backend="acp"),
            [],
        )
        # P1-3：无法保真合并的溢出必须标记（绝不静默丢弃后仍当成功）；
        # 队列保留已入队的完整前缀，由 Session 判定为不完整失败。
        router = UpdateRouter(maxsize=3)
        for i in range(5):
            await router.push("s", i)
        self.assertEqual(router.dropped, 2)
        self.assertGreaterEqual(router.overflow_stats().get("s", 0), 2)
        self.assertEqual(await router.drain("s"), [0, 1, 2])


class AcpConcurrencyLockFaults(AcpFaultBase):
    async def test_waiter_rejected_after_first_cancelled(self) -> None:
        """P1-5：A 持锁运行并被取消标记不可复用 → 等锁的 B 必须被拒绝。"""
        rt, log = await self._runtime(timeout=5.0)
        async with rt.session(thread_id="", cwd=".") as chat:
            a = asyncio.create_task(self._collect(chat, "slow"))
            await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
            b = asyncio.create_task(self._collect(chat, "echoB"))
            await asyncio.sleep(0.05)
            await chat.cancel()
            with self.assertRaises(HarnessCancelledError):
                await asyncio.wait_for(a, 2.0)
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(b, 2.0)
            evs = self._read_log(log)
            self.assertFalse(
                any(e["event"] == "prompt" and e["detail"] == "echoB" for e in evs),
                "等锁任务在会话不可复用后仍发送了 prompt",
            )

    async def test_different_sessions_parallel_and_isolated_cancel(self) -> None:
        rt, log = await self._runtime(timeout=5.0)
        s1 = rt.session(thread_id="", cwd=".")
        s2 = rt.session(thread_id="", cwd=".")
        await s1.__aenter__()
        await s2.__aenter__()
        try:
            t1 = asyncio.create_task(self._collect(s1, "hang"))
            await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
            events = await asyncio.wait_for(self._collect(s2, "ok2"), timeout=3.0)
            self.assertEqual(events[-1].data["text"], "echo:ok2")
            await s1.cancel()
            with self.assertRaises(HarnessCancelledError):
                await asyncio.wait_for(t1, 2.0)
            # s2 不受影响，仍可继续
            events2 = await asyncio.wait_for(self._collect(s2, "ok3"), timeout=3.0)
            self.assertEqual(events2[-1].data["text"], "echo:ok3")
        finally:
            await s1.__aexit__(None, None, None)
            await s2.__aexit__(None, None, None)


class AcpPermissionFaults(AcpFaultBase):
    async def _ask_with_handler(self, handler, **extra) -> str:
        rt, log = await self._runtime(timeout=5.0, extra=extra)
        cfg_rt = rt
        # 重新构建带 permission_handler 的 runtime（config 需在构造期传入）
        await rt.close()
        from agent_harness.backends.acp import build_acp_agent

        cfg = {
            "acp": {
                "command": sys.executable,
                "args": [_FAKE_AGENT],
                "timeout": 5.0,
                "permission_handler": handler,
                "env": {"FAKE_ACP_LOG": log},
                **extra,
            }
        }
        rt2 = build_acp_agent(config=cfg)
        await rt2.start()
        try:
            async with rt2.session(thread_id="", cwd=".") as chat:
                return await chat.ask("perm")
        finally:
            await rt2.close()

    async def test_permission_allow_and_deny_roundtrip(self) -> None:
        self.assertEqual(await self._ask_with_handler(lambda s, t, o: "allow"), "perm:allowed:allow")
        self.assertEqual(await self._ask_with_handler(lambda s, t, o: None), "perm:denied")
        self.assertEqual(await self._ask_with_handler(lambda s, t, o: "bogus"), "perm:denied")

    async def test_permission_exception_and_timeout_deny(self) -> None:
        def boom(s, t, o):
            raise RuntimeError("handler bug")

        self.assertEqual(await self._ask_with_handler(boom), "perm:denied")

        async def slow(s, t, o):
            await asyncio.sleep(0.5)
            return "allow"

        self.assertEqual(
            await self._ask_with_handler(slow, permission_timeout=0.05),
            "perm:denied",
        )


class AcpResumeAndCapabilityFaults(AcpFaultBase):
    async def test_resume_ok_unsupported_not_found(self) -> None:
        rt, log = await self._runtime(timeout=5.0)
        # ok：原生会话加载成功，但不等于历史已重放
        async with rt.session(thread_id="fake-existing", cwd=".") as chat:
            self.assertTrue(chat.resumed)
            self.assertFalse(chat.history_replayed)
            self.assertEqual(chat.thread_id, "fake-existing")
        # 不支持恢复（method not found）→ 新建，且缓存键重绑到新 ID
        async with rt.session(thread_id="method-1", cwd=".") as chat:
            self.assertFalse(chat.resumed)
            self.assertEqual(chat.resume_reason, "resume_unsupported")
            self.assertNotEqual(chat.thread_id, "method-1")
            self.assertNotIn("method-1", rt._sessions)
            new_id = chat.thread_id
            self.assertIn(new_id, rt._sessions)
        # 会话不存在 → 新建
        async with rt.session(thread_id="missing-1", cwd=".") as chat:
            self.assertFalse(chat.resumed)
            self.assertEqual(chat.resume_reason, "resume_not_found")
            self.assertNotIn("missing-1", rt._sessions)

    async def test_resume_auth_permission_connection_protocol_raise(self) -> None:
        from agent_harness.backends.acp import AcpResumeError

        rt, log = await self._runtime(timeout=5.0)
        cases = {
            "auth-1": "auth",
            "permfail-1": "permission",
            "connfail-1": "connection",
            "proto-1": "protocol",
        }
        for sid, reason in cases.items():
            with self.subTest(session_id=sid):
                chat = rt.session(thread_id=sid, cwd=".")
                with self.assertRaises(AcpResumeError) as ctx:
                    await chat.__aenter__()
                self.assertEqual(ctx.exception.reason, reason)
                # 不得被静默当作新建会话（失败后缓存占位应被释放）
                self.assertNotIn(sid, rt._sessions)

    async def test_negotiated_capabilities_and_auth_methods_per_runtime(self) -> None:
        rt1, _ = await self._runtime(timeout=5.0, env={"FAKE_ACP_NO_RESUME": "1", "FAKE_ACP_AUTH": "1"})
        rt2, _ = await self._runtime(timeout=5.0)
        eff1 = rt1.effective_capabilities
        eff2 = rt2.effective_capabilities
        self.assertFalse(eff1.resume)
        self.assertTrue(eff2.resume)
        self.assertTrue(eff1.event_stream)
        self.assertTrue(eff1.capabilities_negotiated)
        self.assertEqual(eff1.auth_methods, ("env-token",))
        self.assertEqual(eff2.auth_methods, ())
        self.assertEqual(eff1.mcp_carrier_locations, ())
        # 协商结果不回写全局注册表
        from agent_harness import create_extended_registry

        reg = create_extended_registry(acp=True)
        self.assertTrue(reg.capabilities("acp").resume)
        # 协商不支持恢复 → 不调用 load，直接新建
        async with rt1.session(thread_id="whatever", cwd=".") as chat:
            self.assertFalse(chat.resumed)
            self.assertEqual(chat.resume_reason, "resume_unsupported")

    async def test_session_manager_reports_fallback_and_checkpoints_new_id(self) -> None:
        from agent_harness import (
            HarnessRegistry,
            HarnessSpec,
            SessionManager,
            SessionState,
        )
        from agent_harness.backends.acp import build_acp_agent
        from agent_harness.backends.acp.capabilities import default_acp_capabilities

        log = tempfile.mktemp(prefix="acp_sm_", suffix=".log")
        self.addCleanup(self._remove, log)
        cfg = {"acp": {
            "command": sys.executable, "args": [_FAKE_AGENT], "timeout": 5.0,
            "env": {"FAKE_ACP_LOG": log},
        }}
        reg = HarnessRegistry()
        reg.register(HarnessSpec(
            "acp", lambda *, config=None, logger=None, **kw: build_acp_agent(
                config=config, logger=logger, **kw,
            ),
            capabilities=default_acp_capabilities(),
        ))
        root = tempfile.mkdtemp(prefix="acp_sm_store_")
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        mgr = SessionManager(root=root, registry=reg)
        try:
            # 写入一个旧会话状态（会话不存在；身份为当前配置的有效身份）
            from agent_harness import resolve_runtime_identity

            state = SessionState(
                backend="acp", session_id="missing-1", model="", cwd=".",
                runtime_identity=resolve_runtime_identity("acp", cfg),
            )
            await mgr._store.save("k", state)
            result = await mgr.resume_detailed(
                "k", backend="acp", config=cfg, cwd=".",
            )
            self.assertFalse(result.resumed)
            self.assertEqual(result.reason, "resume_not_found")
            self.assertNotEqual(result.chat.thread_id, "missing-1")
            await mgr.checkpoint("k", result.chat)
            saved = await mgr._store.load("k")
            self.assertEqual(saved.session_id, result.chat.thread_id)
        finally:
            await mgr.close_all()

    async def test_effective_capabilities_used_by_session_manager(self) -> None:
        """握手声明不支持恢复时，SessionManager 直接走新建（不尝试 load）。"""
        from agent_harness import HarnessRegistry, HarnessSpec, SessionManager, SessionState
        from agent_harness.backends.acp import build_acp_agent
        from agent_harness.backends.acp.capabilities import default_acp_capabilities

        log = tempfile.mktemp(prefix="acp_sm2_", suffix=".log")
        self.addCleanup(self._remove, log)
        cfg = {"acp": {
            "command": sys.executable, "args": [_FAKE_AGENT], "timeout": 5.0,
            "env": {"FAKE_ACP_LOG": log, "FAKE_ACP_NO_RESUME": "1"},
        }}
        reg = HarnessRegistry()
        reg.register(HarnessSpec(
            "acp", lambda *, config=None, logger=None, **kw: build_acp_agent(
                config=config, logger=logger, **kw,
            ),
            capabilities=default_acp_capabilities(),
        ))
        root = tempfile.mkdtemp(prefix="acp_sm_store2_")
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        mgr = SessionManager(root=root, registry=reg)
        try:
            from agent_harness import resolve_runtime_identity

            await mgr._store.save("k", SessionState(
                backend="acp", session_id="existing-1", model="", cwd=".",
                runtime_identity=resolve_runtime_identity("acp", cfg),
            ))
            result = await mgr.resume_detailed("k", backend="acp", config=cfg, cwd=".")
            self.assertFalse(result.resumed)
            self.assertEqual(result.reason, "resume_unsupported")
            evs = self._read_log(log)
            self.assertFalse(any(e["event"] == "load" for e in evs), "不应尝试 load")
        finally:
            await mgr.close_all()


class AcpLifecycleFaults(AcpFaultBase):
    async def test_start_close_idempotent_and_concurrent(self) -> None:
        log = tempfile.mktemp(prefix="acp_life_", suffix=".log")
        self.addCleanup(self._remove, log)
        from agent_harness.backends.acp import build_acp_agent

        cfg = {"acp": {
            "command": sys.executable, "args": [_FAKE_AGENT], "timeout": 5.0,
            "env": {"FAKE_ACP_LOG": log},
        }}
        rt = build_acp_agent(config=cfg)
        await asyncio.gather(rt.start(), rt.start(), rt.start())
        self.assertEqual(sum(1 for e in self._read_log(log) if e["event"] == "initialize"), 1)
        await asyncio.gather(rt.close(), rt.close())
        await rt.close()  # 幂等
        # 关闭后可重新启动
        await rt.start()
        async with rt.session(thread_id="", cwd=".") as chat:
            self.assertEqual(await chat.ask("ok"), "echo:ok")
        await rt.close()

    async def test_spawn_failure_gives_clear_error(self) -> None:
        from agent_harness.backends.acp import build_acp_agent, build_codex_acp_agent

        rt = build_acp_agent(config={"acp": {
            "command": "definitely-not-exist-acp-binary-xyz", "args": [],
        }})
        with self.assertRaises(RuntimeError) as ctx:
            await rt.start()
        self.assertIn("启动失败", str(ctx.exception))
        # codex-acp 缺失时给出适配器安装/配置提示
        rt2 = build_codex_acp_agent(config={"acp": {
            "codex_acp_command": "definitely-not-exist-codex-acp-xyz",
        }})
        with self.assertRaises(RuntimeError) as ctx2:
            await rt2.start()
        self.assertIn("@agentclientprotocol/codex-acp", str(ctx2.exception))

    async def test_stderr_redaction(self) -> None:
        from agent_harness.backends.acp.transport import _redact, _secret_values

        secrets = _secret_values({"DEEPSEEK_API_KEY": "sk-super-secret-123456", "PATH": "x"})
        line = "token=sk-super-secret-123456 auth Bearer abcdef123456789"
        out = _redact(line, secrets)
        self.assertNotIn("sk-super-secret-123456", out)
        self.assertNotIn("abcdef123456789", out)
        self.assertIn("***", out)

    async def test_session_cache_and_lock_cleanup(self) -> None:
        rt, log = await self._runtime(timeout=5.0)
        for _ in range(6):
            async with rt.session(thread_id="", cwd=".") as chat:
                await chat.ask("ok")
        self.assertEqual(rt._sessions, {})
        self.assertEqual(rt._session_locks, {})
        await rt.close()
        self.assertEqual(rt._router.session_ids(), [])
        self.assertEqual(rt._unsafe_sessions, set())

    async def test_descendant_process_cleanup_on_close(self) -> None:
        rt, log = await self._runtime(
            timeout=5.0, env={"FAKE_ACP_SPAWN_CHILD": "1"},
        )
        evs = await self._wait_log(log, lambda es: any(e["event"] == "child" for e in es))
        child = next((e["detail"] for e in evs if e["event"] == "child"), "")
        self.assertTrue(child.isdigit(), f"未记录子进程 pid: {evs}")
        pid = int(child)
        self.assertTrue(_pid_alive(pid))
        await rt.close()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and _pid_alive(pid):
            await asyncio.sleep(0.1)
        self.assertFalse(_pid_alive(pid), f"Runtime 关闭后后代进程仍存活 pid={pid}")


if __name__ == "__main__":
    unittest.main()
