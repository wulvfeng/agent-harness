"""阶段 C 第一部分：ACP 事件映射 / 预设安全边界 / 路由（纯逻辑，不依赖子进程）。"""

from __future__ import annotations

import asyncio
import unittest

from agent_harness import EventType
from agent_harness.backends.acp.client import UpdateRouter
from agent_harness.backends.acp.config import acp_section, prompt_timeout
from agent_harness.backends.acp.events import map_session_update, map_stop_reason
from agent_harness.backends.acp.presets import (
    child_env,
    custom_preset,
    resolve_preset,
)


class _U:
    """轻量假 update（map 层只按属性取值，不依赖 pydantic 类型）。"""

    def __init__(self, session_update: str, **kw):
        self.sessionUpdate = session_update
        self.__dict__.update(kw)


class _Resp:
    def __init__(self, stop_reason: str, usage=None):
        self.stopReason = stop_reason
        self.usage = usage


class _Content:
    def __init__(self, text: str):
        self.text = text


class EventMappingTests(unittest.TestCase):
    def test_message_chunk_maps_to_text_delta(self) -> None:
        evs = map_session_update(
            _U("agent_message_chunk", content=_Content("你好")),
            session_id="s", backend="codex-acp",
        )
        self.assertEqual(len(evs), 1)
        self.assertIs(evs[0].type, EventType.TEXT_DELTA)
        self.assertEqual(evs[0].data["text"], "你好")
        self.assertEqual(evs[0].session_id, "s")
        self.assertEqual(evs[0].backend, "codex-acp")

    def test_thought_maps_to_reasoning_delta(self) -> None:
        evs = map_session_update(
            _U("agent_thought_chunk", content=_Content("thinking")),
            session_id="s", backend="acp",
        )
        self.assertEqual(len(evs), 1)
        self.assertIs(evs[0].type, EventType.REASONING_DELTA)

    def test_tool_lifecycle(self) -> None:
        start = map_session_update(
            _U("tool_call", toolCallId="1", title="读文件", status="in_progress", kind="read"),
            session_id="s", backend="acp",
        )
        self.assertIs(start[0].type, EventType.TOOL_STARTED)
        done = map_session_update(
            _U("tool_call_update", toolCallId="1", title="读文件", status="completed"),
            session_id="s", backend="acp",
        )
        self.assertIs(done[0].type, EventType.TOOL_COMPLETED)
        self.assertTrue(done[0].data["ok"])
        failed = map_session_update(
            _U("tool_call_update", toolCallId="1", status="failed"),
            session_id="s", backend="acp",
        )
        self.assertIs(failed[0].type, EventType.TOOL_FAILED)
        self.assertFalse(failed[0].data["ok"])

    def test_unknown_update_ignored(self) -> None:
        for kind in ("plan", "config_option_update", "available_commands_update", "usage_update"):
            self.assertEqual(
                map_session_update(_U(kind), session_id="s", backend="acp"), []
            )

    def test_stop_reason_terminal(self) -> None:
        self.assertIs(
            map_stop_reason(_Resp("end_turn"), session_id="s", backend="acp").type,
            EventType.TURN_COMPLETED,
        )
        self.assertIs(
            map_stop_reason(_Resp("cancelled"), session_id="s", backend="acp").type,
            EventType.TURN_CANCELLED,
        )
        self.assertIs(
            map_stop_reason(_Resp("refusal"), session_id="s", backend="acp").type,
            EventType.TURN_FAILED,
        )

    def test_stop_reason_usage_is_informational(self) -> None:
        # P2-3：ACP SDK 1.1.0 的 Usage 字段是 total_tokens/input_tokens/output_tokens
        class _Usage:
            total_tokens = 42
            input_tokens = 20
            output_tokens = 22
        ev = map_stop_reason(
            _Resp("end_turn", _Usage()), session_id="s", backend="acp"
        )
        self.assertEqual(ev.data["usage"]["total_tokens"], 42)
        self.assertEqual(ev.data["usage"]["input_tokens"], 20)


class PresetTests(unittest.TestCase):
    def test_dsh_and_codex_presets(self) -> None:
        dsh = resolve_preset("dsh-acp")
        self.assertEqual(dsh.command, "dsh")
        self.assertEqual(dsh.args, ("--profile", "acp"))
        codex = resolve_preset("codex-acp")
        self.assertEqual(codex.command, "codex-acp")
        self.assertTrue(codex.requires_explicit is False)

    def test_dsh_preset_requires_home_injection(self) -> None:
        # 实测：dsh runtime 要求显式 DSH_HOME，预设从 config 注入
        dsh = resolve_preset("dsh-acp", {"acp": {"dsh_home": "/tmp/dsh-home"}})
        self.assertEqual(dsh.env["DSH_HOME"], "/tmp/dsh-home")
        self.assertEqual(resolve_preset("dsh-acp").env, {})

    def test_custom_requires_explicit_command(self) -> None:
        with self.assertRaises(ValueError):
            custom_preset({})
        p = custom_preset({"acp": {"command": "my-agent", "args": ["--x"]}})
        self.assertEqual(p.command, "my-agent")
        self.assertEqual(p.args, ("--x",))
        self.assertTrue(p.requires_explicit)

    def test_custom_command_from_flat_config(self) -> None:
        p = resolve_preset("acp", {"command": "flat-agent"})
        self.assertEqual(p.command, "flat-agent")

    def test_unknown_preset_raises(self) -> None:
        with self.assertRaises(ValueError):
            resolve_preset("bogus")

    def test_child_env_minimal(self) -> None:
        env = child_env({"TOKEN": "v"}, allowlist=())
        self.assertEqual(env, {"TOKEN": "v"})
        env2 = child_env({"TOKEN": "v"}, allowlist=("PATH",))
        self.assertIn("TOKEN", env2)
        self.assertIn("PATH", env2)  # 本机有 PATH
        self.assertNotIn("SystemRoot", env2)


class ConfigTests(unittest.TestCase):
    def test_section_flat_and_nested(self) -> None:
        self.assertEqual(acp_section({"acp": {"timeout": 5}}), {"timeout": 5})
        self.assertEqual(acp_section({"timeout": 5}), {"timeout": 5})

    def test_prompt_timeout_fallback(self) -> None:
        self.assertEqual(prompt_timeout({"acp": {"timeout": 3}}), 3.0)
        self.assertEqual(prompt_timeout({"acp": {"timeout": "bad"}}), 120.0)
        self.assertEqual(prompt_timeout({"acp": {"timeout": -1}}), 120.0)


class RouterTests(unittest.IsolatedAsyncioTestCase):
    async def test_routes_by_session_id(self) -> None:
        router = UpdateRouter()
        await router.push("a", "u1")
        await router.push("b", "u2")
        await router.push("a", "u3")
        self.assertEqual(await router.drain("a"), ["u1", "u3"])
        self.assertEqual(await router.drain("b"), ["u2"])
        self.assertEqual(await router.drain("a"), [])

    async def test_push_before_ensure(self) -> None:
        router = UpdateRouter()
        await router.push("late", "u")  # 先于 ensure 到达
        q = await router.ensure("late")
        self.assertEqual(q.get_nowait(), "u")


class ResumeErrorClassificationTests(unittest.TestCase):
    def test_dsh_not_resumable_maps_to_not_found(self) -> None:
        """真实 dsh 0.3.0rc2：session/resume 未知 id 返回 not resumable → 新建。"""
        from agent_harness.backends.acp.transport import classify_resume_error

        exc = Exception("Invalid params: session is not resumable: placeholder-key")
        exc.code = -32602
        self.assertEqual(classify_resume_error(exc), "not_found")

    def test_malformed_invalid_params_stays_protocol(self) -> None:
        from agent_harness.backends.acp.transport import classify_resume_error

        exc = Exception("invalid params: malformed session payload")
        exc.code = -32602
        self.assertEqual(classify_resume_error(exc), "protocol")


if __name__ == "__main__":
    unittest.main()
