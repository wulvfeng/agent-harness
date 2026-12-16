from __future__ import annotations

import unittest

from agent_harness import (
    HarnessCapabilities,
    HarnessRegistry,
    HarnessSpec,
    SandboxLevel,
    create_default_registry,
)


def _fake_factory(*, config=None, logger=None, **_kwargs):
    return {"config": config, "logger": logger}


class TestDefaultRegistry(unittest.TestCase):
    def test_builtin_backends_registered(self) -> None:
        reg = create_default_registry()
        self.assertEqual(reg.names(), ("codex", "dsh"))

    def test_builtin_capabilities_declared(self) -> None:
        reg = create_default_registry()

        codex = reg.capabilities("codex")
        self.assertEqual(codex.sandbox_scope, "per_turn")
        self.assertTrue(codex.interrupt)
        self.assertTrue(codex.steer)
        self.assertTrue(codex.user_input)
        self.assertTrue(codex.stream_items)
        self.assertTrue(codex.resume)
        self.assertEqual(codex.resume_scope, "thread")
        # model 必须进指纹：codex resume 不透传 model，不比对会让换模型静默失效
        self.assertIn("session_id", codex.resume_requires)
        self.assertIn("model", codex.resume_requires)
        self.assertTrue(codex.portable_export)

        dsh = reg.capabilities("dsh")
        self.assertEqual(dsh.sandbox_scope, "per_session")
        self.assertFalse(dsh.interrupt)   # wire 未暴露 per-turn cancel
        self.assertFalse(dsh.stream_items)
        self.assertTrue(dsh.user_input)
        self.assertTrue(dsh.resume)
        self.assertEqual(dsh.resume_scope, "session")
        self.assertIn("model", dsh.resume_requires)
        self.assertIn("sandbox", dsh.resume_requires)

    def test_both_declare_three_sandbox_levels(self) -> None:
        reg = create_default_registry()
        for name in reg.names():
            cap = reg.capabilities(name)
            self.assertEqual(len(cap.sandbox_levels), 3, msg=name)
            self.assertTrue(cap.supports(SandboxLevel.FULL_ACCESS), msg=name)


class TestCustomRegistry(unittest.TestCase):
    def test_register_and_lookup(self) -> None:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("mine", _fake_factory))
        self.assertEqual(reg.names(), ("mine",))
        self.assertIs(reg.get("mine").factory, _fake_factory)

    def test_name_is_normalized(self) -> None:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("  My-Agent  ", _fake_factory))
        self.assertEqual(reg.names(), ("my-agent",))
        self.assertIs(reg.get("MY-AGENT").factory, _fake_factory)

    def test_duplicate_raises(self) -> None:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("dup", _fake_factory))
        with self.assertRaises(ValueError):
            reg.register(HarnessSpec("dup", _fake_factory))

    def test_replace_allows_override(self) -> None:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("dup", _fake_factory))

        def other(*, config=None, logger=None, **_kwargs):
            return "other"

        reg.register(HarnessSpec("dup", other), replace=True)
        self.assertEqual(reg.build("dup"), "other")

    def test_unknown_name_raises_with_list(self) -> None:
        reg = create_default_registry()
        with self.assertRaises(ValueError) as ctx:
            reg.get("nope")
        msg = str(ctx.exception)
        self.assertIn("nope", msg)
        self.assertIn("codex", msg)

    def test_undeclared_capabilities_returns_defaults(self) -> None:
        """第三方未声明能力时必须给保守默认值，而不是 None（否则 .supports 会崩）。"""
        reg = HarnessRegistry()
        reg.register(HarnessSpec("bare", _fake_factory))
        cap = reg.capabilities("bare")
        self.assertIsInstance(cap, HarnessCapabilities)
        self.assertFalse(cap.interrupt)
        self.assertFalse(cap.supports(SandboxLevel.READ_ONLY))

    def test_build_forwards_config_and_kwargs(self) -> None:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("mine", _fake_factory))
        out = reg.build("mine", config={"k": 1}, logger_="L", extra="x")
        self.assertEqual(out["config"], {"k": 1})
        self.assertEqual(out["logger"], "L")


if __name__ == "__main__":
    unittest.main()
