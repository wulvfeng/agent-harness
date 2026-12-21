"""B1（1.4）测试：扩展注册表 + backend/transport 解析 + 贯通。"""

from __future__ import annotations

import asyncio
import unittest

from agent_harness import (
    AgentBackend,
    HarnessRegistry,
    HarnessSpec,
    build_agent,
    create_default_registry,
    create_extended_registry,
    resolve_backend,
    resolve_target,
)
from agent_harness.scope import TaskAgentScope


class _FakeRuntime:
    def __init__(self, config=None, logger=None):
        self.config = config
        self.logger = logger
        self.started = False
        self.closed = False

    async def start(self):
        self.started = True

    async def close(self):
        self.closed = True


def _fake_factory(*, config=None, logger=None, **_kwargs):
    return _FakeRuntime(config, logger)


class ResolveTargetTests(unittest.TestCase):
    def test_legacy_transport_none_unchanged(self) -> None:
        self.assertEqual(resolve_target("codex"), "codex")
        self.assertEqual(resolve_target("dsh"), "dsh")
        self.assertEqual(resolve_target(None), "codex")
        self.assertEqual(resolve_target(AgentBackend.DSH), "dsh")
        self.assertEqual(resolve_target("my-agent"), "my-agent")

    def test_explicit_sdk_is_identity(self) -> None:
        self.assertEqual(resolve_target("codex", transport="sdk"), "codex")
        self.assertEqual(resolve_target("dsh", transport="sdk"), "dsh")
        self.assertEqual(resolve_target("third-party", transport="sdk"), "third-party")

    def test_acp_maps_codex_and_dsh(self) -> None:
        reg = create_extended_registry(acp=True)
        self.assertEqual(resolve_target("codex", transport="acp", registry=reg), "codex-acp")
        self.assertEqual(resolve_target("dsh", transport="acp", registry=reg), "dsh-acp")

    def test_acp_on_default_registry_raises_early(self) -> None:
        reg = create_default_registry()
        with self.assertRaises(ValueError):
            resolve_target("codex", transport="acp", registry=reg)

    def test_acp_on_third_party_raises(self) -> None:
        with self.assertRaises(ValueError):
            resolve_target("third-party", transport="acp")

    def test_canonical_names_reject_conflicting_transport(self) -> None:
        self.assertEqual(resolve_target("codex-acp", transport="acp"), "codex-acp")
        self.assertEqual(resolve_target("acp", transport="acp"), "acp")
        self.assertEqual(resolve_target("llm", transport="sdk"), "llm")
        with self.assertRaises(ValueError):
            resolve_target("llm", transport="acp")
        with self.assertRaises(ValueError):
            resolve_target("codex-acp", transport="sdk")

    def test_unknown_transport_raises(self) -> None:
        with self.assertRaises(ValueError):
            resolve_target("codex", transport="stdio")

    def test_resolve_backend_still_defaults_to_codex(self) -> None:
        self.assertEqual(resolve_backend().value, "codex")


class ExtendedRegistryTests(unittest.TestCase):
    def test_default_registry_never_gains_extended_names(self) -> None:
        reg = create_default_registry()
        self.assertEqual(reg.names(), ("codex", "dsh"))

    def test_extended_registry_is_independent(self) -> None:
        ext = create_extended_registry(acp=True, llm=True)
        self.assertEqual(
            ext.names(), ("acp", "codex", "codex-acp", "dsh", "dsh-acp", "llm"),
        )
        self.assertEqual(create_default_registry().names(), ("codex", "dsh"))
        # 改动扩展实例不影响默认表
        ext.register(HarnessSpec("extra", _fake_factory))
        self.assertNotIn("extra", create_default_registry().names())

    def test_selective_extension(self) -> None:
        self.assertEqual(
            create_extended_registry(acp=True).names(),
            ("acp", "codex", "codex-acp", "dsh", "dsh-acp"),
        )
        self.assertEqual(
            create_extended_registry(llm=True).names(),
            ("codex", "dsh", "llm"),
        )

    def test_extended_capabilities_are_conservative(self) -> None:
        reg = create_extended_registry(acp=True, llm=True)
        # ACP 协议层静态声明：原生事件通道 + cancel + 会话恢复（协议支持，
        # 实例握手后由协商结果收窄）；stream_items 保守默认 False。
        for name in ("codex-acp", "dsh-acp", "acp"):
            cap = reg.capabilities(name)
            self.assertTrue(cap.event_stream, name)
            self.assertTrue(cap.interrupt, name)
            self.assertTrue(cap.resume, name)
            self.assertTrue(cap.capabilities_negotiated, name)
            self.assertFalse(cap.stream_items, name)
        # LLM 静态能力：原生事件通道；无中断/无工具；会话续接仅限同进程内存
        llm = reg.capabilities("llm")
        self.assertTrue(llm.event_stream)
        self.assertFalse(llm.interrupt)
        self.assertTrue(llm.resume)
        self.assertEqual(llm.resume_scope, "session")
        self.assertFalse(llm.stream_items)
        self.assertFalse(llm.capabilities_negotiated)

    def test_build_extended_modules_are_resolvable(self) -> None:
        """阶段 C/D 落地后，扩展工厂能解析到真实 build 函数（不再报未实现）。"""
        reg = create_extended_registry(acp=True, llm=True)
        llm_agent = build_agent(
            "llm", registry=reg,
            config={"protocol": "openai-chat", "base_url": "http://x", "model": "m", "api_key": "k"},
        )
        self.assertEqual(type(llm_agent).__name__, "LlmRuntime")
        acp_agent = build_agent("codex-acp", registry=reg, config={})
        self.assertEqual(type(acp_agent).__name__, "AcpRuntime")


class ScopeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_scope_get_uses_extended_registry(self) -> None:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("codex", _fake_factory))
        reg.register(HarnessSpec("codex-acp", _fake_factory))
        async with TaskAgentScope(registry=reg) as scope:
            a = await scope.get("codex", config={"m": 1})
            b = await scope.get("codex", transport="sdk", config={"m": 1})
            c = await scope.get("codex", transport="acp", config={"m": 1})
            self.assertIs(a, b)          # 同规范名（codex / codex+sdk）命中缓存
            self.assertIsNot(a, c)       # codex vs codex-acp 独立实例，不串运行时
            self.assertTrue(a.started and c.started)
        self.assertTrue(a.closed and c.closed)

    async def test_build_agent_transport_goes_through_registry(self) -> None:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("codex-acp", _fake_factory))
        out = build_agent("codex", transport="acp", registry=reg, config={"k": 1})
        self.assertEqual(out.config, {"k": 1})

        # 规范名直传 + transport 省略
        out2 = build_agent("codex-acp", registry=reg, config={"k": 2})
        self.assertEqual(out2.config, {"k": 2})


if __name__ == "__main__":
    unittest.main()
