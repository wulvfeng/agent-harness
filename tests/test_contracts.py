from __future__ import annotations

import unittest

from agent_harness import (
    AgentBackend,
    AgentRuntime,
    AgentSession,
    HarnessRuntime,
    HarnessSession,
)


class TestAgentBackendParse(unittest.TestCase):
    def test_empty_falls_back_to_codex(self) -> None:
        self.assertIs(AgentBackend.parse(""), AgentBackend.CODEX)
        self.assertIs(AgentBackend.parse(None), AgentBackend.CODEX)

    def test_case_and_whitespace_insensitive(self) -> None:
        self.assertIs(AgentBackend.parse("CODEX"), AgentBackend.CODEX)
        self.assertIs(AgentBackend.parse("  Dsh  "), AgentBackend.DSH)

    def test_unknown_raises_with_supported_list(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            AgentBackend.parse("bogus")
        msg = str(ctx.exception)
        self.assertIn("bogus", msg)
        self.assertIn("codex", msg)
        self.assertIn("dsh", msg)

    def test_values_match_config_strings(self) -> None:
        self.assertEqual(AgentBackend.CODEX.value, "codex")
        self.assertEqual(AgentBackend.DSH.value, "dsh")


class TestAliases(unittest.TestCase):
    def test_harness_aliases_point_to_same_protocols(self) -> None:
        self.assertIs(HarnessRuntime, AgentRuntime)
        self.assertIs(HarnessSession, AgentSession)

    def test_protocol_is_runtime_checkable(self) -> None:
        class FakeRuntime:
            async def start(self) -> None: ...
            async def close(self) -> None: ...
            def session(self, **_kwargs): ...

        self.assertIsInstance(FakeRuntime(), AgentRuntime)


if __name__ == "__main__":
    unittest.main()
