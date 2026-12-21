"""P1-6 身份隔离贯穿 + 两类 Runner 多轮连续性测试。

覆盖：
- resolve_runtime_identity 全配置维度（dsh_home / env 值 / allowlist / 权限值 /
  args 结构化序列化 / 回调切换 / LLM extra_headers）；
- TaskAgentScope 换程序/账号/回调时真实重建运行时（不只是摘要相等）；
- ConversationRunner 外部相同 config_fp 下换配置仍隔离，同配置可原生恢复；
- LLM 在 ConversationRunner / StepRunner 中多轮历史连续。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest

from agent_harness import (
    ConversationRunner,
    EventType,
    HarnessCapabilities,
    HarnessRegistry,
    HarnessSpec,
    RuntimePool,
    SessionManager,
    StepRequest,
    StepRunner,
    TaskAgentScope,
    TurnRequest,
    resolve_runtime_identity,
    runtime_fingerprint,
)

_FAKE_AGENT = str(pathlib.Path(__file__).with_name("_fake_acp_agent.py").resolve())


class IdentityCoverageTests(unittest.TestCase):
    def test_dsh_home_and_allowlist_and_env_values(self) -> None:
        a = resolve_runtime_identity("dsh-acp", {"acp": {"dsh_home": "A"}})
        b = resolve_runtime_identity("dsh-acp", {"acp": {"dsh_home": "B"}})
        self.assertNotEqual(a, b)
        c = resolve_runtime_identity("acp", {"acp": {"command": "x", "env_allowlist": ["PATH"]}})
        d = resolve_runtime_identity("acp", {"acp": {"command": "x", "env_allowlist": ["PATH", "HOME"]}})
        self.assertNotEqual(c, d)

    def test_api_key_and_env_both_covered(self) -> None:
        base = {"protocol": "openai-chat", "model": "m", "base_url": "u", "api_key": "k"}
        a = resolve_runtime_identity("llm", {**base, "env": {"X": "1"}})
        b = resolve_runtime_identity("llm", {**base, "env": {"X": "2"}})
        self.assertNotEqual(a, b)
        h1 = resolve_runtime_identity("llm", {**base, "llm": {"extra_headers": {"X-A": "1"}}})
        h2 = resolve_runtime_identity("llm", {**base, "llm": {"extra_headers": {"X-A": "2"}}})
        self.assertNotEqual(h1, h2)

    def test_permissions_dict_values_and_structured_args(self) -> None:
        a = resolve_runtime_identity("acp", {"acp": {"command": "x", "permissions": {"allow": ["read"]}}})
        b = resolve_runtime_identity("acp", {"acp": {"command": "x", "permissions": {"allow": ["write"]}}})
        self.assertNotEqual(a, b)
        # 分隔符拼接碰撞（args=["a|b"] vs ["a","b"]）不得发生
        c = resolve_runtime_identity("acp", {"acp": {"command": "x", "args": ["a|b"]}})
        d = resolve_runtime_identity("acp", {"acp": {"command": "x", "args": ["a", "b"]}})
        self.assertNotEqual(c, d)
        self.assertNotEqual(
            runtime_fingerprint(args=["a|b"]), runtime_fingerprint(args=["a", "b"]),
        )

    def test_permission_handler_switch_changes_identity(self) -> None:
        h1 = lambda s, t, o: "allow"  # noqa: E731
        h2 = lambda s, t, o: "allow"  # noqa: E731
        a = resolve_runtime_identity("acp", {"acp": {"command": "x", "permission_handler": h1}})
        b = resolve_runtime_identity("acp", {"acp": {"command": "x", "permission_handler": h2}})
        self.assertNotEqual(a, b)
        # 敏感值不进明文摘要
        digest = resolve_runtime_identity("llm", {
            "protocol": "openai-chat", "model": "m", "base_url": "u", "api_key": "SUPER-SECRET",
        })
        self.assertNotIn("SUPER-SECRET", digest)


class _FakeRuntime:
    def __init__(self, config=None, logger=None):
        self.config = config or {}
        self.closed = False
        self.started = False

    async def start(self):
        self.started = True

    async def close(self):
        self.closed = True


def _factory(*, config=None, logger=None, **_kw):
    return _FakeRuntime(config, logger)


class ScopeRebuildTests(unittest.IsolatedAsyncioTestCase):
    async def test_scope_rebuilds_on_program_credential_and_handler_change(self) -> None:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("acp", _factory, capabilities=HarnessCapabilities(event_stream=True)))
        reg.register(HarnessSpec("llm", _factory, capabilities=HarnessCapabilities(event_stream=True)))
        auth = lambda s, t, o: "allow"  # noqa: E731
        async with TaskAgentScope(registry=reg) as scope:
            a = await scope.get("acp", config={"acp": {"command": "bin-A"}})
            same = await scope.get("acp", config={"acp": {"command": "bin-A"}})
            self.assertIs(a, same)
            b = await scope.get("acp", config={"acp": {"command": "bin-B"}})
            self.assertIsNot(a, b)
            self.assertTrue(a.closed)
            c = await scope.get("acp", config={"acp": {"command": "bin-B", "env": {"KEY": "acc-1"}}})
            self.assertIsNot(b, c)
            self.assertTrue(b.closed)
            d = await scope.get("acp", config={"acp": {"command": "bin-B", "env": {"KEY": "acc-2"}}})
            self.assertIsNot(c, d)
            e = await scope.get("acp", config={"acp": {"command": "bin-B", "env": {"KEY": "acc-2"}, "permission_handler": auth}})
            self.assertIsNot(d, e)
            # LLM extra_headers 切换也会重建
            l1 = await scope.get("llm", config={"protocol": "openai-chat", "model": "m", "base_url": "u", "api_key": "k"})
            l2 = await scope.get("llm", config={"protocol": "openai-chat", "model": "m", "base_url": "u", "api_key": "k", "llm": {"extra_headers": {"X-Tenant": "t2"}}})
            self.assertIsNot(l1, l2)

    async def test_scope_does_not_rebuild_on_same_env_value(self) -> None:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("acp", _factory))
        cfg = {"acp": {"command": "bin", "env": {"KEY": "v"}}}
        async with TaskAgentScope(registry=reg) as scope:
            a = await scope.get("acp", config=cfg)
            b = await scope.get("acp", config={"acp": {"command": "bin", "env": {"KEY": "v"}}})
            self.assertIs(a, b)


@unittest.skipUnless(importlib.util.find_spec("acp"), "agent-client-protocol 未安装")
class AcpRuntimeReuseTests(unittest.IsolatedAsyncioTestCase):
    async def _runner(self):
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
        root = tempfile.mkdtemp(prefix="acp_runner_store_")
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        pool = RuntimePool(lambda o, k: SessionManager(root=root, registry=reg))
        runner = ConversationRunner(pool, sweep_idle=False)
        self.addAsyncCleanup(pool.close_all)
        return runner

    def _cfg(self, log: str):
        return {"acp": {
            "command": sys.executable, "args": [_FAKE_AGENT], "timeout": 5.0,
            "env": {"FAKE_ACP_LOG": log},
        }}

    async def test_same_config_resumes_native_session(self) -> None:
        log = tempfile.mktemp(prefix="acp_reuse_", suffix=".log")
        self.addCleanup(lambda: __import__("os").remove(log) if __import__("os").path.exists(log) else None)
        runner = await self._runner()
        cfg = self._cfg(log)
        events1 = [ev async for ev in runner.stream(
            owner="u", key="s", backend="acp", config=cfg, cwd=".",
            request=TurnRequest(prompt="first"),
        )]
        ck1 = [e for e in events1 if e.type is EventType.SESSION_CHECKPOINTED][0]
        sid1 = ck1.data["session_id"]
        events2 = [ev async for ev in runner.stream(
            owner="u", key="s", backend="acp", config=cfg, cwd=".",
            request=TurnRequest(prompt="second"),
        )]
        ck2 = [e for e in events2 if e.type is EventType.SESSION_CHECKPOINTED][0]
        self.assertTrue(ck2.data["resumed"], ck2.data)
        self.assertEqual(ck2.data["session_id"], sid1)
        # 日志确有 load 调用（原生恢复真的走了）
        with open(log, encoding="utf-8") as fh:
            evs = [json.loads(line)["event"] for line in fh if line.strip()]
        self.assertIn("load", evs)

    async def test_same_external_config_fp_different_config_isolated(self) -> None:
        log_a = tempfile.mktemp(prefix="acp_a_", suffix=".log")
        log_b = tempfile.mktemp(prefix="acp_b_", suffix=".log")
        self.addCleanup(lambda: __import__("os").remove(log_a) if __import__("os").path.exists(log_a) else None)
        self.addCleanup(lambda: __import__("os").remove(log_b) if __import__("os").path.exists(log_b) else None)
        runner = await self._runner()
        cfg_a = self._cfg(log_a)
        cfg_b = self._cfg(log_b)
        events1 = [ev async for ev in runner.stream(
            owner="u", key="s", backend="acp", config=cfg_a, cwd=".",
            config_fp="fixed-external-fp",
            request=TurnRequest(prompt="first"),
        )]
        ck1 = [e for e in events1 if e.type is EventType.SESSION_CHECKPOINTED][0]
        sid1 = ck1.data["session_id"]
        self.assertFalse(ck1.data["resumed"])
        events2 = [ev async for ev in runner.stream(
            owner="u", key="s", backend="acp", config=cfg_b, cwd=".",
            config_fp="fixed-external-fp",  # 外部旧指纹相同 → 仍必须隔离
            request=TurnRequest(prompt="second"),
        )]
        ck2 = [e for e in events2 if e.type is EventType.SESSION_CHECKPOINTED][0]
        self.assertFalse(ck2.data["resumed"])
        self.assertIn("runtime_identity", ck2.data["resume_reason"])
        self.assertNotEqual(ck2.data["session_id"], sid1)
        # 新配置确实启动了新 runtime（新的 initialize 日志）
        with open(log_b, encoding="utf-8") as fh:
            evs_b = [json.loads(line)["event"] for line in fh if line.strip()]
        self.assertIn("initialize", evs_b)
        self.assertNotIn("load", evs_b)


def _llm_server_transport(seen: list, *, reply: str = "pong"):
    def transport(req, *, cancel_event=None, timeout=None):
        body = json.loads(req["body"])
        seen.append(body)
        if body.get("stream"):
            lines = [
                "data: " + json.dumps({"choices": [{"delta": {"content": reply}, "finish_reason": None}]}),
                "",
                "data: " + json.dumps({
                    "choices": [{"delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }),
                "",
                "data: [DONE]",
                "",
            ]
        else:
            lines = [json.dumps({
                "choices": [{"message": {"content": reply}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 2},
            })]
        return iter(lines)

    return transport


class LlmRunnerMultiTurnTests(unittest.IsolatedAsyncioTestCase):
    def _cfg(self):
        return {
            "protocol": "openai-chat", "base_url": "http://unused/v1",
            "model": "m", "api_key": "k",
        }

    async def test_conversation_runner_llm_multi_turn_continuity(self) -> None:
        from agent_harness.backends.llm import build_llm_agent

        seen: list[dict] = []
        transport = _llm_server_transport(seen)
        reg = HarnessRegistry()
        reg.register(HarnessSpec(
            "llm",
            lambda *, config=None, logger=None, **kw: build_llm_agent(
                config=config, logger=logger, transport=transport, **kw,
            ),
            capabilities=HarnessCapabilities(
                event_stream=True, resume=True, resume_scope="session",
                resume_requires=("session_id", "model"),
            ),
        ))
        root = tempfile.mkdtemp(prefix="llm_runner_store_")
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        pool = RuntimePool(lambda o, k: SessionManager(root=root, registry=reg))
        self.addAsyncCleanup(pool.close_all)
        runner = ConversationRunner(pool, sweep_idle=False)
        events1 = [ev async for ev in runner.stream(
            owner="u", key="s", backend="llm", config=self._cfg(), cwd=".",
            request=TurnRequest(prompt="第一轮"),
        )]
        ck1 = [e for e in events1 if e.type is EventType.SESSION_CHECKPOINTED][0]
        events2 = [ev async for ev in runner.stream(
            owner="u", key="s", backend="llm", config=self._cfg(), cwd=".",
            request=TurnRequest(prompt="第二轮"),
        )]
        ck2 = [e for e in events2 if e.type is EventType.SESSION_CHECKPOINTED][0]
        self.assertTrue(ck2.data["resumed"], ck2.data)
        self.assertEqual(ck2.data["session_id"], ck1.data["session_id"])
        # 第二轮请求携带第一轮 user/assistant
        msgs = seen[-1]["messages"]
        contents = [m["content"] for m in msgs]
        self.assertIn("第一轮", contents)
        self.assertIn("pong", contents)
        self.assertEqual(contents[-1], "第二轮")

    async def test_step_runner_llm_multi_turn_continuity(self) -> None:
        from agent_harness.backends.llm import build_llm_agent

        seen: list[dict] = []
        transport = _llm_server_transport(seen, reply="答")
        rt = build_llm_agent(config=self._cfg(), transport=transport)
        await rt.start()
        self.addAsyncCleanup(rt.close)
        chat = rt.session()
        await chat.__aenter__()
        self.addAsyncCleanup(chat.__aexit__, None, None, None)
        out1 = await StepRunner.run_chat(chat, StepRequest(prompt="一"))
        self.assertEqual(out1.reply, "答")
        out2 = await StepRunner.run_chat(chat, StepRequest(prompt="二"))
        self.assertEqual(out2.reply, "答")
        contents = [m["content"] for m in seen[-1]["messages"]]
        self.assertIn("一", contents)
        self.assertIn("答", contents)
        self.assertEqual(contents[-1], "二")


if __name__ == "__main__":
    unittest.main()
