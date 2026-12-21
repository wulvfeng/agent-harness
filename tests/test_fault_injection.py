"""审核报告故障注入测试（P1/P2）—— 先立失败用例，再逐个修复。

覆盖：
- ACP 等待竞态（prompt 先完成、update 迟到）
- ACP 同会话并发串行
- ACP usage 真实字段（total_tokens 等）
- ACP 能力协商结果保存
- LLM 断流误判、SSE 跨行、历史连续性、工具请求拒绝、逻辑会话 ID
"""

from __future__ import annotations

import asyncio
import json
import time
import unittest

from agent_harness import EventType, HarnessIncompleteTurnError


def _sse(obj) -> str:
    return "data: " + json.dumps(obj) + "\n\n"


# ---------------- ACP 纯逻辑故障注入 ----------------

class RuntimeIdentityFaults(unittest.TestCase):
    """P1-2：指纹必须随程序/凭据值变化，且原生后端保持旧指纹。"""

    def test_switch_program_changes_identity(self) -> None:
        from agent_harness import resolve_runtime_identity

        a = resolve_runtime_identity("acp", {"acp": {"command": "agent-A"}})
        b = resolve_runtime_identity("acp", {"acp": {"command": "agent-B"}})
        self.assertNotEqual(a, b)

    def test_switch_credential_value_changes_identity(self) -> None:
        """报告重点：只取 env 键名不够，值变化（换账号）必须换身份。"""
        from agent_harness import resolve_runtime_identity

        a = resolve_runtime_identity("acp", {"acp": {
            "command": "agent", "env": {"API_KEY": "account-A"},
        }})
        b = resolve_runtime_identity("acp", {"acp": {
            "command": "agent", "env": {"API_KEY": "account-B"},
        }})
        self.assertNotEqual(a, b)

    def test_native_backends_keep_config_fingerprint(self) -> None:
        from agent_harness import config_fingerprint, resolve_runtime_identity

        cfg = {"provider_id": "p", "api_key": "k", "model": "m"}
        self.assertEqual(
            resolve_runtime_identity("codex", cfg), config_fingerprint(cfg),
        )
        self.assertEqual(
            resolve_runtime_identity("dsh", cfg), config_fingerprint(cfg),
        )

    def test_llm_identity_covers_provider_and_key(self) -> None:
        from agent_harness import resolve_runtime_identity

        base = {"protocol": "openai-chat", "model": "m", "base_url": "http://x"}
        a = resolve_runtime_identity("llm", {**base, "api_key": "k1"})
        b = resolve_runtime_identity("llm", {**base, "api_key": "k2"})
        c = resolve_runtime_identity("llm", {**base, "api_key": "k1", "protocol": "anthropic"})
        self.assertNotEqual(a, b)
        self.assertNotEqual(a, c)


class AcpUsageMappingFaults(unittest.TestCase):
    def test_prompt_usage_uses_real_sdk_fields(self) -> None:
        """P2-3：PromptResponse.usage 是 token 计数（total_tokens 等），不是 used。"""
        from agent_harness.backends.acp.events import map_stop_reason

        class _Usage:
            total_tokens = 11
            input_tokens = 4
            output_tokens = 7

        class _Resp:
            stopReason = "end_turn"
            usage = _Usage()

        ev = map_stop_reason(_Resp(), session_id="s", backend="acp")
        self.assertEqual(ev.data["usage"]["total_tokens"], 11)
        self.assertEqual(ev.data["usage"]["input_tokens"], 4)
        self.assertEqual(ev.data["usage"]["output_tokens"], 7)


class AcpWaitRaceFaults(unittest.IsolatedAsyncioTestCase):
    """P1-1：prompt 已完成但无后续 update 时，必须立即返回，不等整个 timeout。"""

    async def test_prompt_done_without_more_updates_returns_fast(self) -> None:
        from agent_harness.backends.acp.session import AcpSession

        class _Queue:
            def get_nowait(self):
                raise asyncio.QueueEmpty
            async def get(self):
                return await asyncio.Event().wait()  # 永远不来

        class _Router:
            async def ensure(self, sid):
                return _Queue()
            async def drain(self, sid):
                return []
            async def push(self, sid, update):
                pass

        class _Conn:
            async def prompt(self, **kw):
                # prompt 立即完成，不发任何 update
                return type("R", (), {"stopReason": "end_turn", "usage": None})()
            async def cancel(self, **kw):
                return None

        class _Runtime:
            backend = "acp"
            config = {}
            def __init__(self):
                self.router = _Router()
                self.conn = _Conn()
            def session_lock(self, sid):
                return asyncio.Lock()
            async def new_session(self, cwd):
                return "s1"
            async def load_session(self, cwd, sid):
                return False

        rt = _Runtime()
        chat = AcpSession(rt, thread_id="s1")
        await chat.__aenter__()
        try:
            start = time.monotonic()
            # timeout=3 秒，但 prompt 已完成 → 应在远小于 3 秒内返回
            reply = await asyncio.wait_for(chat.ask("hi", timeout=3.0), timeout=4.0)
            elapsed = time.monotonic() - start
            self.assertEqual(reply, "")
            self.assertLess(elapsed, 1.0, f"prompt 已完成却等了 {elapsed:.2f}s")
        finally:
            await chat.__aexit__(None, None, None)


class AcpConcurrencyFaults(unittest.IsolatedAsyncioTestCase):
    async def test_same_native_session_serializes_prompts(self) -> None:
        """P1-6：同一原生 sessionId 的两个并发 prompt 必须串行。"""
        from agent_harness.backends.acp.session import AcpSession

        class _Router:
            async def ensure(self, sid):
                return _Queue()
            async def drain(self, sid):
                return []
            async def push(self, sid, update):
                pass

        class _Queue:
            def get_nowait(self):
                raise asyncio.QueueEmpty
            async def get(self):
                # 永远挂着，直到 prompt_task 完成唤醒 asyncio.wait
                return await asyncio.Event().wait()

        class _Conn:
            def __init__(self):
                self.active = 0
                self.max_active = 0
                self.calls = []
            async def prompt(self, **kw):
                self.calls.append(kw)
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                await asyncio.sleep(0.05)
                self.active -= 1
                return type("R", (), {"stopReason": "end_turn", "usage": None})()
            async def cancel(self, **kw):
                return None

        class _Runtime:
            backend = "acp"
            config = {}
            def __init__(self):
                self.router = _Router()
                self.conn = _Conn()
                self._locks = {}
            def session_lock(self, sid):
                if sid not in self._locks:
                    self._locks[sid] = asyncio.Lock()
                return self._locks[sid]
            async def new_session(self, cwd):
                return "s1"
            async def load_session(self, cwd, sid):
                return False

        rt = _Runtime()
        chat = AcpSession(rt, thread_id="s1")
        await chat.__aenter__()
        try:
            await asyncio.gather(
                chat.ask("A"),
                chat.ask("B"),
            )
            self.assertEqual(rt.conn.max_active, 1, "同一会话并发没有串行")
        finally:
            await chat.__aexit__(None, None, None)


# ---------------- LLM 故障注入 ----------------

class _FakeRuntime:
    def __init__(self, protocol, lines, config=None):
        self.protocol = protocol
        self.config = config or {
            "protocol": protocol, "base_url": "http://x", "model": "m", "api_key": "k",
        }
        self._lines = lines

    def send_stream(self, req, *, cancel_event=None):
        async def _gen():
            for line in self._lines:
                yield line
        return _gen()

    def send_nonstream(self, req):
        return "".join(self._lines)


class CapabilityLayeringFaults(unittest.TestCase):
    """P2-1：静态声明 ∩ 协商结果 ∩ 宿主允许 = 有效能力。"""

    def test_effective_capabilities_is_intersection(self) -> None:
        from agent_harness import HarnessCapabilities, effective_capabilities

        declared = HarnessCapabilities(mcp_carrier_locations=("header", "query", "env"))

        class _AgentCaps:
            class mcpCapabilities:
                http = True
                sse = False
                acp = False

        class _Init:
            agentCapabilities = _AgentCaps()

        eff = effective_capabilities(
            declared, _Init(), allowed_mcp_carriers=("header", "env"),
        )
        self.assertEqual(eff.mcp_carrier_locations, ())

    def test_negotiated_does_not_erase_other_capabilities(self) -> None:
        from agent_harness import HarnessCapabilities, effective_capabilities

        declared = HarnessCapabilities(interrupt=True, user_input=True, resume=True)
        eff = effective_capabilities(declared, None)
        self.assertTrue(eff.interrupt)
        self.assertTrue(eff.user_input)
        self.assertTrue(eff.resume)


class LlmFaultInjection(unittest.IsolatedAsyncioTestCase):
    async def test_truncated_stream_must_not_succeed(self) -> None:
        """P1-4：只有半截正文、无结束信号 → 必须抛 HarnessIncompleteTurnError。"""
        from agent_harness.backends.llm.session import LlmSession

        lines = [_sse({"choices": [{"delta": {"content": "partial"}, "finish_reason": None}]})]
        rt = _FakeRuntime("openai-chat", lines)
        async with LlmSession(rt, thread_id="t") as chat:
            with self.assertRaises(HarnessIncompleteTurnError):
                [ev async for ev in chat.stream("hi")]

    async def test_cross_line_sse_event(self) -> None:
        """P2-6：event 行与 data 行分帧，event 状态不能被丢弃；多行 data 拼接。"""
        from agent_harness.backends.llm.sse import iter_frames

        lines = iter([
            "event: response.completed",
            'data: {"type":"response.completed",',
            'data: "response":{"usage":{"total_tokens":3}}}',
            "",
        ])
        out = list(iter_frames(lines))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].event, "response.completed")
        self.assertIn("total_tokens", out[0].data)

    async def test_history_persists_across_turns(self) -> None:
        """P2-5：基础历史必须在每一轮都带上，不能第二轮消失。"""
        from agent_harness.backends.llm.session import LlmSession

        seen = []

        async def transport(req, *, timeout=None):
            seen.append(json.loads(req["body"])["messages"])
            return json.dumps({
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"total_tokens": 1},
            })

        rt = _FakeRuntime("openai-chat", [])
        rt.send_nonstream = transport
        async with LlmSession(rt, thread_id="t", history="基础历史") as chat:
            await chat.ask("第一轮")
            await chat.ask("第二轮")
        self.assertIn("基础历史", [m["content"] for m in seen[1]], "第二轮历史丢失")

    async def test_tool_request_must_not_be_success(self) -> None:
        """P2-7：finish_reason=tool_calls 不得当成成功完成。"""
        from agent_harness.backends.llm.session import LlmSession

        from agent_harness import HarnessTurnFailedError

        lines = [_sse({
            "choices": [{"delta": {}, "finish_reason": "tool_calls"}],
        })]
        rt = _FakeRuntime("openai-chat", lines)
        async with LlmSession(rt, thread_id="t") as chat:
            with self.assertRaises(HarnessTurnFailedError):
                [ev async for ev in chat.stream("hi")]

    async def test_llm_has_logical_session_id(self) -> None:
        """P2-4：新建 LLM session 必须有稳定的逻辑 ID。"""
        from agent_harness.backends.llm import build_llm_agent

        rt = build_llm_agent(config={
            "protocol": "openai-chat", "base_url": "http://x", "model": "m", "api_key": "k",
        })
        await rt.start()
        try:
            chat = rt.session()
            self.assertTrue(chat.thread_id, "LLM 会话 thread_id 不能为空")
            self.assertTrue(chat.thread_id.startswith("llm_"))
        finally:
            await rt.close()


if __name__ == "__main__":
    unittest.main()
