"""阶段 D 测试：LLM 直连 provider 适配 + 会话流 + 历史所有权。"""

from __future__ import annotations

import json
import unittest

from agent_harness import EventType
from agent_harness.backends.llm import build_llm_agent
from agent_harness.backends.llm import providers


class _Runtime:
    """轻量假 runtime：协议 + 注入的 SSE 行。"""

    def __init__(self, protocol: str, lines: list[str], config: dict | None = None):
        self.protocol = protocol
        self.config = config or {"protocol": protocol, "base_url": "http://x", "model": "m", "api_key": "k"}
        self._lines = lines

    def send_stream(self, req, *, cancel_event=None):
        async def _gen():
            for line in self._lines:
                # 模拟 httpx.aiter_lines()：把行内 \n\n 拆成独立空行帧
                for part in line.split("\n"):
                    yield part
        return _gen()

    async def send_nonstream(self, req, *, timeout=None):
        return "".join(self._lines)


def _sse(obj) -> str:
    return "data: " + json.dumps(obj) + "\n\n"


class RequestBuildTests(unittest.TestCase):
    def _cfg(self, protocol: str):
        return {"protocol": protocol, "base_url": "https://api.x/v1", "model": "m", "api_key": "KEY"}

    def test_openai_chat_request(self) -> None:
        req = providers.build_request(
            "openai-chat", self._cfg("openai-chat"),
            [{"role": "user", "content": "hi"}],
        )
        self.assertEqual(req["url"], "https://api.x/v1/chat/completions")
        self.assertEqual(req["headers"]["Authorization"], "Bearer KEY")
        body = json.loads(req["body"])
        self.assertTrue(body["stream"])
        self.assertEqual(body["messages"][0]["content"], "hi")

    def test_openai_responses_request(self) -> None:
        req = providers.build_request(
            "openai-responses", self._cfg("openai-responses"),
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        )
        self.assertEqual(req["url"], "https://api.x/v1/responses")
        body = json.loads(req["body"])
        self.assertEqual(body["instructions"], "sys")
        self.assertEqual(body["input"][0]["role"], "user")

    def test_anthropic_request(self) -> None:
        req = providers.build_request(
            "anthropic", self._cfg("anthropic"),
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        )
        self.assertEqual(req["url"], "https://api.x/v1/messages")
        self.assertEqual(req["headers"]["x-api-key"], "KEY")
        body = json.loads(req["body"])
        self.assertEqual(body["system"], "sys")

    def test_missing_url_or_model_raises(self) -> None:
        with self.assertRaises(ValueError):
            providers.build_request("openai-chat", {"model": "m"}, [])
        with self.assertRaises(ValueError):
            providers.build_request("openai-chat", {"base_url": "http://x"}, [])

    def test_no_auth_leak_to_unrelated_headers(self) -> None:
        req = providers.build_request(
            "openai-chat", self._cfg("openai-chat"), [],
            )
        self.assertEqual(req["headers"]["Authorization"], "Bearer KEY")
        self.assertNotIn("api_key", req["headers"])


class ChunkParseTests(unittest.TestCase):
    def test_openai_chat_stream(self) -> None:
        d1, u1, s1 = providers.parse_chunk(
            "openai-chat", "", json.dumps({"choices": [{"delta": {"content": "你"}, "finish_reason": None}]}),
        )
        self.assertEqual(d1, "你")
        self.assertEqual(s1, "streaming")
        d2, u2, s2 = providers.parse_chunk(
            "openai-chat", "", json.dumps({
                "choices": [{"delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
            }),
        )
        self.assertEqual(s2, "done")
        self.assertEqual(u2["total_tokens"], 5)

    def test_responses_stream(self) -> None:
        d, _, s = providers.parse_chunk(
            "openai-responses", "", json.dumps({
                "type": "response.output_text.delta", "delta": "hi",
            }),
        )
        self.assertEqual(d, "hi")
        _, u, s = providers.parse_chunk(
            "openai-responses", "", json.dumps({
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
                },
            }),
        )
        self.assertEqual(s, "done")
        self.assertEqual(u["total_tokens"], 3)

    def test_anthropic_stream(self) -> None:
        d, _, s = providers.parse_chunk(
            "anthropic", "", json.dumps({
                "type": "content_block_delta", "delta": {"text": "好"},
            }),
        )
        self.assertEqual(d, "好")
        # 有状态解析器：message_delta 的 stop_reason 才构成有效终态
        parser = providers.create_stream_parser("anthropic")
        r1 = parser.feed("", json.dumps({
            "type": "message_delta", "delta": {"stop_reason": "end_turn"},
        }))
        self.assertEqual(r1.status, "streaming")
        r2 = parser.feed("", json.dumps({"type": "message_stop"}))
        self.assertEqual(r2.status, "done")
        # 缺少 stop_reason 的 message_stop 不构成有效终态
        parser2 = providers.create_stream_parser("anthropic")
        parser2.feed("", json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "x"}}))
        res = parser2.feed("", json.dumps({"type": "message_stop"}))
        self.assertEqual(res.status, "streaming")

    def test_sse_lines_ignore_noise(self) -> None:
        lines = iter([": ping\n", "event: x\n", "data: {\"a\":1}\n", "data: [DONE]\n"])
        out = list(providers.iter_sse_lines(lines))
        self.assertEqual(out, [("x", "{\"a\":1}")])

    def test_nonstream_parse(self) -> None:
        text, usage = providers.parse_nonstream(
            "openai-chat", json.dumps({
                "choices": [{"message": {"content": "答"}}],
                "usage": {"total_tokens": 9},
            }),
        )
        self.assertEqual(text, "答")
        self.assertEqual(usage["total_tokens"], 9)


class LlmSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_openai_chat(self) -> None:
        lines = [
            _sse({"choices": [{"delta": {"content": "你"}, "finish_reason": None}]}),
            _sse({"choices": [{"delta": {"content": "好"}, "finish_reason": None}]}),
            _sse({
                "choices": [{"delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
            }),
        ]
        rt = _Runtime("openai-chat", lines)
        from agent_harness.backends.llm.session import LlmSession
        async with LlmSession(rt, thread_id="t") as chat:
            evs = [e async for e in chat.stream("hi")]
        types = [e.type for e in evs]
        self.assertEqual(types.count(EventType.TEXT_DELTA), 2)
        self.assertEqual(types[-1], EventType.TURN_COMPLETED)
        self.assertEqual(evs[-1].data["text"], "你好")
        self.assertEqual(evs[-1].data["usage"]["total_tokens"], 3)

    async def test_ask_nonstream(self) -> None:
        rt = _Runtime("openai-chat", [json.dumps({
            "choices": [{"message": {"content": "答"}}],
            "usage": {"total_tokens": 4},
        })])
        from agent_harness.backends.llm.session import LlmSession
        async with LlmSession(rt, thread_id="t") as chat:
            self.assertEqual(await chat.ask("hi"), "答")

    async def test_history_present_every_turn(self) -> None:
        """P2-5：基础历史每轮都带（HTTP 直连无服务端会话状态）。"""
        seen: list[list[dict]] = []

        async def transport(req, *, timeout=None):
            seen.append(json.loads(req["body"])["messages"])
            return json.dumps({
                "choices": [{"message": {"content": "x"}}],
                "usage": {"total_tokens": 1},
            })

        rt = build_llm_agent(config={
            "protocol": "openai-chat", "base_url": "http://x", "model": "m", "api_key": "k",
        }, transport=transport)
        await rt.start()
        try:
            from agent_harness.backends.llm.session import LlmSession
            async with LlmSession(rt, thread_id="t", history="历史回放") as chat:
                await chat.ask("第一轮")
                await chat.ask("第二轮")
            self.assertEqual(len(seen), 2)
            # 两轮都带基础历史（P2-5 修正）
            self.assertIn("历史回放", [m["content"] for m in seen[0]])
            self.assertIn("历史回放", [m["content"] for m in seen[1]])
            # 第二轮额外带上第一轮 user/assistant 对
            self.assertIn("assistant", [m["role"] for m in seen[1]])
        finally:
            await rt.close()


if __name__ == "__main__":
    unittest.main()
