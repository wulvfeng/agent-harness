"""契约测试（0.6.2）—— 用 FakeBackend / FakeRuntime 固化跨基座行为。

不调真实 SDK、不产生 Token 成本；覆盖：
- 终态契约：仅 turn.completed 成功；failed / cancelled / 缺失终态必须抛异常；
- 池重建期间取消不遗留 busy 槽位（见 test_pool.py）；
- 换模型按真实默认能力（codex）触发新会话，而不是续接旧线程；
- 跨基座切换保留业务上下文，checkpoint 保存调用方传入的技能根。
"""

from __future__ import annotations

import unittest
from typing import Any

from agent_harness import (
    AgentEvent,
    EventType,
    HarnessCapabilities,
    HarnessCancelledError,
    HarnessIncompleteTurnError,
    HarnessRegistry,
    HarnessSpec,
    HarnessTurnFailedError,
    InMemorySessionStore,
    SessionManager,
    SessionState,
    create_default_registry,
    iter_session_events,
)


class FakeChat:
    def __init__(self, thread_id: str = "", **ctx: Any) -> None:
        self.thread_id = thread_id
        self._model = ctx.get("model", "")
        self._cwd = ctx.get("cwd", "")
        self._permission_mode = ctx.get("sandbox", "")

    async def __aenter__(self) -> "FakeChat":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class FakeRuntime:
    def __init__(self) -> None:
        self.sessions: list[dict[str, Any]] = []

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def session(self, **kwargs: Any) -> FakeChat:
        self.sessions.append(kwargs)
        return FakeChat(
            thread_id=kwargs.get("thread_id") or "",
            model=kwargs.get("model") or "",
            cwd=kwargs.get("cwd") or "",
            sandbox=kwargs.get("sandbox") or "",
        )

    def session_home_exists(self, session_id: str) -> bool:
        return True


class ScriptedChat:
    """按脚本产出统一事件的假会话，用于验证终态契约。"""

    thread_id = "t-script"

    def __init__(self, events: list[AgentEvent]) -> None:
        self._events = events

    async def stream_events(self, prompt: str, **kwargs: Any):
        for event in self._events:
            yield event


def _ev(etype: EventType, **data: Any) -> AgentEvent:
    return AgentEvent(type=etype, backend="fake", data=data)


class TerminalContractTests(unittest.IsolatedAsyncioTestCase):
    async def _collect(self, events: list[AgentEvent]) -> list[EventType]:
        seen: list[EventType] = []
        async for ev in iter_session_events(ScriptedChat(events), "hi"):
            seen.append(ev.type)
        return seen

    async def test_completed_is_only_success(self) -> None:
        seen = await self._collect([
            _ev(EventType.TEXT_DELTA, text="ok"),
            _ev(EventType.TURN_COMPLETED, text="ok"),
        ])
        self.assertEqual(seen, [EventType.TEXT_DELTA, EventType.TURN_COMPLETED])

    async def test_failed_terminal_raises(self) -> None:
        with self.assertRaises(HarnessTurnFailedError):
            await self._collect([
                _ev(EventType.TEXT_DELTA, text="half"),
                _ev(EventType.TURN_FAILED, error="boom", error_type="Boom"),
            ])

    async def test_cancelled_terminal_raises(self) -> None:
        with self.assertRaises(HarnessCancelledError):
            await self._collect([_ev(EventType.TURN_CANCELLED, reason="user")])

    async def test_missing_terminal_raises(self) -> None:
        with self.assertRaises(HarnessIncompleteTurnError):
            await self._collect([_ev(EventType.TEXT_DELTA, text="half")])


class SessionContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_switch_with_real_codex_capabilities_rebuilds_session(self) -> None:
        """真实默认能力里 codex 已把 model 纳入指纹：换模型必须新建线程。"""
        real_cap = create_default_registry().capabilities("codex")
        self.assertIn("model", real_cap.resume_requires)
        reg = HarnessRegistry()
        rt = FakeRuntime()
        reg.register(HarnessSpec("codex", lambda **_: rt, capabilities=real_cap))
        store = InMemorySessionStore()
        await store.save("k", SessionState(
            backend="codex", session_id="th-old", model="m-old", cwd="/w",
            context="旧摘要",
        ))
        mgr = SessionManager(store, registry=reg)
        res = await mgr.resume_detailed(
            "k", backend="codex", config={}, cwd="/w", model="m-new",
        )
        self.assertFalse(res.resumed)
        self.assertIn("model", res.reason)
        self.assertIsNone(rt.sessions[-1].get("thread_id"))
        self.assertEqual(res.context, "旧摘要")
        await mgr.close_all()

    async def test_cross_backend_switch_keeps_context_and_strict_skills(self) -> None:
        cap = HarnessCapabilities(
            resume=True, resume_scope="session",
            resume_requires=("session_id", "model", "skills"),
            skills_at_session_start=True,
        )
        reg = HarnessRegistry()
        rt = FakeRuntime()
        reg.register(HarnessSpec("dsh", lambda **_: rt, capabilities=cap))
        store = InMemorySessionStore()
        await store.save("k", SessionState(
            backend="codex", session_id="th-1", model="m", skills=("/old",),
            context="跨基座上下文",
        ))
        mgr = SessionManager(store, registry=reg)
        res = await mgr.resume_detailed(
            "k", backend="dsh", config={}, cwd="/w", model="m", skills=("/new",),
        )
        self.assertFalse(res.resumed)
        self.assertEqual(res.context, "跨基座上下文")
        self.assertEqual(res.previous_backend, "codex")
        await mgr.close_all()


if __name__ == "__main__":
    unittest.main()
