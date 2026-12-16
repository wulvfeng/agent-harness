"""上下文交接（0.6.0）测试：SessionState.context / resume_detailed / append_turn。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from agent_harness import (
    CONTEXT_DEFAULT_MAX_CHARS,
    FileSystemSessionStore,
    HarnessCapabilities,
    HarnessRegistry,
    HarnessSpec,
    InMemorySessionStore,
    ResumeResult,
    SessionManager,
    SessionState,
    append_turn,
)


class FakeChat:
    def __init__(self, thread_id: str = "", **ctx: Any) -> None:
        self.thread_id = thread_id
        self._model = ctx.get("model", "")
        self._cwd = ctx.get("cwd", "")
        self._skill_roots = ctx.get("skills", ())
        self._permission_mode = ctx.get("sandbox", "")
        self.entered = False

    async def __aenter__(self) -> "FakeChat":
        self.entered = True
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class FakeRuntime:
    def __init__(self, *, home_exists: bool = True) -> None:
        self.home_exists = home_exists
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
            skills=kwargs.get("skills") or (),
            sandbox=kwargs.get("sandbox") or "",
        )

    def session_home_exists(self, session_id: str) -> bool:
        return self.home_exists


CODEX_CAP = HarnessCapabilities(
    resume=True,
    resume_scope="thread",
    resume_requires=("session_id", "model"),
)

DSH_CAP = HarnessCapabilities(
    resume=True,
    resume_scope="session",
    resume_requires=("session_id", "sandbox"),
    skills_at_session_start=True,
)


def _registry(runtime: FakeRuntime | None = None):
    reg = HarnessRegistry()
    rt = runtime or FakeRuntime()
    reg.register(HarnessSpec("codex", lambda **_: rt, capabilities=CODEX_CAP))
    reg.register(HarnessSpec("dsh", lambda **_: rt, capabilities=DSH_CAP))
    return reg, rt


class AppendTurnTests(unittest.TestCase):
    def test_basic_accumulate(self) -> None:
        text = append_turn("", "你好", "你好，有什么可以帮你？")
        self.assertEqual(text, "用户：你好\n助手：你好，有什么可以帮你？")
        text2 = append_turn(text, "继续", "好的")
        self.assertTrue(text2.startswith(text + "\n"))
        self.assertIn("用户：继续", text2)
        self.assertIn("助手：好的", text2)

    def test_empty_inputs_keep_previous(self) -> None:
        self.assertEqual(append_turn("", "", ""), "")
        self.assertEqual(append_turn("old", "  ", None), "old")
        self.assertEqual(append_turn("", "only user", ""), "用户：only user")

    def test_whitespace_collapsed(self) -> None:
        out = append_turn("", "a\nb\t c", "x\n\ny")
        self.assertEqual(out, "用户：a b c\n助手：x y")

    def test_per_message_clip(self) -> None:
        long_reply = "头" + "x" * 5000 + "尾"
        out = append_turn("", "问", long_reply)
        self.assertIn("头", out)
        self.assertIn("尾", out)
        self.assertIn("…", out)
        self.assertLess(len(out), 1200)

    def test_total_max_chars_keeps_tail(self) -> None:
        out = append_turn("", "A" * 500, "B" * 500, max_chars=100)
        self.assertLessEqual(len(out), 100)
        self.assertTrue(out.startswith("…"))
        self.assertTrue(out.endswith("B" * 10))

    def test_unlimited_when_max_zero(self) -> None:
        out = append_turn("", "u" * 3000, "a" * 3000, max_chars=0)
        self.assertGreater(len(out), 1000)
        self.assertEqual(CONTEXT_DEFAULT_MAX_CHARS, 4000)

    def test_max_chars_one_never_exceeds_limit(self) -> None:
        out = append_turn("", "u", "a", max_chars=1)
        self.assertEqual(len(out), 1)
        self.assertEqual(out, "…")


class SessionStateContextTests(unittest.TestCase):
    def test_dict_roundtrip(self) -> None:
        state = SessionState(backend="codex", session_id="th", context="摘要内容")
        data = state.to_dict()
        self.assertEqual(data["context"], "摘要内容")
        back = SessionState.from_dict(data)
        self.assertEqual(back.context, "摘要内容")

    def test_old_json_without_context_defaults_empty(self) -> None:
        back = SessionState.from_dict({"backend": "codex", "session_id": "th"})
        self.assertEqual(back.context, "")

    def test_task_context_roundtrip(self) -> None:
        state = SessionState(
            backend="codex", session_id="th",
            task_context={"objective": "毕业论文", "artifacts": ["a.docx"]},
        )
        data = state.to_dict()
        self.assertEqual(data["task_context"]["objective"], "毕业论文")
        back = SessionState.from_dict(data)
        assert back is not None
        self.assertEqual(back.task_context["artifacts"], ["a.docx"])

    def test_old_json_without_task_context_defaults_empty(self) -> None:
        back = SessionState.from_dict({"backend": "codex", "session_id": "th"})
        assert back is not None
        self.assertEqual(back.task_context, {})
        bad = SessionState.from_dict({"task_context": "not-a-dict"})
        assert bad is not None
        self.assertEqual(bad.task_context, {})

    def test_filesystem_store_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = FileSystemSessionStore(Path(tmp))

            async def run() -> SessionState | None:
                await store.save(
                    "k", SessionState(backend="codex", session_id="th", context="c1"),
                )
                return await store.load("k")

            import asyncio

            loaded = asyncio.run(run())
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.context, "c1")


class ResumeDetailedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.store = InMemorySessionStore()

    def _manager(self, rt: FakeRuntime | None = None):
        reg, runtime = _registry(rt)
        return SessionManager(self.store, registry=reg), runtime

    async def test_resumed_returns_context(self) -> None:
        await self.store.save("k", SessionState(
            backend="codex", session_id="th-1", model="m", cwd="/w", context="旧摘要",
        ))
        mgr, rt = self._manager()
        res = await mgr.resume_detailed(
            "k", backend="codex", config={}, cwd="/w", model="m",
        )
        self.assertIsInstance(res, ResumeResult)
        self.assertTrue(res.resumed)
        self.assertEqual(res.reason, "")
        self.assertEqual(res.context, "旧摘要")
        self.assertEqual(res.previous_backend, "codex")
        self.assertEqual(res.previous_session_id, "th-1")
        self.assertTrue(res.chat.entered)
        self.assertEqual(rt.sessions[-1].get("thread_id"), "th-1")
        await mgr.close_all()

    async def test_backend_switch_new_session_keeps_context(self) -> None:
        await self.store.save("k", SessionState(
            backend="codex", session_id="th-1", model="m", cwd="/w", context="跨基座摘要",
        ))
        mgr, rt = self._manager()
        res = await mgr.resume_detailed(
            "k", backend="dsh", config={}, cwd="/w", model="m",
        )
        self.assertFalse(res.resumed)
        self.assertIn("backend", res.reason)
        self.assertEqual(res.context, "跨基座摘要")
        self.assertEqual(res.previous_backend, "codex")
        self.assertEqual(res.previous_session_id, "th-1")
        self.assertIsNone(rt.sessions[-1].get("thread_id"))
        await mgr.close_all()

    async def test_model_mismatch_new_session_keeps_context(self) -> None:
        await self.store.save("k", SessionState(
            backend="codex", session_id="th-1", model="m1", cwd="/w", context="m1 的摘要",
        ))
        mgr, _ = self._manager()
        res = await mgr.resume_detailed(
            "k", backend="codex", config={}, cwd="/w", model="m2",
        )
        self.assertFalse(res.resumed)
        self.assertIn("model", res.reason)
        self.assertEqual(res.context, "m1 的摘要")
        await mgr.close_all()

    async def test_home_missing_no_payload_keeps_context(self) -> None:
        await self.store.save("k", SessionState(
            backend="codex", session_id="th-1", model="m", cwd="/w", context="home 丢了也要能接上",
        ))
        mgr, _ = self._manager(FakeRuntime(home_exists=False))
        res = await mgr.resume_detailed(
            "k", backend="codex", config={}, cwd="/w", model="m",
        )
        self.assertFalse(res.resumed)
        self.assertEqual(res.reason, "state_missing")
        self.assertEqual(res.context, "home 丢了也要能接上")
        await mgr.close_all()

    async def test_no_state_context_empty(self) -> None:
        mgr, _ = self._manager()
        res = await mgr.resume_detailed(
            "k", backend="codex", config={}, cwd="/w", model="m",
        )
        self.assertFalse(res.resumed)
        self.assertEqual(res.reason, "no_state")
        self.assertEqual(res.context, "")
        await mgr.close_all()

    async def test_resume_wrapper_still_returns_chat(self) -> None:
        mgr, _ = self._manager()
        chat = await mgr.resume("k", backend="codex", config={}, cwd="/w", model="m")
        self.assertTrue(hasattr(chat, "thread_id"))
        await mgr.close_all()

    async def test_checkpoint_context_preserve_and_override(self) -> None:
        mgr, _ = self._manager()
        chat = await mgr.resume("k", backend="codex", config={}, cwd="/w", model="m")
        chat.thread_id = "th-9"
        # 首次写入 context
        state = await mgr.checkpoint("k", chat, context="第一轮摘要")
        self.assertEqual(state.context, "第一轮摘要")
        # 不传 context：保留旧值
        state2 = await mgr.checkpoint("k", chat)
        self.assertEqual(state2.context, "第一轮摘要")
        self.assertEqual(state2.created_at, state.created_at)
        # 显式传空串：清空
        state3 = await mgr.checkpoint("k", chat, context="")
        self.assertEqual(state3.context, "")
        await mgr.close_all()

    async def test_task_context_returned_and_checkpoint_preserve_override_clear(self) -> None:
        from agent_harness import TaskContext

        await self.store.save("k", SessionState(
            backend="codex", session_id="th-1", model="m", cwd="/w",
            task_context={"objective": "旧目标", "artifacts": ["a.docx"]},
        ))
        mgr, _ = self._manager()
        res = await mgr.resume_detailed(
            "k", backend="dsh", config={}, cwd="/w", model="m",
        )
        # 跨基座新建会话也带回结构化任务上下文
        self.assertFalse(res.resumed)
        self.assertEqual(res.task_context["objective"], "旧目标")

        chat = res.chat
        chat.thread_id = "s-2"
        # 不传 task_context：保留旧值
        state = await mgr.checkpoint("k", chat)
        self.assertEqual(state.task_context["objective"], "旧目标")
        # 传 TaskContext：覆盖
        state2 = await mgr.checkpoint(
            "k", chat,
            task_context=TaskContext(objective="新目标", stage="第四章"),
        )
        self.assertEqual(state2.task_context["objective"], "新目标")
        self.assertEqual(state2.task_context["stage"], "第四章")
        self.assertEqual(state2.task_context["artifacts"], [])
        # 显式空 TaskContext：清空
        state3 = await mgr.checkpoint("k", chat, task_context=TaskContext())
        self.assertEqual(state3.task_context, {})
        await mgr.close_all()

    async def test_empty_supplied_skills_triggers_new_dsh_session(self) -> None:
        """取消全部技能后不能续接旧会话（旧会话的 customSkillDirs 关不掉）。"""
        reg = HarnessRegistry()
        rt = FakeRuntime()
        reg.register(HarnessSpec("dsh", lambda **_: rt, capabilities=HarnessCapabilities(
            resume=True, resume_scope="session",
            resume_requires=("session_id", "skills"),
            skills_at_session_start=True,
        )))
        store = InMemorySessionStore()
        await store.save("k", SessionState(
            backend="dsh", session_id="s-1", skills=("/root/skills",),
        ))
        mgr = SessionManager(store, registry=reg)
        res = await mgr.resume_detailed(
            "k", backend="dsh", config={}, cwd="/w", skills=(),
        )
        self.assertFalse(res.resumed)
        self.assertIn("skills", res.reason)
        self.assertEqual(res.chat._skill_roots, ())
        await mgr.close_all()

    async def test_checkpoint_keeps_supplied_skills_form(self) -> None:
        """state.skills 记调用方入参，而不是适配器归一化后的 chat._skill_roots。

        否则下一轮指纹拿归一化值与原始入参比会永远不一致 → 每轮新建会话。
        """
        store = InMemorySessionStore()
        reg, _rt = _registry()
        mgr = SessionManager(store, registry=reg)
        res = await mgr.resume_detailed(
            "k", backend="dsh", config={}, cwd="/w", skills=("/sessions/k/.skills",),
        )
        chat = res.chat
        chat.thread_id = "s-1"
        # 模拟 dsh 适配器内部归一化（resolve / 取父目录）
        chat._skill_roots = ("/normalized/root",)
        state = await mgr.checkpoint("k", chat)
        self.assertEqual(state.skills, ("/sessions/k/.skills",))
        await mgr.close_all()


if __name__ == "__main__":
    unittest.main()
