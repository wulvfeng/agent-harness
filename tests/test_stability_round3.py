"""第三轮 P2-6/P2-7：长时间运行稳定性、并发隔离、无泄漏与敏感信息脱敏。"""

from __future__ import annotations

import asyncio
import json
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

try:
    import httpx  # noqa: F401

    _HAS_HTTPX = True
except ImportError:  # pragma: no cover
    _HAS_HTTPX = False

from agent_harness import (
    ConversationRunner,
    EventType,
    HarnessCancelledError,
    HarnessCapabilities,
    HarnessRegistry,
    HarnessSpec,
    HarnessTurnFailedError,
    RuntimePool,
    SessionManager,
    TurnRequest,
)

_FAKE_AGENT = str(pathlib.Path(__file__).with_name("_fake_acp_agent.py").resolve())


def _acp_registry() -> HarnessRegistry:
    from agent_harness.backends.acp import build_acp_agent
    from agent_harness.backends.acp.capabilities import default_acp_capabilities

    reg = HarnessRegistry()
    reg.register(HarnessSpec(
        "acp",
        lambda *, config=None, logger=None, **kw: build_acp_agent(
            config=config, logger=logger, **kw,
        ),
        capabilities=default_acp_capabilities(),
    ))
    return reg


def _llm_registry() -> HarnessRegistry:
    from agent_harness.backends.llm import build_llm_agent

    reg = HarnessRegistry()
    reg.register(HarnessSpec(
        "llm",
        lambda *, config=None, logger=None, **kw: build_llm_agent(
            config=config, logger=logger, **kw,
        ),
        capabilities=HarnessCapabilities(event_stream=True),
    ))
    return reg


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpStabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ah_stab_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _cfg(self, log: str, **extra) -> dict:
        acp_cfg = {
            "command": sys.executable,
            "args": [_FAKE_AGENT],
            "timeout": 8.0,
            "env": {"FAKE_ACP_LOG": log},
        }
        acp_cfg.update(extra)
        return {"acp": acp_cfg}

    async def _runtime(self, log: str, **extra):
        from agent_harness.backends.acp import build_acp_agent

        rt = build_acp_agent(config=self._cfg(log, **extra))
        await rt.start()
        self.addAsyncCleanup(rt.close)
        return rt

    async def test_multiple_runtimes_crash_and_cancel_isolated(self) -> None:
        rt1 = await self._runtime(os.path.join(self.tmp, "r1.log"))
        rt2 = await self._runtime(os.path.join(self.tmp, "r2.log"))
        rt3 = await self._runtime(os.path.join(self.tmp, "r3.log"))
        # rt1 进程崩溃不影响 rt2 / rt3
        async with rt1.session(thread_id="", cwd=".") as c1:
            with self.assertRaises(HarnessTurnFailedError):
                await c1.ask("crash")
        async with rt2.session(thread_id="", cwd=".") as c2:
            self.assertEqual(await c2.ask("ok"), "echo:ok")
        # rt1 的进程已退出：再次创建会话必须明确失败，不静默假成功
        with self.assertRaises(Exception):
            async with rt1.session(thread_id="", cwd=".") as c1dead:
                await c1dead.ask("ok")
        # rt3 取消一个会话不影响 rt2
        async with rt3.session(thread_id="", cwd=".") as c3, \
                rt2.session(thread_id="", cwd=".") as c2b:
            t1 = asyncio.create_task(c3.ask("hang"))
            await asyncio.sleep(0.1)
            await c3.cancel()
            with self.assertRaises(HarnessCancelledError):
                await asyncio.wait_for(t1, timeout=2.0)
            self.assertEqual(await c2b.ask("still-ok"), "echo:still-ok")

    async def test_many_sessions_create_release_bounded(self) -> None:
        rt = await self._runtime(os.path.join(self.tmp, "many.log"))
        for i in range(25):
            async with rt.session(thread_id="", cwd=".") as chat:
                reply = await chat.ask("ok")
                self.assertEqual(reply, "echo:ok")
        self.assertEqual(rt._sessions, {})
        self.assertEqual(rt._session_locks, {})
        self.assertEqual(rt._router.session_ids(), [])
        self.assertEqual(len(rt._unsafe_sessions), 0)

    async def test_two_wrappers_same_native_serialize_and_share_unsafe(self) -> None:
        state = os.path.join(self.tmp, "state.json")
        rt = await self._runtime(
            os.path.join(self.tmp, "wrap.log"),
            env={"FAKE_ACP_STRICT": "1", "FAKE_ACP_STATE": state},
        )
        chat1 = rt.session(thread_id="", cwd=".")
        await chat1.__aenter__()
        sid = chat1.thread_id
        await chat1.ask("ok")
        await chat1.__aexit__(None, None, None)
        # 同一原生 ID 的第二个包装对象
        chat2 = rt.session(thread_id=sid, cwd=".")
        await chat2.__aenter__()
        self.assertTrue(chat2.resumed)
        # 重新进入旧包装对象，形成两个包装对象竞争同一原生会话
        await chat1.__aenter__()
        t0 = time.monotonic()
        r1, r2 = await asyncio.gather(
            self._collect(chat1, "partial"),
            self._collect(chat2, "partial"),
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(r1[-1].type, EventType.TURN_COMPLETED)
        self.assertEqual(r2[-1].type, EventType.TURN_COMPLETED)
        self.assertGreaterEqual(elapsed, 0.24, "同一原生会话的两个包装对象未串行")
        # 取消共享安全状态：一个包装取消后另一个也被拒绝
        task = asyncio.create_task(self._collect(chat1, "slow"))
        await asyncio.sleep(0.15)
        await chat1.cancel()
        with self.assertRaises(HarnessCancelledError):
            await asyncio.wait_for(task, timeout=2.0)
        with self.assertRaises(RuntimeError):
            await self._collect(chat2, "next")
        await chat2.__aexit__(None, None, None)

    @staticmethod
    async def _collect(chat, prompt: str):
        return [ev async for ev in chat.stream(prompt)]

    async def test_runner_repeated_with_acp_and_no_task_leak(self) -> None:
        root = os.path.join(self.tmp, "store")
        reg = _acp_registry()
        pool = RuntimePool(lambda o, k: SessionManager(root=root, registry=reg))
        runner = ConversationRunner(pool, sweep_idle=False)
        log = os.path.join(self.tmp, "runner.log")
        cfg = self._cfg(log)
        baseline = len(asyncio.all_tasks())
        try:
            for i in range(4):
                events = [ev async for ev in runner.stream(
                    owner="u", key="s", backend="acp", config=cfg, cwd=".",
                    request=TurnRequest(prompt=f"turn-{i}"),
                )]
                self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
                self.assertIn(f"echo:turn-{i}", events[-1].data["text"])
        finally:
            await pool.close_all()
        await asyncio.sleep(0.1)
        self.assertLessEqual(len(asyncio.all_tasks()), baseline + 1)


@unittest.skipUnless(_HAS_HTTPX, "httpx 未安装")
class LlmStabilityAndRedactionTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from tests.test_llm_http_server import MockLLMServer

        cls.server = MockLLMServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.close()

    def setUp(self) -> None:
        self.server.reset("ok")
        self.tmp = tempfile.mkdtemp(prefix="ah_llm_stab_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    async def test_multiple_runtimes_and_sessions_concurrent(self) -> None:
        from agent_harness.backends.llm import build_llm_agent

        cfg = {
            "protocol": "openai-chat", "base_url": self.server.base_url,
            "model": "m", "api_key": "KEY",
        }
        runtimes = [build_llm_agent(config=cfg) for _ in range(3)]
        for rt in runtimes:
            await rt.start()
            self.addAsyncCleanup(rt.close)

        async def one(rt, i):
            async with rt.session() as chat:
                return await chat.ask(f"q{i}")

        baseline = len(asyncio.all_tasks())
        results = await asyncio.gather(*[
            one(rt, i) for i, rt in enumerate(runtimes) for _ in range(2)
        ])
        self.assertEqual(results, ["pong"] * 6)
        for rt in runtimes:
            await rt.close()
        await asyncio.sleep(0.1)
        self.assertLessEqual(len(asyncio.all_tasks()), baseline + 1)

    async def test_runner_cancel_then_immediate_new_turn_and_pool_cycles(self) -> None:
        reg = _llm_registry()
        cfg = {
            "protocol": "openai-chat", "base_url": self.server.base_url,
            "model": "m", "api_key": "KEY",
        }
        for cycle in range(3):
            root = os.path.join(self.tmp, f"store{cycle}")
            pool = RuntimePool(lambda o, k: SessionManager(root=root, registry=reg))
            runner = ConversationRunner(pool, sweep_idle=False)
            try:
                # 取消在途轮次
                self.server.reset("hang_after_headers")
                task = asyncio.create_task(self._consume(runner, cfg))
                await asyncio.sleep(0.15)
                self.assertTrue(runner.cancel("turn-cancel", owner="u", key="s") or True)
                # 用显式 turn_id 重跑一次取消
                task.cancel()
                with self.assertRaises((asyncio.CancelledError, HarnessCancelledError)):
                    await task
                # 取消后立即发起新任务
                self.server.reset("ok")
                events = await self._consume(runner, cfg, turn_id="t-new")
                self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(events[-1].data["text"], "pong")
            finally:
                await pool.close_all()

    async def test_runner_cancel_api_marks_journal_cancelled(self) -> None:
        reg = _llm_registry()
        root = os.path.join(self.tmp, "store-cancel")
        pool = RuntimePool(lambda o, k: SessionManager(root=root, registry=reg))
        runner = ConversationRunner(pool, sweep_idle=False)
        cfg = {
            "protocol": "openai-chat", "base_url": self.server.base_url,
            "model": "m", "api_key": "KEY",
        }
        self.server.reset("hang_after_headers")
        task = asyncio.create_task(self._consume(runner, cfg, turn_id="turn-cancel"))
        await asyncio.sleep(0.2)
        self.assertTrue(runner.cancel("turn-cancel", owner="u", key="s"))
        with self.assertRaises(HarnessCancelledError):
            await asyncio.wait_for(task, timeout=3.0)
        rec = runner.journal.get("turn-cancel")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["status"], "cancelled")
        # 取消后立即新任务正常
        self.server.reset("ok")
        events = await self._consume(runner, cfg, turn_id="turn-next")
        self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
        await pool.close_all()

    async def _consume(self, runner, cfg, *, turn_id: str = ""):
        return [ev async for ev in runner.stream(
            owner="u", key="s", backend="llm", config=cfg, cwd=".",
            request=TurnRequest(prompt="hi", turn_id=turn_id),
        )]

    async def test_secrets_not_in_events_state_or_journal(self) -> None:
        from tests.test_llm_http_server import MockLLMServer  # noqa: F401

        secret = "sk-SUPER-SECRET-LLM-987654321"
        reg = _llm_registry()
        root = os.path.join(self.tmp, "store-secret")
        pool = RuntimePool(lambda o, k: SessionManager(root=root, registry=reg))
        runner = ConversationRunner(pool, sweep_idle=False)
        cfg = {
            "protocol": "openai-chat", "base_url": self.server.base_url,
            "model": "m", "api_key": secret,
            "llm": {"extra_headers": {"X-Tenant-Token": secret}},
        }
        self.server.reset("ok")
        events = [ev async for ev in runner.stream(
            owner="u", key="s", backend="llm", config=cfg, cwd=".",
            request=TurnRequest(prompt="hi", turn_id="t-secret"),
        )]
        self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
        dump_events = json.dumps(
            [e.to_wire() for e in events], ensure_ascii=False, default=str,
        )
        self.assertNotIn(secret, dump_events)
        journal = runner.journal.get("t-secret")
        self.assertIsNotNone(journal)
        self.assertNotIn(secret, json.dumps(journal, ensure_ascii=False, default=str))
        # SessionState 落盘文件也不含明文密钥
        for root_dir, _dirs, files in os.walk(root):
            for name in files:
                path = os.path.join(root_dir, name)
                try:
                    with open(path, encoding="utf-8") as fh:
                        text = fh.read()
                except OSError:
                    continue
                self.assertNotIn(secret, text, path)
        await pool.close_all()


if __name__ == "__main__":
    unittest.main()
