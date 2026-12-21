"""第三轮 LLM 回归测试（P1-4/5, P2-1, P1-6）。

- 三协议空响应 / 纯空白 / 只有结束标志 / 半截正文 + [DONE]：绝不伪造成功；
- 终态矩阵：迟到正文、多次终态、异常后正常结束、工具请求后普通结束；
- 会话缓存有界 LRU、活跃会话不淘汰、release/close_session、Runtime.close 中止在途；
- 历史不跨会话泄漏。
"""

from __future__ import annotations

import asyncio
import json
import unittest

from agent_harness import (
    EventType,
    HarnessCancelledError,
    HarnessIncompleteTurnError,
    HarnessTurnFailedError,
)
from agent_harness.backends.llm import build_llm_agent
from tests.test_llm_http_server import PROTOCOLS, MockLLMServer

try:
    import httpx  # noqa: F401

    _HAS_HTTPX = True
except ImportError:  # pragma: no cover
    _HAS_HTTPX = False


def _ok_transport(seen: list):
    def transport(req, *, cancel_event=None, timeout=None):
        body = json.loads(req["body"])
        seen.append(body)
        if body.get("stream"):
            return iter([
                "data: " + json.dumps({"choices": [{"delta": {"content": "pong"}, "finish_reason": None}]}),
                "",
                "data: " + json.dumps({
                    "choices": [{"delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }),
                "",
            ])
        return json.dumps({
            "choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}],
            "usage": {"total_tokens": 2},
        })

    return transport


@unittest.skipUnless(_HAS_HTTPX, "httpx 未安装（agent-harness[llm]）")
class LlmStreamTerminalMatrixTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = MockLLMServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.close()

    def setUp(self) -> None:
        self.server.reset("ok")

    async def _runtime(self, protocol: str = "openai-chat", **extra):
        cfg = {
            "protocol": protocol,
            "base_url": self.server.base_url,
            "model": "m",
            "api_key": "KEY",
            **extra,
        }
        rt = build_llm_agent(config=cfg)
        await rt.start()
        self.addAsyncCleanup(rt.close)
        return rt

    async def _session(self, protocol: str = "openai-chat", **extra):
        rt = await self._runtime(protocol, **extra)
        chat = rt.session()
        await chat.__aenter__()
        self.addAsyncCleanup(chat.__aexit__, None, None, None)
        return chat

    # ---- P1-4：空响应 / 纯空白 / 只有结束标志 --------------------------

    async def test_empty_and_marker_only_never_succeed(self) -> None:
        modes = ("empty_stream", "whitespace_stream", "done_only", "partial_done")
        for protocol in PROTOCOLS:
            for mode in modes:
                with self.subTest(protocol=protocol, mode=mode):
                    self.server.reset(mode)
                    chat = await self._session(protocol)
                    seen: list = []
                    with self.assertRaises(HarnessIncompleteTurnError):
                        async for ev in chat.stream("hi"):
                            seen.append(ev)
                    self.assertNotIn(EventType.TURN_COMPLETED, [e.type for e in seen])
                    self.assertEqual(len(chat._history), 0)

    async def test_empty_nonstream_all_protocols(self) -> None:
        for protocol in PROTOCOLS:
            for mode in ("empty", "whitespace", "no_choices"):
                with self.subTest(protocol=protocol, mode=mode):
                    self.server.reset(mode)
                    chat = await self._session(protocol)
                    with self.assertRaises(HarnessIncompleteTurnError):
                        await chat.ask("hi")
                    self.assertEqual(len(chat._history), 0)
        # Anthropic 非流式缺失 stop_reason 不视为成功
        self.server.reset("no_stop_reason")
        chat = await self._session("anthropic")
        with self.assertRaises(HarnessIncompleteTurnError):
            await chat.ask("hi")
        self.assertEqual(len(chat._history), 0)

    # ---- P1-5：半截正文 + [DONE] 不得绕过断流检查 ---------------------

    async def test_partial_plus_done_without_native_terminal_fails(self) -> None:
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.server.reset("partial_done")
                chat = await self._session(protocol)
                seen: list = []
                with self.assertRaises(HarnessIncompleteTurnError):
                    async for ev in chat.stream("hi"):
                        seen.append(ev)
                self.assertNotIn(EventType.TURN_COMPLETED, [e.type for e in seen])
                self.assertEqual(len(chat._history), 0)

    # ---- 终态矩阵 ------------------------------------------------------

    async def test_late_text_after_terminal_ignored(self) -> None:
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.server.reset("late_text")
                chat = await self._session(protocol)
                events = [ev async for ev in chat.stream("hi")]
                self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(events[-1].data["text"], "ok")
                self.assertEqual(len(chat._history), 1)

    async def test_double_terminal_keeps_first(self) -> None:
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.server.reset("double_terminal")
                chat = await self._session(protocol)
                events = [ev async for ev in chat.stream("hi")]
                self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(events[-1].data["text"], "ok")
                self.assertEqual(
                    sum(
                        1 for e in events
                        if e.type in (
                            EventType.TURN_COMPLETED, EventType.TURN_FAILED,
                            EventType.TURN_CANCELLED,
                        )
                    ),
                    1,
                )

    async def test_error_then_completed_stays_failed(self) -> None:
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.server.reset("error_then_completed")
                chat = await self._session(protocol)
                seen: list = []
                with self.assertRaises(HarnessTurnFailedError):
                    async for ev in chat.stream("hi"):
                        seen.append(ev)
                self.assertNotIn(EventType.TURN_COMPLETED, [e.type for e in seen])
                self.assertEqual(len(chat._history), 0)

class LlmParserMatrixTests(unittest.TestCase):
    def test_parser_tool_then_normal_stop_maps_tool_call(self) -> None:
        from agent_harness.backends.llm import providers
        from agent_harness.backends.llm.providers.common import (
            DONE_TOOL_CALL,
            DONE_LENGTH,
        )

        # OpenAI Chat：tool_calls 后出现 finish stop 仍按工具请求处理
        p = providers.create_stream_parser("openai-chat")
        p.feed("", json.dumps({"choices": [{"delta": {"tool_calls": [{"id": "c1"}]}, "finish_reason": None}]}))
        res = p.feed("", json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]}))
        self.assertEqual(res.status, "done")
        self.assertEqual(res.done_kind, DONE_TOOL_CALL)

        # Responses：function_call 后 completed 仍是工具请求
        p2 = providers.create_stream_parser("openai-responses")
        p2.feed("", json.dumps({
            "type": "response.output_item.added",
            "item": {"type": "function_call", "name": "f"},
        }))
        res2 = p2.feed("", json.dumps({
            "type": "response.completed",
            "response": {"status": "completed", "output": [{"type": "function_call"}]},
        }))
        self.assertEqual(res2.done_kind, DONE_TOOL_CALL)

        # Anthropic：tool_use 后 message_delta end_turn + message_stop 仍是工具请求
        p3 = providers.create_stream_parser("anthropic")
        p3.feed("", json.dumps({"type": "content_block_start", "content_block": {"type": "tool_use"}}))
        p3.feed("", json.dumps({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}))
        res3 = p3.feed("", json.dumps({"type": "message_stop"}))
        self.assertEqual(res3.done_kind, DONE_TOOL_CALL)

        # Anthropic：非正常 stop_reason 不被后续普通结束原因覆盖
        p4 = providers.create_stream_parser("anthropic")
        p4.feed("", json.dumps({"type": "message_delta", "delta": {"stop_reason": "max_tokens"}}))
        p4.feed("", json.dumps({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}))
        res4 = p4.feed("", json.dumps({"type": "message_stop"}))
        self.assertEqual(res4.done_kind, DONE_LENGTH)

        # [DONE] 不再替代任何协议的完成事件
        for proto in PROTOCOLS:
            parser = providers.create_stream_parser(proto)
            parser.feed("", json.dumps({"choices": [{"delta": {"content": "x"}}]}))
            marker = parser.on_stream_marker()
            self.assertEqual(marker.status, "streaming", proto)
            self.assertFalse(parser.done_seen, proto)


class LlmSessionCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_cache_bounded_lru_and_no_history_leak(self) -> None:
        seen: list = []
        rt = build_llm_agent(
            config={
                "protocol": "openai-chat", "base_url": "http://unused",
                "model": "m", "api_key": "k", "llm": {"max_sessions": 8},
            },
            transport=_ok_transport(seen),
        )
        await rt.start()
        self.addAsyncCleanup(rt.close)
        for i in range(1000):
            chat = rt.session()
            await chat.__aenter__()
            await chat.__aexit__(None, None, None)
            self.assertLessEqual(len(rt._sessions), 8)
        # 历史不跨会话泄漏
        seen.clear()
        s1 = rt.session()
        s2 = rt.session()
        await s1.__aenter__()
        await s2.__aenter__()
        try:
            await s1.ask("alpha")
            await s2.ask("beta")
            msgs2 = seen[-1]["messages"]
            self.assertEqual([m["content"] for m in msgs2], ["beta"])
            await s1.ask("gamma")
            msgs1 = seen[-1]["messages"]
            self.assertIn("alpha", [m["content"] for m in msgs1])
            self.assertNotIn("beta", [m["content"] for m in msgs1])
        finally:
            await s1.__aexit__(None, None, None)
            await s2.__aexit__(None, None, None)

    async def test_busy_session_not_evicted_and_release_close(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocking_transport(req, *, cancel_event=None, timeout=None):
            body = json.loads(req["body"])
            if body.get("stream"):
                async def _gen():
                    yield "data: " + json.dumps({"choices": [{"delta": {"content": "pong"}, "finish_reason": None}]})
                    yield ""
                    yield "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})
                    yield ""
                return _gen()
            started.set()
            await release.wait()
            return json.dumps({
                "choices": [{"message": {"content": "done"}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 1},
            })

        rt = build_llm_agent(
            config={
                "protocol": "openai-chat", "base_url": "http://unused",
                "model": "m", "api_key": "k", "llm": {"max_sessions": 4},
            },
            transport=blocking_transport,
        )
        await rt.start()
        self.addAsyncCleanup(rt.close)
        busy = rt.session()
        await busy.__aenter__()
        task = asyncio.create_task(busy.ask("blocked"))
        await started.wait()
        busy_id = busy.thread_id
        # 创建远超过上限的新会话：正在执行的 busy 不能被淘汰
        for _ in range(20):
            rt.session()
        self.assertIn(busy_id, rt._sessions)
        release.set()
        self.assertEqual(await task, "done")
        # 显式释放 / 关闭
        self.assertTrue(rt.release_session(busy_id))
        self.assertFalse(rt.session_home_exists(busy_id))
        other = rt.session()
        await other.__aenter__()
        other_id = other.thread_id
        await rt.close_session(other_id)
        self.assertFalse(rt.session_home_exists(other_id))
        self.assertFalse(rt.release_session("not-exist"))
        await other.__aexit__(None, None, None)

    @unittest.skipUnless(_HAS_HTTPX, "httpx 未安装")
    async def test_runtime_close_aborts_inflight_request(self) -> None:
        server = MockLLMServer()
        self.addCleanup(server.close)
        server.reset("hang_before_headers")
        rt = build_llm_agent(config={
            "protocol": "openai-chat", "base_url": server.base_url,
            "model": "m", "api_key": "k",
        })
        await rt.start()
        chat = rt.session()
        await chat.__aenter__()
        task = asyncio.create_task(chat.ask("hi", timeout=30))
        await asyncio.sleep(0.15)
        await rt.close()
        with self.assertRaises(HarnessCancelledError):
            await asyncio.wait_for(task, timeout=2.0)
        self.assertEqual(len(chat._history), 0)


if __name__ == "__main__":
    unittest.main()
