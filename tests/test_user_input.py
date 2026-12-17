"""用户输入桥（1.1.0）：提问 / 权限申请的归一化与 ConversationRunner 集成。"""

from __future__ import annotations

import asyncio
import threading
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

from agent_harness import (
    AgentEvent,
    ConversationRunner,
    EventType,
    HarnessCancelledError,
    RuntimePool,
    TurnRequest,
)
from agent_harness.user_input import (
    UserInputBridge,
    UserInputRouter,
    codex_approval_payload,
    codex_decision,
    codex_question_payload,
    codex_question_response,
    dsh_approval_payload,
    dsh_approval_response,
    dsh_question_payload,
    dsh_question_response,
)


def _ev(etype: EventType, **data: Any) -> AgentEvent:
    return AgentEvent(type=etype, backend="fake", data=data)


class PayloadHelperTests(unittest.TestCase):
    def test_codex_command_approval_payload_and_decision(self) -> None:
        payload = codex_approval_payload(
            "item/commandExecution/requestApproval",
            {"command": "rm -rf build", "reason": "清理构建产物"},
        )
        self.assertEqual(payload["kind"], "approval")
        self.assertIn("rm -rf build", payload["detail"])
        self.assertIn("清理构建产物", payload["detail"])
        self.assertTrue(payload["allow_session"])
        self.assertEqual(codex_decision({"approved": True}), {"decision": "accept"})
        self.assertEqual(
            codex_decision({"approved": True, "answer": "session"}),
            {"decision": "acceptForSession"},
        )
        self.assertEqual(codex_decision({"approved": False}), {"decision": "decline"})
        self.assertEqual(codex_decision(None), {"decision": "cancel"})

    def test_codex_question_payload_and_response(self) -> None:
        payload = codex_question_payload(
            {
                "questions": [
                    {
                        "id": "q1",
                        "header": "方案选择",
                        "question": "用哪个框架？",
                        "isOther": True,
                        "options": [
                            {"label": "Django", "description": "后端"},
                            {"label": "FastAPI", "description": "轻量"},
                        ],
                    }
                ]
            }
        )
        self.assertEqual(payload["kind"], "question")
        self.assertEqual(payload["question"], "用哪个框架？")
        self.assertEqual(payload["detail"], "方案选择")
        self.assertEqual(len(payload["questions"]), 1)
        q = payload["questions"][0]
        self.assertEqual([o["label"] for o in q["options"]], ["Django", "FastAPI"])
        self.assertTrue(q["isOther"])

        out = codex_question_response(
            payload,
            {"answers": [{"id": "q1", "selected": ["Django"], "custom": "加 Redis"}]},
        )
        self.assertEqual(
            out, {"answers": {"q1": {"answers": ["Django", "加 Redis"]}}},
        )
        # 未回答 / 中止：每个问题仍有条目（空答案）
        self.assertEqual(
            codex_question_response(payload, None),
            {"answers": {"q1": {"answers": []}}},
        )

    def test_approval_conversion_rejects_non_bool_values(self) -> None:
        """1.1.1：非布尔 approved（尤其字符串 "false"）绝不能被当成允许。"""
        for bad in ("false", "true", "0", "1", 1, 0, [], ["allow"], {"ok": True}):
            self.assertEqual(
                codex_decision({"approved": bad}), {"decision": "decline"},
                f"codex_decision({bad!r}) 应拒绝",
            )
            self.assertEqual(
                dsh_approval_response({"approved": bad}), {"outcome": "rejected"},
                f"dsh_approval_response({bad!r}) 应拒绝",
            )
        # 合法的 None + 文本回答仍按原语义处理
        self.assertEqual(
            dsh_approval_response({"approved": None, "answer": "allow"}),
            {"outcome": "allowed-once"},
        )
        self.assertEqual(
            codex_decision({"approved": None, "answer": "同意"}),
            {"decision": "accept"},
        )

    def test_dsh_question_and_approval_helpers(self) -> None:
        questions = [
            {
                "id": "q1",
                "question": "确认继续？",
                "options": [{"label": "继续"}, {"label": "停止"}],
            }
        ]
        payload = dsh_question_payload(
            {"request_id": "r1", "questions": questions},
        )
        self.assertEqual(payload["kind"], "question")
        self.assertEqual(payload["questions"][0]["id"], "q1")
        # 中止 → dsh 原生驳回回执
        self.assertEqual(dsh_question_response(payload, None), {"cancelled": True})
        answered = dsh_question_response(
            payload,
            {"answers": [{"id": "q1", "selected": ["继续"], "custom": ""}]},
        )
        self.assertEqual(
            answered,
            {"answers": [{"id": "q1", "selected": ["继续"]}]},
        )

        approval = dsh_approval_payload(
            {"sessionId": "s1", "toolName": "bash", "reason": "执行命令"},
        )
        self.assertEqual(approval["kind"], "approval")
        self.assertIn("bash", approval["question"])
        self.assertEqual(
            dsh_approval_response({"approved": True}), {"outcome": "allowed-once"},
        )
        self.assertEqual(
            dsh_approval_response({"approved": False}), {"outcome": "rejected"},
        )
        self.assertEqual(dsh_approval_response(None), {"outcome": "cancelled"})


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_router_codex_approach(self) -> None:
        loop = asyncio.get_running_loop()
        bridge = UserInputBridge(loop, "t1")
        router = UserInputRouter()
        router.set_bridge(bridge)
        result_box: dict[str, Any] = {}

        def sdk_thread() -> None:
            result_box["decision"] = router(
                "item/commandExecution/requestApproval",
                {"command": "ls"},
            )

        thread = threading.Thread(target=sdk_thread)
        thread.start()
        item = await asyncio.wait_for(bridge.next_event(), timeout=2)
        self.assertEqual(item["op"], "request")
        rid = item["data"]["request_id"]
        self.assertTrue(router.has_bridge())
        self.assertTrue(
            bridge.answer(rid, approved=True),
        )
        resolved = await asyncio.wait_for(bridge.next_event(), timeout=2)
        self.assertEqual(resolved["op"], "resolved")
        self.assertTrue(resolved["data"]["approved"])
        await asyncio.to_thread(thread.join, 2)
        self.assertEqual(result_box["decision"], {"decision": "accept"})
        # 重复回答无效
        self.assertFalse(bridge.answer(rid, approved=False))

    async def test_answer_rejects_non_bool_approved(self) -> None:
        loop = asyncio.get_running_loop()
        bridge = UserInputBridge(loop, "t3")
        request_task = asyncio.create_task(
            asyncio.to_thread(bridge.request, {"kind": "approval", "question": "?"}),
        )
        item = await asyncio.wait_for(bridge.next_event(), timeout=2)
        rid = item["data"]["request_id"]
        with self.assertRaises(ValueError):
            bridge.answer(rid, approved="false")
        # 非法参数不消耗请求，仍可正常回答
        self.assertTrue(bridge.has_pending())
        self.assertTrue(bridge.answer(rid, approved=True))
        resolved = await asyncio.wait_for(bridge.next_event(), timeout=2)
        self.assertEqual(resolved["op"], "resolved")
        self.assertTrue(resolved["data"]["approved"])
        result = await asyncio.wait_for(request_task, timeout=2)
        self.assertTrue(result["approved"])

    async def test_router_dsh_question_and_fail_closed_without_bridge(self) -> None:
        loop = asyncio.get_running_loop()
        router = UserInputRouter()
        # 无桥 → fail-closed：审批拒绝 / 提问驳回
        self.assertEqual(
            router.dsh_approval_handler({"toolName": "bash"}),
            {"outcome": "cancelled"},
        )
        self.assertEqual(
            router.dsh_question_handler({"questions": [{"id": "q", "question": "?"}]}),
            {"cancelled": True},
        )

        bridge = UserInputBridge(loop, "t2")
        router.set_bridge(bridge)
        box: dict[str, Any] = {}

        def sdk_thread() -> None:
            box["answer"] = router.dsh_question_handler(
                {
                    "request_id": "r1",
                    "questions": [{"id": "q1", "question": "继续吗？"}],
                }
            )

        thread = threading.Thread(target=sdk_thread)
        thread.start()
        item = await asyncio.wait_for(bridge.next_event(), timeout=2)
        self.assertEqual(item["data"]["kind"], "question")
        self.assertTrue(
            bridge.answer(
                item["data"]["request_id"],
                answers=[{"id": "q1", "selected": [], "custom": "继续"}],
            )
        )
        await asyncio.to_thread(thread.join, 2)
        self.assertEqual(
            box["answer"],
            {"answers": [{"id": "q1", "selected": [], "custom": "继续"}]},
        )


class _UiChat:
    """假会话：在独立线程里同步调用用户输入处理器（模拟 SDK 的阻塞回调）。"""

    thread_id = "th-ui"

    def __init__(self, handler: Any, loop: asyncio.AbstractEventLoop) -> None:
        self.handler = handler
        self.loop = loop
        self.future: asyncio.Future[Any] | None = None
        self.prompts: list[str] = []

    async def apply_skills(self, roots: list[str]) -> dict[str, Any]:
        return {"supported": True, "visible": [], "missing": []}

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def stream_events(self, prompt: str, **kwargs: Any):
        self.prompts.append(prompt)
        if self.handler is None:
            yield _ev(EventType.TURN_COMPLETED, text="完成")
            return
        self.future = self.loop.run_in_executor(
            None, self.handler,
            "item/commandExecution/requestApproval",
            {"command": "rm -rf build", "reason": "清理旧产物"},
        )
        yield _ev(EventType.TEXT_DELTA, text="需要先确认：")
        decision = await self.future
        self.decision = decision
        if decision.get("decision") in ("accept", "acceptForSession"):
            yield _ev(EventType.TEXT_DELTA, text="已执行清理")
        yield _ev(EventType.TURN_COMPLETED, text="完成")


class _BlockingCleanupChat(_UiChat):
    """模拟 SDK 清理必须等审批线程退出：取消后会卡在等待审批结果上。"""

    async def stream_events(self, prompt: str, **kwargs: Any):
        self.prompts.append(prompt)
        if self.handler is None:
            yield _ev(EventType.TURN_COMPLETED, text="完成")
            return
        self.future = self.loop.run_in_executor(
            None, self.handler,
            "item/commandExecution/requestApproval",
            {"command": "rm -rf build"},
        )
        try:
            yield _ev(EventType.TEXT_DELTA, text="等待审批")
            decision = await asyncio.shield(self.future)
            self.decision = decision
            yield _ev(EventType.TURN_COMPLETED, text="完成")
        finally:
            await asyncio.shield(self.future)


class _UiManager:
    def __init__(
        self, loop: asyncio.AbstractEventLoop, *, blocking_cleanup: bool = False,
    ) -> None:
        self.loop = loop
        self.blocking_cleanup = blocking_cleanup
        self.chat: _UiChat | None = None
        self.resume_kwargs: dict[str, Any] = {}
        self.all_resume_kwargs: list[dict[str, Any]] = []
        self.checkpoints = 0
        self.router = UserInputRouter()

    def user_input_router(self) -> UserInputRouter:
        """模拟 SessionManager：跨轮次返回同一个稳定 Router。"""
        return self.router

    async def resume_detailed(self, key: str, **kwargs: Any) -> Any:
        self.resume_kwargs = dict(kwargs)
        self.all_resume_kwargs.append(dict(kwargs))
        chat_cls = _BlockingCleanupChat if self.blocking_cleanup else _UiChat
        self.chat = chat_cls(kwargs.get("user_input_handler"), self.loop)
        return SimpleNamespace(
            chat=self.chat, resumed=False, reason="no_state",
            previous_backend="", previous_session_id="",
            context="", task_context={},
        )

    async def checkpoint(self, key: str, chat: Any, **kwargs: Any) -> Any:
        self.checkpoints += 1
        return SimpleNamespace(session_id="s-ui")

    async def close_all(self) -> None:
        return None


class UserInputRunnerTests(unittest.IsolatedAsyncioTestCase):
    def _make(self, *, blocking_cleanup: bool = False) -> tuple[ConversationRunner, _UiManager]:
        loop = asyncio.get_running_loop()
        manager = _UiManager(loop, blocking_cleanup=blocking_cleanup)
        pool = RuntimePool(lambda owner, key: manager, max_per_owner=4, max_entries=8)
        runner = ConversationRunner(pool, handoff_chars=0, sweep_idle=False)
        return runner, manager

    async def test_answer_unblocks_stream_and_emits_events(self) -> None:
        runner, manager = self._make()
        turn_id = "turn-ui-accept-1"
        seen: list[AgentEvent] = []
        async for ev in runner.stream(
            owner="u1", key="sess-ui", backend="codex",
            config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
            request=TurnRequest(
                prompt="清理构建", turn_id=turn_id, allow_user_input=True,
            ),
        ):
            seen.append(ev)
            if ev.type is EventType.USER_INPUT_REQUEST:
                self.assertEqual(ev.data["kind"], "approval")
                self.assertIn("rm -rf build", ev.data["detail"])
                self.assertTrue(runner.has_pending_user_input(turn_id))
                # 归属不符 / 未知请求 → 拒绝
                self.assertFalse(runner.answer_user_input(
                    turn_id, ev.data["request_id"], approved=True, owner="other",
                ))
                self.assertFalse(runner.answer_user_input(
                    turn_id, "no-such-request", approved=True, owner="u1",
                ))
                self.assertTrue(runner.answer_user_input(
                    turn_id, ev.data["request_id"], approved=True, owner="u1",
                ))
        types = [e.type for e in seen]
        self.assertEqual(types[0], EventType.USER_INPUT_REQUEST)
        self.assertEqual(types[1], EventType.USER_INPUT_RESOLVED)
        self.assertIn(EventType.TEXT_DELTA, types)
        self.assertEqual(types[-2:], [EventType.SESSION_CHECKPOINTED, EventType.TURN_COMPLETED])
        self.assertTrue(seen[1].data["approved"])
        self.assertEqual(seen[1].data["request_id"], seen[0].data["request_id"])
        # 序号连续
        self.assertEqual([e.sequence for e in seen], list(range(1, len(seen) + 1)))
        assert manager.chat is not None
        self.assertEqual(manager.chat.decision, {"decision": "accept"})
        self.assertIn("user_input_handler", manager.resume_kwargs)
        self.assertFalse(runner.has_pending_user_input(turn_id))
        # 轮次结束后再回答 → False
        self.assertFalse(runner.answer_user_input(
            turn_id, seen[0].data["request_id"], approved=True, owner="u1",
        ))

    async def test_cancel_while_waiting_for_user_aborts_bridge(self) -> None:
        runner, manager = self._make()
        turn_id = "turn-ui-cancel-1"
        seen: list[AgentEvent] = []
        with self.assertRaises(HarnessCancelledError):
            async for ev in runner.stream(
                owner="u1", key="sess-ui", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(
                    prompt="清理构建", turn_id=turn_id, allow_user_input=True,
                ),
            ):
                seen.append(ev)
                if ev.type is EventType.USER_INPUT_REQUEST:
                    self.assertTrue(runner.cancel(turn_id))
        self.assertEqual(seen[-1].type, EventType.TURN_CANCELLED)
        assert manager.chat is not None and manager.chat.future is not None
        decision = await asyncio.wait_for(manager.chat.future, timeout=2)
        # 中止 → codex handler 返回 cancel（不继续越权动作）
        self.assertEqual(decision, {"decision": "cancel"})
        # 轮次结束后 Router 已解除本轮 Bridge（Router 本身归 SessionManager 持有）
        self.assertFalse(manager.router.has_bridge())
        self.assertFalse(runner.has_pending_user_input(turn_id))

    async def test_answer_after_cancel_rejected(self) -> None:
        """1.1.3 P0：取消轮次后迟到的审批回答必须被拒绝（SDK 不能收到 allow）。"""
        runner, manager = self._make()
        turn_id = "turn-ui-late-answer"
        seen: list[AgentEvent] = []
        late_ok = True
        with self.assertRaises(HarnessCancelledError):
            async for ev in runner.stream(
                owner="u1", key="sess-late", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(
                    prompt="清理构建", turn_id=turn_id, allow_user_input=True,
                ),
            ):
                seen.append(ev)
                if ev.type is EventType.USER_INPUT_REQUEST:
                    self.assertTrue(runner.cancel(turn_id))
                    late_ok = runner.answer_user_input(
                        turn_id, ev.data["request_id"], approved=True, owner="u1",
                    )
        self.assertFalse(late_ok, "取消后的迟到回答不应被接受")
        self.assertEqual(seen[-1].type, EventType.TURN_CANCELLED)
        assert manager.chat is not None and manager.chat.future is not None
        self.assertEqual(
            await asyncio.wait_for(manager.chat.future, timeout=2),
            {"decision": "cancel"},
        )

    async def test_cancel_from_other_thread_rejects_late_answer(self) -> None:
        """1.1.3 P0：从其他线程调用 cancel 后，主线程迟到的回答同样被拒绝。"""
        runner, manager = self._make()
        turn_id = "turn-ui-cross-thread-cancel"
        seen: list[AgentEvent] = []
        with self.assertRaises(HarnessCancelledError):
            async for ev in runner.stream(
                owner="u1", key="sess-xthread", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(
                    prompt="清理构建", turn_id=turn_id, allow_user_input=True,
                ),
            ):
                seen.append(ev)
                if ev.type is EventType.USER_INPUT_REQUEST:
                    self.assertTrue(
                        await asyncio.to_thread(runner.cancel, turn_id)
                    )
                    # 事件循环可能还没处理 call_soon_threadsafe，但桥已同步中止
                    self.assertFalse(runner.answer_user_input(
                        turn_id, ev.data["request_id"], approved=True, owner="u1",
                    ))
        self.assertEqual(seen[-1].type, EventType.TURN_CANCELLED)

    async def test_cancel_aborts_bridge_immediately(self) -> None:
        """1.1.3 P0：cancel 返回前输入桥即已中止、挂起请求立即被唤醒。"""
        runner, manager = self._make()
        turn_id = "turn-ui-cancel-bridge"
        seen: list[AgentEvent] = []
        with self.assertRaises(HarnessCancelledError):
            async for ev in runner.stream(
                owner="u1", key="sess-cancel-bridge", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(
                    prompt="清理构建", turn_id=turn_id, allow_user_input=True,
                ),
            ):
                seen.append(ev)
                if ev.type is EventType.USER_INPUT_REQUEST:
                    bridge = runner._ui_by_turn.get(turn_id)
                    self.assertIsNotNone(bridge)
                    assert bridge is not None
                    self.assertFalse(bridge.aborted)
                    self.assertTrue(bridge.has_pending())
                    self.assertTrue(runner.cancel(turn_id))
                    # 无需等事件循环：桥同步中止、挂起请求已结束
                    self.assertTrue(bridge.aborted)
                    self.assertFalse(bridge.has_pending())
                    self.assertFalse(bridge.answer(
                        ev.data["request_id"], approved=True,
                    ))
        self.assertEqual(seen[-1].type, EventType.TURN_CANCELLED)
        assert manager.chat is not None and manager.chat.future is not None
        self.assertEqual(
            await asyncio.wait_for(manager.chat.future, timeout=2),
            {"decision": "cancel"},
        )

    async def test_cancel_while_sdk_cleanup_waits_approval_no_deadlock(self) -> None:
        """1.1.1：SDK 清理要等审批线程退出时，取消不能形成循环等待。"""
        runner, manager = self._make(blocking_cleanup=True)
        turn_id = "turn-ui-cancel-deadlock-1"
        seen: list[AgentEvent] = []

        async def consume() -> None:
            async for ev in runner.stream(
                owner="u1", key="sess-deadlock", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(
                    prompt="清理构建", turn_id=turn_id, allow_user_input=True,
                ),
            ):
                seen.append(ev)
                if ev.type is EventType.USER_INPUT_REQUEST:
                    self.assertTrue(runner.cancel(turn_id))

        with self.assertRaises(HarnessCancelledError):
            await asyncio.wait_for(consume(), timeout=3)
        self.assertEqual(seen[-1].type, EventType.TURN_CANCELLED)
        self.assertFalse(runner.has_pending_user_input(turn_id))
        assert manager.chat is not None and manager.chat.future is not None
        self.assertEqual(
            await asyncio.wait_for(manager.chat.future, timeout=2),
            {"decision": "cancel"},
        )

    async def test_queued_same_session_turn_does_not_steal_bridge(self) -> None:
        """1.1.1：同会话排队的下一轮不得抢走正在执行轮次的审批路由。"""
        runner, manager = self._make()
        tid_a, tid_b = "turn-ui-serial-a", "turn-ui-serial-b"
        seen_a: list[AgentEvent] = []
        seen_b: list[AgentEvent] = []
        a_got_request = asyncio.Event()

        async def run_a() -> None:
            async for ev in runner.stream(
                owner="u1", key="sess-serial", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(
                    prompt="A", turn_id=tid_a, allow_user_input=True,
                ),
            ):
                seen_a.append(ev)
                if ev.type is EventType.USER_INPUT_REQUEST:
                    a_got_request.set()

        async def run_b() -> None:
            async for ev in runner.stream(
                owner="u1", key="sess-serial", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(
                    prompt="B", turn_id=tid_b, allow_user_input=True,
                ),
            ):
                seen_b.append(ev)
                if ev.type is EventType.USER_INPUT_REQUEST:
                    runner.answer_user_input(
                        tid_b, ev.data["request_id"], approved=True, owner="u1",
                    )

        task_a = asyncio.create_task(run_a())
        await asyncio.wait_for(a_got_request.wait(), timeout=3)
        self.assertTrue(runner.has_pending_user_input(tid_a))
        # B 同会话排队：等待租约期间绝不能覆盖 A 的输入桥
        task_b = asyncio.create_task(run_b())
        await asyncio.sleep(0.05)
        self.assertTrue(runner.has_pending_user_input(tid_a))
        self.assertFalse(runner.has_pending_user_input(tid_b))
        self.assertEqual(seen_b, [])
        req_a = next(e for e in seen_a if e.type is EventType.USER_INPUT_REQUEST)
        self.assertTrue(runner.answer_user_input(
            tid_a, req_a.data["request_id"], approved=True, owner="u1",
        ))
        await asyncio.wait_for(task_a, timeout=5)
        await asyncio.wait_for(task_b, timeout=5)
        self.assertIn(EventType.USER_INPUT_REQUEST, [e.type for e in seen_b])
        self.assertEqual(seen_a[-1].type, EventType.TURN_COMPLETED)
        self.assertEqual(seen_b[-1].type, EventType.TURN_COMPLETED)
        # 两轮复用同一个 Router（归 manager 所有），轮次间 Bridge 已解除
        self.assertFalse(manager.router.has_bridge())
        self.assertEqual(
            [kw.get("user_input_handler") for kw in manager.all_resume_kwargs],
            [manager.router, manager.router],
        )

    async def test_cancel_queued_turn_does_not_affect_active_approval(self) -> None:
        runner, _manager = self._make()
        tid_a, tid_b = "turn-ui-queue-a", "turn-ui-queue-b"
        seen_a: list[AgentEvent] = []
        a_got_request = asyncio.Event()

        async def run_a() -> None:
            async for ev in runner.stream(
                owner="u1", key="sess-queue", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(
                    prompt="A", turn_id=tid_a, allow_user_input=True,
                ),
            ):
                seen_a.append(ev)
                if ev.type is EventType.USER_INPUT_REQUEST:
                    a_got_request.set()

        async def run_b() -> None:
            async for _ in runner.stream(
                owner="u1", key="sess-queue", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(
                    prompt="B", turn_id=tid_b, allow_user_input=True,
                ),
            ):
                pass

        task_a = asyncio.create_task(run_a())
        await asyncio.wait_for(a_got_request.wait(), timeout=3)
        task_b = asyncio.create_task(run_b())
        await asyncio.sleep(0.05)
        self.assertTrue(runner.cancel(tid_b))
        with self.assertRaises(HarnessCancelledError):
            await asyncio.wait_for(task_b, timeout=3)
        # A 的审批仍在等待，且可正常回答完成
        self.assertTrue(runner.has_pending_user_input(tid_a))
        req_a = next(e for e in seen_a if e.type is EventType.USER_INPUT_REQUEST)
        self.assertTrue(runner.answer_user_input(
            tid_a, req_a.data["request_id"], approved=True, owner="u1",
        ))
        await asyncio.wait_for(task_a, timeout=5)
        self.assertEqual(seen_a[-1].type, EventType.TURN_COMPLETED)

    async def test_disabled_by_default_passes_no_handler(self) -> None:
        runner, manager = self._make()
        events = [
            ev async for ev in runner.stream(
                owner="u1", key="sess-ui", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(prompt="普通对话", turn_id="turn-ui-off-1"),
            )
        ]
        # 1.1.2：不允许交互时显式下发 None（关闭运行时上可能残留的处理器），
        # 而不是不传 key（不传 = 未指定 = 保持原配置）。
        self.assertIn("user_input_handler", manager.resume_kwargs)
        self.assertIsNone(manager.resume_kwargs["user_input_handler"])
        self.assertFalse(any(
            e.type in (EventType.USER_INPUT_REQUEST, EventType.USER_INPUT_RESOLVED)
            for e in events
        ))

    async def test_toggle_enabled_disabled_enabled(self) -> None:
        """1.1.2：交互开关 True→False→True 的处理器下发矩阵。"""
        runner, manager = self._make()
        for i, allow in enumerate((True, False, True)):
            async for ev in runner.stream(
                owner="u1", key="sess-toggle", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(
                    prompt=f"t{i}", turn_id=f"turn-ui-toggle-{i}",
                    allow_user_input=allow,
                ),
            ):
                if ev.type is EventType.USER_INPUT_REQUEST:
                    self.assertTrue(runner.answer_user_input(
                        f"turn-ui-toggle-{i}", ev.data["request_id"],
                        approved=True, owner="u1",
                    ))
        got = [kw.get("user_input_handler") for kw in manager.all_resume_kwargs]
        self.assertEqual(got, [manager.router, None, manager.router])

    async def test_disabled_then_enabled(self) -> None:
        runner, manager = self._make()
        for i, allow in enumerate((False, True)):
            async for ev in runner.stream(
                owner="u1", key="sess-enable", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(
                    prompt=f"t{i}", turn_id=f"turn-ui-enable-{i}",
                    allow_user_input=allow,
                ),
            ):
                if ev.type is EventType.USER_INPUT_REQUEST:
                    self.assertTrue(runner.answer_user_input(
                        f"turn-ui-enable-{i}", ev.data["request_id"],
                        approved=True, owner="u1",
                    ))
        got = [kw.get("user_input_handler") for kw in manager.all_resume_kwargs]
        self.assertEqual(got, [None, manager.router])


class DshApprovalPumpTests(unittest.TestCase):
    def test_pump_answers_approval_request_via_router(self) -> None:
        import time as _time
        from agent_harness.backends.dsh import DshRuntime

        class _Req:
            id = 7
            method = "approval/request"
            payload = {"sessionId": "s", "toolName": "bash", "reason": "执行命令"}

        class _Client:
            def __init__(self) -> None:
                self.sent: list[tuple[Any, Any]] = []
                self.errors: list[tuple[Any, str]] = []
                self.calls = 0
                self.done = threading.Event()

            def next_request(self) -> Any:
                self.calls += 1
                if self.calls == 1:
                    return _Req()
                self.done.wait(1.0)
                raise RuntimeError("closed")

            def respond(self, rid: Any, result: Any) -> None:
                self.sent.append((rid, result))
                self.done.set()

            def respond_error(self, rid: Any, **kwargs: Any) -> None:
                self.errors.append((rid, kwargs.get("message", "")))
                self.done.set()

        client = _Client()
        runtime = DshRuntime({"dsh_home": "/tmp/unused"}, logger_=mock.MagicMock())
        router = UserInputRouter()
        runtime._user_input_handler = router
        runtime._start_approval_pump(SimpleNamespace(client=client), router)
        deadline = _time.time() + 2.0
        while not client.sent and _time.time() < deadline:
            _time.sleep(0.01)
        # 无桥 → fail-closed（cancelled）
        self.assertEqual(client.sent, [(7, {"outcome": "cancelled"})])


class _FakeUiClient:
    """阻塞式请求队列：模拟 dsh HarnessClient.next_request/respond。"""

    def __init__(self) -> None:
        import queue

        self._q: "queue.Queue[Any]" = queue.Queue()
        self.sent: list[tuple[Any, Any]] = []

    def push(self, req: Any) -> None:
        self._q.put(req)

    def close(self) -> None:
        self._q.put(None)

    def next_request(self) -> Any:
        item = self._q.get()
        if item is None:
            raise RuntimeError("closed")
        return item

    def respond(self, rid: Any, result: Any) -> None:
        self.sent.append((rid, result))

    def respond_error(self, rid: Any, **kwargs: Any) -> None:
        self.sent.append((rid, {"error": kwargs.get("message", "")}))


class DshApprovalMultiTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_router_serves_second_turn_approval(self) -> None:
        """1.1.2 P1：跨轮次复用同一 Router，dsh 审批泵不能绑死在旧对象上。"""
        from agent_harness.backends.dsh import DshRuntime

        class _Req:
            def __init__(self, rid: int) -> None:
                self.id = rid
                self.method = "approval/request"
                self.payload = {"sessionId": "s", "toolName": "bash", "reason": "cmd"}

        client = _FakeUiClient()
        runtime = DshRuntime({"dsh_home": "/tmp/unused"}, logger_=mock.MagicMock())
        router = UserInputRouter()
        runtime._user_input_handler = router
        runtime._start_approval_pump(SimpleNamespace(client=client), router)

        loop = asyncio.get_running_loop()
        for turn, rid in (("t1", 1), ("t2", 2)):
            bridge = UserInputBridge(loop, turn)
            router.set_bridge(bridge)
            client.push(_Req(rid))
            item = await asyncio.wait_for(bridge.next_event(), timeout=2)
            self.assertEqual(item["op"], "request")
            self.assertTrue(bridge.answer(item["data"]["request_id"], approved=True))
            for _ in range(200):
                if len(client.sent) >= rid:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(client.sent[-1], (rid, {"outcome": "allowed-once"}))
            # 轮次结束解除 Bridge（Router 本身保留给下一轮）
            router.clear_bridge(bridge)
            self.assertFalse(router.has_bridge())
        client.close()

    async def test_same_router_serves_second_turn_question(self) -> None:
        """1.1.2 P1：普通提问（on_user_question）跨轮次同样复用同一 Router。"""
        loop = asyncio.get_running_loop()
        router = UserInputRouter()
        for turn in ("q1", "q2"):
            bridge = UserInputBridge(loop, turn)
            router.set_bridge(bridge)
            box: dict[str, Any] = {}

            def worker() -> None:
                box["out"] = router.dsh_question_handler(
                    {"request_id": turn, "questions": [{"id": "q", "question": "继续？"}]},
                )

            thread = threading.Thread(target=worker)
            thread.start()
            item = await asyncio.wait_for(bridge.next_event(), timeout=2)
            self.assertEqual(item["op"], "request")
            self.assertTrue(bridge.answer(
                item["data"]["request_id"],
                answers=[{"id": "q", "selected": [], "custom": turn}],
            ))
            await asyncio.to_thread(thread.join, 2)
            self.assertEqual(box["out"]["answers"][0]["custom"], turn)
            router.clear_bridge(bridge)

    async def test_approval_pump_uses_spawn_handler(self) -> None:
        """1.1.5 P1：旧进程的审批请求必须由启动期处理器应答，不能被新 Handler 接管。"""
        from agent_harness.backends.dsh import DshRuntime

        class _Req:
            def __init__(self, rid: int) -> None:
                self.id = rid
                self.method = "approval/request"
                self.payload = {"sessionId": "s", "toolName": "bash"}

        client = _FakeUiClient()
        runtime = DshRuntime({"dsh_home": "/tmp/unused"}, logger_=mock.MagicMock())
        old_router, new_router = UserInputRouter(), UserInputRouter()
        runtime._user_input_handler = old_router
        runtime._start_approval_pump(SimpleNamespace(client=client), old_router)
        runtime._user_input_handler = new_router
        loop = asyncio.get_running_loop()

        # 新处理器挂了桥：旧进程的请求不得落到它上面（新桥收不到请求）
        bridge_new = UserInputBridge(loop, "t-new")
        new_router.set_bridge(bridge_new)
        client.push(_Req(9))
        for _ in range(200):
            if client.sent:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(client.sent, [(9, {"outcome": "cancelled"})])
        self.assertFalse(bridge_new.has_pending())

        # 旧处理器有桥时由旧处理器回答（仍是 A 的归属）
        bridge_old = UserInputBridge(loop, "t-old")
        old_router.set_bridge(bridge_old)
        client.push(_Req(10))
        item = await asyncio.wait_for(bridge_old.next_event(), timeout=2)
        self.assertTrue(bridge_old.answer(item["data"]["request_id"], approved=True))
        for _ in range(200):
            if len(client.sent) >= 2:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(client.sent[-1], (10, {"outcome": "allowed-once"}))
        self.assertFalse(bridge_new.has_pending())
        client.close()

    async def test_set_handler_closes_idle_slots_on_identity_change(self) -> None:
        from agent_harness.backends.dsh import DshRuntime, _Slot

        runtime = DshRuntime({"dsh_home": "/tmp/unused"}, logger_=mock.MagicMock())
        slot = _Slot(
            cwd="/w", model="m", skill_roots=(), permission_mode="",
            lock=asyncio.Lock(),
        )
        runtime._slots[("k", "", (), "")] = slot
        r1, r2 = UserInputRouter(), UserInputRouter()
        runtime._user_input_handler = r1
        with mock.patch.object(runtime, "_close_slot", new=mock.AsyncMock()) as close:
            await runtime.set_user_input_handler(r2)
        close.assert_awaited_once_with(slot)
        with mock.patch.object(runtime, "_close_slot", new=mock.AsyncMock()) as close:
            await runtime.set_user_input_handler(r2)
        close.assert_not_awaited()

    async def test_handler_change_marks_busy_slot_stale(self) -> None:
        """1.1.3 P1：正在使用的槽位切换处理器后被标记失效（不立刻关闭）。"""
        from agent_harness.backends.dsh import DshRuntime, _Slot

        runtime = DshRuntime({"dsh_home": "/tmp/unused"}, logger_=mock.MagicMock())
        key = ("k", "", (), "")
        slot = _Slot(
            cwd="/w", model="m", skill_roots=(), permission_mode="",
            lock=asyncio.Lock(), inflight=1,
        )
        runtime._slots[key] = slot
        runtime._user_input_handler = UserInputRouter()
        with mock.patch.object(runtime, "_close_slot", new=mock.AsyncMock()) as close:
            await runtime.set_user_input_handler(UserInputRouter())
        close.assert_not_awaited()
        self.assertTrue(slot.stale)
        self.assertIs(runtime._slots.get(key), slot)

    async def test_dsh_disable_input_while_busy(self) -> None:
        """1.1.3 P1：忙槽位关闭交互处理器（→None）同样标记失效。"""
        from agent_harness.backends.dsh import DshRuntime, _Slot

        runtime = DshRuntime({"dsh_home": "/tmp/unused"}, logger_=mock.MagicMock())
        slot = _Slot(
            cwd="/w", model="m", skill_roots=(), permission_mode="",
            lock=asyncio.Lock(), inflight=1,
        )
        runtime._slots[("k", "", (), "")] = slot
        runtime._user_input_handler = UserInputRouter()
        with mock.patch.object(runtime, "_close_slot", new=mock.AsyncMock()) as close:
            await runtime.set_user_input_handler(None)
        close.assert_not_awaited()
        self.assertTrue(slot.stale)

    async def test_close_closes_retired_busy_slot(self) -> None:
        """1.1.5 P1：被摘除的过期忙槽位进入退役登记，Runtime.close() 必须关闭它。"""
        from pathlib import Path

        from agent_harness.backends.dsh import DshRuntime, _Slot

        runtime = DshRuntime({"dsh_home": "/tmp/unused"}, logger_=mock.MagicMock())
        cwd = "/w"
        key = (str(Path(cwd).resolve()), "m", (), "read-only")
        old = _Slot(
            cwd=cwd, model="m", permission_mode="read-only",
            lock=asyncio.Lock(), inflight=1, stale=True,
        )
        runtime._slots[key] = old
        with mock.patch.object(runtime, "_ensure_started", new=mock.AsyncMock()):
            fresh = await runtime._acquire(cwd, "m", (), "read-only")
        # 旧槽位已从活跃池摘除，但仍在退役登记里
        self.assertIs(runtime._slots.get(key), fresh)
        self.assertTrue(any(s is old for s in runtime._retired_slots))
        with mock.patch.object(runtime, "_close_slot", new=mock.AsyncMock()) as close:
            await runtime.close()
        closed = [call.args[0] for call in close.await_args_list]
        self.assertTrue(any(s is old for s in closed), "close() 遗漏退役忙槽位")
        self.assertTrue(any(s is fresh for s in closed))
        self.assertEqual(runtime._slots, {})
        self.assertEqual(runtime._retired_slots, [])
        # 关闭后再释放旧槽位不报错（harness 已空，收尾为空操作）
        await runtime._release(old)
        self.assertEqual(old.inflight, 0)

    async def test_close_closes_stale_busy_slot_after_handler_switch(self) -> None:
        """1.1.5 P1：切换处理器后忙槽位标 stale，close() 在释放前即关闭旧进程。"""
        from pathlib import Path

        from agent_harness.backends.dsh import DshRuntime, _Slot

        runtime = DshRuntime({"dsh_home": "/tmp/unused"}, logger_=mock.MagicMock())
        old_router, new_router = UserInputRouter(), UserInputRouter()
        runtime._user_input_handler = old_router
        cwd = "/w"
        key = (str(Path(cwd).resolve()), "m", (), "read-only")
        old = _Slot(
            cwd=cwd, model="m", permission_mode="read-only",
            lock=asyncio.Lock(), inflight=1,
        )
        runtime._slots[key] = old
        with mock.patch.object(runtime, "_close_slot", new=mock.AsyncMock()) as close:
            await runtime.set_user_input_handler(new_router)
        close.assert_not_awaited()
        self.assertTrue(old.stale)
        # 新会话不复用旧槽位 → 旧槽位退役、新槽位接管 key
        with mock.patch.object(runtime, "_ensure_started", new=mock.AsyncMock()):
            fresh = await runtime._acquire(cwd, "m", (), "read-only")
        self.assertIs(runtime._slots.get(key), fresh)
        self.assertTrue(any(s is old for s in runtime._retired_slots))
        with mock.patch.object(runtime, "_close_slot", new=mock.AsyncMock()) as close:
            await runtime.close()
        closed = [call.args[0] for call in close.await_args_list]
        self.assertTrue(any(s is old for s in closed))
        self.assertTrue(any(s is fresh for s in closed))

    async def test_stale_slot_closed_after_release(self) -> None:
        """1.1.3 P1：失效槽位在最后一个会话释放后摘除并关闭。"""
        from agent_harness.backends.dsh import DshRuntime, _Slot

        runtime = DshRuntime({"dsh_home": "/tmp/unused"}, logger_=mock.MagicMock())
        key = ("k", "", (), "")
        slot = _Slot(
            cwd="/w", model="m", skill_roots=(), permission_mode="",
            lock=asyncio.Lock(), inflight=1, stale=True,
        )
        runtime._slots[key] = slot
        with mock.patch.object(runtime, "_close_slot", new=mock.AsyncMock()) as close:
            await runtime._release(slot)
            for _ in range(10):
                if close.await_count:
                    break
                await asyncio.sleep(0.01)
        close.assert_awaited_once_with(slot)
        self.assertNotIn(key, runtime._slots)
        self.assertEqual(slot.inflight, 0)

    async def test_acquire_skips_stale_slot_and_release_keeps_new(self) -> None:
        """1.1.3 P1：绝不向失效槽位分配新会话；旧槽位释放不误删新槽位。"""
        from pathlib import Path

        from agent_harness.backends.dsh import DshRuntime, _Slot

        runtime = DshRuntime({"dsh_home": "/tmp/unused"}, logger_=mock.MagicMock())
        cwd = "/w"
        key = (str(Path(cwd).resolve()), "m", (), "read-only")
        old = _Slot(
            cwd=cwd, model="m", permission_mode="read-only",
            lock=asyncio.Lock(), inflight=1, stale=True,
        )
        runtime._slots[key] = old
        with mock.patch.object(runtime, "_ensure_started", new=mock.AsyncMock()), \
                mock.patch.object(runtime, "_close_slot", new=mock.AsyncMock()) as close:
            fresh = await runtime._acquire(cwd, "m", (), "read-only")
            self.assertIsNot(fresh, old)
            self.assertFalse(fresh.stale)
            self.assertIs(runtime._slots.get(key), fresh)
            # 旧槽位释放：关闭旧槽位，但不能把同 key 的新槽位摘掉
            await runtime._release(old)
            for _ in range(10):
                if close.await_count:
                    break
                await asyncio.sleep(0.01)
            close.assert_awaited_once_with(old)
            self.assertIs(runtime._slots.get(key), fresh)
            await runtime._release(fresh)


class BridgeAbortRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_answer_after_abort_rejected(self) -> None:
        """1.1.3：abort 后回答一律返回 False；被阻塞的请求收到 None。"""
        loop = asyncio.get_running_loop()
        bridge = UserInputBridge(loop, "race-1")
        box: dict[str, Any] = {}

        def worker() -> None:
            box["answer"] = bridge.request(
                {"kind": "approval", "question": "允许？", "detail": ""},
            )

        thread = threading.Thread(target=worker)
        thread.start()
        item = await asyncio.wait_for(bridge.next_event(), timeout=2)
        rid = item["data"]["request_id"]
        bridge.abort()
        await asyncio.to_thread(thread.join, 2)
        self.assertIsNone(box["answer"])
        self.assertFalse(bridge.answer(rid, approved=True))
        self.assertTrue(bridge.aborted)

    async def test_concurrent_cancel_and_approve_serialized(self) -> None:
        """1.1.3 P0：并发 cancel 与 approve 只能二选一，且结果一致。"""
        loop = asyncio.get_running_loop()
        for i in range(30):
            bridge = UserInputBridge(loop, f"race-{i}")
            box: dict[str, Any] = {}

            def worker(b: UserInputBridge = bridge) -> None:
                box["answer"] = b.request(
                    {"kind": "approval", "question": "允许？", "detail": ""},
                )

            thread = threading.Thread(target=worker)
            thread.start()
            item = await asyncio.wait_for(bridge.next_event(), timeout=2)
            rid = item["data"]["request_id"]
            barrier = threading.Barrier(2)
            outcome: dict[str, Any] = {}

            def do_cancel() -> None:
                barrier.wait(2)
                bridge.abort()

            def do_answer() -> None:
                barrier.wait(2)
                outcome["accepted"] = bridge.answer(rid, approved=True)

            t1 = threading.Thread(target=do_cancel)
            t2 = threading.Thread(target=do_answer)
            t1.start()
            t2.start()
            await asyncio.to_thread(t1.join, 2)
            await asyncio.to_thread(t2.join, 2)
            await asyncio.to_thread(thread.join, 2)
            accepted = bool(outcome.get("accepted"))
            if accepted:
                # 回答在 abort 之前落定：审批线程必须拿到允许（取消前已提交）
                self.assertEqual(box["answer"].get("approved"), True)
            else:
                # 取消先落定：审批线程必须被中止（拿不到任何批准）
                self.assertIsNone(box["answer"])
            # 无论谁赢，之后任何回答都不再被接受
            self.assertFalse(bridge.answer(rid, approved=True))


class _FakeSpawnHarness:
    def __init__(self) -> None:
        self.closed = False
        self.client = None

    def close(self) -> None:
        self.closed = True


class DshSpawnLifecycleTests(unittest.IsolatedAsyncioTestCase):
    """1.1.6 P1：DSH 启动（spawn）与关闭 / 取消 / 切换处理器并发的生命周期。"""

    def _runtime_with_gate(self):
        from agent_harness.backends.dsh import DshRuntime

        runtime = DshRuntime({"dsh_home": "/tmp/unused"}, logger_=mock.MagicMock())
        started = threading.Event()
        release = threading.Event()
        spawned: list[_FakeSpawnHarness] = []

        def fake_spawn(slot: Any) -> _FakeSpawnHarness:
            started.set()
            if not release.wait(5):
                raise TimeoutError("spawn gate timeout")
            harness = _FakeSpawnHarness()
            spawned.append(harness)
            return harness

        patcher = mock.patch.object(runtime, "_spawn_blocking", side_effect=fake_spawn)
        patcher.start()
        self.addCleanup(patcher.stop)
        return runtime, started, release, spawned

    async def test_close_during_spawn(self) -> None:
        from agent_harness.backends.dsh import DshError

        runtime, started, release, spawned = self._runtime_with_gate()
        acquire_task = asyncio.create_task(runtime._acquire("/w", "m", (), ""))
        self.assertTrue(await asyncio.to_thread(started.wait, 2))

        close_task = asyncio.create_task(runtime.close())
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.wait_for(close_task, timeout=3)
        with self.assertRaises(DshError):
            await asyncio.wait_for(acquire_task, timeout=3)
        self.assertEqual(len(spawned), 1)
        self.assertTrue(spawned[0].closed, "启动中 close 后迟到的实例必须被关闭")
        self.assertEqual(runtime._slots, {})
        self.assertEqual(runtime._retired_slots, [])

    async def test_close_waits_for_starting_slots(self) -> None:
        from agent_harness.backends.dsh import DshError

        runtime, started, release, spawned = self._runtime_with_gate()
        acquire_task = asyncio.create_task(runtime._acquire("/w", "m", (), ""))
        self.assertTrue(await asyncio.to_thread(started.wait, 2))
        close_task = asyncio.create_task(runtime.close())
        await asyncio.sleep(0.05)
        self.assertFalse(close_task.done(), "close() 应等待进行中的启动任务")
        release.set()
        await asyncio.wait_for(close_task, timeout=3)
        self.assertTrue(spawned and spawned[0].closed)
        with self.assertRaises(DshError):
            await asyncio.wait_for(acquire_task, timeout=3)

    async def test_cancel_during_spawn(self) -> None:
        runtime, started, release, spawned = self._runtime_with_gate()
        acquire_task = asyncio.create_task(runtime._acquire("/w", "m", (), ""))
        self.assertTrue(await asyncio.to_thread(started.wait, 2))
        acquire_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await acquire_task
        # 后台线程仍在跑 → 放开后其迟到实例必须被收尾关闭
        release.set()
        deadline = asyncio.get_running_loop().time() + 3
        while not (spawned and spawned[0].closed):
            if asyncio.get_running_loop().time() > deadline:
                self.fail("取消启动后迟到实例未被关闭")
            await asyncio.sleep(0.01)
        # 槽位未被赋上实例，后续 close 无残留
        slot = next(iter(runtime._slots.values()), None)
        self.assertTrue(slot is None or slot.harness is None)
        await runtime.close()
        self.assertTrue(spawned[0].closed)

    async def _cancel_blocked_spawn(self, runtime, started):
        task = asyncio.create_task(runtime._acquire("/w"))
        self.assertTrue(await asyncio.to_thread(started.wait, 2))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)

    async def test_close_after_cancelled_spawn_is_bounded(self) -> None:
        runtime, started, release, spawned = self._runtime_with_gate()
        runtime._config["spawn_close_wait"] = 0.03
        try:
            await self._cancel_blocked_spawn(runtime, started)
            await asyncio.wait_for(runtime.close(), 1)
            self.assertFalse(spawned)
            self.assertTrue(runtime._spawn_tasks)
        finally:
            release.set()
        await asyncio.wait_for(runtime.close(), 2)
        self.assertEqual([h.closed for h in spawned], [True])

    async def test_cancel_close_preserves_late_spawn_cleanup(self) -> None:
        runtime, started, release, spawned = self._runtime_with_gate()
        try:
            await self._cancel_blocked_spawn(runtime, started)
            close = asyncio.create_task(runtime.close())
            await asyncio.sleep(0)
            self.assertTrue(runtime._closed)
            close.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await close
        finally:
            release.set()
        await asyncio.wait_for(runtime.close(), 2)
        self.assertEqual([h.closed for h in spawned], [True])
        self.assertFalse(runtime._spawn_tasks)

    async def test_retry_after_cancel_preserves_home_lock(self) -> None:
        runtime, started, release, spawned = self._runtime_with_gate()
        try:
            await self._cancel_blocked_spawn(runtime, started)
            started.clear()
            retry = asyncio.create_task(runtime._acquire("/w"))
            self.assertFalse(await asyncio.to_thread(started.wait, 0.1))
        finally:
            release.set()
        slot = await asyncio.wait_for(retry, 2)
        self.assertEqual([h.closed for h in spawned], [True, False])
        self.assertIs(slot.harness, spawned[1])
        await runtime._release(slot)
        await runtime.close()
        self.assertTrue(all(h.closed for h in spawned))

    async def test_cancel_preserves_home_lock_across_runtimes(self) -> None:
        first, started, release, spawned = self._runtime_with_gate()
        second, entered, proceed, other = self._runtime_with_gate()
        proceed.set()
        try:
            await self._cancel_blocked_spawn(first, started)
            retry = asyncio.create_task(second._acquire("/other"))
            self.assertFalse(await asyncio.to_thread(entered.wait, 0.1))
        finally:
            release.set()
        slot = await asyncio.wait_for(retry, 2)
        self.assertEqual([h.closed for h in spawned], [True])
        self.assertIs(slot.harness, other[0])
        await second._release(slot)
        await asyncio.gather(first.close(), second.close())
        self.assertTrue(other[0].closed)

    async def test_cancel_queued_spawns_does_not_launch_more_processes(self) -> None:
        runtime, started, release, spawned = self._runtime_with_gate()
        try:
            await self._cancel_blocked_spawn(runtime, started)
            for i in range(3):
                waiter = asyncio.create_task(runtime._acquire(f"/w{i}"))
                await asyncio.sleep(0)
                waiter.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiter
        finally:
            release.set()
        await asyncio.wait_for(runtime.close(), 2)
        self.assertEqual([h.closed for h in spawned], [True])
        self.assertFalse(runtime._spawn_tasks)

    async def test_handler_change_during_spawn(self) -> None:
        from agent_harness.backends.dsh import DshError

        runtime, started, release, spawned = self._runtime_with_gate()
        old_router, new_router = UserInputRouter(), UserInputRouter()
        runtime._user_input_handler = old_router
        acquire_task = asyncio.create_task(runtime._acquire("/w", "m", (), ""))
        self.assertTrue(await asyncio.to_thread(started.wait, 2))
        await runtime.set_user_input_handler(new_router)
        release.set()
        with self.assertRaises(DshError):
            await asyncio.wait_for(acquire_task, timeout=3)
        self.assertTrue(spawned[0].closed, "启动期间处理器变更，旧实例不得交付")
        self.assertEqual(runtime._slots, {})
        await runtime.close()

    async def test_no_live_process_after_close(self) -> None:
        from agent_harness.backends.dsh import DshError

        runtime, started, release, spawned = self._runtime_with_gate()
        acquire_task = asyncio.create_task(runtime._acquire("/w", "m", (), ""))
        self.assertTrue(await asyncio.to_thread(started.wait, 2))
        release.set()
        # 同时 close：无论谁先拿到池锁，close 返回后都不得有存活实例
        await runtime.close()
        with self.assertRaises((DshError, asyncio.CancelledError)):
            await asyncio.wait_for(acquire_task, timeout=3)
        deadline = asyncio.get_running_loop().time() + 3
        while not (spawned and spawned[0].closed):
            if asyncio.get_running_loop().time() > deadline:
                self.fail("close() 后仍有存活实例")
            await asyncio.sleep(0.01)
        self.assertTrue(all(h.closed for h in spawned))


class SessionInputSemanticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_none_disables_and_omitted_keeps(self) -> None:
        """1.1.2：未指定=保持；显式 None=关闭；Handler=启用/更新。"""
        from agent_harness import (
            HarnessRegistry,
            HarnessSpec,
            InMemorySessionStore,
            SessionManager,
        )

        calls: list[Any] = []
        seen_allow: list[bool] = []

        class _Chat:
            thread_id = ""

            async def __aenter__(self) -> "_Chat":
                return self

            async def __aexit__(self, *exc: Any) -> None:
                return None

        class _Rt:
            async def start(self) -> None:
                return None

            async def close(self) -> None:
                return None

            def session(self, **kwargs: Any) -> _Chat:
                seen_allow.append(bool(kwargs.get("allow_user_input")))
                return _Chat()

            async def set_user_input_handler(self, handler: Any) -> None:
                calls.append(handler)

        rt = _Rt()
        reg = HarnessRegistry()
        reg.register(
            HarnessSpec("codex", lambda *, config=None, logger=None, **_kw: rt),
        )
        manager = SessionManager(InMemorySessionStore(), registry=reg)
        router = manager.user_input_router()
        self.assertIs(router, manager.user_input_router())

        await manager.resume_detailed(
            "k", backend="codex", config={}, cwd="/w",
            user_input_handler=router,
        )
        self.assertIs(calls[-1], router)
        self.assertTrue(seen_allow[-1])

        # 未指定（旧调用方）：保持现有处理器 —— 不调用 setter
        n_calls = len(calls)
        await manager.resume_detailed("k", backend="codex", config={}, cwd="/w")
        self.assertEqual(len(calls), n_calls)
        self.assertFalse(seen_allow[-1])

        # 显式 None：关闭处理器
        await manager.resume_detailed(
            "k", backend="codex", config={}, cwd="/w", user_input_handler=None,
        )
        self.assertEqual(len(calls), n_calls + 1)
        self.assertIsNone(calls[-1])
        self.assertFalse(seen_allow[-1])


class _StuckAsyncIter:
    """吞掉取消的假事件流：收尾时继续阻塞（模拟行为异常的 SDK）。"""

    def __aiter__(self) -> "_StuckAsyncIter":
        return self

    async def __anext__(self) -> Any:
        try:
            await asyncio.sleep(10)
        finally:
            await asyncio.sleep(10)
        raise StopAsyncIteration


class _SwallowCancelIter:
    """持续吞掉 CancelledError 的假事件流（模拟极端 SDK 任务）。"""

    def __init__(self) -> None:
        self.release = asyncio.Event()

    def __aiter__(self) -> "_SwallowCancelIter":
        return self

    async def __anext__(self) -> Any:
        while not self.release.is_set():
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                continue
        raise StopAsyncIteration


class PumpCloseTests(unittest.IsolatedAsyncioTestCase):
    async def test_aclose_is_bounded_when_stream_ignores_cancel(self) -> None:
        from agent_harness.conversation import _TurnEventPump

        loop = asyncio.get_running_loop()
        pump = _TurnEventPump(
            _StuckAsyncIter(), asyncio.Event(), None, close_timeout=0.1,
        )
        task = asyncio.create_task(pump.next())
        await asyncio.sleep(0.05)
        started = loop.time()
        await pump.aclose()
        self.assertLess(loop.time() - started, 2.0)
        self.assertTrue(pump.close_failed)
        task.cancel()
        try:
            await task
        except BaseException:  # noqa: BLE001
            pass

    async def test_aclose_abandons_task_swallowing_cancel(self) -> None:
        """1.1.2 P1：持续吞 CancelledError 的任务不能拖住关闭（asyncio.wait）。"""
        from agent_harness.conversation import _TurnEventPump

        loop = asyncio.get_running_loop()
        iter_ = _SwallowCancelIter()
        pump = _TurnEventPump(
            iter_, asyncio.Event(), None, close_timeout=0.05,
        )
        task = asyncio.create_task(pump.next())
        await asyncio.sleep(0.03)
        started = loop.time()
        await pump.aclose()
        elapsed = loop.time() - started
        self.assertLess(elapsed, 0.5, "aclose 被吞取消的任务拖住了")
        self.assertTrue(pump.close_failed)
        # 解除阻塞让孤儿任务退出并回收
        iter_.release.set()
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except BaseException:  # noqa: BLE001
            pass

    async def test_orphan_task_metrics(self) -> None:
        """1.1.4 P2：孤儿任务纳入可观测指标（计数 + 明细 + 回收）。"""
        from agent_harness import orphan_pump_stats
        from agent_harness.conversation import _TurnEventPump

        before = orphan_pump_stats()
        iter_ = _SwallowCancelIter()
        pump = _TurnEventPump(
            iter_, asyncio.Event(), None, close_timeout=0.05,
            backend="fake", turn_id="turn-orphan-metrics",
        )
        task = asyncio.create_task(pump.next())
        await asyncio.sleep(0.03)
        await pump.aclose()
        mid = orphan_pump_stats()
        self.assertEqual(mid["orphan_tasks_total"], before["orphan_tasks_total"] + 1)
        self.assertEqual(mid["pump_close_timeouts"], before["pump_close_timeouts"] + 1)
        self.assertEqual(mid["orphan_tasks_current"], before["orphan_tasks_current"] + 1)
        self.assertEqual(mid["orphan_tasks_recovered"], before["orphan_tasks_recovered"])
        item = next(x for x in mid["items"] if x["turn_id"] == "turn-orphan-metrics")
        self.assertEqual(item["backend"], "fake")
        self.assertEqual(item["task"], "_raw_task")
        self.assertIn("close_timeout", item["reason"])
        self.assertIn("age_ms", item)
        self.assertTrue(item["alive"])

        # 解除阻塞后任务退出 → 计入 recovered，明细与 current 回落
        iter_.release.set()
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except BaseException:  # noqa: BLE001
            pass
        after = orphan_pump_stats()
        self.assertEqual(after["orphan_tasks_total"], mid["orphan_tasks_total"])
        self.assertEqual(
            after["orphan_tasks_recovered"],
            before["orphan_tasks_recovered"] + 1,
        )
        self.assertEqual(after["orphan_tasks_current"], before["orphan_tasks_current"])
        self.assertFalse(any(
            x["turn_id"] == "turn-orphan-metrics" for x in after["items"]
        ))


if __name__ == "__main__":
    unittest.main()
