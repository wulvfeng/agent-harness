"""第四轮 LLM 回归测试（P1-2/P1-3/P2-6/P2-7）。

- P1-2：Runtime 关闭开始即阻止新请求，中止在途/等锁任务，旧句柄重启后不可复活；
- P1-3：OpenAI Responses 状态/事件联合校验（非正常/缺失/冲突状态不得成功）；
- P2-6：缓存命中前的空闲过期判断与模型切换；
- P2-7：上下文内句柄不被 LRU 淘汰、同 ID 串行、嵌套退出不误取消其他调用。
"""

from __future__ import annotations

import asyncio
import json
import unittest

from agent_harness import (
    EventType,
    HarnessCancelledError,
    HarnessError,
    HarnessIncompleteTurnError,
    HarnessTurnFailedError,
)
from agent_harness.backends.llm import build_llm_agent
from tests.test_llm_http_server import MockLLMServer

try:
    import httpx  # noqa: F401

    _HAS_HTTPX = True
except ImportError:  # pragma: no cover
    _HAS_HTTPX = False


def _json_reply(text: str = "pong") -> str:
    return json.dumps({
        "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": {"total_tokens": 1},
    })


def _stream_lines(text: str = "pong") -> list[str]:
    return [
        "data: " + json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": None}]}),
        "",
        "data: " + json.dumps({
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }),
        "",
    ]


def _recording_transport(calls: list):
    def transport(req, *, cancel_event=None, timeout=None):
        body = json.loads(req["body"])
        calls.append(body)
        if body.get("stream"):
            return iter(_stream_lines())
        return _json_reply()
    return transport


async def _consume_stream(chat, prompt: str = "hi") -> list:
    return [ev async for ev in chat.stream(prompt)]


async def _consume_stream_events(chat, prompt: str = "hi") -> list:
    return [ev async for ev in chat.stream_events(prompt)]


@unittest.skipUnless(_HAS_HTTPX, "httpx 未安装（agent-harness[llm]）")
class LlmRuntimeCloseRound4Tests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = MockLLMServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.close()

    def setUp(self) -> None:
        self.server.reset("ok")

    def _cfg(self, **extra) -> dict:
        return {
            "protocol": "openai-chat", "base_url": self.server.base_url,
            "model": "m", "api_key": "KEY", **extra,
        }

    async def test_close_blocks_old_session_calls_even_after_restart(self) -> None:
        rt = build_llm_agent(config=self._cfg())
        await rt.start()
        s = rt.session(thread_id="t")
        await s.__aenter__()
        try:
            self.server.reset("ok")
            await rt.close()
            self.assertEqual(len(self.server.requests), 0)
            for label, call in (
                ("ask", lambda: s.ask("after-close")),
                ("stream", lambda: _consume_stream(s, "after-close")),
                ("stream_events", lambda: _consume_stream_events(s, "after-close")),
            ):
                with self.subTest(method=label):
                    with self.assertRaises((RuntimeError, HarnessCancelledError, HarnessError)):
                        await call()
                    self.assertEqual(
                        len(self.server.requests), 0,
                        f"{label} 在 Runtime 关闭后仍发起了新 HTTP 请求",
                    )
            self.assertFalse(rt.session_home_exists("t"))
            # Runtime 重新 start 后旧 Session 仍不可复活，新会话可用
            await rt.start()
            with self.assertRaises((RuntimeError, HarnessCancelledError, HarnessError)):
                await s.ask("after-restart")
            self.assertEqual(len(self.server.requests), 0)
            async with rt.session(thread_id="t2") as fresh:
                self.assertEqual(await fresh.ask("hi"), "pong")
            self.assertEqual(len(self.server.requests), 1)
        finally:
            await s.__aexit__(None, None, None)
            await rt.close()

    async def test_close_aborts_inflight_and_waiter_without_extra_request(self) -> None:
        self.server.reset("hang_before_headers")
        rt = build_llm_agent(config=self._cfg())
        await rt.start()
        s = rt.session(thread_id="t")
        await s.__aenter__()
        t1 = asyncio.create_task(s.ask("first", timeout=10))
        await asyncio.to_thread(self.server.request_event.wait, 2.0)
        t2 = asyncio.create_task(s.ask("second", timeout=10))
        await asyncio.sleep(0.05)
        await rt.close()
        for task in (t1, t2):
            with self.assertRaises((HarnessCancelledError, RuntimeError, HarnessError)):
                await asyncio.wait_for(task, timeout=2.0)
        self.assertEqual(len(self.server.requests), 1, "等待同会话锁的任务不应在关闭后发请求")
        with self.assertRaises((RuntimeError, HarnessCancelledError, HarnessError)):
            await s.ask("third", timeout=5)
        self.assertEqual(len(self.server.requests), 1)
        await s.__aexit__(None, None, None)

    async def test_close_aborts_injected_blocking_transport_and_waiter(self) -> None:
        calls: list[dict] = []
        started = asyncio.Event()

        async def blocking(req, *, cancel_event=None, timeout=None):
            body = json.loads(req["body"])
            calls.append(body)
            started.set()
            # 故意不响应 cancel_event；验证 runtime 层仍能中止/清理任务
            await asyncio.Event().wait()
            return _json_reply()

        rt = build_llm_agent(config=self._cfg(), transport=blocking)
        await rt.start()
        s = rt.session(thread_id="t")
        await s.__aenter__()
        t1 = asyncio.create_task(s.ask("first", timeout=10))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        t2 = asyncio.create_task(s.ask("second", timeout=10))
        await asyncio.sleep(0.05)
        await rt.close()
        for task in (t1, t2):
            with self.assertRaises((HarnessCancelledError, RuntimeError, HarnessError)):
                await asyncio.wait_for(task, timeout=2.0)
        self.assertEqual(len(calls), 1)
        with self.assertRaises((RuntimeError, HarnessCancelledError, HarnessError)):
            await s.ask("after", timeout=5)
        self.assertEqual(len(calls), 1)
        self.assertFalse(rt.session_home_exists("t"))
        await s.__aexit__(None, None, None)
        await rt.close()  # 幂等

    async def test_release_close_and_eviction_invalidate_old_handles(self) -> None:
        calls: list[dict] = []
        rt = build_llm_agent(
            config=self._cfg(llm={"max_sessions": 1}),
            transport=_recording_transport(calls),
        )
        await rt.start()
        try:
            s = rt.session(thread_id="t")
            await s.__aenter__()
            await s.ask("one")
            self.assertTrue(rt.release_session("t"))
            with self.assertRaises((RuntimeError, HarnessCancelledError, HarnessError)):
                await s.ask("two")
            self.assertEqual(len(calls), 1, "release 后旧句柄仍发起了请求")
            with self.assertRaises((RuntimeError, HarnessCancelledError, HarnessError)):
                await s.__aenter__()
            # 同 ID 新句柄使用新的历史与锁，旧句柄不能并行执行
            s2 = rt.session(thread_id="t")
            self.assertIsNot(s2, s)
            await s2.__aenter__()
            await s2.ask("three")
            self.assertEqual(len(calls), 2)
            self.assertEqual(
                [m["content"] for m in calls[-1]["messages"]], ["three"],
                "释放后的新会话不应继承旧会话历史",
            )
            await s2.__aexit__(None, None, None)
            await rt.close_session("t")
            with self.assertRaises((RuntimeError, HarnessCancelledError, HarnessError)):
                await s2.ask("four")
            self.assertEqual(len(calls), 2)
            await s.__aexit__(None, None, None)

            # LRU 淘汰后的旧句柄同样失效，不复用旧锁/旧历史
            a = rt.session(thread_id="a")
            await a.__aenter__()
            await a.ask("alpha")
            await a.__aexit__(None, None, None)
            b = rt.session(thread_id="b")
            await b.__aenter__()
            await b.ask("beta")
            await b.__aexit__(None, None, None)
            self.assertNotIn("a", rt._sessions)
            with self.assertRaises((RuntimeError, HarnessCancelledError, HarnessError)):
                await a.__aenter__()
            a2 = rt.session(thread_id="a")
            self.assertIsNot(a, a2)
            await a2.__aenter__()
            await a2.ask("fresh")
            self.assertEqual([m["content"] for m in calls[-1]["messages"]], ["fresh"])
            await a2.__aexit__(None, None, None)
        finally:
            await rt.close()

    async def test_release_session_aborts_active_request(self) -> None:
        started = asyncio.Event()

        async def blocking(req, *, cancel_event=None, timeout=None):
            started.set()
            await asyncio.Event().wait()
            return _json_reply()

        rt = build_llm_agent(config=self._cfg(), transport=blocking)
        await rt.start()
        s = rt.session(thread_id="active")
        await s.__aenter__()
        task = asyncio.create_task(s.ask("x", timeout=10))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        self.assertTrue(rt.release_session("active"))
        with self.assertRaises((HarnessCancelledError, RuntimeError, HarnessError)):
            await asyncio.wait_for(task, timeout=2.0)
        with self.assertRaises((RuntimeError, HarnessCancelledError, HarnessError)):
            await s.ask("y", timeout=5)
        await s.__aexit__(None, None, None)
        await rt.close()


@unittest.skipUnless(_HAS_HTTPX, "httpx 未安装（agent-harness[llm]）")
class LlmIdleModelSerializationRound4Tests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = MockLLMServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.close()

    def setUp(self) -> None:
        self.server.reset("ok")

    def _cfg(self, **extra) -> dict:
        return {
            "protocol": "openai-chat", "base_url": self.server.base_url,
            "model": "m", "api_key": "KEY", **extra,
        }

    async def test_idle_expiry_checked_before_touch_and_home_consistent(self) -> None:
        rt = build_llm_agent(config=self._cfg(llm={"session_idle_seconds": 0.05}))
        await rt.start()
        self.addAsyncCleanup(rt.close)
        # 路径 1：session_home_exists 先判断过期
        s = rt.session(thread_id="t1")
        await s.__aenter__()
        await s.ask("first")
        await s.__aexit__(None, None, None)
        self.assertTrue(rt.session_home_exists("t1"))
        await asyncio.sleep(0.12)
        self.assertFalse(rt.session_home_exists("t1"))
        s2 = rt.session(thread_id="t1")
        self.assertIsNot(s2, s)
        await s2.__aenter__()
        await s2.ask("second")
        msgs = [m["content"] for m in self.server.requests[-1]["body"]["messages"]]
        self.assertEqual(msgs, ["second"], "过期缓存命中了旧历史")
        await s2.__aexit__(None, None, None)

        # 路径 2：直接 session(thread_id) 先判过期再刷新访问时间
        s3 = rt.session(thread_id="t2")
        await s3.__aenter__()
        await s3.ask("old-turn")
        await s3.__aexit__(None, None, None)
        await asyncio.sleep(0.12)
        s4 = rt.session(thread_id="t2")
        self.assertIsNot(s4, s3)
        await s4.__aenter__()
        await s4.ask("new-turn")
        msgs2 = [m["content"] for m in self.server.requests[-1]["body"]["messages"]]
        self.assertEqual(msgs2, ["new-turn"])
        await s4.__aexit__(None, None, None)

    async def test_explicit_model_switch_on_cached_session_not_silently_old(self) -> None:
        rt = build_llm_agent(config=self._cfg(model="m1"))
        await rt.start()
        self.addAsyncCleanup(rt.close)
        s = rt.session(thread_id="m", model="m1")
        await s.__aenter__()
        await s.ask("one")
        self.assertEqual(self.server.requests[-1]["body"]["model"], "m1")
        s2 = rt.session(thread_id="m", model="m2")
        self.assertIs(s2, s)
        await s.ask("two")
        self.assertEqual(
            self.server.requests[-1]["body"]["model"], "m2",
            "显式指定新模型后仍发给旧模型",
        )
        await s.__aexit__(None, None, None)

    async def test_entered_session_not_evicted_and_history_preserved(self) -> None:
        calls: list[dict] = []
        rt = build_llm_agent(
            config=self._cfg(llm={"max_sessions": 1}),
            transport=_recording_transport(calls),
        )
        await rt.start()
        try:
            a = rt.session(thread_id="a")
            await a.__aenter__()
            await a.ask("ha1")
            b = rt.session(thread_id="b")
            await b.__aenter__()
            await b.ask("hb1")
            # 容量上限 1 但在用引用允许暂时超限，且 a 不被淘汰
            self.assertIn("a", rt._sessions)
            self.assertIn("b", rt._sessions)
            self.assertLessEqual(len(rt._sessions), 2)
            a2 = rt.session(thread_id="a")
            self.assertIs(a2, a, "上下文内的同 ID 会话被淘汰并创建了第二个对象")
            await a.ask("ha2")
            self.assertEqual(
                [m["content"] for m in calls[-1]["messages"]],
                ["ha1", "pong", "ha2"],
            )
            await a.__aexit__(None, None, None)
            # 退出上下文后及时回收超限会话，旧句柄失效
            self.assertLessEqual(len(rt._sessions), 1)
            self.assertNotIn("a", rt._sessions)
            with self.assertRaises((RuntimeError, HarnessCancelledError, HarnessError)):
                await a.__aenter__()
            await b.__aexit__(None, None, None)
        finally:
            await rt.close()

    async def test_same_id_serialized_and_nested_exit_does_not_cancel_active(self) -> None:
        calls: list[dict] = []
        active = 0
        max_active = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def transport(req, *, cancel_event=None, timeout=None):
            nonlocal active, max_active
            body = json.loads(req["body"])
            calls.append(body)
            if body.get("stream"):
                async def _gen():
                    for line in _stream_lines():
                        yield line
                return _gen()
            active += 1
            max_active = max(max_active, active)
            try:
                prompt = body["messages"][-1]["content"]
                if prompt == "slow":
                    started.set()
                    await release.wait()
                await asyncio.sleep(0.04)
                return _json_reply()
            finally:
                active -= 1

        rt = build_llm_agent(config=self._cfg(llm={"max_sessions": 1}), transport=transport)
        await rt.start()
        try:
            a = rt.session(thread_id="a")
            await a.__aenter__()
            a2 = rt.session(thread_id="a")
            self.assertIs(a2, a)
            await a2.__aenter__()  # 嵌套进入同一个句柄
            t_slow = asyncio.create_task(a.ask("slow", timeout=10))
            await asyncio.wait_for(started.wait(), timeout=2.0)
            await a2.__aexit__(None, None, None)  # 内层退出不得取消外层调用
            await asyncio.sleep(0.05)
            self.assertFalse(t_slow.done(), "嵌套退出误取消了仍在进行的请求")
            release.set()
            self.assertEqual(await asyncio.wait_for(t_slow, timeout=2.0), "pong")
            self.assertEqual(max_active, 1)

            # 同 ID 并发提交必须串行（不能存在两把可执行锁）
            max_active = 0
            r1, r2 = await asyncio.gather(a.ask("one"), a.ask("two"))
            self.assertEqual((r1, r2), ("pong", "pong"))
            self.assertEqual(max_active, 1, "同一逻辑 ID 同时提交了两个模型请求")
            await a.__aexit__(None, None, None)
        finally:
            await rt.close()


class LlmResponsesStateRound4Tests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = MockLLMServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.close()

    def setUp(self) -> None:
        self.server.reset("ok")

    def _cfg(self) -> dict:
        return {
            "protocol": "openai-responses", "base_url": self.server.base_url,
            "model": "m", "api_key": "KEY",
        }

    def test_parser_strict_status_and_event_validation(self) -> None:
        from agent_harness.backends.llm import providers
        from agent_harness.backends.llm.providers.common import (
            DONE_LENGTH,
            DONE_NORMAL,
        )

        def feed_seq(events: list[dict]) -> object:
            parser = providers.create_stream_parser("openai-responses")
            res = None
            for ev in events:
                res = parser.feed("", json.dumps(ev))
            return res

        partial = {"type": "response.output_text.delta", "delta": "partial"}
        bad_events = [
            {"type": "response.completed", "response": {"status": "in_progress", "output": []}},
            {"type": "response.completed", "response": {"status": "queued", "output": []}},
            {"type": "response.completed", "response": {"status": "mystery", "output": []}},
            {"type": "response.completed", "response": {"output": []}},
            {"type": "response.failed", "response": {"output": []}},
            {"type": "response.cancelled", "response": {"status": "cancelled", "output": []}},
        ]
        for done_ev in bad_events:
            with self.subTest(done=done_ev["type"], resp=done_ev.get("response")):
                res = feed_seq([partial, done_ev])
                is_success = (
                    getattr(res, "status", "") == "done"
                    and getattr(res, "done_kind", "") == DONE_NORMAL
                )
                self.assertFalse(is_success, f"非法终态被当作成功: {res}")
                if res.status == "done":
                    self.assertNotEqual(res.done_kind, DONE_NORMAL)

        res = feed_seq([partial, {
            "type": "response.incomplete",
            "response": {
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [],
            },
        }])
        self.assertNotEqual(res.done_kind, DONE_NORMAL)
        self.assertEqual(res.done_kind, DONE_LENGTH)

        res2 = feed_seq([partial, {
            "type": "response.completed",
            "response": {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [],
            },
        }])
        self.assertNotEqual(res2.done_kind, DONE_NORMAL)

        res3 = feed_seq([partial, {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [],
            },
        }])
        self.assertNotEqual(res3.done_kind, DONE_NORMAL)

    def test_nonstream_body_strict_status(self) -> None:
        from agent_harness.backends.llm import providers

        good = {
            "status": "completed",
            "output": [{
                "type": "message",
                "content": [{"type": "output_text", "text": "pong"}],
            }],
            "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
        }
        text, usage = providers.parse_nonstream("openai-responses", json.dumps(good))
        self.assertEqual(text, "pong")
        self.assertEqual(usage["total_tokens"], 3)

        output = [{
            "type": "message",
            "content": [{"type": "output_text", "text": "partial"}],
        }]
        bad = [
            {"status": "queued", "output": output},
            {"status": "in_progress", "output": output},
            {"status": "mystery", "output": output},
            {"output": output},
            {"status": "cancelled", "output": output},
            {"status": "failed", "error": {"message": "boom"}, "output": output},
            {
                "status": "completed",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": output,
            },
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": output,
            },
        ]
        for payload in bad:
            with self.subTest(status=payload.get("status")):
                with self.assertRaises(HarnessTurnFailedError):
                    providers.parse_nonstream("openai-responses", json.dumps(payload))

    @unittest.skipUnless(_HAS_HTTPX, "httpx 未安装（agent-harness[llm]）")
    async def test_http_stream_and_ask_bad_responses_states_never_succeed(self) -> None:
        from agent_harness.backends.llm import providers

        self.assertTrue(providers.DONE_NORMAL)
        # 把"坏状态"补进后续测试（放在 test_http 里避免只测 parser）
        _ = providers.DONE_NORMAL

        modes = (
            "status_in_progress",
            "status_queued",
            "status_unknown",
            "status_missing",
            "contradictory",
            "incomplete_missing_status",
            "cancelled_event",
            "failed_missing_status",
            "partial_done_in_progress",
            "incomplete",
            "failed",
        )
        for mode in modes:
            with self.subTest(mode=mode, call="stream"):
                self.server.reset(mode)
                rt = build_llm_agent(config=self._cfg())
                await rt.start()
                try:
                    async with rt.session(thread_id="s1") as chat:
                        seen: list = []
                        with self.assertRaises(
                            (HarnessTurnFailedError, HarnessIncompleteTurnError)
                        ):
                            async for ev in chat.stream("hi"):
                                seen.append(ev)
                        self.assertNotIn(EventType.TURN_COMPLETED, [e.type for e in seen])
                        self.assertEqual(len(chat._history), 0)
                finally:
                    await rt.close()
                self.assertEqual(len(self.server.requests), 1, "失败后不应重试请求")

            with self.subTest(mode=mode, call="ask"):
                self.server.reset(mode)
                rt = build_llm_agent(config=self._cfg())
                await rt.start()
                try:
                    async with rt.session(thread_id="s2") as chat:
                        with self.assertRaises(
                            (HarnessTurnFailedError, HarnessIncompleteTurnError)
                        ):
                            await chat.ask("hi")
                        self.assertEqual(len(chat._history), 0)
                finally:
                    await rt.close()
                self.assertEqual(len(self.server.requests), 1, "失败后不应重试请求")

    @unittest.skipUnless(_HAS_HTTPX, "httpx 未安装（agent-harness[llm]）")
    async def test_http_normal_completed_keeps_usage_and_unique_terminal(self) -> None:
        self.server.reset("ok")
        rt = build_llm_agent(config=self._cfg())
        await rt.start()
        try:
            async with rt.session(thread_id="ok") as chat:
                events = [ev async for ev in chat.stream("hi")]
                self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(events[-1].data["text"], "pong")
                self.assertEqual(events[-1].data["usage"]["total_tokens"], 3)
                terminals = [
                    e for e in events
                    if e.type in (
                        EventType.TURN_COMPLETED, EventType.TURN_FAILED,
                        EventType.TURN_CANCELLED,
                    )
                ]
                self.assertEqual(len(terminals), 1)
                self.assertEqual(len(chat._history), 1)
        finally:
            await rt.close()


if __name__ == "__main__":
    unittest.main()
