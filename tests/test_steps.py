"""StepRunner（0.8.0）测试 —— 单轮执行结果归集、TaskContext 注入、错误传播。"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from typing import Any

from agent_harness import (
    AgentEvent,
    EventType,
    HarnessCancelledError,
    HarnessIncompleteTurnError,
    HarnessTurnFailedError,
    StepRequest,
    StepRunner,
)


class FakeChat:
    thread_id = "th-step-1"

    def __init__(self, events: list[AgentEvent], *, apply_fail: bool = False) -> None:
        self.events = events
        self.apply_fail = apply_fail
        self.prompts: list[str] = []
        self.applied: list[list[str]] = []
        self.closed = False

    async def apply_skills(self, roots: list[str]) -> dict[str, Any]:
        self.applied.append(list(roots))
        if self.apply_fail:
            raise RuntimeError("skills boom")
        return {"supported": True, "visible": roots}

    async def stream_events(self, prompt: str, **kwargs: Any):
        self.prompts.append(prompt)
        for ev in self.events:
            yield ev

    async def __aenter__(self) -> "FakeChat":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.closed = True


def _ev(etype: EventType, **data: Any) -> AgentEvent:
    return AgentEvent(type=etype, backend="codex", data=data)


class StepRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_chat_collects_outcome_and_callbacks(self) -> None:
        chat = FakeChat([
            _ev(EventType.TURN_STARTED),
            _ev(EventType.TEXT_DELTA, text="你好"),
            _ev(EventType.TOOL_COMPLETED, kind="command", title="ls", ok=True),
            _ev(EventType.TOOL_FAILED, kind="file", title="edit", ok=False),
            _ev(EventType.TEXT_DELTA, text="世界"),
            _ev(EventType.TURN_COMPLETED, text="你好世界", status="completed",
                usage={"total_tokens": 5}),
        ])
        seen: list[EventType] = []

        async def on_event(ev: AgentEvent) -> None:
            seen.append(ev.type)

        outcome = await StepRunner.run_chat(chat, StepRequest(prompt="hi"), on_event=on_event)
        self.assertEqual(outcome.reply, "你好世界")
        self.assertEqual(outcome.content, "你好世界")
        self.assertEqual(outcome.text_chars, 4)
        self.assertEqual(outcome.status, "completed")
        self.assertEqual(outcome.usage, {"total_tokens": 5})
        self.assertEqual(outcome.thread_id, "th-step-1")
        self.assertEqual(len(outcome.tool_events), 2)
        self.assertEqual(outcome.tool_events[0]["title"], "ls")
        self.assertEqual(outcome.tool_events[1]["type"], "tool.failed")
        self.assertEqual(len(seen), 6)

    async def test_run_chat_injects_task_context_and_skills(self) -> None:
        chat = FakeChat([_ev(EventType.TURN_COMPLETED, text="ok")])
        outcome = await StepRunner.run_chat(
            chat,
            StepRequest(
                prompt="继续第四章",
                skills=("/skills/a",),
                task_context={"objective": "完成论文", "artifacts": ["初稿.docx"]},
            ),
            apply_skills=True,
        )
        self.assertEqual(outcome.reply, "ok")
        self.assertEqual(chat.applied, [["/skills/a"]])
        self.assertIn("【任务上下文】", chat.prompts[0])
        self.assertIn("目标：完成论文", chat.prompts[0])
        self.assertTrue(chat.prompts[0].endswith("继续第四章"))

    async def test_run_chat_reply_falls_back_to_deltas(self) -> None:
        chat = FakeChat([
            _ev(EventType.TEXT_DELTA, text="只有增量"),
            _ev(EventType.TURN_COMPLETED, text=""),
        ])
        outcome = await StepRunner.run_chat(chat, StepRequest(prompt="hi"))
        self.assertEqual(outcome.reply, "只有增量")
        self.assertEqual(outcome.content, "只有增量")

    async def test_run_chat_applies_text_replace_per_step(self) -> None:
        chat = FakeChat([
            _ev(EventType.TURN_STARTED),
            _ev(EventType.TEXT_DELTA, text="第一段", turn=1, step=1),
            _ev(EventType.TEXT_DELTA, text="Hel", turn=1, step=2),
            _ev(EventType.TEXT_REPLACE, text="", turn=1, step=2, reason="retry"),
            _ev(EventType.TEXT_DELTA, text="Hello", turn=1, step=2),
            _ev(EventType.TEXT_REPLACE, text="Hello!", turn=1, step=2, reason="reconcile"),
            _ev(EventType.TURN_COMPLETED, text="", status="completed"),
        ])
        outcome = await StepRunner.run_chat(chat, StepRequest(prompt="hi"))
        # 第一步不受影响；第二步最终以 text.replace 的 Hello! 为准（无 HelHello 重复）
        self.assertEqual(outcome.content, "第一段Hello!")
        self.assertEqual(outcome.reply, "第一段Hello!")
        # 流量口径（收到 3+3+5=11 字）与有效正文口径（最终 第一段Hello! 9 字）分离
        self.assertEqual(outcome.received_chars, 11)
        self.assertEqual(outcome.text_chars, 9)
        self.assertEqual(outcome.content_chars, 9)

    async def test_run_chat_propagates_terminal_errors(self) -> None:
        chat = FakeChat([
            _ev(EventType.TEXT_DELTA, text="半截"),
            _ev(EventType.TURN_FAILED, error="boom", error_type="Boom"),
        ])
        with self.assertRaises(HarnessTurnFailedError):
            await StepRunner.run_chat(chat, StepRequest(prompt="hi"))
        chat2 = FakeChat([_ev(EventType.TEXT_DELTA, text="半截")])
        with self.assertRaises(HarnessIncompleteTurnError):
            await StepRunner.run_chat(chat2, StepRequest(prompt="hi"))

    async def test_run_chat_apply_skill_failure_is_tolerated(self) -> None:
        chat = FakeChat([_ev(EventType.TURN_COMPLETED, text="ok")], apply_fail=True)
        outcome = await StepRunner.run_chat(
            chat, StepRequest(prompt="hi", skills=("/a",)), apply_skills=True,
        )
        self.assertEqual(outcome.reply, "ok")

    async def test_step_runner_run_uses_scope(self) -> None:
        chat = FakeChat([
            _ev(EventType.TEXT_DELTA, text="好"),
            _ev(EventType.TURN_COMPLETED, text="好"),
        ])

        class FakeAgent:
            def __init__(self) -> None:
                self.session_kwargs: dict[str, Any] = {}

            def session(self, **kwargs: Any):
                self.session_kwargs = dict(kwargs)
                return chat

        agent = FakeAgent()

        class FakeScope:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, Any] | None]] = []

            async def get(self, backend: str, config: dict[str, Any] | None = None):
                self.calls.append((backend, config))
                return agent

        scope = FakeScope()
        runner = StepRunner(scope)  # type: ignore[arg-type]
        outcome = await runner.run(
            StepRequest(
                backend="codex", prompt="做一步", model="m", cwd="/tmp/w",
                thread_id="th-old", skills=("/a",), sandbox="read-only",
            ),
            config={"model": "m"},
        )
        self.assertEqual(scope.calls, [("codex", {"model": "m"})])
        self.assertEqual(agent.session_kwargs["thread_id"], "th-old")
        self.assertEqual(agent.session_kwargs["skills"], ["/a"])
        self.assertEqual(agent.session_kwargs["sandbox"], "read-only")
        self.assertEqual(outcome.reply, "好")
        self.assertEqual(outcome.content, "好")

    async def test_run_chat_ignores_events_after_completed(self) -> None:
        """0.8.4：首个终态生效——done 之后的 delta / 重复终态不得污染 outcome。"""
        chat = FakeChat([
            _ev(EventType.TURN_STARTED),
            _ev(EventType.TEXT_DELTA, text="你好"),
            _ev(
                EventType.TURN_COMPLETED, text="你好", status="completed",
                usage={"total_tokens": 7},
            ),
            _ev(EventType.TEXT_DELTA, text="迟到的增量"),
            _ev(
                EventType.TURN_COMPLETED, text="第二次终态", status="completed",
                usage={"total_tokens": 999},
            ),
        ])
        seen: list[EventType] = []

        async def on_event(ev: AgentEvent) -> None:
            seen.append(ev.type)

        outcome = await StepRunner.run_chat(
            chat, StepRequest(backend="codex", prompt="做一步", model="m"),
            on_event=on_event,
        )
        self.assertEqual(outcome.reply, "你好")
        self.assertEqual(outcome.content, "你好")
        self.assertEqual(outcome.usage, {"total_tokens": 7})
        self.assertEqual(outcome.status, "completed")
        # done 之后的事件不再外发
        self.assertEqual(
            seen,
            [EventType.TURN_STARTED, EventType.TEXT_DELTA,
             EventType.TURN_COMPLETED],
        )

    async def test_step_failed_then_completed_raises(self) -> None:
        """0.9.0：失败后补发 completed —— 绝不能把失败执行当成功返回。"""
        chat = FakeChat([
            _ev(EventType.TURN_FAILED, error="boom", error_type="RuntimeError"),
            _ev(EventType.TURN_COMPLETED, text="late", status="completed"),
        ])
        with self.assertRaises(HarnessTurnFailedError):
            await StepRunner.run_chat(
                chat, StepRequest(backend="codex", prompt="做一步"),
                drain_timeout=0.2,
            )

    async def test_step_cancelled_then_completed_raises(self) -> None:
        """0.9.0：取消后补发 completed —— 必须按取消收尾。"""
        chat = FakeChat([
            _ev(EventType.TURN_CANCELLED, reason="sdk"),
            _ev(EventType.TURN_COMPLETED, text="late", status="completed"),
        ])
        with self.assertRaises(HarnessCancelledError):
            await StepRunner.run_chat(
                chat, StepRequest(backend="codex", prompt="做一步"),
                drain_timeout=0.2,
            )

    async def test_step_failed_then_blocking_fails_fast(self) -> None:
        """0.9.0：失败后上游阻塞 —— 按宽限超时及时失败，不无限期等待。"""

        class BlockingAfterFailedChat(FakeChat):
            async def stream_events(self, prompt: str, **kwargs: Any):
                self.prompts.append(prompt)
                yield _ev(EventType.TURN_FAILED, error="boom")
                await asyncio.sleep(3600)

        chat = BlockingAfterFailedChat([])
        with self.assertRaises(HarnessTurnFailedError):
            await asyncio.wait_for(
                StepRunner.run_chat(
                    chat, StepRequest(backend="codex", prompt="做一步"),
                    drain_timeout=0.05,
                ),
                timeout=3.0,
            )

    async def test_step_closes_stream_before_return(self) -> None:
        """0.9.0：返回前必须显式关闭上游流，不依赖 GC 时机。"""

        class TrackingChat(FakeChat):
            def __init__(self, events: list[AgentEvent]) -> None:
                super().__init__(events)
                self.stream_closed = False

            async def stream_events(self, prompt: str, **kwargs: Any):
                try:
                    for ev in self.events:
                        yield ev
                finally:
                    self.stream_closed = True

        chat = TrackingChat([
            _ev(EventType.TEXT_DELTA, text="你好"),
            _ev(EventType.TURN_COMPLETED, text="你好", status="completed"),
        ])
        outcome = await StepRunner.run_chat(
            chat, StepRequest(backend="codex", prompt="做一步"),
        )
        self.assertEqual(outcome.reply, "你好")
        self.assertTrue(chat.stream_closed)


if __name__ == "__main__":
    unittest.main()
