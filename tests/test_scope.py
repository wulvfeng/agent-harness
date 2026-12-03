from __future__ import annotations

import asyncio
import os
import unittest
from unittest import mock

from agent_harness import (
    AgentBackend,
    HarnessRegistry,
    HarnessSpec,
    TaskAgentScope,
    build_agent,
    resolve_backend,
)


class FakeRuntime:
    """最小运行时：只实现契约，不碰任何 SDK。"""

    def __init__(self, *, config=None, logger=None) -> None:
        self.config = config
        self.logger = logger
        self.started = 0
        self.closed = 0

    async def start(self) -> None:
        self.started += 1

    async def close(self) -> None:
        self.closed += 1

    def session(self, **_kwargs):
        raise NotImplementedError


def _fake_factory(*, config=None, logger=None, **_kwargs) -> FakeRuntime:
    return FakeRuntime(config=config, logger=logger)


class TestResolveBackend(unittest.TestCase):
    def test_default_is_codex_without_config(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEN_AGENT_BACKEND", None)
            self.assertIs(resolve_backend(), AgentBackend.CODEX)

    def test_env_var_is_honoured(self) -> None:
        with mock.patch.dict(os.environ, {"GEN_AGENT_BACKEND": "dsh"}):
            self.assertIs(resolve_backend(), AgentBackend.DSH)

    def test_injected_settings_takes_precedence(self) -> None:
        class Settings:
            GEN_AGENT_BACKEND = "dsh"

        with mock.patch.dict(os.environ, {"GEN_AGENT_BACKEND": "codex"}):
            self.assertIs(resolve_backend(Settings()), AgentBackend.DSH)


class TestBuildAgent(unittest.TestCase):
    def test_builtin_name_via_custom_registry(self) -> None:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("codex", _fake_factory))
        agent = build_agent("codex", registry=reg)
        self.assertIsInstance(agent, FakeRuntime)

    def test_third_party_name_passes_through(self) -> None:
        """未知名字应交给注册表，而不是被枚举卡死。"""
        reg = HarnessRegistry()
        reg.register(HarnessSpec("my-agent", _fake_factory))
        agent = build_agent("my-agent", registry=reg)
        self.assertIsInstance(agent, FakeRuntime)

    def test_unknown_name_raises(self) -> None:
        reg = HarnessRegistry()
        with self.assertRaises(ValueError):
            build_agent("nope", registry=reg)

    def test_config_and_kwargs_forwarded(self) -> None:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("my-agent", _fake_factory))
        agent = build_agent("my-agent", config={"k": 1}, registry=reg)
        self.assertEqual(agent.config, {"k": 1})


class TestTaskAgentScope(unittest.IsolatedAsyncioTestCase):
    def _registry(self) -> HarnessRegistry:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("my-agent", _fake_factory))
        return reg

    async def test_get_starts_once_and_caches(self) -> None:
        reg = self._registry()
        async with TaskAgentScope(registry=reg) as scope:
            first = await scope.get("my-agent", config={"k": 1})
            second = await scope.get("my-agent")
            self.assertIs(first, second)
            self.assertEqual(first.started, 1)

    async def test_concurrent_get_starts_once(self) -> None:
        reg = self._registry()
        async with TaskAgentScope(registry=reg) as scope:
            got = await asyncio.gather(*[scope.get("my-agent") for _ in range(5)])
            self.assertEqual(len({id(g) for g in got}), 1)
            self.assertEqual(got[0].started, 1)

    async def test_close_closes_pool(self) -> None:
        reg = self._registry()
        scope = TaskAgentScope(registry=reg)
        agent = await scope.get("my-agent")
        await scope.close()
        self.assertEqual(agent.closed, 1)

    async def test_close_is_idempotent(self) -> None:
        reg = self._registry()
        scope = TaskAgentScope(registry=reg)
        await scope.get("my-agent")
        await scope.close()
        await scope.close()   # 不应抛错或重复关闭

    async def test_close_swallows_agent_errors(self) -> None:
        """收尾路径不能因为某个 agent 关闭失败而向上抛。"""

        class Boom(FakeRuntime):
            async def close(self) -> None:
                raise RuntimeError("boom")

        def boom_factory(*, config=None, logger=None, **_kw):
            return Boom()

        reg = HarnessRegistry()
        reg.register(HarnessSpec("boom", boom_factory))
        scope = TaskAgentScope(registry=reg)
        await scope.get("boom")
        await scope.close()   # 不抛即通过


if __name__ == "__main__":
    unittest.main()
