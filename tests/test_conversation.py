"""ConversationRunner（0.7.0）测试 —— 结构化提示词、上下文交接、终态与指标。"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from typing import Any

from agent_harness import (
    AgentEvent,
    ConversationRunner,
    EventType,
    HarnessCancelledError,
    HarnessTurnFailedError,
    RuntimePool,
    TurnRequest,
    TaskContext,
)


def _ev(etype: EventType, *, sequence: int = 0, **data: Any) -> AgentEvent:
    return AgentEvent(type=etype, backend="fake", sequence=sequence, data=data)


class ScriptedChat:
    thread_id = "th-1"

    def __init__(self, script: dict[str, Any]) -> None:
        self.script = script
        self.prompts: list[str] = []
        self.stream_kwargs: list[dict[str, Any]] = []
        self.apply_calls: list[list[str]] = []
        self.enforce_calls: list[tuple[tuple[str, ...], bool]] = []
        self.closed = 0
        self.stream_closed = 0

    async def apply_skills(self, roots: list[str]) -> dict[str, Any]:
        self.apply_calls.append(list(roots))
        if self.script.get("apply_fail"):
            raise RuntimeError("apply boom")
        if self.script.get("apply_bad"):
            return "not-a-dict"  # type: ignore[return-value]
        return self.script.get(
            "apply_result",
            {"supported": True, "visible": ["a"], "missing": []},
        )

    async def enforce_skill_selection(
        self, roots: Any, *, keep_system_skills: bool = False,
    ) -> dict[str, Any]:
        self.enforce_calls.append((tuple(roots), keep_system_skills))
        if self.script.get("enforce_fail"):
            raise RuntimeError("enforce boom")
        return self.script.get(
            "enforce_result",
            {"supported": True, "enabled": ["a"], "changed": 0},
        )

    async def stream_events(self, prompt: str, **kwargs: Any):
        self.prompts.append(prompt)
        self.stream_kwargs.append(dict(kwargs))
        try:
            for index, event in enumerate(self.script.get("events", [])):
                yield event
                if self.script.get("block_after") == index:
                    await asyncio.sleep(3600)
        finally:
            self.stream_closed += 1

    async def __aexit__(self, *exc: Any) -> None:
        self.closed += 1


class ScriptedManager:
    def __init__(self, script: dict[str, Any]) -> None:
        self.script = script
        self.chat: ScriptedChat | None = None
        self.resume_kwargs: dict[str, Any] = {}
        self.checkpoints: list[dict[str, Any]] = []
        self.closed = 0

    async def resume_detailed(self, key: str, **kwargs: Any) -> Any:
        self.resume_kwargs = dict(kwargs)
        self.chat = ScriptedChat(self.script)
        return SimpleNamespace(
            chat=self.chat,
            resumed=bool(self.script.get("resumed", False)),
            reason=str(self.script.get("reason", "")),
            previous_backend=str(self.script.get("previous_backend", "")),
            previous_session_id=str(self.script.get("previous_session_id", "")),
            context=str(self.script.get("context", "")),
            task_context=dict(self.script.get("task_context") or {}),
        )

    async def checkpoint(
        self, key: str, chat: Any, *, context: str | None = None,
        task_context: Any = None, portable: bool = False,
    ) -> Any:
        self.checkpoints.append({
            "key": key, "context": context, "task_context": task_context,
        })
        if self.script.get("checkpoint_fail"):
            raise RuntimeError("checkpoint boom")
        return SimpleNamespace(session_id=str(self.script.get("session_id", "s-1")))

    async def close_all(self) -> None:
        self.closed += 1


class ConversationRunnerTests(unittest.IsolatedAsyncioTestCase):
    def make_runner(
        self, script: dict[str, Any], **runner_kwargs: Any,
    ) -> tuple[ConversationRunner, ScriptedManager, RuntimePool]:
        manager = ScriptedManager(script)
        pool = RuntimePool(
            lambda owner, key: manager, max_per_owner=4, max_entries=8,
        )
        defaults: dict[str, Any] = {"handoff_chars": 4000, "sweep_idle": False}
        defaults.update(runner_kwargs)
        return ConversationRunner(pool, **defaults), manager, pool

    async def collect(
        self, runner: ConversationRunner, *, request: TurnRequest, **overrides: Any,
    ) -> list[AgentEvent]:
        kwargs: dict[str, Any] = {
            "owner": "u1",
            "key": "sess-1",
            "backend": "codex",
            "config": {"model": "m"},
            "cwd": "/tmp/conv-test-cwd",
            "model": "m",
            "request": request,
        }
        kwargs.update(overrides)
        return [ev async for ev in runner.stream(**kwargs)]

    async def test_fresh_session_composes_task_context_history_and_prompt(self) -> None:
        script = {
            "resumed": False,
            "reason": "no_state",
            "context": "旧摘要不应出现",
            "task_context": {
                "objective": "完成毕业论文", "artifacts": ["论文/初稿.docx"],
            },
            "events": [
                _ev(EventType.TEXT_DELTA, text="你好"),
                _ev(EventType.TURN_COMPLETED, sequence=5, text="最终回复",
                    usage={"total_tokens": 9}),
            ],
        }
        runner, manager, pool = self.make_runner(script)
        request = TurnRequest(
            prompt="继续第四章",
            history="用户：之前的问题\n助手：之前的回答",
            task_context={"stage": "第四章修改", "next_action": "补实现细节"},
        )
        events = await self.collect(runner, request=request)

        self.assertEqual(
            [e.type for e in events],
            [EventType.TEXT_DELTA, EventType.SESSION_CHECKPOINTED, EventType.TURN_COMPLETED],
        )
        assert manager.chat is not None
        prompt = manager.chat.prompts[-1]
        self.assertIn("【任务上下文】", prompt)
        self.assertIn("目标：完成毕业论文", prompt)
        self.assertIn("当前阶段：第四章修改", prompt)
        self.assertIn("下一步：补实现细节", prompt)
        self.assertIn("用户：之前的问题", prompt)
        self.assertNotIn("旧摘要不应出现", prompt)
        self.assertTrue(prompt.endswith("继续第四章"))

        cp = events[1]
        self.assertEqual(cp.data["session_id"], "s-1")
        self.assertFalse(cp.data["resumed"])
        self.assertEqual(cp.data["resume_reason"], "no_state")
        self.assertTrue(cp.data["history_applied"])
        self.assertTrue(cp.data["history_injected"])
        self.assertTrue(cp.data["task_context_injected"])
        self.assertFalse(cp.data["summary_injected"])
        self.assertEqual(cp.data["usage"], {"total_tokens": 9})
        self.assertEqual(cp.data["chars"], 2)
        self.assertEqual(cp.data["reply"], "最终回复")
        self.assertEqual(cp.data["skills"]["visible"], 1)
        self.assertEqual(events[2].data["text"], "最终回复")
        self.assertEqual(cp.sequence, 2)
        self.assertEqual(events[2].sequence, 3)
        # 所有对外事件统一使用请求 turn_id 与从 1 连续的序号
        self.assertEqual([e.sequence for e in events], [1, 2, 3])

        # checkpoint：摘要基于请求原文（不含历史），任务上下文合并持久化
        saved = manager.checkpoints[-1]
        self.assertIn("用户：继续第四章", saved["context"])
        self.assertIn("助手：最终回复", saved["context"])
        self.assertNotIn("之前的问题", saved["context"])
        self.assertEqual(saved["task_context"]["objective"], "完成毕业论文")
        self.assertEqual(saved["task_context"]["stage"], "第四章修改")

        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_completed"], 1)
        self.assertEqual(snap["fresh"], 1)
        self.assertEqual(snap["resume_reasons"], {"no_state": 1})
        self.assertEqual(snap["history_injected"], 1)
        self.assertEqual(snap["handoff_injected"], 0)
        self.assertEqual(snap["task_context_injected"], 1)
        self.assertIsNotNone(snap["avg_first_token_ms"])
        self.assertEqual(manager.chat.closed, 1)
        await pool.close_all()

    async def test_resumed_ignores_history_but_acks_it(self) -> None:
        script = {
            "resumed": True,
            "context": "已有原生摘要",
            "events": [
                _ev(EventType.TEXT_DELTA, text="ok"),
                _ev(EventType.TURN_COMPLETED, text="ok"),
            ],
        }
        runner, manager, pool = self.make_runner(script)
        events = await self.collect(
            runner,
            request=TurnRequest(
                prompt="新问题", history="【历史回放】用户：旧问题",
                timeout=12.5,
            ),
        )
        assert manager.chat is not None
        self.assertEqual(manager.chat.prompts[-1], "新问题")
        self.assertEqual(manager.chat.stream_kwargs[-1].get("timeout"), 12.5)
        cp = [e for e in events if e.type is EventType.SESSION_CHECKPOINTED][0]
        self.assertTrue(cp.data["resumed"])
        self.assertTrue(cp.data["history_applied"])
        self.assertFalse(cp.data["history_injected"])
        self.assertFalse(cp.data["summary_injected"])
        # 续接时摘要基于旧摘要滚动累加
        saved = manager.checkpoints[-1]
        self.assertIn("已有原生摘要", saved["context"])
        self.assertIn("用户：新问题", saved["context"])
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["resumed"], 1)
        self.assertEqual(snap["resume_rate"], 1.0)
        self.assertEqual(snap["history_injected"], 0)
        await pool.close_all()

    async def test_fresh_session_injects_rolling_summary_when_no_history(self) -> None:
        script = {
            "resumed": False, "reason": "backend: 'codex' != 'dsh'",
            "context": "上一轮的滚动摘要",
            "events": [_ev(EventType.TURN_COMPLETED, text="答")],
        }
        runner, manager, pool = self.make_runner(script)
        events = await self.collect(
            runner, request=TurnRequest(prompt="接着来"), backend="dsh",
        )
        assert manager.chat is not None
        prompt = manager.chat.prompts[-1]
        self.assertIn("【上一会话的上下文摘要", prompt)
        self.assertIn("上一轮的滚动摘要", prompt)
        self.assertTrue(prompt.endswith("接着来"))
        cp = [e for e in events if e.type is EventType.SESSION_CHECKPOINTED][0]
        self.assertTrue(cp.data["summary_injected"])
        self.assertFalse(cp.data["history_applied"])
        self.assertIn("上一轮的滚动摘要", manager.checkpoints[-1]["context"])
        self.assertIn("用户：接着来", manager.checkpoints[-1]["context"])
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["handoff_injected"], 1)
        self.assertEqual(snap["fresh"], 1)
        self.assertIn("backend", snap["resume_reasons"])
        await pool.close_all()

    async def test_fresh_with_history_resets_digest_base(self) -> None:
        script = {
            "resumed": False, "reason": "no_state", "context": "很旧很旧的摘要",
            "events": [_ev(EventType.TURN_COMPLETED, text="答")],
        }
        runner, manager, pool = self.make_runner(script)
        await self.collect(
            runner,
            request=TurnRequest(prompt="新问题", history="用户：完整历史"),
        )
        saved = manager.checkpoints[-1]
        self.assertEqual(saved["context"], "用户：新问题\n助手：答")
        self.assertNotIn("很旧很旧的摘要", saved["context"])
        await pool.close_all()

    async def test_handoff_chars_zero_disables_summary_and_clears_context(self) -> None:
        script = {
            "resumed": False, "reason": "no_state", "context": "旧摘要",
            "events": [_ev(EventType.TURN_COMPLETED, text="答")],
        }
        runner, manager, pool = self.make_runner(script, handoff_chars=0)
        await self.collect(runner, request=TurnRequest(prompt="问"))
        assert manager.chat is not None
        self.assertEqual(manager.chat.prompts[-1], "问")
        self.assertEqual(manager.checkpoints[-1]["context"], "")
        await pool.close_all()

    async def test_task_context_not_injected_when_resumed_but_persisted(self) -> None:
        script = {
            "resumed": True, "context": "",
            "task_context": {"objective": "旧目标", "completed": ["step1"]},
            "events": [_ev(EventType.TURN_COMPLETED, text="ok")],
        }
        runner, manager, pool = self.make_runner(script)
        await self.collect(runner, request=TurnRequest(prompt="继续"))
        assert manager.chat is not None
        self.assertEqual(manager.chat.prompts[-1], "继续")
        saved = manager.checkpoints[-1]
        self.assertEqual(saved["task_context"]["objective"], "旧目标")
        self.assertEqual(saved["task_context"]["completed"], ["step1"])
        await pool.close_all()

    async def test_task_context_injected_on_fresh_even_without_request_update(self) -> None:
        script = {
            "resumed": False, "reason": "state_missing", "context": "",
            "task_context": {"objective": "完成论文", "constraints": ["保持章节编号"]},
            "events": [_ev(EventType.TURN_COMPLETED, text="ok")],
        }
        runner, manager, pool = self.make_runner(script)
        await self.collect(runner, request=TurnRequest(prompt="继续"))
        assert manager.chat is not None
        prompt = manager.chat.prompts[-1]
        self.assertIn("目标：完成论文", prompt)
        self.assertIn("保持章节编号", prompt)
        self.assertTrue(prompt.endswith("继续"))
        await pool.close_all()

    async def test_failed_terminal_raises_without_checkpoint(self) -> None:
        script = {
            "resumed": True,
            "events": [
                _ev(EventType.TEXT_DELTA, text="半截"),
                _ev(EventType.TURN_FAILED, error="boom", error_type="Boom"),
            ],
        }
        runner, manager, pool = self.make_runner(script)

        seen: list[EventType] = []
        with self.assertRaises(HarnessTurnFailedError):
            async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/conv-test-cwd2", request=TurnRequest(prompt="hi"),
            ):
                seen.append(ev.type)
        self.assertEqual(seen, [EventType.TEXT_DELTA, EventType.TURN_FAILED])
        self.assertEqual(manager.checkpoints, [])
        assert manager.chat is not None
        self.assertEqual(manager.chat.closed, 1)
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_failed"], 1)
        self.assertEqual(snap["turns_completed"], 0)
        await pool.close_all()

    async def test_cancelled_terminal_counts_cancelled(self) -> None:
        script = {
            "resumed": True,
            "events": [_ev(EventType.TURN_CANCELLED, reason="user")],
        }
        runner, manager, pool = self.make_runner(script)
        with self.assertRaises(HarnessCancelledError):
            async for _ in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/conv-test-cwd3", request=TurnRequest(prompt="hi"),
            ):
                pass
        self.assertEqual(manager.checkpoints, [])
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_cancelled"], 1)
        self.assertEqual(snap["turns_failed"], 0)
        await pool.close_all()

    async def test_checkpoint_failure_blocks_completion_signal(self) -> None:
        script = {
            "resumed": True, "checkpoint_fail": True,
            "events": [
                _ev(EventType.TEXT_DELTA, text="ok"),
                _ev(EventType.TURN_COMPLETED, text="ok"),
            ],
        }
        runner, manager, pool = self.make_runner(script)
        seen: list[AgentEvent] = []
        # 原始异常原样抛出（不被改写成 HarnessTurnFailedError）
        with self.assertRaises(RuntimeError):
            async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/conv-test-cwd4", request=TurnRequest(prompt="hi"),
            ):
                seen.append(ev)
        # 0.8.4：checkpoint 失败也补发 turn.failed（事件层表现统一），
        # 但绝不能出现 session.checkpointed / turn.completed。
        self.assertEqual(
            [e.type for e in seen],
            [EventType.TEXT_DELTA, EventType.TURN_FAILED],
        )
        failed = seen[-1]
        self.assertEqual(failed.data["phase"], "checkpoint")
        self.assertEqual(failed.data["error_type"], "RuntimeError")
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["checkpoint_failures"], 1)
        self.assertEqual(snap["turns_failed"], 1)
        self.assertEqual(snap["turns_completed"], 0)
        await pool.close_all()

    async def test_skills_always_applied_and_missing_root_name_filtered(self) -> None:
        script = {
            "resumed": True,
            "apply_result": {
                "supported": True, "visible": ["a", "b"],
                "missing": [".skills", "gone"],
            },
            "enforce_result": {"supported": True, "enabled": ["a"], "changed": 2},
            "events": [_ev(EventType.TURN_COMPLETED, text="ok")],
        }
        runner, manager, pool = self.make_runner(script, keep_system_skills=True)
        roots = ("/sessions/u/.skills", "/sessions/u/.skills/a")
        events = await self.collect(
            runner, request=TurnRequest(prompt="hi", skills=roots),
        )
        assert manager.chat is not None
        self.assertEqual(manager.chat.apply_calls, [list(roots)])
        self.assertEqual(manager.chat.enforce_calls, [(roots, True)])
        self.assertEqual(manager.resume_kwargs["skills"], roots)
        cp = [e for e in events if e.type is EventType.SESSION_CHECKPOINTED][0]
        report = cp.data["skills"]
        self.assertEqual(report["requested"], 2)
        self.assertEqual(report["visible"], 1)
        self.assertEqual(report["suspended"], 2)
        self.assertEqual(report["missing"], ["gone"])
        await pool.close_all()

    async def test_empty_skills_still_calls_apply(self) -> None:
        script = {"resumed": True, "events": [_ev(EventType.TURN_COMPLETED, text="ok")]}
        runner, manager, pool = self.make_runner(script)
        await self.collect(runner, request=TurnRequest(prompt="hi", skills=()))
        assert manager.chat is not None
        self.assertEqual(manager.chat.apply_calls, [[]])
        await pool.close_all()

    async def test_skill_failures_are_tolerated_and_counted(self) -> None:
        script = {
            "resumed": True, "apply_fail": True, "enforce_fail": True,
            "events": [_ev(EventType.TURN_COMPLETED, text="ok")],
        }
        runner, manager, pool = self.make_runner(script)
        events = await self.collect(
            runner, request=TurnRequest(prompt="hi", skills=("/s/a",)),
        )
        cp = [e for e in events if e.type is EventType.SESSION_CHECKPOINTED][0]
        self.assertFalse(cp.data["skills"]["supported"])
        self.assertIn("boom", cp.data["skills"]["reason"])
        self.assertEqual(runner.metrics.snapshot()["skill_apply_failures"], 2)
        await pool.close_all()

    async def test_stats_includes_pool_without_owner_details(self) -> None:
        script = {"resumed": True, "events": [_ev(EventType.TURN_COMPLETED, text="ok")]}
        runner, manager, pool = self.make_runner(script)
        await self.collect(runner, request=TurnRequest(prompt="hi"))
        stats = runner.stats()
        self.assertIn("metrics", stats)
        self.assertIn("pool", stats)
        self.assertNotIn("owners", stats["pool"])
        self.assertEqual(stats["pool"]["entries"], 1)
        self.assertEqual(stats["pool"]["metrics"]["acquires"], 1)
        self.assertEqual(stats["metrics"]["turns_completed"], 1)
        await pool.close_all()

    async def test_task_context_without_request_or_state_stays_empty(self) -> None:
        script = {"resumed": True, "events": [_ev(EventType.TURN_COMPLETED, text="ok")]}
        runner, manager, pool = self.make_runner(script)
        await self.collect(runner, request=TurnRequest(prompt="hi"))
        self.assertIsNone(manager.checkpoints[-1]["task_context"])
        await pool.close_all()

    async def test_close_after_checkpoint_still_counts_completed(self) -> None:
        script = {
            "resumed": True,
            "events": [
                _ev(EventType.TEXT_DELTA, text="hi"),
                _ev(EventType.TURN_COMPLETED, text="hi"),
            ],
        }
        runner, manager, pool = self.make_runner(script)
        agen = runner.stream(
            owner="u1", key="k", backend="codex", config={},
            cwd="/tmp/conv-test-cwd-early", request=TurnRequest(prompt="hi"),
        )
        seen: list[EventType] = []
        async for ev in agen:
            seen.append(ev.type)
            if ev.type is EventType.SESSION_CHECKPOINTED:
                break
        await agen.aclose()  # type: ignore[attr-defined]
        self.assertEqual(seen, [EventType.TEXT_DELTA, EventType.SESSION_CHECKPOINTED])
        self.assertEqual(len(manager.checkpoints), 1)
        assert manager.chat is not None
        self.assertEqual(manager.chat.closed, 1)
        # 底层事件流必须被显式关闭（不能等 GC / 后台轮次继续跑）
        self.assertEqual(manager.chat.stream_closed, 1)
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_completed"], 1)
        self.assertEqual(snap["turns_failed"], 0)
        self.assertEqual(snap["turns_cancelled"], 0)
        await pool.close_all()

    async def test_early_close_during_stream_closes_stream_and_chat(self) -> None:
        script = {
            "resumed": True,
            "events": [
                _ev(EventType.TEXT_DELTA, text="a"),
                _ev(EventType.TEXT_DELTA, text="b"),
                _ev(EventType.TURN_COMPLETED, text="ab"),
            ],
        }
        runner, manager, pool = self.make_runner(script)
        agen = runner.stream(
            owner="u1", key="k", backend="codex", config={},
            cwd="/tmp/conv-test-cwd-early2", request=TurnRequest(prompt="hi"),
        )
        first = await agen.__anext__()
        self.assertIs(first.type, EventType.TEXT_DELTA)
        await agen.aclose()
        self.assertEqual(manager.checkpoints, [])
        assert manager.chat is not None
        self.assertEqual(manager.chat.stream_closed, 1)
        self.assertEqual(manager.chat.closed, 1)
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_completed"], 0)
        self.assertEqual(snap["turns_failed"], 0)
        await pool.close_all()

    async def test_cancel_active_turn_yields_cancelled_and_no_checkpoint(self) -> None:
        script = {
            "resumed": True,
            "block_after": 0,
            "events": [
                _ev(EventType.TEXT_DELTA, text="部分"),
                _ev(EventType.TURN_COMPLETED, text="完整"),
            ],
        }
        runner, manager, pool = self.make_runner(script)
        request = TurnRequest(prompt="长任务", turn_id="turn-cancel-1")
        agen = runner.stream(
            owner="u1", key="k", backend="codex", config={},
            cwd="/tmp/conv-test-cwd-cancel", request=request,
        )
        first = await agen.__anext__()
        self.assertIs(first.type, EventType.TEXT_DELTA)
        # 另起一个任务拿下一个事件（此时底层流阻塞在 sleep 上）
        pending = asyncio.ensure_future(agen.__anext__())
        await asyncio.sleep(0.02)
        self.assertTrue(runner.cancel("turn-cancel-1", owner="u1"))
        # 先收到取消终态事件，再拿到 HarnessCancelledError
        cancelled_ev = await asyncio.wait_for(pending, timeout=1.0)
        self.assertIs(cancelled_ev.type, EventType.TURN_CANCELLED)
        self.assertEqual(cancelled_ev.data.get("reason"), "user")
        with self.assertRaises(HarnessCancelledError):
            await asyncio.wait_for(agen.__anext__(), timeout=1.0)
        self.assertEqual(manager.checkpoints, [])
        assert manager.chat is not None
        self.assertEqual(manager.chat.closed, 1)
        self.assertEqual(manager.chat.stream_closed, 1)
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_cancelled"], 1)
        self.assertEqual(snap["turns_completed"], 0)
        # journal 记录 cancelled 状态与事件
        info = runner.turn_events("turn-cancel-1", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "cancelled")
        self.assertTrue(any(e["type"] == "turn.cancelled" for e in info["events"]))
        # 已结束的轮次不能再取消；owner 不匹配也拒绝
        self.assertFalse(runner.cancel("turn-cancel-1"))
        self.assertFalse(runner.cancel("no-such-turn"))
        await pool.close_all()

    async def test_cancel_rejects_wrong_owner_and_journal_replays_events(self) -> None:
        script = {
            "resumed": True, "block_after": 0,
            "events": [
                _ev(EventType.TEXT_DELTA, sequence=2, text="a"),
                _ev(EventType.TURN_COMPLETED, sequence=3, text="ab"),
            ],
        }
        runner, manager, pool = self.make_runner(script)
        request = TurnRequest(prompt="长任务", turn_id="turn-owner-1")
        agen = runner.stream(
            owner="u1", key="k", backend="codex", config={},
            cwd="/tmp/conv-test-cwd-owner", request=request,
        )
        await agen.__anext__()
        pending = asyncio.ensure_future(agen.__anext__())
        await asyncio.sleep(0.02)
        self.assertFalse(runner.cancel("turn-owner-1", owner="u2"))
        self.assertTrue(runner.cancel("turn-owner-1", owner="u1", key="k"))
        cancelled_event = await asyncio.wait_for(pending, timeout=1.0)
        self.assertIs(cancelled_event.type, EventType.TURN_CANCELLED)
        with self.assertRaises(HarnessCancelledError):
            await asyncio.wait_for(agen.__anext__(), timeout=1.0)
        # 重放：after_seq 过滤
        all_info = runner.turn_events("turn-owner-1", owner="u1")
        assert all_info is not None
        self.assertGreaterEqual(all_info["last_sequence"], 2)
        self.assertEqual(
            [e["sequence"] for e in all_info["events"]], [1, 2],
        )
        later = runner.turn_events("turn-owner-1", after_seq=100, owner="u1")
        assert later is not None
        self.assertEqual(later["events"], [])
        other = runner.turn_events("turn-owner-1", owner="u2")
        self.assertIsNone(other)
        stats = runner.stats()
        self.assertEqual(stats["journal"]["by_status"].get("cancelled"), 1)
        await pool.close_all()

    async def test_text_replace_recorded_and_used_for_fallback_reply(self) -> None:
        script = {
            "resumed": True,
            "events": [
                _ev(EventType.TEXT_DELTA, sequence=1, text="Hel", turn=1, step=1),
                _ev(EventType.TEXT_REPLACE, sequence=2, text="", turn=1, step=1,
                    reason="retry"),
                _ev(EventType.TEXT_DELTA, sequence=3, text="Hello", turn=1, step=1),
                _ev(EventType.TEXT_REPLACE, sequence=4, text="Hello!", turn=1, step=1,
                    reason="reconcile"),
                _ev(EventType.TURN_COMPLETED, sequence=5, text=""),
            ],
        }
        runner, _manager, pool = self.make_runner(script)
        events = await self.collect(
            runner, request=TurnRequest(prompt="hi", turn_id="turn-replace-1"),
        )
        info = runner.turn_events("turn-replace-1")
        assert info is not None
        types = [e["type"] for e in info["events"]]
        self.assertIn("text.replace", types)
        # done 不带正文时按分段累计兜底：只用最终修正后的 Hello!
        self.assertEqual(info["result"].get("reply"), "Hello!")
        # 流量口径 vs 有效正文口径：收到 3+5=8 字，最终有效正文 Hello! 为 6 字
        self.assertEqual(info["result"].get("chars"), 8)
        self.assertEqual(info["result"].get("received_chars"), 8)
        self.assertEqual(info["result"].get("content_chars"), 6)
        checkpointed = next(e for e in events if e.type is EventType.SESSION_CHECKPOINTED)
        self.assertEqual(checkpointed.data.get("received_chars"), 8)
        self.assertEqual(checkpointed.data.get("content_chars"), 6)
        await pool.close_all()

    async def test_success_journal_replays_full_terminal(self) -> None:
        script = {
            "resumed": True,
            "events": [
                _ev(EventType.TEXT_DELTA, sequence=2, text="ok"),
                _ev(EventType.TURN_COMPLETED, sequence=3, text="ok"),
            ],
        }
        runner, manager, pool = self.make_runner(script)
        await self.collect(
            runner, request=TurnRequest(prompt="hi", turn_id="turn-ok-1"),
        )
        info = runner.turn_events("turn-ok-1")
        assert info is not None
        self.assertEqual(info["status"], "completed")
        types = [e["type"] for e in info["events"]]
        self.assertIn("text.delta", types)
        self.assertIn("session.checkpointed", types)
        self.assertEqual(types[-1], "turn.completed")
        self.assertEqual(info["result"].get("reply"), "ok")
        await pool.close_all()

    async def test_cancel_while_waiting_for_session_lease(self) -> None:
        script = {
            "resumed": True, "block_after": 0,
            "events": [
                _ev(EventType.TEXT_DELTA, text="a"),
                _ev(EventType.TURN_COMPLETED, text="a"),
            ],
        }
        runner, _manager, pool = self.make_runner(script)

        async def hold() -> None:
            async for _ in runner.stream(
                owner="u1", key="same", backend="codex", config={},
                cwd="/tmp/conv-test-cwd-queue",
                request=TurnRequest(prompt="first", turn_id="turn-hold"),
            ):
                pass

        holder = asyncio.ensure_future(hold())
        await asyncio.sleep(0.05)

        queued: list[Any] = []

        async def wait_turn() -> None:
            try:
                async for ev in runner.stream(
                    owner="u1", key="same", backend="codex", config={},
                    cwd="/tmp/conv-test-cwd-queue",
                    request=TurnRequest(prompt="second", turn_id="turn-queue"),
                ):
                    queued.append(ev)
            except HarnessCancelledError:
                queued.append("cancelled")

        waiter = asyncio.ensure_future(wait_turn())
        await asyncio.sleep(0.05)
        self.assertTrue(runner.cancel("turn-queue", owner="u1"))
        await asyncio.wait_for(waiter, timeout=2.0)
        self.assertEqual(len(queued), 2)
        self.assertIs(queued[0].type, EventType.TURN_CANCELLED)
        self.assertEqual(queued[1], "cancelled")
        info = runner.turn_events("turn-queue", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "cancelled")
        # 取消排队者不能影响已持有租约的轮次
        self.assertEqual(pool.stats(include_owners=False)["busy"], 1)
        self.assertTrue(runner.cancel("turn-hold", owner="u1"))
        with self.assertRaises(HarnessCancelledError):
            await asyncio.wait_for(holder, timeout=2.0)
        await asyncio.sleep(0.02)
        self.assertEqual(pool.stats(include_owners=False)["busy"], 0)
        await pool.close_all()

    async def test_non_dict_skill_result_degrades(self) -> None:
        script = {
            "resumed": True, "apply_bad": True,
            "events": [_ev(EventType.TURN_COMPLETED, text="ok")],
        }
        runner, manager, pool = self.make_runner(script)
        events = await self.collect(
            runner, request=TurnRequest(prompt="hi", skills=("/s/a",)),
        )
        cp = [e for e in events if e.type is EventType.SESSION_CHECKPOINTED][0]
        self.assertFalse(cp.data["skills"]["supported"])
        self.assertEqual(cp.data["skills"]["reason"], "invalid apply_skills result")
        await pool.close_all()


class TaskContextTests(unittest.TestCase):
    def test_render_and_roundtrip(self) -> None:
        ctx = TaskContext(
            objective="完成毕业论文", stage="第四章修改", notes="初稿已写完前三章",
            completed=["需求分析", "结构设计"],
            artifacts=["论文/初稿.docx", "论文/图表.png"],
            decisions=["保留现有章节编号"],
            constraints=["正文使用学校模板"],
            next_action="补充第四章实现细节",
        )
        text = ctx.render()
        for needle in (
            "【任务上下文】", "目标：完成毕业论文", "当前阶段：第四章修改",
            "补充摘要：初稿已写完前三章", "已完成：", "需求分析",
            "已有产物：", "论文/初稿.docx", "已确认决定 / 关键要点：",
            "保留现有章节编号", "约束条件：", "正文使用学校模板",
            "下一步：补充第四章实现细节",
        ):
            self.assertIn(needle, text)
        back = TaskContext.from_dict(ctx.to_dict())
        self.assertEqual(back.to_dict(), ctx.to_dict())

    def test_empty_context_renders_empty(self) -> None:
        self.assertEqual(TaskContext().render(), "")
        self.assertTrue(TaskContext.from_dict(None).is_empty())

    def test_merge_prefers_non_empty_rhs(self) -> None:
        base = TaskContext(objective="旧目标", artifacts=["a.docx"], constraints=["c1"])
        merged = base.merge({"stage": "新阶段", "artifacts": ["b.docx"]})
        self.assertEqual(merged.objective, "旧目标")
        self.assertEqual(merged.stage, "新阶段")
        self.assertEqual(merged.artifacts, ["b.docx"])
        self.assertEqual(merged.constraints, ["c1"])
        # 不修改原对象
        self.assertEqual(base.artifacts, ["a.docx"])

    def test_normalization_dedupes_and_trims(self) -> None:
        ctx = TaskContext(
            objective="  目标  ", completed=["a", " a ", "", "b"],
            artifacts=("x", "y"),
        )
        self.assertEqual(ctx.objective, "目标")
        self.assertEqual(ctx.completed, ["a", "b"])
        self.assertEqual(ctx.artifacts, ["x", "y"])

    def test_weird_inputs_do_not_raise(self) -> None:
        ctx = TaskContext.from_dict({"completed": "not-a-list", "objective": 123})
        self.assertEqual(ctx.completed, [])
        self.assertEqual(ctx.objective, "123")
        for bad_version in ("abc", [1], {"x": 1}, 0, -3, True):
            parsed = TaskContext.from_dict({"version": bad_version, "stage": "s"})
            self.assertEqual(parsed.version, 1)
            self.assertEqual(parsed.stage, "s")


if __name__ == "__main__":
    unittest.main()
