"""阶段 B 验收：假后端跑通两类 Runner + 同 owner/key 切换不误复用。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest

from agent_harness import (
    AgentEvent,
    EventType,
    HarnessCapabilities,
    HarnessRegistry,
    HarnessSpec,
    RuntimePool,
    SessionManager,
    StepRunner,
    TurnRequest,
    runtime_fingerprint,
)
from agent_harness.conversation import ConversationRunner


class _Chat:
    def __init__(self, label: str) -> None:
        self.thread_id = f"th-{label}"
        self._label = label

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def stream_events(self, prompt: str, **kwargs):
        yield AgentEvent(
            type=EventType.TEXT_DELTA, session_id=self.thread_id,
            backend=self._label, data={"text": self._label},
        )
        yield AgentEvent(
            type=EventType.TURN_COMPLETED, session_id=self.thread_id,
            backend=self._label,
            data={"text": self._label, "status": "completed", "usage": {"total_tokens": 1}},
        )


class _RT:
    def __init__(self, label: str) -> None:
        self.label = label
        self.started = False
        self.closed = False

    async def start(self):
        self.started = True

    async def close(self):
        self.closed = True

    def session(self, **kwargs):
        return _Chat(self.label)

    def session_home_exists(self, _sid):
        return False  # 无原生 home → 每次新建，隔离更彻底


def _factory(label: str):
    def _make(*, config=None, logger=None, **_kw):
        return _RT(label)
    return _make


class PhaseBAcceptance(unittest.IsolatedAsyncioTestCase):
    def _make_pool(self):
        reg = HarnessRegistry()
        for name in ("codex", "codex-acp", "llm"):
            reg.register(HarnessSpec(name, _factory(name), capabilities=HarnessCapabilities(
                resume=True, resume_scope="session",
                resume_requires=("session_id",), portable_export=True,
            )))
        tmp = tempfile.TemporaryDirectory()
        pool = RuntimePool(
            lambda owner, key: SessionManager(root=tmp.name, registry=reg),
            max_per_owner=4, max_entries=8,
        )
        return pool, tmp

    async def test_conversation_runner_runs_and_isolates_transport_switch(self) -> None:
        pool, tmp = self._make_pool()
        runner = ConversationRunner(pool, sweep_idle=False)
        try:
            fp_sdk = runtime_fingerprint(backend="codex", program="codex")
            fp_acp = runtime_fingerprint(backend="codex-acp", program="dsh", args=["--profile", "acp"])
            self.assertNotEqual(fp_sdk, fp_acp)

            async def run_once(backend, fp, identity):
                req = TurnRequest(prompt="hi", runtime_identity=identity)
                return [
                    ev async for ev in runner.stream(
                        owner="u", key="s", backend=backend,
                        config={}, cwd="/tmp", model="", request=req, config_fp=fp,
                    )
                ]

            ev1 = await run_once("codex", fp_sdk, "id-sdk")
            ev2 = await run_once("codex-acp", fp_acp, "id-acp")
            # 两轮都跑通，各有终态
            for evs in (ev1, ev2):
                self.assertEqual(evs[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(evs[0].type, EventType.TEXT_DELTA)

            # 同 owner/key 切 config_fp → pool 重建（不复用旧 runtime）
            stats = pool.stats()
            self.assertGreaterEqual(stats["metrics"]["rebuilds"], 1)
        finally:
            await pool.close_all()
            tmp.cleanup()

    async def test_step_runner_dispatches_by_backend(self) -> None:
        pool, tmp = self._make_pool()
        try:
            reg = pool._factory("u", "s")._registry
            from agent_harness import TaskAgentScope
            scope = TaskAgentScope(registry=reg)
            try:
                runner = StepRunner(scope)
                from agent_harness import StepRequest
                o1 = await runner.run(StepRequest(
                    prompt="hi", backend="codex", cwd="/tmp",
                ))
                o2 = await runner.run(StepRequest(
                    prompt="hi", backend="codex-acp", cwd="/tmp",
                ))
                self.assertEqual(o1.status, "completed")
                self.assertEqual(o2.status, "completed")
                # 两个 backend 各自独立 runtime（backend 标签不同）
                self.assertEqual(o1.reply, "codex")
                self.assertEqual(o2.reply, "codex-acp")
            finally:
                await scope.close()
        finally:
            await pool.close_all()
            tmp.cleanup()

    async def test_identity_switch_does_not_reuse_native_id(self) -> None:
        """会话身份切换时 resume_detailed 返回新建，reason 指明身份变化。"""
        pool, tmp = self._make_pool()
        try:
            mgr = SessionManager(root=tmp.name, registry=pool._factory("u", "s")._registry)
            try:
                r1 = await mgr.resume_detailed(
                    "k", backend="codex-acp", config={}, cwd="/w",
                    runtime_identity="program-A",
                )
                self.assertFalse(r1.resumed)
                await mgr.checkpoint("k", r1.chat)
                r2 = await mgr.resume_detailed(
                    "k", backend="codex-acp", config={}, cwd="/w",
                    runtime_identity="program-B",
                )
                self.assertFalse(r2.resumed)
                self.assertIn("runtime_identity", r2.reason)
            finally:
                await mgr.close_all()
        finally:
            await pool.close_all()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
