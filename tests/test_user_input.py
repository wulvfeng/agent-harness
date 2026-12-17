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


class _UiManager:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.chat: _UiChat | None = None
        self.resume_kwargs: dict[str, Any] = {}
        self.checkpoints = 0

    async def resume_detailed(self, key: str, **kwargs: Any) -> Any:
        self.resume_kwargs = dict(kwargs)
        self.chat = _UiChat(kwargs.get("user_input_handler"), self.loop)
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
    def _make(self) -> tuple[ConversationRunner, _UiManager]:
        loop = asyncio.get_running_loop()
        manager = _UiManager(loop)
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

    async def test_disabled_by_default_passes_no_handler(self) -> None:
        runner, manager = self._make()
        events = [
            ev async for ev in runner.stream(
                owner="u1", key="sess-ui", backend="codex",
                config={"model": "m"}, cwd="/tmp/ui-test-cwd", model="m",
                request=TurnRequest(prompt="普通对话", turn_id="turn-ui-off-1"),
            )
        ]
        self.assertNotIn("user_input_handler", manager.resume_kwargs)
        self.assertFalse(any(
            e.type in (EventType.USER_INPUT_REQUEST, EventType.USER_INPUT_RESOLVED)
            for e in events
        ))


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


if __name__ == "__main__":
    unittest.main()
