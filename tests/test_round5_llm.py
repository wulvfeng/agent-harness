"""第五轮 LLM 回归测试。

P1-3 建流阶段取消/截止时间；P1-4 排队请求模型绑定；P2-5 启停竞态；
P2-6 三协议文本字段类型校验（流式/非流式）。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import unittest
from unittest import mock

from agent_harness import (
    EventType,
    HarnessCancelledError,
    HarnessError,
    HarnessTimeoutError,
    HarnessTurnFailedError,
)
from agent_harness.backends.llm import build_llm_agent, providers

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


def _cfg(protocol: str = "openai-chat") -> dict:
    return {
        "protocol": protocol,
        "base_url": "http://unused.invalid/v1",
        "model": "m1",
        "api_key": "KEY",
    }


async def _consume(chat, prompt: str, *, timeout: float | None = None, method: str = "stream_events"):
    events: list = []
    err: BaseException | None = None
    try:
        gen = chat.stream_events(prompt, timeout=timeout) if method == "stream_events" else chat.stream(prompt, timeout=timeout)
        async for ev in gen:
            events.append(ev)
    except BaseException as exc:  # noqa: BLE001
        err = exc
    return events, err


class _TransportBase:
    """可注入 async transport，按 stream 标志返回 JSON 或 SSE 行。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def reply(self, body: dict):
        if body.get("stream"):
            return _stream_lines()
        return _json_reply()


class LlmStreamOpenDeadlineRound5Tests(unittest.IsolatedAsyncioTestCase):
    async def test_open_delay_uses_absolute_timeout_and_cancels_transport(self) -> None:
        cancelled: list[bool] = []
        calls: list[dict] = []

        async def transport(req, *, cancel_event=None, timeout=None):
            body = json.loads(req["body"])
            calls.append(body)
            if len(calls) == 1:
                try:
                    await asyncio.sleep(0.4)
                except asyncio.CancelledError:
                    cancelled.append(True)
                    raise
                return []
            if body.get("stream"):
                return _stream_lines()
            return _json_reply()

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            async with rt.session(thread_id="t") as chat:
                started = time.monotonic()
                events, err = await _consume(chat, "first-timeout", timeout=0.03)
                elapsed = time.monotonic() - started
                self.assertIsInstance(err, HarnessTimeoutError, f"unexpected: {err!r}")
                self.assertLess(elapsed, 0.25, f"建流阶段未被截止时间约束: {elapsed:.3f}s")
                terminal = [
                    e.type for e in events
                    if e.type in (EventType.TURN_COMPLETED, EventType.TURN_FAILED, EventType.TURN_CANCELLED)
                ]
                self.assertEqual(terminal, [EventType.TURN_FAILED])
                await asyncio.sleep(0.02)
                self.assertTrue(cancelled, "超时后注入 transport 协程未被取消")
                # 失败轮次不进入历史：下一次请求只应带本轮 prompt
                reply = await chat.ask("next")
                self.assertEqual(reply, "pong")
                second_msgs = calls[1]["messages"]
                contents = [m.get("content") for m in second_msgs]
                self.assertNotIn("first-timeout", contents)
                self.assertIn("next", contents)
        finally:
            await rt.close()

    async def test_open_waiting_event_cancelled_by_chat_cancel_without_release(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        cancelled: list[bool] = []

        async def transport(req, *, cancel_event=None, timeout=None):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
            return []

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        task = None
        try:
            async with rt.session(thread_id="t") as chat:
                task = asyncio.create_task(_consume(chat, "cancel-open", timeout=5.0))
                await asyncio.wait_for(entered.wait(), timeout=1.0)
                await chat.cancel()
                try:
                    events, err = await asyncio.wait_for(task, timeout=0.3)
                except asyncio.TimeoutError:
                    self.fail("chat.cancel() 后建流阶段仍挂起（未受取消信号约束）")
                self.assertIsInstance(err, HarnessCancelledError)
                terminal = [
                    e.type for e in events
                    if e.type in (EventType.TURN_COMPLETED, EventType.TURN_FAILED, EventType.TURN_CANCELLED)
                ]
                self.assertEqual(terminal, [EventType.TURN_CANCELLED])
                await asyncio.sleep(0.02)
                self.assertTrue(cancelled, "取消后 transport 协程未被取消")
                self.assertFalse(chat._turn_lock.locked())
                self.assertFalse(rt._active_tasks)
        finally:
            release.set()
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await rt.close()

    async def test_open_waiting_event_times_out_and_closes_stream_resource(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        closed: list[bool] = []

        async def transport(req, *, cancel_event=None, timeout=None):
            async def gen():
                try:
                    entered.set()
                    await release.wait()
                    if False:  # pragma: no cover - 仅用于保持 async generator
                        yield ""
                finally:
                    closed.append(True)

            return gen()

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            async with rt.session(thread_id="t") as chat:
                started = time.monotonic()
                events, err = await _consume(chat, "timeout-open", timeout=0.05)
                elapsed = time.monotonic() - started
                self.assertIsInstance(err, HarnessTimeoutError)
                self.assertLess(elapsed, 0.3)
                terminal = [
                    e.type for e in events
                    if e.type in (EventType.TURN_COMPLETED, EventType.TURN_FAILED, EventType.TURN_CANCELLED)
                ]
                self.assertEqual(terminal, [EventType.TURN_FAILED])
                await asyncio.sleep(0.02)
                self.assertTrue(closed, "超时后流资源未 aclose")
                self.assertFalse(chat._turn_lock.locked())
        finally:
            release.set()
            await rt.close()

    async def test_open_waiting_event_release_and_close_abort_cleanly(self) -> None:
        for mode in ("release_session", "runtime_close"):
            with self.subTest(mode=mode):
                entered = asyncio.Event()
                release = asyncio.Event()
                cancelled: list[bool] = []

                async def transport(req, *, cancel_event=None, timeout=None):
                    entered.set()
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        cancelled.append(True)
                        raise
                    return []

                rt = build_llm_agent(config=_cfg(), transport=transport)
                await rt.start()
                chat = rt.session(thread_id="t")
                await chat.__aenter__()
                task = asyncio.create_task(_consume(chat, f"{mode}-open", timeout=5.0))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=1.0)
                    if mode == "release_session":
                        self.assertTrue(rt.release_session("t"))
                    else:
                        await rt.close()
                    events, err = await asyncio.wait_for(task, timeout=0.5)
                    self.assertIsInstance(err, (HarnessCancelledError, RuntimeError))
                    terminal = [
                        e.type for e in events
                        if e.type in (EventType.TURN_COMPLETED, EventType.TURN_FAILED, EventType.TURN_CANCELLED)
                    ]
                    self.assertLessEqual(len(terminal), 1)
                    if mode == "release_session":
                        with self.assertRaises(RuntimeError):
                            await chat.ask("after-release")
                finally:
                    release.set()
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    await chat.__aexit__(None, None, None)
                    await rt.close()

    async def test_outer_task_cancel_during_open_cancels_transport_and_cleans_up(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        cancelled: list[bool] = []

        async def transport(req, *, cancel_event=None, timeout=None):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
            return []

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            async with rt.session(thread_id="t") as chat:
                task = asyncio.create_task(_consume(chat, "outer-cancel", timeout=5.0))
                await asyncio.wait_for(entered.wait(), timeout=1.0)
                task.cancel()
                events, err = await asyncio.wait_for(task, timeout=1.0)
                self.assertIsInstance(err, asyncio.CancelledError)
                self.assertEqual(events, [])
                await asyncio.sleep(0.02)
                self.assertTrue(cancelled, "外层任务取消未传递到 transport 协程")
                self.assertFalse(chat._turn_lock.locked())
                self.assertFalse(rt._active_tasks)
        finally:
            release.set()
            await rt.close()

    async def test_normal_first_chunk_still_completes_with_single_terminal(self) -> None:
        closed: list[bool] = []

        async def transport(req, *, cancel_event=None, timeout=None):
            async def gen():
                try:
                    await asyncio.sleep(0.01)
                    for line in _stream_lines("hello"):
                        yield line
                finally:
                    closed.append(True)

            return gen()

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            async with rt.session(thread_id="t") as chat:
                events, err = await _consume(chat, "normal", timeout=1.0)
                self.assertIsNone(err)
                terminal = [
                    e.type for e in events
                    if e.type in (EventType.TURN_COMPLETED, EventType.TURN_FAILED, EventType.TURN_CANCELLED)
                ]
                self.assertEqual(terminal, [EventType.TURN_COMPLETED])
                self.assertEqual(events[-1].data["text"], "hello")
                await asyncio.sleep(0.01)
                self.assertTrue(closed)
        finally:
            await rt.close()


class LlmModelSnapshotRound5Tests(unittest.IsolatedAsyncioTestCase):
    async def test_queued_requests_bind_model_before_lock_for_all_entrypoints(self) -> None:
        for method in ("ask", "stream", "stream_events"):
            with self.subTest(method=method):
                gate = asyncio.Event()
                first_entered = asyncio.Event()
                calls: list[dict] = []

                async def transport(req, *, cancel_event=None, timeout=None):
                    body = json.loads(req["body"])
                    calls.append(body)
                    if len(calls) == 1:
                        first_entered.set()
                        await gate.wait()
                    if body.get("stream"):
                        return _stream_lines()
                    return _json_reply()

                rt = build_llm_agent(config=_cfg(), transport=transport)
                await rt.start()
                try:
                    async with rt.session(thread_id="t", model="m1") as chat:

                        async def invoke(prompt: str):
                            if method == "ask":
                                return await chat.ask(prompt)
                            if method == "stream":
                                return await _consume(chat, prompt, method="stream")
                            return await _consume(chat, prompt)

                        task1 = asyncio.create_task(invoke("first"))
                        await asyncio.wait_for(first_entered.wait(), timeout=1.0)

                        if method == "ask":
                            task2 = asyncio.create_task(chat.ask("queued"))
                        elif method == "stream":
                            gen2 = chat.stream("queued")
                            task2 = asyncio.create_task(
                                (lambda g: _consume_gen(g))(gen2)
                            )
                        else:
                            gen2 = chat.stream_events("queued")
                            task2 = asyncio.create_task(
                                (lambda g: _consume_gen(g))(gen2)
                            )
                        await asyncio.sleep(0.05)

                        same = rt.session(thread_id="t", model="m2")
                        self.assertIs(same, chat)
                        gate.set()
                        await asyncio.wait_for(task1, timeout=2.0)
                        await asyncio.wait_for(task2, timeout=2.0)
                        self.assertEqual(
                            [c["model"] for c in calls], ["m1", "m1"],
                            f"{method} 排队请求被改投到切换后的模型",
                        )

                        # 切换后新发起的请求使用 m2，且共享历史未被拆散
                        await invoke("after-switch")
                        self.assertEqual(calls[-1]["model"], "m2")
                        contents = [m.get("content") for m in calls[-1]["messages"]]
                        self.assertIn("first", contents)
                        self.assertIn("queued", contents)
                        self.assertIn("after-switch", contents)
                finally:
                    gate.set()
                    await rt.close()


async def _consume_gen(gen) -> list:
    return [ev async for ev in gen]


@unittest.skipUnless(_HAS_HTTPX, "httpx 未安装（agent-harness[llm]）")
class LlmLifecycleRaceRound5Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.created = 0
        self.closed = 0
        self.instances: list = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.fail_first = False
        self.block_constructor = False
        created = self
        self_cls = self

        class FakeClient:
            def __init__(self, **kwargs):
                nonlocal created
                if created.fail_first and created.created == 0:
                    created.created += 1
                    raise RuntimeError("constructor failed")
                created.created += 1
                created.entered.set()
                if created.block_constructor and not created.release.wait(timeout=5.0):
                    raise TimeoutError("test barrier timeout")
                self.closed_count = 0
                created.instances.append(self)

            async def aclose(self):
                self.closed_count += 1
                self_cls.closed += 1

        self._fake_cls = FakeClient
        self._patch = mock.patch.object(httpx, "AsyncClient", FakeClient)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    async def test_start_close_race_serialized_and_client_closed(self) -> None:
        self.block_constructor = True
        rt = build_llm_agent(config=_cfg())
        start_task = asyncio.create_task(rt.start())
        try:
            await asyncio.to_thread(self.entered.wait, 2.0)
            self.assertTrue(self.entered.is_set())
            close_task = asyncio.create_task(rt.close())
            await asyncio.sleep(0.05)
            self.release.set()
            await asyncio.wait_for(
                asyncio.gather(start_task, close_task), timeout=3.0,
            )
            self.assertFalse(rt._started, "close 返回后早先的 start 又复活了 Runtime")
            self.assertIsNone(rt._http_client)
            self.assertEqual(self.created, 1)
            self.assertEqual(self.closed, 1, "竞态创建的 HTTP client 未关闭")
            with self.assertRaises(RuntimeError):
                rt.session()
        finally:
            self.release.set()
            if not start_task.done():
                start_task.cancel()
                await asyncio.gather(start_task, return_exceptions=True)
            await rt.close()

    async def test_double_start_creates_single_client_and_close_idempotent(self) -> None:
        rt = build_llm_agent(config=_cfg())
        try:
            await asyncio.wait_for(
                asyncio.gather(rt.start(), rt.start()), timeout=3.0,
            )
            self.assertTrue(rt._started)
            self.assertEqual(self.created, 1, "并发 start 重复创建了 HTTP client")
            await asyncio.wait_for(
                asyncio.gather(rt.close(), rt.close(), rt.close()), timeout=3.0,
            )
            await rt.close()
            self.assertFalse(rt._started)
            self.assertIsNone(rt._http_client)
            self.assertEqual(self.closed, 1, "重复 close 重复关闭或泄漏 client")
        finally:
            self.release.set()
            await rt.close()

    async def test_cancelled_start_cleans_orphan_client_and_allows_restart(self) -> None:
        self.block_constructor = True
        rt = build_llm_agent(config=_cfg())
        start_task = asyncio.create_task(rt.start())
        try:
            await asyncio.to_thread(self.entered.wait, 2.0)
            start_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await start_task
            self.release.set()
            for _ in range(50):
                if self.closed:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(self.closed, 1, "取消 start 后已构造的 client 未清理")
            self.assertFalse(rt._started)
            self.assertIsNone(rt._http_client)
            # 之后可正常重启
            await asyncio.wait_for(rt.start(), timeout=2.0)
            self.assertTrue(rt._started)
            self.assertEqual(self.created, 2)
            await rt.close()
            self.assertEqual(self.closed, 2)
        finally:
            self.release.set()
            if not start_task.done():
                start_task.cancel()
                await asyncio.gather(start_task, return_exceptions=True)
            await rt.close()

    async def test_failed_start_can_restart(self) -> None:
        self.fail_first = True
        rt = build_llm_agent(config=_cfg())
        try:
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(rt.start(), timeout=2.0)
            self.assertFalse(rt._started)
            self.release.set()
            await asyncio.wait_for(rt.start(), timeout=2.0)
            self.assertTrue(rt._started)
            await rt.close()
            self.assertFalse(rt._started)
            self.assertEqual(self.closed, 1)
        finally:
            self.release.set()
            await rt.close()


class LlmTextTypeValidationRound5Tests(unittest.IsolatedAsyncioTestCase):
    def _assert_nonstream_fails(self, protocol: str, payload: dict) -> None:
        with self.assertRaises((HarnessTurnFailedError, HarnessError)) as ctx:
            providers.parse_nonstream(protocol, json.dumps(payload))
        self.assertNotIn("bad", str(ctx.exception))

    def test_nonstream_text_must_be_string_or_valid_parts(self) -> None:
        # OpenAI Chat
        self.assertEqual(
            providers.parse_nonstream("openai-chat", json.dumps({
                "choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}],
            }))[0],
            "pong",
        )
        self.assertEqual(
            providers.parse_nonstream("openai-chat", json.dumps({
                "choices": [{
                    "message": {"content": [
                        {"type": "text", "text": "a"},
                        {"type": "text", "text": "b"},
                    ]},
                    "finish_reason": "stop",
                }],
            }))[0],
            "ab",
        )
        for bad in (
            {"bad": 1},
            123,
            [{"type": "text", "text": "ok"}, {"type": "text", "text": {"bad": 1}}],
            [{"type": "text", "text": "ok"}, {"type": "text", "text": 456}],
            [{"type": "text", "text": "ok"}, "not-a-block"],
        ):
            with self.subTest(protocol="openai-chat", bad=bad):
                self._assert_nonstream_fails("openai-chat", {
                    "choices": [{"message": {"content": bad}, "finish_reason": "stop"}],
                })

        # OpenAI Responses
        self.assertEqual(
            providers.parse_nonstream("openai-responses", json.dumps({
                "status": "completed",
                "output": [{
                    "type": "message",
                    "content": [{"type": "output_text", "text": "pong"}],
                }],
            }))[0],
            "pong",
        )
        self.assertEqual(
            providers.parse_nonstream("openai-responses", json.dumps({
                "status": "completed",
                "output": [{
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": "a"},
                        {"type": "output_text", "text": "b"},
                    ],
                }],
            }))[0],
            "ab",
        )
        for bad in (
            {"bad": 1},
            123,
            [
                {"type": "output_text", "text": "ok"},
                {"type": "output_text", "text": {"bad": 1}},
            ],
            [
                {"type": "output_text", "text": "ok"},
                {"type": "output_text", "text": 456},
            ],
        ):
            with self.subTest(protocol="openai-responses", bad=bad):
                self._assert_nonstream_fails("openai-responses", {
                    "status": "completed",
                    "output": [{
                        "type": "message",
                        "content": [{"type": "output_text", "text": bad}],
                    }],
                })

        # Anthropic
        self.assertEqual(
            providers.parse_nonstream("anthropic", json.dumps({
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "pong"}],
            }))[0],
            "pong",
        )
        self.assertEqual(
            providers.parse_nonstream("anthropic", json.dumps({
                "stop_reason": "end_turn",
                "content": [
                    {"type": "text", "text": "a"},
                    {"type": "text", "text": "b"},
                ],
            }))[0],
            "ab",
        )
        for bad in (
            {"bad": 1},
            123,
            [
                {"type": "text", "text": "ok"},
                {"type": "text", "text": {"bad": 1}},
            ],
            [
                {"type": "text", "text": "ok"},
                {"type": "text", "text": 456},
            ],
        ):
            with self.subTest(protocol="anthropic", bad=bad):
                self._assert_nonstream_fails("anthropic", {
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": bad}],
                })

    def test_stream_delta_text_type_validation(self) -> None:
        # openai-chat
        p = providers.create_stream_parser("openai-chat")
        res = p.feed("", json.dumps({
            "choices": [{"delta": {"content": {"bad": 1}}, "finish_reason": None}],
        }))
        self.assertEqual(res.status, "error")
        self.assertEqual(res.delta, "")
        p = providers.create_stream_parser("openai-chat")
        res = p.feed("", json.dumps({
            "choices": [{"delta": {"content": 123}, "finish_reason": None}],
        }))
        self.assertEqual(res.status, "error")
        p = providers.create_stream_parser("openai-chat")
        res = p.feed("", json.dumps({
            "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}],
        }))
        self.assertEqual(res.status, "done")
        self.assertEqual(res.delta, "ok")
        self.assertEqual(res.done_kind, providers.DONE_NORMAL)
        # 同一帧内 finish_reason 与非法 content 不得成功
        p = providers.create_stream_parser("openai-chat")
        res = p.feed("", json.dumps({
            "choices": [{"delta": {"content": {"bad": 1}}, "finish_reason": "stop"}],
        }))
        self.assertEqual(res.status, "error")

        # openai-responses
        p = providers.create_stream_parser("openai-responses")
        res = p.feed("", json.dumps({
            "type": "response.output_text.delta", "delta": {"bad": 1},
        }))
        self.assertEqual(res.status, "error")
        p = providers.create_stream_parser("openai-responses")
        res = p.feed("", json.dumps({
            "type": "response.output_text.delta", "delta": 123,
        }))
        self.assertEqual(res.status, "error")
        p = providers.create_stream_parser("openai-responses")
        res = p.feed("", json.dumps({
            "type": "response.output_text.delta", "delta": "ok",
        }))
        self.assertEqual(res.status, "streaming")
        self.assertEqual(res.delta, "ok")
        res = p.feed("", json.dumps({
            "type": "response.completed",
            "response": {"status": "completed", "output": []},
        }))
        self.assertEqual(res.status, "done")
        self.assertEqual(res.done_kind, providers.DONE_NORMAL)

        # anthropic
        p = providers.create_stream_parser("anthropic")
        res = p.feed("", json.dumps({
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": {"bad": 1}},
        }))
        self.assertEqual(res.status, "error")
        p = providers.create_stream_parser("anthropic")
        res = p.feed("", json.dumps({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": {"bad": 1}},
        }))
        self.assertEqual(res.status, "error")
        p = providers.create_stream_parser("anthropic")
        res = p.feed("", json.dumps({
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": 123},
        }))
        self.assertEqual(res.status, "error")
        p = providers.create_stream_parser("anthropic")
        res = p.feed("", json.dumps({
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": "ok"},
        }))
        self.assertEqual(res.delta, "ok")
        p.feed("", json.dumps({
            "type": "message_delta", "delta": {"stop_reason": "end_turn"},
        }))
        res = p.feed("", json.dumps({"type": "message_stop"}))
        self.assertEqual(res.status, "done")
        self.assertEqual(res.done_kind, providers.DONE_NORMAL)

    async def test_bad_text_type_failure_not_recorded_in_history(self) -> None:
        calls: list[dict] = []

        def transport(req, *, cancel_event=None, timeout=None):
            body = json.loads(req["body"])
            calls.append(body)
            if len(calls) == 1:
                return json.dumps({
                    "choices": [{
                        "message": {"content": {"bad": 1}},
                        "finish_reason": "stop",
                    }],
                })
            return _json_reply("ok")

        rt = build_llm_agent(config=_cfg(), transport=transport)
        await rt.start()
        try:
            async with rt.session(thread_id="t") as chat:
                with self.assertRaises(HarnessTurnFailedError):
                    await chat.ask("bad-turn")
                self.assertEqual(await chat.ask("good-turn"), "ok")
                contents = [m.get("content") for m in calls[1]["messages"]]
                self.assertNotIn("bad-turn", contents)
                self.assertNotIn("{'bad': 1}", contents)
                self.assertIn("good-turn", contents)
        finally:
            await rt.close()


if __name__ == "__main__":
    unittest.main()
