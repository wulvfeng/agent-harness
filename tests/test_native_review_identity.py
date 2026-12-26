"""1.8.0 第一轮审核 P1-1：有效身份变化必须重建 Runtime（含完整调用链）。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest

from agent_harness import (
    AgentEvent,
    ConversationRunner,
    EventType,
    HarnessCapabilities,
    HarnessRegistry,
    HarnessSpec,
    InMemorySessionStore,
    RuntimePool,
    SessionManager,
    TaskAgentScope,
    TurnRequest,
)


class _ReviewChat:
    def __init__(self, thread_id: str, **ctx):
        self.thread_id = thread_id
        self._model = ctx.get("model", "")
        self._cwd = ctx.get("cwd", "")
        self._skill_roots = ctx.get("skills", ())
        self._permission_mode = ctx.get("sandbox", "")
        self.prompts: list[str] = []
        self.entered = False
        self.exited = False

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, *exc):
        self.exited = True

    async def apply_skills(self, roots):
        return {"supported": True, "visible": [], "missing": []}

    async def enforce_skill_selection(self, roots, *, keep_system_skills=False):
        return {"supported": True, "enabled": [], "changed": 0}

    async def stream_events(self, prompt: str, **kwargs):
        self.prompts.append(prompt)
        yield AgentEvent(
            type=EventType.TURN_COMPLETED,
            session_id=self.thread_id,
            backend="codex",
            sequence=1,
            data={"text": "ok"},
        )


class _ReviewRuntime:
    def __init__(self, index: int, *, start_error=None, close_error=None, close_delay=0.0):
        self.index = index
        self.start_error = start_error
        self.close_error = close_error
        self.close_delay = close_delay
        self.started = 0
        self.closed = 0
        self.close_completed = 0
        self.sessions: list[dict] = []

    async def start(self):
        self.started += 1
        if self.start_error is not None:
            raise self.start_error

    async def close(self):
        self.closed += 1
        if self.close_delay:
            await asyncio.sleep(self.close_delay)
        if self.close_error is not None:
            raise self.close_error
        self.close_completed += 1

    def session(self, **kwargs):
        self.sessions.append(kwargs)
        tid = kwargs.get("thread_id") or "th-1"
        return _ReviewChat(
            tid,
            model=kwargs.get("model") or "",
            cwd=kwargs.get("cwd") or "",
            skills=kwargs.get("skills") or (),
            sandbox=kwargs.get("sandbox") or "",
        )

    def session_home_exists(self, session_id: str) -> bool:
        return True

    def export_session(self, session_id: str, *, portable: bool = False) -> bytes:
        return b""

    def import_session(self, state) -> None:
        return None


def _registry(runtime_specs=None, capabilities: HarnessCapabilities | None = None):
    cap = capabilities or HarnessCapabilities(
        resume=True, resume_scope="thread", resume_requires=("session_id",),
        supported_model_sources=("custom", "native"), native_model_override=True,
    )
    reg = HarnessRegistry()
    runtimes: list[_ReviewRuntime] = []

    def factory(*, config=None, logger=None, **kw):
        index = len(runtimes)
        spec = (runtime_specs or {}).get(index, {})
        rt = _ReviewRuntime(index, **spec)
        runtimes.append(rt)
        return rt

    reg.register(HarnessSpec("codex", factory, capabilities=cap))
    return reg, runtimes


class ScopeIdentityRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_identity_reuses_and_changes_rebuild_scope_runtime(self) -> None:
        reg, rts = _registry()
        cfg = {"model_source": "native", "codex_home": "C:/review-account-a"}
        async with TaskAgentScope(registry=reg) as scope:
            a1 = await scope.get("codex", config=cfg, runtime_identity="account-a")
            a2 = await scope.get("codex", config=cfg, runtime_identity="account-a")
            self.assertIs(a1, a2)
            self.assertEqual(len(rts), 1)

            b1 = await scope.get("codex", config=cfg, runtime_identity="account-b")
            self.assertIsNot(b1, a1)
            self.assertEqual(len(rts), 2)
            self.assertEqual(rts[0].closed, 1)
            self.assertEqual(rts[0].close_completed, 1)
            self.assertEqual(b1.started, 1)
            b2 = await scope.get("codex", config=cfg, runtime_identity="account-b")
            self.assertIs(b2, b1)
            self.assertEqual(len(rts), 2)

            a3 = await scope.get("codex", config=cfg, runtime_identity="account-a")
            self.assertIsNot(a3, b1)
            self.assertEqual(len(rts), 3)
            self.assertEqual(rts[1].closed, 1)
            self.assertEqual(rts[1].close_completed, 1)

    async def test_home_and_native_identity_changes_rebuild_scope_runtime(self) -> None:
        reg, rts = _registry()
        async with TaskAgentScope(registry=reg) as scope:
            a = await scope.get("codex", config={
                "model_source": "native", "codex_home": "C:/review-home-a",
            })
            b = await scope.get("codex", config={
                "model_source": "native", "codex_home": "C:/review-home-b",
            })
            self.assertIsNot(a, b)
            self.assertEqual(rts[0].closed, 1)
            self.assertEqual(len(rts), 2)

            c = await scope.get("codex", config={
                "model_source": "native", "codex_home": "C:/review-home-b",
                "native_identity": "account-x",
            })
            self.assertIsNot(b, c)
            self.assertEqual(rts[1].closed, 1)
            self.assertEqual(len(rts), 3)

    async def test_different_home_same_explicit_identity_rebuilds_scope_runtime(self) -> None:
        reg, rts = _registry()
        async with TaskAgentScope(registry=reg) as scope:
            a = await scope.get("codex", config={
                "model_source": "native", "codex_home": "C:/review-home-a",
            }, runtime_identity="account-same")
            b = await scope.get("codex", config={
                "model_source": "native", "codex_home": "C:/review-home-b",
            }, runtime_identity="account-same")
            self.assertIsNot(a, b)
            self.assertEqual(len(rts), 2)
            self.assertEqual(rts[0].closed, 1)
            self.assertEqual(rts[0].close_completed, 1)
            self.assertEqual(b.started, 1)

    async def test_custom_codex_scope_identity_remains_legacy(self) -> None:
        reg, rts = _registry()
        asymmetric = {"provider_id": "p", "protocol": "openai-chat", "model": "m"}
        async with TaskAgentScope(registry=reg) as scope:
            a = await scope.get("codex", config=asymmetric, runtime_identity="account-a")
            b = await scope.get("codex", config=asymmetric, runtime_identity="account-b")
            self.assertIs(a, b)  # custom codex/dsh 旧语义：Scope 只看 config_fingerprint
            self.assertEqual(len(rts), 1)
            self.assertEqual(rts[0].closed, 0)

    async def test_close_failure_does_not_block_new_runtime(self) -> None:
        reg, rts = _registry({0: {"close_error": RuntimeError("close boom")}})
        cfg = {"model_source": "native", "codex_home": "C:/review-home-a"}
        async with TaskAgentScope(registry=reg) as scope:
            a = await scope.get("codex", config=cfg, runtime_identity="account-a")
            b = await scope.get("codex", config=cfg, runtime_identity="account-b")
            self.assertIsNot(a, b)
            self.assertEqual(len(rts), 2)
            self.assertEqual(rts[0].closed, 1)
            self.assertEqual(rts[0].close_completed, 0)
            self.assertEqual(b.started, 1)

    async def test_start_failure_does_not_fall_back_to_old_runtime(self) -> None:
        reg, rts = _registry({1: {"start_error": RuntimeError("start boom")}})
        cfg = {"model_source": "native", "codex_home": "C:/review-home-a"}
        async with TaskAgentScope(registry=reg) as scope:
            a = await scope.get("codex", config=cfg, runtime_identity="account-a")
            with self.assertRaises(RuntimeError):
                await scope.get("codex", config=cfg, runtime_identity="account-b")
            self.assertEqual(len(rts), 2)
            self.assertEqual(rts[0].closed, 1)
            self.assertEqual(rts[1].started, 1)
            c = await scope.get("codex", config=cfg, runtime_identity="account-b")
            self.assertIsNot(c, a)
            self.assertEqual(len(rts), 3)
            self.assertEqual(rts[2].started, 1)

    async def test_cancel_during_identity_switch_keeps_closing_old_runtime(self) -> None:
        reg, rts = _registry({0: {"close_delay": 0.2}})
        cfg = {"model_source": "native", "codex_home": "C:/review-home-a"}
        async with TaskAgentScope(registry=reg) as scope:
            old = await scope.get("codex", config=cfg, runtime_identity="account-a")
            task = asyncio.create_task(
                scope.get("codex", config=cfg, runtime_identity="account-b")
            )
            await asyncio.sleep(0.03)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(len(rts), 1)  # 新 runtime 尚未创建
            await asyncio.sleep(0.25)
            self.assertEqual(old.closed, 1)
            self.assertEqual(old.close_completed, 1)  # shield：关闭继续完成
            new = await scope.get("codex", config=cfg, runtime_identity="account-b")
            self.assertIsNot(new, old)
            self.assertEqual(len(rts), 2)


class SessionManagerIdentityRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-review-session-")
        self.addCleanup(self.tmp.cleanup)
        self.reg, self.rts = _registry()
        self.mgr = SessionManager(InMemorySessionStore(), registry=self.reg)
        self.addAsyncCleanup(self.mgr.close_all)
        self.cfg = {"model_source": "native", "codex_home": "C:/review-native-a"}

    async def _resume(self, identity: str):
        return await self.mgr.resume_detailed(
            "k", backend="codex", config=self.cfg, cwd=self.tmp.name, model="m",
            runtime_identity=identity,
        )

    async def test_account_switch_creates_and_closes_runtime(self) -> None:
        r1 = await self._resume("account-a")
        await self.mgr.checkpoint("k", r1.chat)
        r2 = await self._resume("account-a")
        self.assertTrue(r2.resumed)
        self.assertEqual(len(self.rts), 1)
        self.assertEqual(r1.chat.thread_id, r2.chat.thread_id)

        r3 = await self._resume("account-b")
        self.assertFalse(r3.resumed)
        self.assertEqual(len(self.rts), 2)
        self.assertIsNot(self.rts[0], self.rts[1])
        self.assertEqual(self.rts[0].closed, 1)
        self.assertEqual(self.rts[0].close_completed, 1)
        self.assertEqual(self.rts[1].started, 1)
        await self.mgr.checkpoint("k", r3.chat)

        r4 = await self._resume("account-a")
        self.assertFalse(r4.resumed)
        self.assertEqual(len(self.rts), 3)
        self.assertEqual(self.rts[1].closed, 1)
        self.assertEqual(self.rts[2].started, 1)

    async def test_different_home_or_native_identity_rebuilds_runtime(self) -> None:
        r1 = await self._resume("account-a")
        await self.mgr.checkpoint("k", r1.chat)
        other_home = dict(self.cfg, codex_home="C:/review-native-b")
        r2 = await self.mgr.resume_detailed(
            "k", backend="codex", config=other_home, cwd=self.tmp.name, model="m",
            runtime_identity="account-a",
        )
        self.assertFalse(r2.resumed)
        self.assertEqual(len(self.rts), 2)
        self.assertEqual(self.rts[0].closed, 1)
        await self.mgr.checkpoint("k", r2.chat)

        tagged = dict(other_home, native_identity="label-x")
        r3 = await self.mgr.resume_detailed(
            "k", backend="codex", config=tagged, cwd=self.tmp.name, model="m",
            runtime_identity="account-a",
        )
        self.assertFalse(r3.resumed)
        self.assertEqual(len(self.rts), 3)
        self.assertEqual(self.rts[1].closed, 1)

    async def test_custom_mode_still_reuses_runtime_when_only_identity_hint_changes(self) -> None:
        r1 = await self.mgr.resume_detailed(
            "k", backend="codex", config={"model_source": "custom"},
            cwd=self.tmp.name, model="m", runtime_identity="account-a",
        )
        r2 = await self.mgr.resume_detailed(
            "k", backend="codex", config={"model_source": "custom"},
            cwd=self.tmp.name, model="m", runtime_identity="account-b",
        )
        self.assertFalse(r2.resumed)  # 会话身份仍会区分，避免跨身份续接
        self.assertEqual(len(self.rts), 1)  # 但 custom 旧 Scope 语义：Runtime 仍复用


class PoolIdentityRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-review-conv-")
        self.addCleanup(self.tmp.cleanup)
        self.reg, self.rts = _registry()
        self.pool = RuntimePool(
            lambda owner, key: SessionManager(InMemorySessionStore(), registry=self.reg),
        )
        self.addAsyncCleanup(self.pool.close_all)
        self.runner = ConversationRunner(self.pool, sweep_idle=False)
        self.cfg = {"model_source": "native", "codex_home": "C:/review-native-a"}

    async def _run(self, identity: str):
        request = TurnRequest(prompt="hi", turn_id="", runtime_identity=identity)
        return [
            event async for event in self.runner.stream(
                owner="u", key="k", backend="codex", config=self.cfg,
                cwd=self.tmp.name, model="m", request=request,
            )
        ]

    async def test_turn_request_runtime_identity_change_rebuilds_runtime(self) -> None:
        events = await self._run("account-a")
        self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
        self.assertEqual(len(self.rts), 1)
        await self._run("account-a")
        self.assertEqual(len(self.rts), 1)
        self.assertEqual(self.rts[0].closed, 0)

        await self._run("account-b")
        self.assertEqual(len(self.rts), 2)
        self.assertEqual(self.rts[0].closed, 1)
        self.assertEqual(self.rts[1].started, 1)
        await self._run("account-b")
        self.assertEqual(len(self.rts), 2)

        await self._run("account-a")
        self.assertEqual(len(self.rts), 3)
        self.assertEqual(self.rts[1].closed, 1)

    async def test_pool_direct_runtime_identity_and_external_fp_are_merged(self) -> None:
        async with self.pool.session(
            owner="u2", key="k2", backend="codex", config=self.cfg,
            runtime_identity="account-a", config_fp="external-old",
        ) as lease:
            first = lease.manager
        async with self.pool.session(
            owner="u2", key="k2", backend="codex", config=self.cfg,
            runtime_identity="account-b", config_fp="external-old",
        ) as lease:
            second = lease.manager
            self.assertTrue(lease.rebuilt)
        self.assertIsNot(first, second)

    async def test_pool_identity_switch_closes_old_and_rebuilds_on_new_start_failure(self) -> None:
        reg, rts = _registry({1: {"start_error": RuntimeError("start boom")}})
        pool = RuntimePool(
            lambda owner, key: SessionManager(InMemorySessionStore(), registry=reg),
        )
        self.addAsyncCleanup(pool.close_all)
        async def run(identity: str):
            async with pool.session(
                owner="u", key="k", backend="codex", config=self.cfg,
                runtime_identity=identity,
            ) as lease:
                return await lease.manager.resume_detailed(
                    "k", backend="codex", config=self.cfg,
                    cwd=self.tmp.name, model="m", runtime_identity=identity,
                )

        first = await run("account-a")
        with self.assertRaises(RuntimeError):
            await run("account-b")
        self.assertEqual(len(rts), 2)
        self.assertEqual(rts[0].closed, 1)
        self.assertEqual(rts[0].close_completed, 1)
        # 新 Runtime 启动失败后旧账号 Runtime 不会被回退复用
        third = await run("account-b")
        self.assertIsNot(third.chat, first.chat)
        self.assertEqual(len(rts), 3)
        self.assertEqual(rts[2].started, 1)

    async def test_different_owners_concurrent_use_separate_runtimes(self) -> None:
        async def one(owner: str):
            async with self.pool.session(
                owner=owner, key="same-key", backend="codex", config=self.cfg,
                runtime_identity="account-a",
            ) as lease:
                result = await lease.manager.resume_detailed(
                    "same-key", backend="codex", config=self.cfg,
                    cwd=self.tmp.name, model="m", runtime_identity="account-a",
                )
                return result.chat

        m1, m2 = await asyncio.gather(one("owner-1"), one("owner-2"))
        self.assertIsNot(m1, m2)
        self.assertEqual(len(self.rts), 2)
        self.assertEqual(len({id(rt) for rt in self.rts}), 2)
