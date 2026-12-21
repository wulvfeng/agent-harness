"""B3（1.4）测试：能力声明扩展 + MCP 凭据 fail-closed + extras 隔离。"""

from __future__ import annotations

import unittest

from agent_harness import (
    HarnessCapabilities,
    SandboxLevel,
    create_default_registry,
    create_extended_registry,
)
from agent_harness.mcp import placement_supported


class CapabilityCarrierTests(unittest.TestCase):
    def test_default_is_fail_closed(self) -> None:
        cap = HarnessCapabilities()
        self.assertEqual(cap.mcp_carrier_locations, ())
        self.assertFalse(cap.supports_mcp_carrier("header"))
        self.assertFalse(cap.supports_mcp_carrier("query"))
        self.assertFalse(cap.capabilities_negotiated)

    def test_builtin_capabilities_declare_carriers(self) -> None:
        reg = create_default_registry()
        codex = reg.capabilities("codex")
        dsh = reg.capabilities("dsh")
        self.assertEqual(set(codex.mcp_carrier_locations), {"header", "env"})
        self.assertEqual(set(dsh.mcp_carrier_locations), {"header", "query", "env"})
        self.assertTrue(codex.supports_mcp_carrier("header"))
        self.assertFalse(codex.supports_mcp_carrier("query"))
        self.assertTrue(dsh.supports_mcp_carrier("query"))

    def test_positional_construction_still_works(self) -> None:
        # 守卫：前 5 个位置参数语义不得漂移（新字段加在末尾）
        cap = HarnessCapabilities(
            (SandboxLevel.READ_ONLY,), "per_turn", True, False, True,
        )
        self.assertEqual(cap.sandbox_scope, "per_turn")
        self.assertTrue(cap.interrupt)
        self.assertFalse(cap.steer)
        self.assertTrue(cap.user_input)
        self.assertEqual(cap.mcp_carrier_locations, ())


class PlacementSupportedTests(unittest.TestCase):
    def test_builtin_matrix_unchanged(self) -> None:
        # codex/dsh 逐字保持旧行为
        self.assertTrue(placement_supported("codex", "header"))
        self.assertTrue(placement_supported("codex", "env"))
        self.assertFalse(placement_supported("codex", "query"))
        self.assertTrue(placement_supported("dsh", "header"))
        self.assertTrue(placement_supported("dsh", "query"))
        self.assertTrue(placement_supported("dsh", "env"))
        self.assertFalse(placement_supported("dsh", "bogus"))

    def test_unknown_backend_fail_closed(self) -> None:
        # 旧实现「非 codex 即放行 query」的漏洞必须堵住
        for backend in ("acp", "llm", "codex-acp", "unknown", ""):
            for loc in ("header", "query", "env"):
                with self.subTest(backend=backend, loc=loc):
                    self.assertFalse(placement_supported(backend, loc))

    def test_extended_backend_uses_declared_capabilities(self) -> None:
        cap = HarnessCapabilities(mcp_carrier_locations=("header", "env"))
        self.assertTrue(placement_supported("my-acp", "header", capabilities=cap))
        self.assertTrue(placement_supported("my-acp", "env", capabilities=cap))
        self.assertFalse(placement_supported("my-acp", "query", capabilities=cap))
        self.assertFalse(placement_supported("my-acp", "bogus", capabilities=cap))

    def test_invalid_location_always_rejected(self) -> None:
        self.assertFalse(placement_supported("dsh", "cookie"))
        self.assertFalse(placement_supported("my-acp", "cookie", capabilities=HarnessCapabilities(
            mcp_carrier_locations=("header",),
        )))


class ExtrasIsolationTests(unittest.TestCase):
    def test_base_and_extended_registry_are_independent(self) -> None:
        self.assertEqual(create_default_registry().names(), ("codex", "dsh"))
        ext = create_extended_registry(acp=True, llm=True)
        self.assertIn("codex-acp", ext.names())
        self.assertIn("llm", ext.names())
        self.assertEqual(create_default_registry().names(), ("codex", "dsh"))

    def test_pyproject_extras_declared(self) -> None:
        import pathlib
        try:
            import tomllib
        except ImportError:  # pragma: no cover
            self.skipTest("tomllib 不可用")
        root = pathlib.Path(__file__).resolve().parents[1]
        with (root / "pyproject.toml").open("rb") as fh:
            data = tomllib.load(fh)
        extras = data["project"]["optional-dependencies"]
        for name in ("codex", "dsh", "all", "acp", "llm"):
            self.assertIn(name, extras)
        # 基础零依赖
        self.assertEqual(data["project"]["dependencies"], [])


if __name__ == "__main__":
    unittest.main()
