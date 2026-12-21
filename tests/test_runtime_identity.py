"""B2（1.4）测试：扩展运行时指纹 + 会话身份校验 + 注册表贯通。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest

from agent_harness import (
    HarnessCapabilities,
    HarnessRegistry,
    HarnessSpec,
    SessionManager,
    SessionState,
    TaskAgentScope,
    runtime_fingerprint,
)
from agent_harness.scope import TaskAgentScope as ScopeAlias


class RuntimeFingerprintTests(unittest.TestCase):
    def test_deterministic_and_16_hex(self) -> None:
        a = runtime_fingerprint(backend="codex-acp", program="dsh", args=["--profile", "acp"])
        b = runtime_fingerprint(backend="codex-acp", program="dsh", args=["--profile", "acp"])
        self.assertEqual(a, b)
        self.assertEqual(len(a), 16)
        int(a, 16)  # 合法十六进制

    def test_sensitive_to_identity_fields(self) -> None:
        base = {"backend": "codex-acp", "program": "dsh"}
        variants = (
            {"program": "other-bin"},
            {"args": ["--profile", "other"]},
            {"env": {"TOKEN": "x"}},
            {"env": {"OTHER": "x"}},
            {"permissions": {"allow-write"}},
            {"model": "m2"},
            {"base_url": "https://other"},
            {"protocol": "anthropic"},
            {"credential": "secret-a"},
        )
        fp = runtime_fingerprint(**base)
        for v in variants:
            with self.subTest(v=v):
                self.assertNotEqual(runtime_fingerprint(**{**base, **v}), fp)

    def test_env_only_uses_keys_not_values(self) -> None:
        # 环境变量只取键名，值变化不影响指纹（避免把密钥内容写进指纹）
        a = runtime_fingerprint(env={"TOKEN": "v1"})
        b = runtime_fingerprint(env={"TOKEN": "v2"})
        self.assertEqual(a, b)

    def test_legacy_config_fingerprint_unaffected(self) -> None:
        from agent_harness import config_fingerprint

        # 老指纹公式不因新增字段而改变
        cfg = {"provider_id": "p", "protocol": "openai-chat", "api_key": "k", "model": "m"}
        self.assertEqual(len(config_fingerprint(cfg)), 16)
        self.assertEqual(config_fingerprint({**cfg, "backend": "llm"}), config_fingerprint(cfg))


class SessionIdentityStateTests(unittest.TestCase):
    def test_new_fields_roundtrip(self) -> None:
        s = SessionState(
            backend="codex-acp", session_id="s", runtime_identity="abc123",
            provider="openai-chat",
        )
        back = SessionState.from_dict(s.to_dict())
        assert back is not None
        self.assertEqual(back.runtime_identity, "abc123")
        self.assertEqual(back.provider, "openai-chat")

    def test_legacy_state_defaults_empty(self) -> None:
        back = SessionState.from_dict({"backend": "codex", "session_id": "s"})
        assert back is not None
        self.assertEqual(back.runtime_identity, "")
        self.assertEqual(back.provider, "")


class _RT:
    def __init__(self, config=None):
        self.config = config
        self._model = ""
        self._cwd = ""
        self._permission_mode = ""
        self.session_calls = []
        self._seq = 0

    async def start(self):
        pass

    async def close(self):
        pass

    def session(self, **kwargs):
        self.session_calls.append(kwargs)
        self._seq += 1
        tid = str(kwargs.get("thread_id") or f"th-new-{self._seq}")
        return _Chat(tid)

    def session_home_exists(self, _sid):
        return True


class _Chat:
    def __init__(self, thread_id: str = "th-1"):
        self.thread_id = thread_id

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _rt_factory(*, config=None, logger=None, **_kw):
    return _RT(config)


class IdentityResumeTests(unittest.IsolatedAsyncioTestCase):
    async def _mgr(self):
        reg = HarnessRegistry()
        reg.register(HarnessSpec("codex-acp", _rt_factory, capabilities=HarnessCapabilities(
            resume=True, resume_scope="session",
            resume_requires=("session_id",), portable_export=True,
        )))
        root = tempfile.TemporaryDirectory()
        mgr = SessionManager(root=root.name, registry=reg)
        return mgr, root

    async def test_identity_change_forces_new_session(self) -> None:
        mgr, root = await self._mgr()
        try:
            chat1 = await mgr.resume(
                "k", backend="codex-acp", config={}, cwd="/w",
                runtime_identity="fp-A",
            )
            await mgr.checkpoint("k", chat1)
            st = SessionState.from_dict(
                (await mgr._store.load("k")).to_dict()
            )
            assert st is not None
            # P1-1：checkpoint 保存的是实际有效身份（调用方附加身份 + 自动身份）
            from agent_harness.identity import effective_runtime_identity

            expected = effective_runtime_identity("codex-acp", {}, "fp-A")
            self.assertEqual(st.runtime_identity, expected)
            self.assertTrue(st.runtime_identity.startswith("fp-A|"))

            # 身份变化 → 新建（resumed=False）
            result = await mgr.resume_detailed(
                "k", backend="codex-acp", config={}, cwd="/w",
                runtime_identity="fp-B",
            )
            self.assertFalse(result.resumed)
            self.assertIn("runtime_identity", result.reason)
            self.assertEqual(result.previous_backend, "codex-acp")

            # checkpoint 新会话（fp-B 落盘）后，身份相同 → 续接
            await mgr.checkpoint("k", result.chat)
            result2 = await mgr.resume_detailed(
                "k", backend="codex-acp", config={}, cwd="/w",
                runtime_identity="fp-B",
            )
            self.assertTrue(result2.resumed)
        finally:
            await mgr.close_all()
            root.cleanup()

    async def test_legacy_identity_empty_keeps_resume(self) -> None:
        """首次调用（未手填身份）由包自动算身份落盘；同配置再调仍可续接。"""
        mgr, root = await self._mgr()
        try:
            chat1 = await mgr.resume("k", backend="codex-acp", config={}, cwd="/w")
            await mgr.checkpoint("k", chat1)
            result = await mgr.resume_detailed(
                "k", backend="codex-acp", config={}, cwd="/w",
            )
            self.assertTrue(result.resumed)
        finally:
            await mgr.close_all()
            root.cleanup()

    async def test_extended_legacy_state_without_identity_is_not_resumed(self) -> None:
        """扩展后端旧存档缺少身份 → 保守新建，绝不加载旧原生 ID。"""
        mgr, root = await self._mgr()
        try:
            await mgr._store.save("k", SessionState(
                backend="codex-acp", session_id="th-1", model="", cwd="/w",
            ))
            result = await mgr.resume_detailed(
                "k", backend="codex-acp", config={}, cwd="/w",
            )
            self.assertFalse(result.resumed)
            self.assertEqual(result.reason, "runtime_identity_missing")
            self.assertNotEqual(result.chat.thread_id, "th-1")
        finally:
            await mgr.close_all()
            root.cleanup()


class ScopeRegistryAlignmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_capabilities_use_scope_registry(self) -> None:
        """仅注入 scope（含扩展 registry）时，能力查询必须走同一份表。"""
        reg = HarnessRegistry()
        reg.register(HarnessSpec("ext", _rt_factory, capabilities=HarnessCapabilities(
            resume=True, resume_scope="session", resume_requires=("session_id",),
        )))
        scope = TaskAgentScope(registry=reg)
        try:
            mgr = SessionManager(scope=scope)
            cap = mgr._capabilities("ext")
            self.assertTrue(cap.resume)
            self.assertEqual(cap.resume_scope, "session")
        finally:
            await scope.close()


if __name__ == "__main__":
    unittest.main()
