"""第三轮 ACP 回归测试（P1-2/3/6, P2-2/4/5/6）。

覆盖：
- 用户取消后远端忽略取消返回 end_turn / 永不返回 / 延迟确认 / 迟到正文 /
  权限等待中取消 / 远端退出：唯一终态 + 对应异常语义；
- 等待锁的任务被取消不影响持锁任务；不同会话隔离；
- 队列保真合并（容量 1/2/10）与不可合并溢出明确失败（绝不残缺成功）；
- 慢消费者不阻塞其他会话；溢出后取消；已关闭会话迟到事件不重建队列；
- 显式 sandbox/model/skills/MCP 能力校验（fail-closed）；
- 严格假 Agent 的会话关闭/恢复边界（keep/close/close_native/重启）；
- 非正常 stop_reason 语义；
- 权限回调异常日志与错误文本脱敏。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import shutil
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
    HarnessUnsupportedCapabilityError,
)

_FAKE_AGENT = str(pathlib.Path(__file__).with_name("_fake_acp_agent.py").resolve())


def _read_log(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


def _terminals(events: list) -> list:
    return [
        e.type for e in events
        if e.type in (EventType.TURN_COMPLETED, EventType.TURN_FAILED, EventType.TURN_CANCELLED)
    ]


class AcpPureSimRound3(unittest.IsolatedAsyncioTestCase):
    """不依赖官方 SDK 的纯模拟测试（无 ACP SDK 环境也运行）。"""

    def _runtime(self, *, maxsize: int = 100, conn_cls=None):
        from agent_harness.backends.acp.client import UpdateRouter
        from agent_harness.backends.acp.session import AcpSession  # noqa: F401

        class _RT:
            backend = "acp"
            config = {}
            session_close_policy = "auto"

            def __init__(self):
                self.router = UpdateRouter(maxsize=maxsize)
                self.conn = (conn_cls or _Conn)()
                self._locks = {}

            def session_lock(self, sid):
                return self._locks.setdefault(sid, asyncio.Lock())

            async def new_session(self, cwd):
                return "s1"

            async def load_session(self, cwd, sid):
                return "ok"

            async def close_session(self, sid):
                pass

        return _RT()


class _Conn:
    async def prompt(self, **kw):
        return type("R", (), {"stop_reason": "end_turn", "usage": None})()

    async def cancel(self, **kw):
        pass


class AcpQueuePureSimTests(AcpPureSimRound3):
    async def test_text_only_burst_coalesces_at_capacity_1(self) -> None:
        from agent_harness.backends.acp.client import UpdateRouter
        from agent_harness.backends.acp.session import AcpSession

        class _RT:
            backend = "acp"
            config = {}
            session_close_policy = "auto"

            def __init__(self):
                self.router = UpdateRouter(maxsize=1)
                self.conn = _Burst2()
                self._locks = {}

            def session_lock(self, sid):
                return self._locks.setdefault(sid, asyncio.Lock())

            async def new_session(self, cwd):
                return "s1"

            async def load_session(self, cwd, sid):
                return "ok"

            async def close_session(self, sid):
                pass

        class _Burst2:
            async def prompt(self, **kw):
                for i in range(60):
                    await rt.router.push(
                        "s1", {"sessionUpdate": "agent_message_chunk", "content": {"text": f"x{i},"}},
                    )
                return type("R", (), {"stop_reason": "end_turn", "usage": None})()

            async def cancel(self, **kw):
                pass

        rt = _RT()
        chat = AcpSession(rt, thread_id="s1")
        await chat.__aenter__()
        events = [ev async for ev in chat.stream("hi")]
        self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
        expected = "".join(f"x{i}," for i in range(60))
        self.assertEqual(events[-1].data["text"], expected)
        self.assertEqual(rt.router.overflow_stats(), {})

    async def test_non_mergeable_overflow_fails_incomplete_not_success(self) -> None:
        class _TextTool:
            async def prompt(self, **kw):
                await rt.router.push(
                    "s1", {"sessionUpdate": "agent_message_chunk", "content": {"text": "A"}},
                )
                await rt.router.push(
                    "s1", {"sessionUpdate": "tool_call", "toolCallId": "1", "status": "in_progress"},
                )
                return type("R", (), {"stop_reason": "end_turn", "usage": None})()

            async def cancel(self, **kw):
                pass

        from agent_harness.backends.acp.client import UpdateRouter
        from agent_harness.backends.acp.session import AcpSession

        class _RT:
            backend = "acp"
            config = {}
            session_close_policy = "auto"

            def __init__(self):
                self.router = UpdateRouter(maxsize=1)
                self.conn = _TextTool()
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
        seen = []
        with self.assertRaises(HarnessIncompleteTurnError):
            async for ev in chat.stream("hi"):
                seen.append(ev.type)
        self.assertNotIn(EventType.TURN_COMPLETED, seen)
        self.assertTrue(chat._unsafe_to_reuse)
        self.assertGreaterEqual(rt.router.overflow_stats().get("s1", 0), 1)

    async def test_router_lifecycle_and_coalescing(self) -> None:
        from agent_harness.backends.acp.client import UpdateRouter

        router = UpdateRouter(maxsize=1, closed_maxsize=2, pending_sessions=2)
        # 文本 / 思考合并 + usage 快照覆盖
        await router.ensure("s")
        await router.push("s", {"sessionUpdate": "agent_thought_chunk", "content": {"text": "a"}})
        await router.push("s", {"sessionUpdate": "agent_thought_chunk", "content": {"text": "b"}})
        drained = await router.drain("s")
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0]["content"]["text"], "ab")
        await router.push("s", {"sessionUpdate": "usage_update", "used": 1, "size": 10})
        await router.push("s", {"sessionUpdate": "usage_update", "used": 2, "size": 10})
        drained = await router.drain("s")
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0]["used"], 2)
        # 已关闭会话迟到事件不重建队列
        await router.drop("s")
        await router.push("s", {"sessionUpdate": "agent_message_chunk", "content": {"text": "late"}})
        self.assertEqual(router.session_ids(), [])
        self.assertGreaterEqual(router.orphaned, 1)
        # 未知会话临时缓存有界
        for i in range(10):
            await router.push(f"u{i}", {"sessionUpdate": "agent_message_chunk", "content": {"text": "x"}})
        self.assertLessEqual(len(router._pending), 2)
        self.assertGreaterEqual(router.dropped, 1)


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpRound3Base(unittest.IsolatedAsyncioTestCase):
    async def _runtime(self, *, timeout: float = 5.0, extra: dict | None = None,
                       env: dict | None = None, log: str | None = None):
        from agent_harness.backends.acp import build_acp_agent

        log_path = log or tempfile.mktemp(prefix="acp_r3_", suffix=".log")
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
    def _remove_dir(path: str) -> None:
        shutil.rmtree(path, ignore_errors=True)

    async def _wait_log(self, path: str, pred, timeout: float = 2.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            evs = _read_log(path)
            if pred(evs):
                return evs
            await asyncio.sleep(0.02)
        return _read_log(path)

    async def _consume(self, chat, prompt: str, **kwargs):
        return [ev async for ev in chat.stream(prompt, **kwargs)]


class AcpCancelRound3Tests(AcpRound3Base):
    async def test_cancel_ignored_end_turn_never_completes(self) -> None:
        rt, log = await self._runtime(timeout=5.0)
        async with rt.session(thread_id="", cwd=".") as chat:
            seen: list = []

            async def consume():
                async for ev in chat.stream("ignore-cancel-end"):
                    seen.append(ev)

            task = asyncio.create_task(consume())
            await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
            await chat.cancel()
            with self.assertRaises(HarnessCancelledError):
                await asyncio.wait_for(task, timeout=2.0)
            self.assertNotIn(EventType.TURN_COMPLETED, [e.type for e in seen])
            terms = _terminals(seen)
            self.assertEqual(terms, [EventType.TURN_CANCELLED])
            self.assertTrue(chat._unsafe_to_reuse)

    async def test_cancel_stubborn_returns_within_stop_grace(self) -> None:
        rt, log = await self._runtime(timeout=5.0, extra={"stop_grace": 0.2})
        async with rt.session(thread_id="", cwd=".") as chat:
            seen: list = []

            async def consume():
                async for ev in chat.stream("stubborn"):
                    seen.append(ev)

            task = asyncio.create_task(consume())
            await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
            t0 = time.monotonic()
            await chat.cancel()
            with self.assertRaises(HarnessCancelledError):
                await asyncio.wait_for(task, timeout=1.5)
            self.assertLess(time.monotonic() - t0, 1.2)
            self.assertFalse(chat.last_abort_confirmed)
            self.assertTrue(chat.last_abort_notified)
            self.assertEqual(_terminals(seen), [EventType.TURN_CANCELLED])

    async def test_delayed_cancel_is_confirmed(self) -> None:
        rt, log = await self._runtime(timeout=5.0, extra={"stop_grace": 1.0})
        async with rt.session(thread_id="", cwd=".") as chat:
            task = asyncio.create_task(self._consume(chat, "delayed-cancel"))
            await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
            await chat.cancel()
            with self.assertRaises(HarnessCancelledError):
                await asyncio.wait_for(task, timeout=2.0)
            self.assertTrue(chat.last_abort_notified)
            self.assertTrue(chat.last_abort_confirmed)

    async def test_late_text_after_cancel_not_emitted(self) -> None:
        rt, log = await self._runtime(timeout=5.0)
        async with rt.session(thread_id="", cwd=".") as chat:
            seen: list = []

            async def consume():
                async for ev in chat.stream("late-text"):
                    seen.append(ev)

            task = asyncio.create_task(consume())
            await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
            await chat.cancel()
            with self.assertRaises(HarnessCancelledError):
                await asyncio.wait_for(task, timeout=2.0)
            texts = [e.data.get("text", "") for e in seen if e.type is EventType.TEXT_DELTA]
            self.assertNotIn("late", texts)
            self.assertEqual(_terminals(seen), [EventType.TURN_CANCELLED])

    async def test_cancel_during_permission_wait(self) -> None:
        async def slow_handler(sid, tool, options):
            await asyncio.sleep(0.25)
            return "allow"

        rt, log = await self._runtime(
            timeout=5.0,
            extra={"permission_handler": slow_handler, "permission_timeout": 5.0},
        )
        async with rt.session(thread_id="", cwd=".") as chat:
            task = asyncio.create_task(self._consume(chat, "perm-cancel"))
            await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
            await asyncio.sleep(0.05)
            t0 = time.monotonic()
            await chat.cancel()
            with self.assertRaises(HarnessCancelledError):
                await asyncio.wait_for(task, timeout=1.5)
            self.assertLess(time.monotonic() - t0, 1.2)
            self.assertTrue(chat._unsafe_to_reuse)
            await asyncio.sleep(0.3)  # 让权限回调线程自然结束

    async def test_cancel_when_remote_process_exits(self) -> None:
        rt, log = await self._runtime(timeout=5.0)
        async with rt.session(thread_id="", cwd=".") as chat:
            seen: list = []

            async def consume():
                async for ev in chat.stream("cancel-crash"):
                    seen.append(ev)

            task = asyncio.create_task(consume())
            await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
            await chat.cancel()
            with self.assertRaises((HarnessCancelledError, HarnessTurnFailedError)):
                await asyncio.wait_for(task, timeout=3.0)
            self.assertNotIn(EventType.TURN_COMPLETED, [e.type for e in seen])
            self.assertLessEqual(len(_terminals(seen)), 1)

    async def test_cancel_after_completed_does_not_override(self) -> None:
        rt, log = await self._runtime(timeout=5.0)
        async with rt.session(thread_id="", cwd=".") as chat:
            events = await self._consume(chat, "ok")
            self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
            await chat.cancel()
            self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
            with self.assertRaises(RuntimeError):
                await self._consume(chat, "again")

    async def test_waiter_cancelled_does_not_cancel_holder(self) -> None:
        rt, log = await self._runtime(timeout=5.0)
        async with rt.session(thread_id="", cwd=".") as chat:
            a = asyncio.create_task(self._consume(chat, "partial"))
            await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
            b = asyncio.create_task(self._consume(chat, "echoB"))
            await asyncio.sleep(0.02)
            b.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await b
            events = await asyncio.wait_for(a, timeout=3.0)
            self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
            self.assertEqual(events[-1].data["text"], "echo:partial")


class AcpQueueRealTests(AcpRound3Base):
    async def test_burst_text_preserved_for_capacities(self) -> None:
        expected = "".join(f"x{i}," for i in range(100))
        for maxsize in (1, 2, 10):
            with self.subTest(maxsize=maxsize):
                rt, log = await self._runtime(
                    timeout=10.0, extra={"update_queue_maxsize": maxsize},
                )
                async with rt.session(thread_id="", cwd=".") as chat:
                    events = await self._consume(chat, "burst:100")
                self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(events[-1].data["text"], expected)
                self.assertEqual(rt.router.overflow_stats(), {})
                await rt.close()

    async def test_overflow_with_slow_consumer_fails_and_isolates(self) -> None:
        rt, log = await self._runtime(
            timeout=10.0, extra={"update_queue_maxsize": 1},
        )
        s1 = rt.session(thread_id="", cwd=".")
        s2 = rt.session(thread_id="", cwd=".")
        await s1.__aenter__()
        await s2.__aenter__()
        try:
            gen = s1.stream("text-tool")
            first = await gen.__anext__()
            self.assertEqual(first.type, EventType.TEXT_DELTA)
            # 慢消费者：暂停消费，让 Agent 把队列灌满（文本/工具交替无法合并）
            await asyncio.sleep(0.25)
            # 其他会话不受影响（burst:1 只有一条文本，容量 1 可完整保留）
            events2 = await asyncio.wait_for(self._consume(s2, "burst:1"), timeout=3.0)
            self.assertEqual(events2[-1].type, EventType.TURN_COMPLETED)
            self.assertEqual(events2[-1].data["text"], "x0,")
            # 恢复消费：溢出必须明确失败，绝不以残缺正文成功
            with self.assertRaises(HarnessIncompleteTurnError):
                async for _ev in gen:
                    pass
            self.assertTrue(s1._unsafe_to_reuse)
            self.assertGreaterEqual(rt.router.overflow_stats().get(s1.thread_id, 0), 1)
        finally:
            await s1.__aexit__(None, None, None)
            await s2.__aexit__(None, None, None)

    async def test_overflow_then_cancel_yields_cancelled_not_success(self) -> None:
        rt, log = await self._runtime(
            timeout=10.0, extra={"update_queue_maxsize": 1},
        )
        async with rt.session(thread_id="", cwd=".") as chat:
            gen = chat.stream("text-tool")
            first = await gen.__anext__()
            self.assertEqual(first.type, EventType.TEXT_DELTA)
            await asyncio.sleep(0.25)
            await chat.cancel()
            with self.assertRaises(HarnessCancelledError):
                async for _ev in gen:
                    pass


class AcpCapabilityRound3Tests(AcpRound3Base):
    async def test_explicit_unsupported_capabilities_rejected_before_prompt(self) -> None:
        rt, log = await self._runtime(timeout=5.0)
        for kwargs, cap in (
            ({"sandbox": "read-only"}, "sandbox"),
            ({"sandbox": "workspace-write"}, "sandbox"),
            ({"model": "other-model"}, "model"),
            ({"skills": ["foo"]}, "skills"),
        ):
            with self.subTest(cap=cap, kwargs=kwargs):
                with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx:
                    rt.session(thread_id="", cwd=".", **kwargs)
                self.assertEqual(ctx.exception.capability, cap)
        evs = [e["event"] for e in _read_log(log)]
        self.assertNotIn("prompt", evs)
        self.assertNotIn("new", evs)
        # 普通无额外要求调用正常
        async with rt.session(thread_id="", cwd=".") as chat:
            self.assertEqual(await chat.ask("ok"), "echo:ok")

    async def test_mcp_transport_validation_and_passing(self) -> None:
        # sse 未协商支持 → 会话创建前失败
        rt, log = await self._runtime(
            timeout=5.0,
            extra={"mcp_servers": [
                {"name": "x", "transport": "sse", "url": "http://127.0.0.1:9/sse"},
            ]},
        )
        with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx:
            rt.session(thread_id="", cwd=".")
        self.assertEqual(ctx.exception.capability, "mcp")
        self.assertNotIn("new", [e["event"] for e in _read_log(log)])
        await rt.close()

        # http 已协商支持 → 实际传给 new_session（假 Agent 日志记录）
        rt2, log2 = await self._runtime(
            timeout=5.0,
            extra={"mcp_servers": [
                {"name": "web", "transport": "http", "url": "http://127.0.0.1:9/mcp",
                 "headers": {"Authorization": "Bearer sk-MCP-SECRET-123456"}},
                {"name": "local", "command": sys.executable, "args": ["-c", "pass"]},
            ]},
        )
        async with rt2.session(thread_id="", cwd=".") as chat:
            self.assertEqual(await chat.ask("ok"), "echo:ok")
        mcp_logs = [e["detail"] for e in _read_log(log2) if e["event"] == "mcp"]
        self.assertTrue(any("web:http" in d and "local:stdio" in d for d in mcp_logs), mcp_logs)
        self.assertNotIn("sk-MCP-SECRET-123456", json.dumps(_read_log(log2)))

    async def test_llm_explicit_capabilities(self) -> None:
        from agent_harness.backends.llm import build_llm_agent

        cfg = {
            "protocol": "openai-chat", "base_url": "http://127.0.0.1:1/v1",
            "model": "m", "api_key": "k",
        }
        rt = build_llm_agent(config=cfg)
        await rt.start()
        self.addAsyncCleanup(rt.close)
        with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx:
            rt.session(sandbox="read-only")
        self.assertEqual(ctx.exception.capability, "sandbox")
        with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx:
            rt.session(skills=["foo"])
        self.assertEqual(ctx.exception.capability, "skills")
        # model 支持（会话级覆盖）
        chat = rt.session(model="other")
        await chat.__aenter__()
        try:
            with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx:
                [ev async for ev in chat.stream("hi", skills=["foo"])]
            self.assertEqual(ctx.exception.capability, "skills")
        finally:
            await chat.__aexit__(None, None, None)

    async def test_session_manager_and_runner_reject_skills_for_extended(self) -> None:
        from agent_harness import (
            ConversationRunner,
            RuntimePool,
            SessionManager,
            TurnRequest,
            create_extended_registry,
        )

        reg = create_extended_registry(acp=True, llm=True)
        root = tempfile.mkdtemp(prefix="ah_cap_store_")
        self.addCleanup(self._remove_dir, root)
        mgr = SessionManager(root=root, registry=reg)
        try:
            with self.assertRaises(HarnessUnsupportedCapabilityError):
                await mgr.resume_detailed(
                    "k", backend="acp", cwd=".",
                    config={"acp": {"command": sys.executable, "args": [_FAKE_AGENT]}},
                    skills=("foo",),
                )
        finally:
            await mgr.close_all()

        # ConversationRunner 同样在任务开始前失败（不发送 prompt）
        log = tempfile.mktemp(prefix="acp_skill_", suffix=".log")
        self.addCleanup(self._remove, log)
        pool = RuntimePool(lambda o, k: SessionManager(root=None, registry=reg))
        runner = ConversationRunner(pool, sweep_idle=False)
        self.addAsyncCleanup(pool.close_all)
        cfg = {"acp": {
            "command": sys.executable, "args": [_FAKE_AGENT], "timeout": 5.0,
            "env": {"FAKE_ACP_LOG": log},
        }}
        with self.assertRaises(HarnessUnsupportedCapabilityError):
            [ev async for ev in runner.stream(
                owner="u", key="s", backend="acp", config=cfg, cwd=".",
                request=TurnRequest(prompt="hi", skills=("foo",)),
            )]
        self.assertNotIn("prompt", [e["event"] for e in _read_log(log)])


class AcpLifecycleRound3Tests(AcpRound3Base):
    async def test_persistent_session_kept_on_exit_and_resumable(self) -> None:
        state = tempfile.mktemp(prefix="acp_state_", suffix=".json")
        self.addCleanup(self._remove, state)
        rt, log = await self._runtime(
            timeout=5.0, env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        )
        chat = rt.session(thread_id="", cwd=".")
        await chat.__aenter__()
        sid = chat.thread_id
        self.assertEqual(await chat.ask("ok"), "echo:ok")
        await chat.__aexit__(None, None, None)
        evs = [e["event"] for e in _read_log(log)]
        self.assertNotIn("close", evs, "可恢复会话退出上下文时不应销毁原生会话")
        # 同 Runtime 恢复：严格假 Agent 仅接受已知 ID → load 成功
        chat2 = rt.session(thread_id=sid, cwd=".")
        await chat2.__aenter__()
        try:
            self.assertTrue(chat2.resumed)
            self.assertEqual(chat2.thread_id, sid)
            self.assertEqual(await chat2.ask("again"), "echo:again")
        finally:
            await chat2.__aexit__(None, None, None)
        # 显式关闭原生会话后旧 ID 失效，不映射到新会话
        await chat2.close_native()
        self.assertIn("close", [e["event"] for e in _read_log(log)])
        chat3 = rt.session(thread_id=sid, cwd=".")
        await chat3.__aenter__()
        try:
            self.assertFalse(chat3.resumed)
            self.assertEqual(chat3.resume_reason, "resume_not_found")
            self.assertNotEqual(chat3.thread_id, sid)
            self.assertNotIn(sid, rt._sessions)
        finally:
            await chat3.__aexit__(None, None, None)

    async def test_no_resume_agent_closes_native_on_exit(self) -> None:
        rt, log = await self._runtime(
            timeout=5.0, env={"FAKE_ACP_NO_RESUME": "1"},
        )
        async with rt.session(thread_id="", cwd=".") as chat:
            sid = chat.thread_id
            await chat.ask("ok")
        self.assertIn("close", [e["event"] for e in _read_log(log)])
        async with rt.session(thread_id=sid, cwd=".") as chat2:
            self.assertFalse(chat2.resumed)
            self.assertEqual(chat2.resume_reason, "resume_unsupported")
            self.assertNotEqual(chat2.thread_id, sid)

    async def test_session_close_policy_close(self) -> None:
        state = tempfile.mktemp(prefix="acp_state_close_", suffix=".json")
        self.addCleanup(self._remove, state)
        rt, log = await self._runtime(
            timeout=5.0,
            extra={"session_close_policy": "close"},
            env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        )
        async with rt.session(thread_id="", cwd=".") as chat:
            sid = chat.thread_id
            await chat.ask("ok")
        self.assertIn("close", [e["event"] for e in _read_log(log)])
        async with rt.session(thread_id=sid, cwd=".") as chat2:
            self.assertFalse(chat2.resumed)
            self.assertNotEqual(chat2.thread_id, sid)

    async def test_runtime_restart_keeps_persistent_session_resumable(self) -> None:
        from agent_harness.backends.acp import build_acp_agent

        state = tempfile.mktemp(prefix="acp_state2_", suffix=".json")
        self.addCleanup(self._remove, state)
        log = tempfile.mktemp(prefix="acp_restart_", suffix=".log")
        self.addCleanup(self._remove, log)
        cfg = {"acp": {
            "command": sys.executable, "args": [_FAKE_AGENT], "timeout": 5.0,
            "env": {"FAKE_ACP_LOG": log, "FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        }}
        rt1 = build_acp_agent(config=cfg)
        await rt1.start()
        chat = rt1.session(thread_id="", cwd=".")
        await chat.__aenter__()
        sid = chat.thread_id
        await chat.ask("ok")
        await chat.__aexit__(None, None, None)
        await rt1.close()
        self.assertNotIn("close", [e["event"] for e in _read_log(log)])
        rt2 = build_acp_agent(config=cfg)
        await rt2.start()
        self.addAsyncCleanup(rt2.close)
        chat2 = rt2.session(thread_id=sid, cwd=".")
        await chat2.__aenter__()
        try:
            self.assertTrue(chat2.resumed, chat2.resume_reason)
            self.assertEqual(chat2.thread_id, sid)
        finally:
            await chat2.__aexit__(None, None, None)

    async def test_auth_method_selection(self) -> None:
        rt, log = await self._runtime(
            timeout=5.0,
            env={"FAKE_ACP_AUTH": "1"},
            extra={"auth_method_id": "env-token"},
        )
        self.assertEqual(rt.auth_methods, ("env-token",))
        evs = _read_log(log)
        self.assertIn("authenticate", [e["event"] for e in evs])
        auth_ev = [e for e in evs if e["event"] == "authenticate"][0]
        self.assertEqual(auth_ev["detail"], "env-token")

    async def test_auth_failure_reports_methods(self) -> None:
        from agent_harness.backends.acp import AcpResumeError, build_acp_agent

        log = tempfile.mktemp(prefix="acp_authfail_", suffix=".log")
        self.addCleanup(self._remove, log)
        cfg = {"acp": {
            "command": sys.executable, "args": [_FAKE_AGENT], "timeout": 5.0,
            "auth_method_id": "bad",
            "env": {"FAKE_ACP_LOG": log, "FAKE_ACP_AUTH": "1"},
        }}
        rt = build_acp_agent(config=cfg)
        with self.assertRaises(AcpResumeError) as ctx:
            await rt.start()
        self.assertEqual(ctx.exception.reason, "auth")
        self.assertIn("env-token", str(ctx.exception))
        await rt.close()

    async def test_new_session_failure_includes_diagnostic_detail(self) -> None:
        rt, log = await self._runtime(
            timeout=5.0, env={"FAKE_ACP_NEW_FAIL": "1"},
        )
        chat = rt.session(thread_id="", cwd=".")
        with self.assertRaises(HarnessTurnFailedError) as ctx:
            await chat.__aenter__()
        self.assertEqual(ctx.exception.error_type, "acp_new_session")
        self.assertIn("koffi.node", str(ctx.exception))

    async def test_session_manager_strict_resume_across_turns(self) -> None:
        from agent_harness import (
            HarnessRegistry,
            HarnessSpec,
            SessionManager,
        )
        from agent_harness.backends.acp import build_acp_agent
        from agent_harness.backends.acp.capabilities import default_acp_capabilities

        state = tempfile.mktemp(prefix="acp_state3_", suffix=".json")
        self.addCleanup(self._remove, state)
        log = tempfile.mktemp(prefix="acp_sm_strict_", suffix=".log")
        self.addCleanup(self._remove, log)
        root = tempfile.mkdtemp(prefix="ah_sm_strict_")
        self.addCleanup(self._remove_dir, root)
        reg = HarnessRegistry()
        reg.register(HarnessSpec(
            "acp",
            lambda *, config=None, logger=None, **kw: build_acp_agent(
                config=config, logger=logger, **kw,
            ),
            capabilities=default_acp_capabilities(),
        ))
        cfg = {"acp": {
            "command": sys.executable, "args": [_FAKE_AGENT], "timeout": 5.0,
            "env": {"FAKE_ACP_LOG": log, "FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        }}
        mgr = SessionManager(root=root, registry=reg)
        try:
            r1 = await mgr.resume_detailed("k", backend="acp", config=cfg, cwd=".")
            self.assertFalse(r1.resumed)
            sid = r1.chat.thread_id
            await mgr.checkpoint("k", r1.chat)
            await r1.chat.__aexit__(None, None, None)
            r2 = await mgr.resume_detailed("k", backend="acp", config=cfg, cwd=".")
            self.assertTrue(r2.resumed, r2.reason)
            self.assertEqual(r2.chat.thread_id, sid)
            await r2.chat.__aexit__(None, None, None)
        finally:
            await mgr.close_all()
        evs = [e["event"] for e in _read_log(log)]
        self.assertIn("new", evs)
        self.assertIn("load", evs)


class AcpStopReasonRound3Tests(AcpRound3Base):
    async def test_non_normal_stop_reasons(self) -> None:
        cases = {
            "max-tokens": ("AcpOutputLimit", "max_tokens"),
            "max-turn": ("AcpTurnLimit", "max_turn_requests"),
            "refusal": ("AcpRefusal", "refusal"),
        }
        rt, log = await self._runtime(timeout=5.0)
        for prompt, (err_type, stop_reason) in cases.items():
            with self.subTest(prompt=prompt):
                seen: list = []
                chat = rt.session(thread_id="", cwd=".")
                await chat.__aenter__()
                try:
                    with self.assertRaises(HarnessTurnFailedError) as ctx:
                        async for ev in chat.stream(prompt):
                            seen.append(ev)
                    self.assertEqual(ctx.exception.error_type, err_type)
                    terms = _terminals(seen)
                    self.assertEqual(terms, [EventType.TURN_FAILED])
                    failed = [e for e in seen if e.type is EventType.TURN_FAILED][0]
                    self.assertEqual(failed.data.get("stop_reason"), stop_reason)
                finally:
                    await chat.__aexit__(None, None, None)
        # 缺失 stop_reason（协议层异常响应无法经真实 SDK 校验，用映射层验证）
        from agent_harness.backends.acp.events import map_stop_reason

        class _NoStop:
            stop_reason = None
            usage = None

        missing = map_stop_reason(_NoStop(), session_id="s", backend="acp")
        self.assertEqual(missing.type, EventType.TURN_FAILED)
        self.assertEqual(missing.data.get("error_type"), "AcpMissingStopReason")
        self.assertEqual(missing.data.get("stop_reason"), "")
        # 未知停止原因保守失败
        class _Unknown:
            stop_reason = "something_new"
            usage = None

        unknown = map_stop_reason(_Unknown(), session_id="s", backend="acp")
        self.assertEqual(unknown.type, EventType.TURN_FAILED)
        self.assertEqual(unknown.data.get("error_type"), "AcpStopReason")
        # max_tokens 场景已流式展示部分输出，但终态明确失败
        chat = rt.session(thread_id="", cwd=".")
        await chat.__aenter__()
        try:
            seen = []
            with self.assertRaises(HarnessTurnFailedError):
                async for ev in chat.stream("max-tokens"):
                    seen.append(ev)
            texts = [e.data.get("text") for e in seen if e.type is EventType.TEXT_DELTA]
            self.assertEqual(texts, ["partial"])
        finally:
            await chat.__aexit__(None, None, None)


class AcpRedactionRound3Tests(AcpRound3Base):
    async def test_error_text_and_permission_log_redacted(self) -> None:
        secret = "sk-SECRET-TOKEN-123456789"
        rt, log = await self._runtime(
            timeout=5.0,
            env={"DEEPSEEK_API_KEY": secret},
        )
        self.assertNotIn(secret, rt._redact_text(f"auth failed with {secret}"))
        await rt.close()

        def boom(sid, tool, options):
            raise RuntimeError(f"handler failure secret={secret}")

        log2 = tempfile.mktemp(prefix="acp_redact_", suffix=".log")
        self.addCleanup(self._remove, log2)
        rt2, _ = await self._runtime(
            timeout=5.0,
            env={"DEEPSEEK_API_KEY": secret, "FAKE_ACP_LOG": log2},
            extra={"permission_handler": boom},
        )
        logger = logging.getLogger("agent_harness.backends.acp.permissions")
        with self.assertLogs(logger, level="WARNING") as cm:
            async with rt2.session(thread_id="", cwd=".") as chat:
                reply = await chat.ask("perm")
        self.assertEqual(reply, "perm:denied")
        joined = "\n".join(cm.output)
        self.assertNotIn(secret, joined)
        self.assertNotIn(secret, json.dumps(_read_log(log2)))


if __name__ == "__main__":
    unittest.main()
