"""SessionManager 编排单测（fake runtime，零 SDK 依赖）。

覆盖 plan P0 的关键分支：
- 无状态 → 新会话（new 事件）
- home 在 → 快路径恢复（resumed，带 thread_id）
- home 丢失但 payload 在 → 慢路径 import 后恢复
- home 丢失且无 payload → state_missing + 新会话
- 指纹不符（backend/model）→ 新会话
- 第三方未声明恢复能力 → 新会话
- checkpoint 写盘、touch、detach、close_all
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from agent_harness import (
    FileSystemSessionStore,
    HarnessCapabilities,
    HarnessRegistry,
    HarnessSpec,
    InMemorySessionStore,
    SessionEvent,
    SessionManager,
    SessionState,
)


class FakeChat:
    def __init__(self, thread_id: str = "", **ctx: Any) -> None:
        self.thread_id = thread_id
        self._model = ctx.get("model", "")
        self._cwd = ctx.get("cwd", "")
        self._skill_roots = ctx.get("skills", ())
        self._permission_mode = ctx.get("sandbox", "")
        self.entered = False
        self.exited = False

    async def __aenter__(self) -> "FakeChat":
        self.entered = True
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.exited = True


class FakeRuntime:
    def __init__(self, *, home_exists: bool = True, fail_import: bool = False) -> None:
        self.home_exists = home_exists
        self.fail_import = fail_import
        self.sessions: list[dict[str, Any]] = []
        self.imported: list[SessionState] = []
        self.started = 0
        self.closed = 0

    async def start(self) -> None:
        self.started += 1

    async def close(self) -> None:
        self.closed += 1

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

    def export_session(self, session_id: str, *, portable: bool = False) -> bytes:
        return b"PK\x03\x04fake" if portable else b""

    def import_session(self, state: SessionState) -> None:
        if self.fail_import:
            raise RuntimeError("bad payload")
        self.imported.append(state)


CODEX_CAP = HarnessCapabilities(
    resume=True, resume_scope="thread", resume_requires=("session_id",),
    portable_export=True,
)


def _registry(cap: HarnessCapabilities | None = None, runtime: FakeRuntime | None = None):
    reg = HarnessRegistry()
    rt = runtime or FakeRuntime()

    def factory(*, config=None, logger=None, **_kw):
        return rt

    reg.register(HarnessSpec("codex", factory, capabilities=cap or CODEX_CAP))
    return reg, rt


class TestSessionManager(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.events: list[SessionEvent] = []
        self.store = InMemorySessionStore()

    def _manager(self, reg, store=None):
        return SessionManager(
            store or self.store,
            registry=reg,
            on_event=self.events.append,
        )

    async def test_no_state_creates_new_session(self) -> None:
        reg, rt = _registry()
        mgr = self._manager(reg)
        chat = await mgr.resume("k", backend="codex", config={}, cwd="/w")
        self.assertTrue(chat.entered)
        self.assertIsNone(rt.sessions[-1].get("thread_id"))
        self.assertEqual([e.kind for e in self.events], ["new"])
        await mgr.close_all()

    async def test_home_present_resumes_fast(self) -> None:
        reg, rt = _registry()
        await self.store.save("k", SessionState(
            backend="codex", session_id="th-1", model="m", cwd="/w",
        ))
        mgr = self._manager(reg)
        await mgr.resume("k", backend="codex", config={}, cwd="/w", model="m")
        self.assertEqual(rt.sessions[-1].get("thread_id"), "th-1")
        self.assertEqual([e.kind for e in self.events], ["resumed"])
        self.assertEqual(rt.imported, [])
        await mgr.close_all()

    async def test_home_missing_with_payload_imports(self) -> None:
        reg, rt = _registry(runtime=FakeRuntime(home_exists=False))
        await self.store.save("k", SessionState(
            backend="codex", session_id="th-1", model="m", cwd="/w",
            payload=b"PKzip",
        ))
        mgr = self._manager(reg)
        await mgr.resume("k", backend="codex", config={}, cwd="/w", model="m")
        self.assertEqual(len(rt.imported), 1)
        self.assertEqual([e.kind for e in self.events], ["resumed"])
        await mgr.close_all()

    async def test_home_missing_no_payload_marks_state_missing(self) -> None:
        reg, rt = _registry(runtime=FakeRuntime(home_exists=False))
        await self.store.save("k", SessionState(
            backend="codex", session_id="th-1", model="m", cwd="/w",
        ))
        mgr = self._manager(reg)
        await mgr.resume("k", backend="codex", config={}, cwd="/w", model="m")
        self.assertIsNone(rt.sessions[-1].get("thread_id"))
        self.assertEqual([e.kind for e in self.events], ["state_missing", "new"])
        await mgr.close_all()

    async def test_import_failure_falls_back(self) -> None:
        reg, rt = _registry(runtime=FakeRuntime(home_exists=False, fail_import=True))
        await self.store.save("k", SessionState(
            backend="codex", session_id="th-1", payload=b"PKzip",
        ))
        mgr = self._manager(reg)
        await mgr.resume("k", backend="codex", config={}, cwd="/w")
        kinds = [e.kind for e in self.events]
        self.assertIn("fallback", kinds)
        self.assertIn("new", kinds)
        await mgr.close_all()

    async def test_backend_mismatch_creates_new(self) -> None:
        reg, rt = _registry()
        await self.store.save("k", SessionState(
            backend="dsh", session_id="s1", cwd="/w",
        ))
        mgr = self._manager(reg)
        await mgr.resume("k", backend="codex", config={}, cwd="/w")
        self.assertIsNone(rt.sessions[-1].get("thread_id"))
        self.assertEqual(self.events[0].kind, "new")
        self.assertIn("backend", self.events[0].reason)
        await mgr.close_all()

    async def test_model_mismatch_respected_when_required(self) -> None:
        cap = HarnessCapabilities(
            resume=True, resume_scope="session",
            resume_requires=("session_id", "model"), portable_export=False,
        )
        reg, rt = _registry(cap=cap)
        await self.store.save("k", SessionState(
            backend="codex", session_id="s1", model="old", cwd="/w",
        ))
        mgr = self._manager(reg)
        await mgr.resume("k", backend="codex", config={}, cwd="/w", model="new")
        self.assertIsNone(rt.sessions[-1].get("thread_id"))
        self.assertIn("model", self.events[0].reason)
        await mgr.close_all()

    async def test_unsupported_backend_creates_new(self) -> None:
        reg, rt = _registry(cap=HarnessCapabilities())  # resume=False
        # 必须先有状态才能走到「能力不支持」分支；否则先命中 no_state。
        await self.store.save("k", SessionState(backend="codex", session_id="s1"))
        mgr = self._manager(reg)
        await mgr.resume("k", backend="codex", config={}, cwd="/w")
        self.assertEqual(self.events[0].reason, "resume_unsupported")
        await mgr.close_all()

    async def test_checkpoint_writes_state(self) -> None:
        reg, rt = _registry()
        mgr = self._manager(reg)
        chat = await mgr.resume("k", backend="codex", config={}, cwd="/w", model="m")
        # 模拟一轮后 thread_id 已确定
        chat.thread_id = "th-42"
        state = await mgr.checkpoint("k", chat)
        self.assertEqual(state.session_id, "th-42")
        self.assertEqual(state.backend, "codex")
        self.assertEqual(state.payload, b"")
        got = await self.store.load("k")
        assert got is not None
        self.assertEqual(got.session_id, "th-42")
        self.assertIn("created", [e.kind for e in self.events])
        # 第二次 checkpoint 不应再发 created
        await mgr.checkpoint("k", chat)
        self.assertEqual([e.kind for e in self.events].count("created"), 1)
        await mgr.close_all()

    async def test_checkpoint_portable_uses_export(self) -> None:
        reg, _ = _registry()
        mgr = self._manager(reg)
        chat = await mgr.resume("k", backend="codex", config={}, cwd="/w")
        chat.thread_id = "th-9"
        state = await mgr.checkpoint("k", chat, portable=True)
        self.assertEqual(state.payload, b"PK\x03\x04fake")
        await mgr.close_all()

    async def test_lifecycle_touch_detach_close(self) -> None:
        reg, rt = _registry()
        mgr = self._manager(reg)
        await mgr.resume("k", backend="codex", config={}, cwd="/w")
        mgr.touch("k")
        await mgr.detach("k")
        self.assertNotIn("k", mgr._live)
        await mgr.close_all()
        self.assertEqual(rt.closed, 1)

    async def test_filesystem_store_roundtrip_via_manager(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg, _ = _registry()
            store = FileSystemSessionStore(Path(td))
            mgr = self._manager(reg, store)
            chat = await mgr.resume("k", backend="codex", config={}, cwd="/w")
            chat.thread_id = "th-fs"
            await mgr.checkpoint("k", chat)
            self.assertEqual((await store.load("k")).session_id, "th-fs")
            await mgr.close_all()


if __name__ == "__main__":
    unittest.main()
