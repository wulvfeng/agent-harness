"""自动化故障矩阵（0.8.2 / 0.8.3）—— 运行时 / 通信 / 数据一致性 / 工作流四组。

与 ``test_conversation`` / ``test_pool`` 等单元测试互补：这里按评审列出的
故障场景集中做回归，确保后续改动不会把「取消 / 断流 / 并发 / 切换基座」
重新弄坏。

四组：
1. 运行时：异常退出后恢复、空闲回收与新请求竞争、容量等待超时、重建过程取消。
2. 聊天通信：原生流中途抛错补终态、连续取消幂等、完成后再取消无效、提前关闭。
3. 数据一致性：两个增量读者序号连续且不重叠、终态后迟到操作不降级、
   journal 并发读写、截断后要求重置。
4. 工作流：步骤中途取消关闭上游、超时参数透传、中途切换基座、
   失败后用新线程/新会话重试。
"""

from __future__ import annotations

import asyncio
import threading
import time
import unittest
from types import SimpleNamespace
from typing import Any

from agent_harness import (
    AgentEvent,
    ConversationRunner,
    DuplicateTurnError,
    EventType,
    ExecutionPhase,
    HarnessCancelledError,
    HarnessIncompleteTurnError,
    HarnessTimeoutError,
    HarnessTurnFailedError,
    RuntimePool,
    StepRequest,
    StepRunner,
    TurnJournal,
    TurnRequest,
)
from agent_harness.errors import HarnessError


def _ev(etype: EventType, *, sequence: int = 0, **data: Any) -> AgentEvent:
    return AgentEvent(type=etype, backend="fake", sequence=sequence, data=data)


class _SlowCloseManager:
    """close_all 慢一点，用来在重建（换 config 指纹）过程中制造取消窗口。"""

    _seq = 0

    def __init__(self, owner: str, key: str) -> None:
        _SlowCloseManager._seq += 1
        self.id = _SlowCloseManager._seq
        self.owner = owner
        self.key = key
        self.closed = 0

    async def close_all(self) -> None:
        await asyncio.sleep(0.25)
        self.closed += 1


class _FlakyChat:
    """可控异常/阻塞的会话：模拟运行时进程异常退出与长任务。"""

    thread_id = "flaky-1"

    def __init__(self, script: dict[str, Any]) -> None:
        self.script = script
        self.prompts: list[str] = []
        self.stream_closed = 0
        self.closed = 0

    async def stream_events(self, prompt: str, **kwargs: Any):
        self.prompts.append(prompt)
        try:
            mode = self.script.get("mode", "ok")
            if mode == "crash":
                yield _ev(EventType.TEXT_DELTA, sequence=1, text="半截")
                raise RuntimeError("runtime transport closed")
            if mode == "block":
                yield _ev(EventType.TEXT_DELTA, sequence=1, text="开始")
                await asyncio.sleep(3600)
            else:
                yield _ev(EventType.TEXT_DELTA, sequence=1, text="完成")
                yield _ev(
                    EventType.TURN_COMPLETED, sequence=2,
                    text="完成", status="completed",
                    usage={"input_tokens": 1, "output_tokens": 2},
                )
        finally:
            self.stream_closed += 1

    async def __aexit__(self, *exc: Any) -> None:
        self.closed += 1


class _FlakyManager:
    def __init__(self, script: dict[str, Any]) -> None:
        self.script = script
        self.chat: _FlakyChat | None = None
        self.checkpoints = 0

    async def resume_detailed(self, key: str, **kwargs: Any) -> Any:
        self.chat = _FlakyChat(self.script)
        return SimpleNamespace(
            chat=self.chat, resumed=True, reason="ok",
            previous_backend="", previous_session_id="", context="",
            task_context={},
        )

    async def checkpoint(self, *args: Any, **kwargs: Any) -> Any:
        self.checkpoints += 1
        return SimpleNamespace(session_id="s-1")

    async def close_all(self) -> None:
        pass


def _make_runner(script: dict[str, Any]) -> tuple[ConversationRunner, RuntimePool]:
    manager = _FlakyManager(script)
    pool = RuntimePool(lambda owner, key: manager, max_per_owner=4, max_entries=8)
    runner = ConversationRunner(pool, handoff_chars=4000, sweep_idle=False)
    return runner, pool


def _runner_for_chat(
    chat: Any, *, checkpoints: list[dict[str, Any]] | None = None,
) -> tuple[ConversationRunner, RuntimePool]:
    """用单个自定义 chat 构造 runner（供 0.8.3 回归用例使用）。"""
    saved = checkpoints if checkpoints is not None else []

    class _Manager:
        async def resume_detailed(self, key: str, **kwargs: Any) -> Any:
            return SimpleNamespace(
                chat=chat, resumed=True, reason="ok",
                previous_backend="", previous_session_id="", context="",
                task_context={},
            )

        async def checkpoint(
            self, key: str, chat_obj: Any, *, context: str | None = None,
            task_context: Any = None, portable: bool = False,
        ) -> Any:
            saved.append({"context": context, "task_context": task_context})
            return SimpleNamespace(session_id="s-x")

        async def close_all(self) -> None:
            pass

    pool = RuntimePool(lambda owner, key: _Manager(), max_per_owner=1, max_entries=2)
    runner = ConversationRunner(pool, handoff_chars=4000, sweep_idle=False)
    return runner, pool


class _BlockingManager:
    """终态后阻塞的会话管理（0.8.4：验证 drain 宽限超时不会把本轮挂死）。"""

    def __init__(self, chat: Any) -> None:
        self.chat = chat

    async def resume_detailed(self, key: str, **kwargs: Any) -> Any:
        return SimpleNamespace(
            chat=self.chat, resumed=True, reason="ok",
            previous_backend="", previous_session_id="", context="",
            task_context={},
        )

    async def checkpoint(self, *args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(session_id="s-x")

    async def close_all(self) -> None:
        pass


class RuntimeFaultMatrixTests(unittest.IsolatedAsyncioTestCase):
    async def test_unexpected_runtime_exit_fails_turn_then_next_turn_recovers(self) -> None:
        script: dict[str, Any] = {"mode": "crash"}
        runner, pool = _make_runner(script)
        seen: list[EventType] = []
        with self.assertRaises(RuntimeError):
            async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-runtime", request=TurnRequest(prompt="跑", turn_id="fault-crash-1"),
            ):
                seen.append(ev.type)
        # 中途异常必须先补发 turn.failed 终态再上抛
        self.assertEqual(seen[-1], EventType.TURN_FAILED)
        info = runner.turn_events("fault-crash-1", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "failed")
        self.assertTrue(any(e["type"] == "turn.failed" for e in info["events"]))
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_failed"], 1)

        script["mode"] = "ok"
        events = [
            ev async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-runtime", request=TurnRequest(prompt="再来", turn_id="fault-crash-2"),
            )
        ]
        self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
        self.assertEqual(runner.metrics.snapshot()["turns_completed"], 1)
        await pool.close_all()

    async def test_idle_release_racing_with_new_request(self) -> None:
        managers: list[_SlowCloseManager] = []

        def factory(owner: str, key: str) -> _SlowCloseManager:
            mgr = _SlowCloseManager(owner, key)
            managers.append(mgr)
            return mgr

        pool = RuntimePool(factory, max_per_owner=4, max_entries=8, idle_timeout=0.02)
        async with pool.session(owner="u1", key="s1"):
            pass
        await asyncio.sleep(0.03)

        async def use() -> None:
            async with pool.session(owner="u1", key="s1"):
                await asyncio.sleep(0.01)

        await asyncio.gather(pool.release_idle(), use())
        stats = pool.stats()
        self.assertEqual(stats["busy"], 0)
        self.assertGreaterEqual(len(managers), 1)
        # 池仍可正常复用
        async with pool.session(owner="u1", key="s1"):
            pass
        self.assertEqual(pool.stats()["busy"], 0)
        await pool.close_all()

    async def test_acquire_timeout_when_pool_saturated(self) -> None:
        managers: list[_SlowCloseManager] = []

        def factory(owner: str, key: str) -> _SlowCloseManager:
            mgr = _SlowCloseManager(owner, key)
            managers.append(mgr)
            return mgr

        pool = RuntimePool(factory, max_per_owner=1, max_entries=8)
        hold = asyncio.Event()
        entered = asyncio.Event()

        async def holder() -> None:
            async with pool.session(owner="u1", key="s1"):
                entered.set()
                await hold.wait()

        task = asyncio.create_task(holder())
        await entered.wait()
        with self.assertRaises(HarnessTimeoutError):
            async with pool.session(owner="u1", key="s2", timeout=0.02):
                pass
        self.assertEqual(pool.stats()["waiting"], 0)
        self.assertEqual(pool.stats()["metrics"]["acquire_timeouts"], 1)
        hold.set()
        await task
        async with pool.session(owner="u1", key="s2", timeout=1.0):
            pass
        await pool.close_all()

    async def test_cancel_during_rebuild_does_not_leak_slot(self) -> None:
        managers: list[_SlowCloseManager] = []

        def factory(owner: str, key: str) -> _SlowCloseManager:
            mgr = _SlowCloseManager(owner, key)
            managers.append(mgr)
            return mgr

        pool = RuntimePool(factory, max_per_owner=4, max_entries=8)
        async with pool.session(owner="u1", key="s1", config_fp="fp-a"):
            pass
        self.assertEqual(len(managers), 1)

        async def rebuild() -> None:
            async with pool.session(owner="u1", key="s1", config_fp="fp-b"):
                pass

        task = asyncio.create_task(rebuild())
        await asyncio.sleep(0.05)  # 卡在 close 旧 manager（0.25s）
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        # 取消后槽位不得残留 busy；下一次请求能正常重建
        await asyncio.wait_for(
            self._acquire_once(pool, "u1", "s1", "fp-b"), timeout=2.0,
        )
        self.assertEqual(pool.stats()["busy"], 0)
        await pool.close_all()

    @staticmethod
    async def _acquire_once(pool: RuntimePool, owner: str, key: str, fp: str) -> None:
        async with pool.session(owner=owner, key=key, config_fp=fp):
            pass


class ChatCommunicationFaultTests(unittest.IsolatedAsyncioTestCase):

    async def test_drain_bounds_immediately_ready_events(self) -> None:
        from agent_harness import StepRequest, StepRunner, HarnessTurnFailedError

        class Burst:
            count = 0

            async def stream_events(self, *args, **kwargs):
                yield AgentEvent(type=EventType.TURN_FAILED, data={"error": "boom"})
                for _ in range(2000):
                    self.count += 1
                    yield AgentEvent(type=EventType.TEXT_DELTA)

        chat = Burst()
        with self.assertRaises(HarnessTurnFailedError):
            await StepRunner.run_chat(chat, StepRequest(prompt="hi"))
        self.assertGreater(chat.count, 0)
        self.assertLessEqual(chat.count, 256)

    async def test_step_close_timeout_preserves_completed_reply(self) -> None:
        from agent_harness import StepRequest, StepRunner

        class Chat:
            async def stream_events(self, *args, **kwargs):
                try:
                    yield AgentEvent(type=EventType.TURN_COMPLETED, data={"text": "ok"})
                finally:
                    await asyncio.sleep(5)

        async with asyncio.timeout(1):
            outcome = await StepRunner.run_chat(
                Chat(), StepRequest(prompt="hi"), close_timeout=0.03,
            )
        self.assertEqual(outcome.reply, "ok")

    async def test_close_timeout_evicts_lease(self) -> None:
        class Chat:
            async def stream_events(self, *args, **kwargs):
                try:
                    yield AgentEvent(type=EventType.TURN_COMPLETED, data={"text": "ok"})
                finally:
                    if block_stream:
                        await asyncio.sleep(5)

            async def __aexit__(self, *args):
                if not block_stream:
                    await asyncio.sleep(5)

        for block_stream in (True, False):
            runner, pool = _runner_for_chat(Chat())
            runner.close_timeout = 0.03
            async with asyncio.timeout(1):
                events = [ev async for ev in runner.stream(
                    owner="o", key="k", backend="codex", config={}, cwd=".",
                    request=TurnRequest(prompt="hi"),
                )]
            self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
            self.assertEqual(pool.stats()["entries"], 0)
            await pool.close_all()

    async def test_rapid_repeated_cancel_is_idempotent(self) -> None:
        script: dict[str, Any] = {"mode": "block"}
        runner, pool = _make_runner(script)
        seen: list[EventType] = []
        got_cancel = asyncio.Event()

        async def consume() -> None:
            try:
                async for ev in runner.stream(
                    owner="u1", key="k", backend="codex", config={},
                    cwd="/tmp/fault-cancel", request=TurnRequest(prompt="长任务", turn_id="fault-cancel-1"),
                ):
                    seen.append(ev.type)
            finally:
                got_cancel.set()

        task = asyncio.create_task(consume())
        for _ in range(50):
            if runner.active_turns():
                break
            await asyncio.sleep(0.005)
        results = [runner.cancel("fault-cancel-1", owner="u1") for _ in range(5)]
        self.assertTrue(results[0])
        await asyncio.wait_for(got_cancel.wait(), timeout=1.0)
        with self.assertRaises(HarnessCancelledError):
            await task
        cancelled_events = [e for e in seen if e is EventType.TURN_CANCELLED]
        self.assertEqual(len(cancelled_events), 1)
        info = runner.turn_events("fault-cancel-1", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "cancelled")
        # 结束后再取消必须返回 False，且不改变终态
        self.assertFalse(runner.cancel("fault-cancel-1", owner="u1"))
        await pool.close_all()

    async def test_cancel_after_completion_keeps_completed_journal(self) -> None:
        script: dict[str, Any] = {"mode": "ok"}
        runner, pool = _make_runner(script)
        events = [
            ev async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-late-cancel", request=TurnRequest(prompt="hi", turn_id="fault-late-1"),
            )
        ]
        self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
        self.assertFalse(runner.cancel("fault-late-1", owner="u1"))
        info = runner.turn_events("fault-late-1", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "completed")
        self.assertEqual(runner.metrics.snapshot()["turns_cancelled"], 0)
        await pool.close_all()

    async def test_all_events_share_request_turn_id(self) -> None:
        class ChatWithWeirdIds:
            thread_id = "tid-chat"

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield AgentEvent(
                    type=EventType.TEXT_DELTA, turn_id="", sequence=7,
                    backend="fake", data={"text": "hi"},
                )
                yield AgentEvent(
                    type=EventType.TURN_COMPLETED, turn_id="provider-id",
                    sequence=9, backend="fake",
                    data={"text": "hi", "status": "completed"},
                )

            async def __aexit__(self, *exc: Any) -> None:
                pass

        runner, pool = _runner_for_chat(ChatWithWeirdIds())
        events = [
            ev async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-turn-id",
                request=TurnRequest(prompt="hi", turn_id="req-turn-1"),
            )
        ]
        self.assertEqual([e.turn_id for e in events], ["req-turn-1"] * 3)
        self.assertEqual([e.sequence for e in events], [1, 2, 3])
        info = runner.turn_events("req-turn-1", owner="u1")
        assert info is not None
        self.assertEqual(
            [e["turn_id"] for e in info["events"]], ["req-turn-1"] * 3,
        )
        self.assertEqual([e["sequence"] for e in info["events"]], [1, 2, 3])
        await pool.close_all()

    async def test_delta_only_response_saved_to_checkpoint(self) -> None:
        class DeltaOnlyChat:
            thread_id = "tid-delta"

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield AgentEvent(
                    type=EventType.TEXT_DELTA, backend="fake",
                    data={"text": "hello"},
                )
                yield AgentEvent(
                    type=EventType.TURN_COMPLETED, backend="fake",
                    data={"text": "", "status": "completed"},
                )

            async def __aexit__(self, *exc: Any) -> None:
                pass

        checkpoints: list[dict[str, Any]] = []
        runner, pool = _runner_for_chat(DeltaOnlyChat(), checkpoints=checkpoints)
        events = [
            ev async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-delta-only",
                request=TurnRequest(prompt="hi", turn_id="delta-only-1"),
            )
        ]
        cp = next(e for e in events if e.type is EventType.SESSION_CHECKPOINTED)
        self.assertEqual(cp.data.get("reply"), "hello")
        terminal = events[-1]
        self.assertIs(terminal.type, EventType.TURN_COMPLETED)
        self.assertEqual(terminal.data.get("text"), "hello")
        info = runner.turn_events("delta-only-1", owner="u1")
        assert info is not None
        self.assertEqual(info["result"].get("reply"), "hello")
        self.assertIn("助手：hello", str(checkpoints[-1]["context"]))
        await pool.close_all()

    async def test_cancel_inside_completed_event(self) -> None:
        runner, pool = _make_runner({"mode": "ok"})
        cancel_results: list[bool] = []
        async for ev in runner.stream(
            owner="u1", key="k", backend="codex", config={},
            cwd="/tmp/fault-cancel-completed",
            request=TurnRequest(prompt="hi", turn_id="cancel-in-completed"),
        ):
            if ev.type is EventType.TURN_COMPLETED:
                cancel_results.append(
                    runner.cancel("cancel-in-completed", owner="u1")
                )
        self.assertEqual(cancel_results, [False])
        info = runner.turn_events("cancel-in-completed", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "completed")
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_completed"], 1)
        self.assertEqual(snap["turns_cancelled"], 0)
        await pool.close_all()

    async def test_close_immediately_after_cancelled_event(self) -> None:
        runner, pool = _make_runner({"mode": "block"})
        agen = runner.stream(
            owner="u1", key="k", backend="codex", config={},
            cwd="/tmp/fault-cancel-aclose",
            request=TurnRequest(prompt="长任务", turn_id="cancel-aclose-1"),
        )
        first = await agen.__anext__()
        self.assertIs(first.type, EventType.TEXT_DELTA)
        pending = asyncio.ensure_future(agen.__anext__())
        await asyncio.sleep(0.02)
        self.assertTrue(runner.cancel("cancel-aclose-1", owner="u1"))
        cancelled_ev = await asyncio.wait_for(pending, timeout=1.0)
        self.assertIs(cancelled_ev.type, EventType.TURN_CANCELLED)
        await agen.aclose()  # 不再请求下一个事件，直接关闭
        self.assertEqual(runner.metrics.snapshot()["turns_cancelled"], 1)
        info = runner.turn_events("cancel-aclose-1", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "cancelled")
        self.assertEqual(runner.active_turns(), [])
        await pool.close_all()

    async def test_duplicate_turn_id_rejected(self) -> None:
        runner, pool = _make_runner({"mode": "ok"})
        _ = [
            ev async for ev in runner.stream(
                owner="u1", key="k1", backend="codex", config={},
                cwd="/tmp/fault-dup",
                request=TurnRequest(prompt="hi", turn_id="dup-completed"),
            )
        ]
        with self.assertRaises(DuplicateTurnError):
            async for _ev in runner.stream(
                owner="u1", key="k2", backend="codex", config={},
                cwd="/tmp/fault-dup",
                request=TurnRequest(prompt="hi", turn_id="dup-completed"),
            ):
                pass
        # 原记录保持不变
        info = runner.turn_events("dup-completed", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "completed")
        await pool.close_all()

        # 活跃轮次使用同一 ID 同样拒绝
        runner2, pool2 = _make_runner({"mode": "block"})
        agen = runner2.stream(
            owner="u1", key="k", backend="codex", config={},
            cwd="/tmp/fault-dup-active",
            request=TurnRequest(prompt="长任务", turn_id="dup-active"),
        )
        await agen.__anext__()
        with self.assertRaises(DuplicateTurnError):
            async for _ev in runner2.stream(
                owner="u2", key="other", backend="codex", config={},
                cwd="/tmp/fault-dup-active",
                request=TurnRequest(prompt="hi", turn_id="dup-active"),
            ):
                pass
        self.assertTrue(runner2.cancel("dup-active", owner="u1"))
        await agen.aclose()
        await pool2.close_all()

    async def test_terminal_metrics_and_events_exactly_once(self) -> None:
        runner, pool = _make_runner({"mode": "ok"})
        events = [
            ev async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-terminal-once",
                request=TurnRequest(prompt="hi", turn_id="terminal-once-ok"),
            )
        ]
        self.assertEqual(
            len([e for e in events if e.type is EventType.TURN_COMPLETED]), 1,
        )
        info = runner.turn_events("terminal-once-ok", owner="u1")
        assert info is not None
        self.assertEqual(
            len([e for e in info["events"] if e["type"] == "turn.completed"]), 1,
        )
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_completed"], 1)
        self.assertEqual(snap["turns_failed"], 0)
        self.assertEqual(snap["turns_cancelled"], 0)
        await pool.close_all()

        # 失败：收到 turn.failed 后立即关闭，也必须只记一次失败
        runner2, pool2 = _make_runner({"mode": "crash"})
        seen_failed: list[EventType] = []
        agen = runner2.stream(
            owner="u1", key="k", backend="codex", config={},
            cwd="/tmp/fault-terminal-fail",
            request=TurnRequest(prompt="hi", turn_id="terminal-once-fail"),
        )
        async for ev in agen:
            seen_failed.append(ev.type)
            if ev.type is EventType.TURN_FAILED:
                break
        await agen.aclose()
        self.assertEqual(seen_failed.count(EventType.TURN_FAILED), 1)
        snap2 = runner2.metrics.snapshot()
        self.assertEqual(snap2["turns_failed"], 1)
        self.assertEqual(snap2["turns_cancelled"], 0)
        self.assertEqual(snap2["turns_completed"], 0)
        info2 = runner2.turn_events("terminal-once-fail", owner="u1")
        assert info2 is not None
        self.assertEqual(info2["status"], "failed")
        self.assertEqual(
            len([e for e in info2["events"] if e["type"] == "turn.failed"]), 1,
        )
        self.assertEqual(runner2.active_turns(), [])
        await pool2.close_all()

    async def test_failed_then_completed_keeps_single_failed_terminal(self) -> None:
        """底层先发 turn.failed 又发 turn.completed：终态必须唯一且不得进成功路径。"""

        class DoubleTerminalChat:
            thread_id = "tid-double"
            closed = 0

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(EventType.TEXT_DELTA, sequence=1, text="半截")
                yield _ev(
                    EventType.TURN_FAILED, sequence=2,
                    error="boom", error_type="RuntimeError",
                )
                yield _ev(
                    EventType.TURN_COMPLETED, sequence=3,
                    text="不该成功", status="completed",
                )

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        saved: list[dict[str, Any]] = []
        runner, pool = _runner_for_chat(DoubleTerminalChat(), checkpoints=saved)
        seen: list[EventType] = []
        with self.assertRaises(HarnessError):
            async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-double-terminal",
                request=TurnRequest(prompt="hi", turn_id="double-terminal"),
            ):
                seen.append(ev.type)

        # 失败终态之后不得再出现 checkpointed / completed
        self.assertNotIn(EventType.SESSION_CHECKPOINTED, seen)
        self.assertNotIn(EventType.TURN_COMPLETED, seen)
        self.assertEqual(seen.count(EventType.TURN_FAILED), 1)
        # 失败轮次不得 checkpoint 落盘
        self.assertEqual(saved, [])

        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_failed"], 1)
        self.assertEqual(snap["turns_completed"], 0)
        self.assertEqual(snap["turns_cancelled"], 0)

        info = runner.turn_events("double-terminal", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "failed")
        self.assertEqual(info["error"], "boom")
        self.assertEqual(
            [e["type"] for e in info["events"]],
            ["text.delta", "turn.failed"],
        )
        await pool.close_all()

    async def test_cancelled_terminal_stops_consuming_later_events(self) -> None:
        """底层发 turn.cancelled 后不再消费后续事件，终态唯一。"""

        class LateEventChat:
            thread_id = "tid-late"
            closed = 0

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(EventType.TURN_CANCELLED, sequence=1, reason="sdk")
                yield _ev(EventType.TEXT_DELTA, sequence=2, text="迟到的增量")

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        runner, pool = _runner_for_chat(LateEventChat())
        seen: list[EventType] = []
        with self.assertRaises(HarnessCancelledError):
            async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-late-after-cancel",
                request=TurnRequest(prompt="hi", turn_id="late-after-cancel"),
            ):
                seen.append(ev.type)

        self.assertEqual(seen, [EventType.TURN_CANCELLED])
        info = runner.turn_events("late-after-cancel", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "cancelled")
        self.assertEqual([e["type"] for e in info["events"]], ["turn.cancelled"])
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_cancelled"], 1)
        self.assertEqual(snap["turns_completed"], 0)
        await pool.close_all()

    # ---- 0.8.4：终态策略 / 异常分类 / 阶段化失败 / 指标守恒 ----------------

    async def test_completed_then_delta_is_ignored(self) -> None:
        """行为异常的 SDK 在 done 之后补发 delta：不得污染最终正文。"""

        class LateDeltaChat:
            thread_id = "tid-late-delta"
            closed = 0

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(EventType.TEXT_DELTA, sequence=1, text="hello")
                yield _ev(
                    EventType.TURN_COMPLETED, sequence=2,
                    text="", status="completed",
                )
                yield _ev(EventType.TEXT_DELTA, sequence=3, text="late")

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        saved: list[dict[str, Any]] = []
        runner, pool = _runner_for_chat(LateDeltaChat(), checkpoints=saved)
        events = [
            ev async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-late-delta",
                request=TurnRequest(prompt="hi", turn_id="late-delta"),
            )
        ]
        # done 之后的 delta 不得再对外产出
        self.assertEqual(
            [e.type for e in events],
            [EventType.TEXT_DELTA, EventType.SESSION_CHECKPOINTED,
             EventType.TURN_COMPLETED],
        )
        self.assertEqual(events[0].data["text"], "hello")
        self.assertEqual(events[1].data["reply"], "hello")
        info = runner.turn_events("late-delta", owner="u1")
        assert info is not None
        self.assertEqual(info["result"]["reply"], "hello")
        self.assertEqual(
            [e["type"] for e in info["events"]],
            ["text.delta", "session.checkpointed", "turn.completed"],
        )
        await pool.close_all()

    async def test_completed_then_completed_is_ignored(self) -> None:
        """重复成功终态：只认第一个，不得出现两条 turn.completed。"""

        class DoubleCompletedChat:
            thread_id = "tid-double-completed"
            closed = 0

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(
                    EventType.TURN_COMPLETED, sequence=1,
                    text="第一次", status="completed",
                )
                yield _ev(
                    EventType.TURN_COMPLETED, sequence=2,
                    text="第二次", status="completed",
                )

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        runner, pool = _runner_for_chat(DoubleCompletedChat())
        events = [
            ev async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-double-completed",
                request=TurnRequest(prompt="hi", turn_id="double-completed"),
            )
        ]
        self.assertEqual(
            [e.type for e in events],
            [EventType.SESSION_CHECKPOINTED, EventType.TURN_COMPLETED],
        )
        self.assertEqual(events[-1].data["text"], "第一次")
        info = runner.turn_events("double-completed", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "completed")
        self.assertEqual(info["result"]["reply"], "第一次")
        self.assertEqual(
            len([e for e in info["events"] if e["type"] == "turn.completed"]), 1,
        )
        await pool.close_all()

    async def test_completed_then_failed_obeys_terminal_policy(self) -> None:
        """先 completed 后 failed：首个终态生效，不得被降级成失败。"""

        class CompletedThenFailedChat:
            thread_id = "tid-completed-failed"
            closed = 0

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(
                    EventType.TURN_COMPLETED, sequence=1,
                    text="已完成", status="completed",
                )
                yield _ev(
                    EventType.TURN_FAILED, sequence=2,
                    error="迟到的失败", error_type="RuntimeError",
                )

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        runner, pool = _runner_for_chat(CompletedThenFailedChat())
        events = [
            ev async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-completed-failed",
                request=TurnRequest(prompt="hi", turn_id="completed-then-failed"),
            )
        ]
        self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
        info = runner.turn_events("completed-then-failed", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "completed")
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_completed"], 1)
        self.assertEqual(snap["turns_failed"], 0)
        await pool.close_all()

    async def test_preserve_timeout_error(self) -> None:
        """底层抛 TimeoutError：调用方必须拿到原始 TimeoutError。"""

        class TimeoutChat:
            thread_id = "tid-timeout"
            closed = 0

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(EventType.TEXT_DELTA, sequence=1, text="半截")
                raise TimeoutError("provider timeout")

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        runner, pool = _runner_for_chat(TimeoutChat())
        seen: list[EventType] = []
        with self.assertRaises(TimeoutError):
            async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-timeout",
                request=TurnRequest(prompt="hi", turn_id="preserve-timeout"),
            ):
                seen.append(ev.type)
        # 事件层仍要有失败终态
        self.assertEqual(seen[-1], EventType.TURN_FAILED)
        info = runner.turn_events("preserve-timeout", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "failed")
        self.assertEqual(runner.metrics.snapshot()["turns_failed"], 1)
        await pool.close_all()

    async def test_preserve_incomplete_turn_error(self) -> None:
        """底层没有终态：调用方必须拿到 HarnessIncompleteTurnError。"""

        class NoTerminalChat:
            thread_id = "tid-no-terminal"
            closed = 0

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(EventType.TEXT_DELTA, sequence=1, text="半截")

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        runner, pool = _runner_for_chat(NoTerminalChat())
        seen: list[EventType] = []
        with self.assertRaises(HarnessIncompleteTurnError):
            async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-incomplete",
                request=TurnRequest(prompt="hi", turn_id="preserve-incomplete"),
            ):
                seen.append(ev.type)
        self.assertEqual(seen[-1], EventType.TURN_FAILED)
        info = runner.turn_events("preserve-incomplete", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "failed")
        await pool.close_all()

    async def test_checkpoint_failure_emits_failed_with_phase(self) -> None:
        """checkpoint 写入失败：补发带 phase 的 turn.failed，保留原始异常。"""

        class OkChat:
            thread_id = "tid-ckpt-fail"
            closed = 0

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(EventType.TEXT_DELTA, sequence=1, text="hi")
                yield _ev(
                    EventType.TURN_COMPLETED, sequence=2,
                    text="hi", status="completed",
                )

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        class _FailingManager:
            async def resume_detailed(self, key: str, **kwargs: Any) -> Any:
                return SimpleNamespace(
                    chat=OkChat(), resumed=True, reason="ok",
                    previous_backend="", previous_session_id="", context="",
                    task_context={},
                )

            async def checkpoint(self, *args: Any, **kwargs: Any) -> Any:
                raise OSError("write failed")

            async def close_all(self) -> None:
                pass

        pool = RuntimePool(
            lambda owner, key: _FailingManager(), max_per_owner=1, max_entries=2,
        )
        runner = ConversationRunner(pool, handoff_chars=4000, sweep_idle=False)
        seen: list[AgentEvent] = []
        with self.assertRaises(OSError):
            async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-ckpt-fail",
                request=TurnRequest(prompt="hi", turn_id="ckpt-fail"),
            ):
                seen.append(ev)

        self.assertEqual(
            [e.type for e in seen],
            [EventType.TEXT_DELTA, EventType.TURN_FAILED],
        )
        self.assertNotIn(EventType.SESSION_CHECKPOINTED, [e.type for e in seen])
        failed = seen[-1]
        self.assertEqual(failed.data["phase"], ExecutionPhase.CHECKPOINT.value)
        self.assertEqual(failed.data["error_type"], "OSError")
        self.assertIn("write failed", failed.data["error"])
        info = runner.turn_events("ckpt-fail", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "failed")
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_failed"], 1)
        self.assertEqual(snap["turns_completed"], 0)
        self.assertEqual(snap["checkpoint_failures"], 1)
        await pool.close_all()

    async def test_interrupted_metrics(self) -> None:
        """消费方提前关闭：Journal 记 interrupted，指标也要有 turns_interrupted。"""
        runner, pool = _make_runner({"mode": "ok"})
        agen = runner.stream(
            owner="u1", key="k", backend="codex", config={},
            cwd="/tmp/fault-interrupted",
            request=TurnRequest(prompt="hi", turn_id="interrupted-metrics"),
        )
        async for ev in agen:
            if ev.type is EventType.TEXT_DELTA:
                await agen.aclose()
                break
        info = runner.turn_events("interrupted-metrics", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "interrupted")
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_interrupted"], 1)
        self.assertEqual(snap["turns_started"], 1)
        self.assertEqual(snap["turns_completed"], 0)
        self.assertEqual(snap["turns_failed"], 0)
        self.assertEqual(snap["turns_cancelled"], 0)
        self.assertEqual(runner.active_turns(), [])
        await pool.close_all()

    async def test_metrics_conservation(self) -> None:
        """turns_started == completed + failed + cancelled + interrupted + running。"""

        def check(runner: ConversationRunner) -> None:
            snap = runner.metrics.snapshot()
            total = (
                snap["turns_completed"] + snap["turns_failed"]
                + snap["turns_cancelled"] + snap["turns_interrupted"]
                + runner.stats()["turns_running"]
            )
            self.assertEqual(snap["turns_started"], total, snap)

        # 完成
        runner, pool = _make_runner({"mode": "ok"})
        _ = [
            ev async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-conserve-ok",
                request=TurnRequest(prompt="hi", turn_id="conserve-ok"),
            )
        ]
        check(runner)
        await pool.close_all()

        # 失败（0.8.4 起保留原始异常类型，不再统一包成 HarnessError）
        runner2, pool2 = _make_runner({"mode": "crash"})
        with self.assertRaises(RuntimeError):
            async for _ev2 in runner2.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-conserve-fail",
                request=TurnRequest(prompt="hi", turn_id="conserve-fail"),
            ):
                pass
        check(runner2)
        await pool2.close_all()

        # 中断
        runner3, pool3 = _make_runner({"mode": "ok"})
        agen = runner3.stream(
            owner="u1", key="k", backend="codex", config={},
            cwd="/tmp/fault-conserve-int",
            request=TurnRequest(prompt="hi", turn_id="conserve-int"),
        )
        async for ev in agen:
            if ev.type is EventType.TEXT_DELTA:
                await agen.aclose()
                break
        check(runner3)
        await pool3.close_all()

    async def test_session_exit_after_terminal(self) -> None:
        """终态后必须关闭会话（资源释放），且不影响已落定的终态。"""

        class TrackingChat:
            thread_id = "tid-exit"
            closed = 0

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(EventType.TEXT_DELTA, sequence=1, text="hi")
                yield _ev(
                    EventType.TURN_COMPLETED, sequence=2,
                    text="hi", status="completed",
                )

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        chat = TrackingChat()
        runner, pool = _runner_for_chat(chat)
        _ = [
            ev async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-session-exit",
                request=TurnRequest(prompt="hi", turn_id="session-exit"),
            )
        ]
        self.assertEqual(TrackingChat.closed, 1)
        self.assertEqual(runner.active_turns(), [])
        self.assertEqual(pool.stats(include_owners=False).get("busy", 0), 0)
        info = runner.turn_events("session-exit", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "completed")
        await pool.close_all()

    # ---- 0.9.0：终态策略统一（TerminalPolicy）-----------------------------

    async def test_failed_then_cancelled_exception_consistency(self) -> None:
        """已提交 failed、上游却抛取消：异常类型必须与 Journal 终态一致。"""

        class FailedThenCancelledChat:
            thread_id = "tid-f-then-c"
            closed = 0

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(EventType.TURN_FAILED, sequence=1, error="boom")
                yield _ev(EventType.TURN_CANCELLED, sequence=2, reason="sdk")

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        runner, pool = _runner_for_chat(FailedThenCancelledChat())
        runner.terminal_drain_grace = 0.5
        seen: list[EventType] = []
        with self.assertRaises(HarnessTurnFailedError) as ctx:
            async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-f-then-c",
                request=TurnRequest(prompt="hi", turn_id="failed-then-cancelled"),
            ):
                seen.append(ev.type)
        # 对外只交付首个终态
        self.assertEqual(seen, [EventType.TURN_FAILED])
        # 异常类型与 Journal 终态一致（都是 failed）
        info = runner.turn_events("failed-then-cancelled", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "failed")
        # 原始诊断信息通过异常链保留
        self.assertIsInstance(ctx.exception.__cause__, HarnessCancelledError)
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_failed"], 1)
        self.assertEqual(snap["turns_cancelled"], 0)
        await pool.close_all()

    async def test_cancelled_then_failed_exception_consistency(self) -> None:
        """已提交 cancelled、上游却抛失败：异常类型必须与 Journal 终态一致。"""

        class CancelledThenFailedChat:
            thread_id = "tid-c-then-f"
            closed = 0

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(EventType.TURN_CANCELLED, sequence=1, reason="sdk")
                yield _ev(EventType.TURN_FAILED, sequence=2, error="boom")

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        runner, pool = _runner_for_chat(CancelledThenFailedChat())
        runner.terminal_drain_grace = 0.5
        seen: list[EventType] = []
        with self.assertRaises(HarnessCancelledError) as ctx:
            async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-c-then-f",
                request=TurnRequest(prompt="hi", turn_id="cancelled-then-failed"),
            ):
                seen.append(ev.type)
        self.assertEqual(seen, [EventType.TURN_CANCELLED])
        info = runner.turn_events("cancelled-then-failed", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "cancelled")
        self.assertIsInstance(ctx.exception.__cause__, HarnessTurnFailedError)
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_cancelled"], 1)
        self.assertEqual(snap["turns_failed"], 0)
        await pool.close_all()

    async def test_terminal_policy_shared_by_runners(self) -> None:
        """两个 Runner 必须遵循同一套终态规则（防规则漂移）。"""
        from agent_harness import StepRequest, StepRunner

        class DoubleTerminalChat:
            thread_id = "tid-shared"
            closed = 0

            def __init__(self) -> None:
                self.stream_closed = False

            async def stream_events(self, prompt: str, **kwargs: Any):
                try:
                    yield _ev(EventType.TURN_FAILED, sequence=1, error="boom")
                    yield _ev(
                        EventType.TURN_COMPLETED, sequence=2,
                        text="late", status="completed",
                    )
                finally:
                    self.stream_closed = True

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        # ConversationRunner：失败终态，抛失败异常
        runner, pool = _runner_for_chat(DoubleTerminalChat())
        runner.terminal_drain_grace = 0.3
        with self.assertRaises(HarnessTurnFailedError):
            async for _ev1 in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-shared-conv",
                request=TurnRequest(prompt="hi", turn_id="shared-conv"),
            ):
                pass
        await pool.close_all()

        # StepRunner：同样判定为失败，不返回 outcome
        chat = DoubleTerminalChat()
        with self.assertRaises(HarnessTurnFailedError):
            await StepRunner.run_chat(
                chat, StepRequest(backend="codex", prompt="hi"), drain_timeout=0.3,
            )
        # 两者都在收尾时显式关闭了上游流
        self.assertTrue(chat.stream_closed)

    async def test_terminal_then_blocking_upstream_does_not_hang(self) -> None:
        """终态后上游阻塞：宽限超时后按已交付终态兜底，不得无限期挂住。"""

        class BlockingAfterTerminalChat:
            thread_id = "tid-block-after"
            closed = 0

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(
                    EventType.TURN_FAILED, sequence=1,
                    error="boom", error_type="RuntimeError",
                )
                await asyncio.sleep(3600)

            async def __aexit__(self, *exc: Any) -> None:
                type(self).closed += 1

        pool = RuntimePool(
            lambda owner, key: _BlockingManager(BlockingAfterTerminalChat()),
            max_per_owner=1, max_entries=2,
        )
        runner = ConversationRunner(
            pool, handoff_chars=4000, sweep_idle=False, terminal_drain_grace=0.05,
        )
        seen: list[EventType] = []
        with self.assertRaises(HarnessError):
            async for ev in runner.stream(
                owner="u1", key="k", backend="codex", config={},
                cwd="/tmp/fault-block-after",
                request=TurnRequest(prompt="hi", turn_id="block-after-terminal"),
            ):
                seen.append(ev.type)
        self.assertEqual(seen, [EventType.TURN_FAILED])
        info = runner.turn_events("block-after-terminal", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "failed")
        self.assertEqual(runner.metrics.snapshot()["turns_failed"], 1)
        await pool.close_all()

    async def test_consumer_closing_after_done_keeps_success(self) -> None:
        script: dict[str, Any] = {"mode": "ok"}
        runner, pool = _make_runner(script)
        agen = runner.stream(
            owner="u1", key="k", backend="codex", config={},
            cwd="/tmp/fault-close-done", request=TurnRequest(prompt="hi", turn_id="fault-close-1"),
        )
        seen: list[EventType] = []
        async for ev in agen:
            seen.append(ev.type)
            if ev.type is EventType.TURN_COMPLETED:
                break
        await agen.aclose()  # type: ignore[attr-defined]
        info = runner.turn_events("fault-close-1", owner="u1")
        assert info is not None
        self.assertEqual(info["status"], "completed")
        snap = runner.metrics.snapshot()
        self.assertEqual(snap["turns_completed"], 1)
        self.assertEqual(snap["turns_failed"], 0)
        await pool.close_all()


class DataConsistencyFaultTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_incremental_readers_get_disjoint_contiguous_sequences(self) -> None:
        journal = TurnJournal()
        journal.start("t1", owner="u1", key="k1")
        for seq in range(1, 7):
            journal.append(
                "t1", "u1", "k1", _ev(EventType.TEXT_DELTA, sequence=seq, text=str(seq)),
            )
        journal.finish("t1", "completed", result={"reply": "123456"})

        first = journal.get("t1", owner="u1", after_seq=0)
        assert first is not None
        self.assertEqual([e["sequence"] for e in first["events"]], [1, 2, 3, 4, 5, 6])
        self.assertFalse(first["reset_required"])

        reader_a = []
        cursor = 0
        for _ in range(3):
            part = journal.get("t1", owner="u1", after_seq=cursor)
            assert part is not None
            self.assertFalse(part["reset_required"])
            reader_a.extend(int(e["sequence"]) for e in part["events"])
            cursor = int(part["last_sequence"])
        self.assertEqual(reader_a, [1, 2, 3, 4, 5, 6])

        reader_b = journal.get("t1", owner="u1", after_seq=5)
        assert reader_b is not None
        self.assertEqual([e["sequence"] for e in reader_b["events"]], [6])
        self.assertEqual(reader_b["last_sequence"], 6)
        await asyncio.sleep(0)

    async def test_truncated_journal_requires_reset_for_stale_cursor(self) -> None:
        journal = TurnJournal(max_events_per_turn=10)
        journal.start("t1")
        for seq in range(1, 21):
            journal.append("t1", "", "", _ev(EventType.TEXT_DELTA, sequence=seq, text="x"))
        info = journal.get("t1", after_seq=0)
        assert info is not None
        self.assertTrue(info["truncated"])
        self.assertEqual(info["first_sequence"], 11)
        stale = journal.get("t1", after_seq=3)
        assert stale is not None
        self.assertTrue(stale["reset_required"])
        fresh = journal.get("t1", after_seq=11)
        assert fresh is not None
        self.assertFalse(fresh["reset_required"])

    def test_journal_concurrent_append_and_read_thread_safe(self) -> None:
        journal = TurnJournal(max_turns=16, max_events_per_turn=500)
        errors: list[BaseException] = []

        def writer(turn: str) -> None:
            try:
                journal.start(turn, owner="u", key="k")
                for seq in range(1, 51):
                    journal.append(
                        turn, "u", "k",
                        _ev(EventType.TEXT_DELTA, sequence=seq, text="x"),
                    )
                journal.finish(turn, "completed")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def reader() -> None:
            try:
                for _ in range(200):
                    for idx in range(4):
                        journal.get(f"turn-{idx}", after_seq=10)
                    journal.stats()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=writer, args=(f"turn-{i}",)) for i in range(4)
        ] + [threading.Thread(target=reader) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        self.assertEqual(errors, [])
        for i in range(4):
            info = journal.get(f"turn-{i}", after_seq=0)
            assert info is not None
            self.assertEqual(info["status"], "completed")
            self.assertEqual(len(info["events"]), 50)


class WorkflowFaultMatrixTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_mid_step_closes_upstream_stream(self) -> None:
        class BlockingChat:
            thread_id = "step-block"

            def __init__(self) -> None:
                self.stream_closed = 0
                self.started = asyncio.Event()

            async def stream_events(self, prompt: str, **kwargs: Any):
                try:
                    yield _ev(EventType.TEXT_DELTA, sequence=1, text="开始")
                    self.started.set()
                    await asyncio.sleep(3600)
                finally:
                    self.stream_closed += 1

        chat = BlockingChat()
        task = asyncio.create_task(
            StepRunner.run_chat(chat, StepRequest(prompt="workflow step")),
        )
        await asyncio.wait_for(chat.started.wait(), timeout=1.0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(chat.stream_closed, 1)

    async def test_step_timeout_is_forwarded_to_session_stream(self) -> None:
        seen_kwargs: dict[str, Any] = {}

        class CaptureChat:
            thread_id = "step-capture"

            async def stream_events(self, prompt: str, **kwargs: Any):
                seen_kwargs.update(kwargs)
                yield _ev(EventType.TURN_COMPLETED, text="ok", status="completed")

        outcome = await StepRunner.run_chat(
            CaptureChat(), StepRequest(prompt="hi", timeout=12.5),
        )
        self.assertEqual(outcome.reply, "ok")
        self.assertEqual(seen_kwargs.get("timeout"), 12.5)

    async def test_switch_backend_mid_workflow_uses_new_agent_and_model(self) -> None:
        class StepChat:
            def __init__(self, thread: str) -> None:
                self.thread_id = thread
                self.prompts: list[str] = []

            async def stream_events(self, prompt: str, **kwargs: Any):
                self.prompts.append(prompt)
                yield _ev(EventType.TEXT_DELTA, text="ok")
                yield _ev(EventType.TURN_COMPLETED, text="ok", status="completed")

        class Agent:
            def __init__(self, thread: str) -> None:
                self.chat = StepChat(thread)
                self.session_kwargs: dict[str, Any] = {}

            def session(self, **kwargs: Any):
                self.session_kwargs = dict(kwargs)

                class _Ctx:
                    def __init__(self_inner, chat: StepChat) -> None:
                        self_inner.chat = chat

                    async def __aenter__(self_inner) -> StepChat:
                        return self_inner.chat

                    async def __aexit__(self_inner, *exc: Any) -> None:
                        return None

                return _Ctx(self.chat)

        class Scope:
            def __init__(self) -> None:
                self.agents = {"codex": Agent("cx-1"), "dsh": Agent("dsh-1")}
                self.calls: list[tuple[str, dict[str, Any] | None]] = []

            async def get(self, backend: str, config: dict[str, Any] | None = None):
                self.calls.append((backend, config))
                return self.agents[backend]

        scope = Scope()
        runner = StepRunner(scope)  # type: ignore[arg-type]
        first = await runner.run(
            StepRequest(prompt="第一步", backend="codex", model="gpt-5", cwd="/tmp/w1"),
            config={"model": "gpt-5"},
        )
        # 中途切换基座 + 换模型：不能沿用旧线程 / 旧会话
        second = await runner.run(
            StepRequest(
                prompt="第二步", backend="dsh", model="dsh-chat",
                cwd="/tmp/w2", thread_id="",
            ),
            config={"model": "dsh-chat"},
        )
        self.assertEqual(first.reply, "ok")
        self.assertEqual(second.reply, "ok")
        self.assertEqual(scope.calls, [("codex", {"model": "gpt-5"}), ("dsh", {"model": "dsh-chat"})])
        self.assertEqual(scope.agents["codex"].session_kwargs.get("thread_id"), None)
        self.assertEqual(scope.agents["dsh"].session_kwargs.get("thread_id"), None)
        self.assertEqual(scope.agents["dsh"].session_kwargs.get("model"), "dsh-chat")

    async def test_retry_with_fresh_thread_after_native_failure(self) -> None:
        class FailOnceChat:
            thread_id = "fail-th"

            def __init__(self, fail: bool) -> None:
                self.fail = fail
                self.prompts: list[str] = []

            async def stream_events(self, prompt: str, **kwargs: Any):
                self.prompts.append(prompt)
                yield _ev(EventType.TEXT_DELTA, text="半截")
                if self.fail:
                    raise RuntimeError("native thread broken")
                yield _ev(EventType.TURN_COMPLETED, text="重试完成", status="completed")

        failed = FailOnceChat(True)
        with self.assertRaises(RuntimeError):
            await StepRunner.run_chat(
                failed, StepRequest(prompt="重试", thread_id="old-thread"),
            )
        # 重试时调用方丢弃不可恢复的旧线程（thread_id=""），换新会话即可成功
        retried = FailOnceChat(False)
        outcome = await StepRunner.run_chat(
            retried, StepRequest(prompt="重试", thread_id=""),
        )
        self.assertEqual(outcome.reply, "重试完成")
        self.assertEqual(outcome.status, "completed")

    async def test_success_without_artifacts_is_reported_as_completed_step(self) -> None:
        # StepRunner 只负责执行契约；「声明了产物却一个文件没产出」由平台侧
        # 产物守卫（_persist_success）判定失败。这里验证空回复 + completed
        # 不会被 StepRunner 误判为异常，平台才能拿到结果做产物校验。
        class EmptyChat:
            thread_id = "empty"

            async def stream_events(self, prompt: str, **kwargs: Any):
                yield _ev(EventType.TURN_COMPLETED, text="", status="completed")

        outcome = await StepRunner.run_chat(EmptyChat(), StepRequest(prompt="生成文件"))
        self.assertEqual(outcome.status, "completed")
        self.assertEqual(outcome.reply, "")
        self.assertEqual(outcome.tool_events, [])


if __name__ == "__main__":
    unittest.main()
