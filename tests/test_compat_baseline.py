"""升级基线守卫（阶段 A）。

锁定 1.3.0 中「升级过程必须保持」的旧行为快照。这些断言在升级前全绿；
若阶段 B/C/D 的实现误改了稳定契约，这里会先变红。

只锁「必须保持」的行为，不锁「计划要改变」的行为：
- 不锁 mcp.placement_supported 对未知后端的返回值（B3 要把它改成 fail-closed）。
"""

from __future__ import annotations

import unittest

from agent_harness import (
    AgentBackend,
    HarnessCapabilities,
    HarnessSpec,
    SandboxLevel,
    SessionState,
    config_fingerprint,
    create_default_registry,
)


def _fake_factory(*, config=None, logger=None, **_kwargs):
    return {"config": config, "logger": logger}


# 1.3.0 的完整存档样本（字段名 / 类型 / 默认值口径）。
# 阶段 B2 会给 SessionState 加带默认值的字段；读取这份旧存档时必须全部照常还原。
LEGACY_130_STATE = {
    "version": 1,
    "backend": "codex",
    "session_id": "th-legacy",
    "model": "model-legacy",
    "cwd": "/work",
    "skills": ["skill-a", "skill-b"],
    "sandbox": "full-access",
    "created_at": 1700000000.0,
    "last_active_at": 1700000060.0,
    "context": "上一会话摘要",
    "task_context": {"objective": "写报告", "stage": "第四章"},
    "payload_b64": "AAEC",
}


class LegacyBackendIdentityTests(unittest.TestCase):
    def test_agent_backend_members_exactly_legacy_two(self) -> None:
        """B1 扩展注册表时不得把新后端名塞进 AgentBackend 枚举。"""
        self.assertEqual({m.value for m in AgentBackend}, {"codex", "dsh"})

    def test_default_registry_instances_are_independent(self) -> None:
        """B1 的 create_extended_registry 必须基于独立实例，不能污染默认表。"""
        a = create_default_registry()
        b = create_default_registry()
        self.assertEqual(a.names(), ("codex", "dsh"))
        a.register(HarnessSpec("probe", _fake_factory))
        self.assertIn("probe", a.names())
        self.assertEqual(b.names(), ("codex", "dsh"))


class LegacyFingerprintTests(unittest.TestCase):
    _BASE = {
        "provider_id": "p", "protocol": "openai-chat", "base_url": "http://x",
        "api_key": "fake-key", "model": "m",
    }

    def test_fingerprint_ignores_backend_transport_and_program(self) -> None:
        """B2 新增扩展指纹时，旧 config_fingerprint 不得感知后端身份类字段。"""
        fp = config_fingerprint(self._BASE)
        for extra in (
            {"backend": "codex"},
            {"transport": "acp"},
            {"backend": "llm", "transport": "sdk"},
            {"program": "/usr/bin/dsh", "argv": ["--profile", "acp"]},
        ):
            with self.subTest(extra=extra):
                self.assertEqual(config_fingerprint({**self._BASE, **extra}), fp)


class LegacyStateSerializationTests(unittest.TestCase):
    def test_reads_v130_full_archive(self) -> None:
        state = SessionState.from_dict(dict(LEGACY_130_STATE))
        assert state is not None
        self.assertEqual(state.version, 1)
        self.assertEqual(state.backend, "codex")
        self.assertEqual(state.session_id, "th-legacy")
        self.assertEqual(state.model, "model-legacy")
        self.assertEqual(state.cwd, "/work")
        self.assertEqual(state.skills, ("skill-a", "skill-b"))
        self.assertEqual(state.sandbox, "full-access")
        self.assertEqual(state.created_at, 1700000000.0)
        self.assertEqual(state.last_active_at, 1700000060.0)
        self.assertEqual(state.context, "上一会话摘要")
        self.assertEqual(state.task_context, {"objective": "写报告", "stage": "第四章"})
        self.assertEqual(state.payload, b"\x00\x01\x02")


class LegacyCapabilitiesCtorTests(unittest.TestCase):
    def test_positional_construction_still_works(self) -> None:
        """B3 追加能力字段时必须用带默认值的新字段，不能破坏位置构造。"""
        cap = HarnessCapabilities(
            (SandboxLevel.READ_ONLY,), "per_turn", True, False, True,
        )
        self.assertEqual(cap.sandbox_levels, (SandboxLevel.READ_ONLY,))
        self.assertEqual(cap.sandbox_scope, "per_turn")
        self.assertTrue(cap.interrupt)
        self.assertFalse(cap.steer)
        self.assertTrue(cap.user_input)


if __name__ == "__main__":
    unittest.main()
