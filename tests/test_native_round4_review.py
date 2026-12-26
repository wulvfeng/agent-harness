"""1.8.0 第四轮独立审核回归：TaskAgentScope 并发身份、等待者取消隔离与关闭生命周期。"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_harness import (
    AgentEvent,
    ConversationRunner,
    EventType,
    HarnessCapabilities,
    HarnessError,
    HarnessRegistry,
    HarnessSpec,
    InMemorySessionStore,
    RuntimePool,
    SessionManager,
    TaskAgentScope,
    TurnRequest,
)
from agent_harness.backends.dsh import DshRuntime
from agent_harness.errors import HarnessTimeoutError


class _Runtime:
    def __init__(self, *, home="", start=None, close=None, backend="codex"):
        self.home = str(home)
        self.start_fn = start
        self.close_fn = close
        self.backend = backend
        self.started = 0
        self.closed = 0
        self.close_completed = 0
        self.resources: list[str] = []
        self.cleaning = asyncio.Event()
        self.sessions: list[dict] = []

    async def start(self):
        self.started += 1
        self.resources.append("partial")
        if self.start_fn is not None:
            await self.start_fn(self)

    async def close(self):
        self.closed += 1
        if self.close_fn is not None:
            await self.close_fn(self)
        else:
            self.resources.clear()
        self.close_completed += 1

    def session(self, **kwargs):
        self.sessions.append(kwargs)
        return _Chat(kwargs.get("thread_id") or "th-1", error=getattr(self, "chat_error", None))

    def session_home_exists(self, session_id: str) -> bool:
        return True

    def export_session(self, session_id: str, *, portable: bool = False) -> bytes:
        return b""

    def import_session(self, state) -> None:
        return None


class _Chat:
    def __init__(self, thread_id: str, error: BaseException | None = None):
        self.thread_id = thread_id
        self.error = error
        self._model = "m"
        self._cwd = "/w"
        self._skill_roots = ()
        self._permission_mode = ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def apply_skills(self, roots):
        return {"supported": True, "enabled": [], "changed": 0}

    async def enforce_skill_selection(self, roots, *, keep_system_skills=False):
        return {"supported": True, "enabled": [], "changed": 0}

    async def stream_events(self, prompt: str, **kwargs):
        if self.error is not None:
            raise self.error
        yield AgentEvent(
            type=EventType.TURN_COMPLETED,
            session_id=self.thread_id,
            backend="codex",
            sequence=1,
            data={"text": "ok"},
        )


class _Factory:
    def __init__(self, *, backends=("codex",), specs=None):
        self.runtimes: list[_Runtime] = []
        self.by_backend: dict[str, list[_Runtime]] = {b: [] for b in backends}
        self.specs = specs or {}
        self.reg = HarnessRegistry()
        cap = HarnessCapabilities(
            resume=True, resume_scope="thread", resume_requires=("session_id",),
            supported_model_sources=("custom", "native"), native_model_override=True,
        )
        for backend in backends:
            def factory(*, config=None, logger=None, _backend=backend, **kw):
                cfg = config or {}
                index = len(self.by_backend[_backend])
                spec_map = (
                    self.specs.get(_backend, {})
                    if isinstance(self.specs, dict) and _backend in self.specs
                    else self.specs
                )
                rt = _Runtime(
                    home=cfg.get("dsh_home") or cfg.get("codex_home") or "",
                    backend=_backend,
                    **spec_map.get(index, {}),
                )
                self.runtimes.append(rt)
                self.by_backend[_backend].append(rt)
                return rt

            self.reg.register(HarnessSpec(backend, factory, capabilities=cap))


def _controlled_start(entered: asyncio.Event, release: asyncio.Event):
    async def start(rt):
        entered.set()
        await release.wait()
    return start


def _identity_capture(rt, config, **kw):
    """把请求身份记录到 Runtime 上，便于断言并发请求未拿到错误身份。"""
    rt.home = str(config.get("dsh_home") or config.get("codex_home") or kw.get("dsh_home") or kw.get("codex_home") or "")
    rt.request_identity = (config.get("model_source", "custom"), rt.home,
                           config.get("native_identity", ""), config.get("runtime_identity") or kw.get("runtime_identity") or "")
    return rt


class ConcurrentIdentityIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_dsh_factory_concurrent_different_home_rejected(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="ah-r4-real-dsh-")
        self.addCleanup(tmp.cleanup)
        home_a = str(Path(tmp.name) / "account-A")
        home_b = str(Path(tmp.name) / "account-B")
        entered = asyncio.Event()
        release = asyncio.Event()
        created: list[DshRuntime] = []

        async def controlled_start(self_rt):
            entered.set()
            await release.wait()

        real_init = DshRuntime.__init__

        def recording_init(self_rt, *args, **kwargs):
            real_init(self_rt, *args, **kwargs)
            created.append(self_rt)

        with mock.patch.object(DshRuntime, "__init__", recording_init), \
             mock.patch.object(DshRuntime, "start", controlled_start):
            async with TaskAgentScope() as scope:
                ta = asyncio.create_task(
                    scope.get("dsh", config={"model_source": "native"}, dsh_home=home_a)
                )
                await asyncio.wait_for(entered.wait(), timeout=1.0)
                tb = asyncio.create_task(
                    scope.get("dsh", config={"model_source": "native"}, dsh_home=home_b)
                )
                await asyncio.sleep(0)
                release.set()
                a = await asyncio.wait_for(ta, timeout=1.0)
                with self.assertRaises(HarnessError):
                    await asyncio.wait_for(tb, timeout=1.0)
                self.assertEqual(a._session_home(), Path(home_a))
                self.assertEqual(a._config["dsh_home"], os.path.abspath(home_a))
                self.assertEqual(len(created), 1)
        self.assertEqual(scope._agents, {})

    async def test_same_identity_concurrent_get_shares_init(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        f = _Factory(specs={0: {"start": _controlled_start(entered, release)}})
        async with TaskAgentScope(registry=f.reg) as scope:
            tasks = [asyncio.create_task(scope.get("codex", config={"model_source": "native", "codex_home": "C:/A"}))
                     for _ in range(3)]
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            release.set()
            got = await asyncio.wait_for(asyncio.gather(*tasks), timeout=1.0)
            self.assertIs(got[0], got[1])
            self.assertIs(got[1], got[2])
            self.assertEqual(len(f.runtimes), 1)
            self.assertEqual(f.runtimes[0].started, 1)
        self.assertEqual(f.runtimes[0].closed, 1)

    async def test_concurrent_different_identities_rejected(self) -> None:
        cases = [
            ("different native home via kwargs",
             {"model_source": "native"}, {"dsh_home": "C:/A"},
             {"model_source": "native"}, {"dsh_home": "C:/B"}),
            ("different native home via config",
             {"model_source": "native", "dsh_home": "C:/A"}, {},
             {"model_source": "native", "dsh_home": "C:/B"}, {}),
            ("different runtime_identity",
             {"model_source": "native"}, {"dsh_home": "C:/A", "runtime_identity": "acc-a"},
             {"model_source": "native"}, {"dsh_home": "C:/A", "runtime_identity": "acc-b"}),
            ("different native_identity",
             {"model_source": "native", "dsh_home": "C:/A", "native_identity": "n-a"}, {},
             {"model_source": "native", "dsh_home": "C:/A", "native_identity": "n-b"}, {}),
            ("native vs custom",
             {"model_source": "native", "dsh_home": "C:/A"}, {},
             {"model_source": "custom", "model": "m"}, {}),
            ("different custom connection",
             {"model": "m1", "api_key": "k1"}, {},
             {"model": "m2", "api_key": "k2"}, {}),
        ]
        for label, cfg_a, kw_a, cfg_b, kw_b in cases:
            with self.subTest(label=label):
                entered = asyncio.Event()
                release = asyncio.Event()
                f = _Factory(backends=("codex", "dsh"), specs={0: {"start": _controlled_start(entered, release)}})
                backend = "codex" if label == "different custom connection" else "dsh"
                async with TaskAgentScope(registry=f.reg) as scope:
                    ta = asyncio.create_task(scope.get(backend, config=cfg_a, **kw_a))
                    await asyncio.wait_for(entered.wait(), timeout=1.0)
                    tb = asyncio.create_task(scope.get(backend, config=cfg_b, **kw_b))
                    await asyncio.sleep(0)
                    release.set()
                    a = await asyncio.wait_for(ta, timeout=1.0)
                    with self.assertRaises(HarnessError):
                        await asyncio.wait_for(tb, timeout=1.0)
                    self.assertEqual(len(f.by_backend[backend]), 1)
                    self.assertEqual(a.started, 1)
                self.assertEqual(a.closed, 1)

    async def test_different_backends_initialize_independently(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        f = _Factory(
            backends=("codex", "dsh"),
            specs={"codex": {0: {"start": _controlled_start(entered, release)}}},
        )
        async with TaskAgentScope(registry=f.reg) as scope:
            ta = asyncio.create_task(scope.get("codex", config={"model_source": "native"}))
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            b = await asyncio.wait_for(scope.get("dsh", config={"model_source": "native"}), timeout=1.0)
            release.set()
            a = await asyncio.wait_for(ta, timeout=1.0)
            self.assertIsNot(a, b)
            self.assertEqual(len(f.runtimes), 2)
        self.assertEqual(sorted(rt.closed for rt in f.runtimes), [1, 1])

    async def test_first_identity_fails_then_second_succeeds_sequentially(self) -> None:
        f = _Factory(specs={0: {"start": lambda rt: (_ for _ in ()).throw(RuntimeError("start boom"))}})
        async with TaskAgentScope(registry=f.reg) as scope:
            with self.assertRaises(RuntimeError):
                await scope.get("codex", config={"model_source": "native", "codex_home": "C:/A"})
            a = await scope.get("codex", config={"model_source": "native", "codex_home": "C:/B"})
            self.assertEqual(a.home, "C:/B")
            self.assertEqual(len(f.runtimes), 2)
            self.assertEqual(f.runtimes[0].closed, 1)
        self.assertEqual(a.closed, 1)

    async def test_stale_init_done_callback_does_not_delete_new_state(self) -> None:
        entered_a = asyncio.Event()
        release_a = asyncio.Event()
        f = _Factory(specs={0: {"start": _controlled_start(entered_a, release_a)}})
        scope = TaskAgentScope(registry=f.reg)
        ta = asyncio.create_task(scope.get("codex", config={"model_source": "native", "codex_home": "C:/SC-1"}))
        await asyncio.wait_for(entered_a.wait(), timeout=1.0)
        ta.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(ta, timeout=1.0)
        # 旧初始化仍在延迟清理时，新请求创建新的初始化状态
        b = await asyncio.wait_for(scope.get("codex", config={"model_source": "native", "codex_home": "C:/SC-2"}), timeout=1.0)
        release_a.set()
        await asyncio.sleep(0.02)
        self.assertEqual(b.home, "C:/SC-2")
        self.assertIs(scope._agents.get("codex"), b)
        self.assertEqual(len(f.runtimes), 2)
        self.assertEqual(f.runtimes[0].closed, 1)
        await scope.close()
        self.assertEqual(b.closed, 1)

    async def test_init_finish_racing_with_scope_close(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        f = _Factory(specs={0: {"start": _controlled_start(entered, release)}})
        scope = TaskAgentScope(registry=f.reg)
        t = asyncio.create_task(scope.get("codex", config={"model_source": "native"}))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        close_t = asyncio.create_task(scope.close())
        release.set()
        await asyncio.wait_for(close_t, timeout=1.0)
        try:
            await asyncio.wait_for(t, timeout=1.0)
        except (HarnessError, asyncio.CancelledError):
            pass
        self.assertEqual(len(f.runtimes), 1)
        self.assertEqual(f.runtimes[0].closed, 1)
        self.assertEqual(scope._agents, {})


class WaiterCancellationIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.f = _Factory(specs={0: {"start": _controlled_start(self.entered, self.release)}})
        self.cfg = {"model_source": "native", "codex_home": "C:/waiters"}

    def _make_scope(self):
        return TaskAgentScope(registry=self.f.reg)

    async def test_cancel_second_of_two_waiters(self) -> None:
        scope = self._make_scope()
        ta = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.wait_for(self.entered.wait(), timeout=1.0)
        tb = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.sleep(0)
        tb.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(tb, timeout=1.0)
        self.release.set()
        a = await asyncio.wait_for(ta, timeout=1.0)
        self.assertEqual(a.started, 1)
        self.assertEqual(len(self.f.runtimes), 1)
        await scope.close()
        self.assertEqual(a.closed, 1)
        self.assertEqual(scope._initializing, {})

    async def test_cancel_first_of_two_waiters(self) -> None:
        scope = self._make_scope()
        ta = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.wait_for(self.entered.wait(), timeout=1.0)
        tb = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.sleep(0)
        ta.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(ta, timeout=1.0)
        self.release.set()
        b = await asyncio.wait_for(tb, timeout=1.0)
        self.assertEqual(b.started, 1)
        self.assertEqual(len(self.f.runtimes), 1)
        await scope.close()
        self.assertEqual(b.closed, 1)

    async def test_cancel_two_of_three_waiters(self) -> None:
        scope = self._make_scope()
        ta = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.wait_for(self.entered.wait(), timeout=1.0)
        tb = asyncio.create_task(scope.get("codex", config=self.cfg))
        tc = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.sleep(0)
        ta.cancel(); tb.cancel()
        for t in (ta, tb):
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(t, timeout=1.0)
        self.release.set()
        c = await asyncio.wait_for(tc, timeout=1.0)
        self.assertEqual(c.started, 1)
        self.assertEqual(len(self.f.runtimes), 1)
        await scope.close()
        self.assertEqual(c.closed, 1)

    async def test_all_waiters_cancel_then_retry_immediately(self) -> None:
        scope = self._make_scope()
        ta = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.wait_for(self.entered.wait(), timeout=1.0)
        tb = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.sleep(0)
        ta.cancel(); tb.cancel(); ta.cancel()
        for t in (ta, tb):
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(t, timeout=1.0)
        # 旧任务被回收，立即重试不会继承废弃任务
        self.release.set()
        await asyncio.sleep(0.02)
        fresh = await asyncio.wait_for(scope.get("codex", config=self.cfg), timeout=1.0)
        self.assertEqual(fresh.started, 1)
        self.assertEqual(self.f.runtimes[0].closed, 1)
        self.assertEqual(len(self.f.runtimes), 2)
        await scope.close()
        self.assertEqual(fresh.closed, 1)
        self.assertEqual(scope._initializing, {})

    async def test_single_waiter_cancel_cleans_instance(self) -> None:
        scope = self._make_scope()
        ta = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.wait_for(self.entered.wait(), timeout=1.0)
        ta.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(ta, timeout=1.0)
        self.release.set()
        await asyncio.sleep(0.02)
        self.assertEqual(self.f.runtimes[0].closed, 1)
        self.assertEqual(self.f.runtimes[0].resources, [])
        self.assertEqual(scope._agents, {})
        await scope.close()

    async def test_init_failure_reaches_all_waiters_then_retry(self) -> None:
        async def failing(rt):
            self.entered.set()
            raise RuntimeError("init boom")

        f = _Factory(specs={0: {"start": failing}, 1: {}})
        scope = TaskAgentScope(registry=f.reg)
        ta = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.wait_for(self.entered.wait(), timeout=1.0)
        tb = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.sleep(0)
        for t in (ta, tb):
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(t, timeout=1.0)
        ok = await asyncio.wait_for(scope.get("codex", config=self.cfg), timeout=1.0)
        self.assertEqual(ok.started, 1)
        self.assertEqual(len(f.runtimes), 2)
        await scope.close()
        self.assertEqual(ok.closed, 1)

    async def test_start_ignores_cancel_after_all_waiters_leave(self) -> None:
        async def stubborn(rt):
            self.entered.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                await self.release.wait()

        f = _Factory(specs={0: {"start": stubborn}})
        scope = TaskAgentScope(registry=f.reg)
        t = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.wait_for(self.entered.wait(), timeout=1.0)
        t.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(t, timeout=1.0)
        self.release.set()
        await asyncio.sleep(0.02)
        self.assertEqual(scope._agents, {})
        self.assertEqual(f.runtimes[0].closed, 1)
        await scope.close()

    async def test_close_during_waiters_cancels_all_cleanly(self) -> None:
        scope = self._make_scope()
        ta = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.wait_for(self.entered.wait(), timeout=1.0)
        tb = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.sleep(0)
        await asyncio.wait_for(scope.close(), timeout=1.0)
        for t in (ta, tb):
            with self.assertRaises((asyncio.CancelledError, HarnessError)):
                await asyncio.wait_for(t, timeout=1.0)
        self.assertEqual(self.f.runtimes[0].closed, 1)
        self.assertEqual(scope._agents, {})
        self.assertEqual(scope._initializing, {})


class ScopeCloseLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_and_concurrent_close_idempotent(self) -> None:
        f = _Factory(backends=("codex", "dsh"))
        scope = TaskAgentScope(registry=f.reg)
        await scope.get("codex", config={"model_source": "native"})
        await scope.get("dsh", config={"model_source": "native"})
        await asyncio.wait_for(asyncio.gather(*[scope.close() for _ in range(3)]), timeout=1.0)
        await asyncio.wait_for(scope.close(), timeout=1.0)
        for rt in f.runtimes:
            self.assertEqual(rt.closed, 1)
        with self.assertRaises(HarnessError):
            await scope.get("codex", config={"model_source": "native"})

    async def test_one_close_waiter_cancel_others_continue(self) -> None:
        f = _Factory(specs={0: {"close": lambda rt: asyncio.sleep(0.05)}})
        scope = TaskAgentScope(registry=f.reg)
        await scope.get("codex", config={"model_source": "native"})
        c1 = asyncio.create_task(scope.close())
        c2 = asyncio.create_task(scope.close())
        await asyncio.sleep(0.01)
        c1.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(c1, timeout=1.0)
        await asyncio.wait_for(c2, timeout=1.0)
        self.assertEqual(f.runtimes[0].closed, 1)

    async def test_all_close_waiters_cancel_internal_close_continues(self) -> None:
        f = _Factory(specs={0: {"close": lambda rt: asyncio.sleep(0.05)}})
        scope = TaskAgentScope(registry=f.reg)
        await scope.get("codex", config={"model_source": "native"})
        c1 = asyncio.create_task(scope.close())
        c2 = asyncio.create_task(scope.close())
        await asyncio.sleep(0.01)
        c1.cancel(); c2.cancel()
        for c in (c1, c2):
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(c, timeout=1.0)
        await asyncio.wait_for(scope.close(), timeout=1.0)
        self.assertEqual(f.runtimes[0].closed, 1)
        self.assertEqual(scope._agents, {})

    async def test_close_cancelled_during_init_cleanup_then_retry(self) -> None:
        entered = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()

        async def controlled_start(rt):
            entered.set()
            await release.wait()

        async def controlled_close(rt):
            cleaning.set()
            await release.wait()
            rt.resources.clear()

        f = _Factory(
            backends=("codex", "dsh"),
            specs={"codex": {0: {"start": controlled_start, "close": controlled_close}}},
        )
        scope = TaskAgentScope(registry=f.reg)
        t = asyncio.create_task(scope.get("codex", config={"model_source": "native"}))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        await scope.get("dsh", config={"model_source": "native"})
        c = asyncio.create_task(scope.close())
        await asyncio.wait_for(cleaning.wait(), timeout=1.0)
        c.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(c, timeout=1.0)
        release.set()
        try:
            await asyncio.wait_for(t, timeout=1.0)
        except BaseException:
            pass
        await asyncio.wait_for(scope.close(), timeout=1.0)
        self.assertEqual(f.by_backend["dsh"][0].closed, 1)
        self.assertEqual(scope._agents, {})

    async def test_runtime_close_errors_do_not_block_other_backends(self) -> None:
        async def close_boom(rt):
            raise RuntimeError("close boom")

        f = _Factory(backends=("codex", "dsh"), specs={"codex": {0: {"close": close_boom}}})
        scope = TaskAgentScope(registry=f.reg)
        await scope.get("codex", config={"model_source": "native"})
        await scope.get("dsh", config={"model_source": "native"})
        with mock.patch("agent_harness.scope.CLOSE_TIMEOUT", 0.02):
            await asyncio.wait_for(scope.close(), timeout=1.0)
        self.assertEqual(f.runtimes[0].closed, 1)
        self.assertEqual(f.runtimes[1].closed, 1)
        self.assertEqual(f.runtimes[1].resources, [])

    async def test_runtime_close_timeout_still_bounded_and_managed(self) -> None:
        release = asyncio.Event()

        async def slow_close(rt):
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()  # 忽略取消，验证后台托管最终仍能收尾
            rt.resources.clear()

        f = _Factory(specs={0: {"close": slow_close}})
        scope = TaskAgentScope(registry=f.reg)
        await scope.get("codex", config={"model_source": "native"})
        with mock.patch("agent_harness.scope.CLOSE_TIMEOUT", 0.02):
            await asyncio.wait_for(scope.close(), timeout=1.0)
        release.set()
        for _ in range(30):
            if not f.runtimes[0].resources:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(f.runtimes[0].closed, 1)
        self.assertEqual(f.runtimes[0].resources, [])
        self.assertEqual(len(scope._bg_tasks), 0)

    async def test_get_during_and_after_close_rejected(self) -> None:
        f = _Factory()
        scope = TaskAgentScope(registry=f.reg)
        close_t = asyncio.create_task(scope.close())
        await asyncio.sleep(0)  # 让 close() 进入关闭状态
        with self.assertRaises(HarnessError):
            await scope.get("codex", config={"model_source": "native"})
        await close_t
        with self.assertRaises(HarnessError):
            await scope.get("codex", config={"model_source": "native"})
        self.assertEqual(f.runtimes, [])


class CrossLayerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-r4-cross-")
        self.addCleanup(self.tmp.cleanup)

    async def test_session_manager_cancel_and_close_all_concurrent(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        f = _Factory(specs={0: {"start": _controlled_start(entered, release)}})
        mgr = SessionManager(InMemorySessionStore(), registry=f.reg)
        t = asyncio.create_task(mgr.resume_detailed(
            "k", backend="codex", config={"model_source": "native"}, cwd=self.tmp.name, model="m",
        ))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        t.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(t, timeout=1.0)
        release.set()
        await asyncio.wait_for(mgr.close_all(), timeout=1.0)
        await asyncio.sleep(0.02)
        self.assertEqual(len(f.runtimes), 1)
        self.assertEqual(f.runtimes[0].closed, 1)

    async def test_pool_waiter_cancel_and_recovery(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        f = _Factory(specs={0: {"start": _controlled_start(entered, release)}})
        pool = RuntimePool(lambda owner, key: SessionManager(InMemorySessionStore(), registry=f.reg))
        cfg = {"model_source": "native"}

        async def use():
            async with pool.session(owner="u", key="k", backend="codex", config=cfg) as lease:
                await lease.manager.resume_detailed(
                    "k", backend="codex", config=cfg, cwd=self.tmp.name, model="m",
                )

        t = asyncio.create_task(use())
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        t2 = asyncio.create_task(use())
        await asyncio.sleep(0)
        t2.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(t2, timeout=1.0)
        release.set()
        await asyncio.wait_for(t, timeout=1.0)
        await asyncio.wait_for(pool.close_all(), timeout=1.0)
        self.assertEqual(len(f.runtimes), 1)
        self.assertEqual(f.runtimes[0].closed, 1)

    async def test_conversation_runner_startup_cancel_and_failure_recovery(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        f = _Factory(specs={0: {"start": _controlled_start(entered, release)}})
        pool = RuntimePool(lambda owner, key: SessionManager(InMemorySessionStore(), registry=f.reg))
        runner = ConversationRunner(pool, sweep_idle=False)
        cfg = {"model_source": "native"}

        async def turn():
            return [e async for e in runner.stream(
                owner="u", key="k", backend="codex", config=cfg,
                cwd=self.tmp.name, model="m", request=TurnRequest(prompt="hi"),
            )]

        t = asyncio.create_task(turn())
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        t.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(t, timeout=1.0)
        release.set()
        await asyncio.sleep(0.02)
        await asyncio.wait_for(pool.close_all(), timeout=1.0)
        self.assertEqual(f.runtimes[0].closed, 1)

    async def test_conversation_runner_failure_recycles_runtime(self) -> None:
        class TransportClosedError(RuntimeError):
            pass

        f = _Factory()
        pool = RuntimePool(lambda owner, key: SessionManager(InMemorySessionStore(), registry=f.reg))
        runner = ConversationRunner(pool, sweep_idle=False)
        cfg = {"model_source": "native"}

        async def turn():
            return [e async for e in runner.stream(
                owner="u", key="k", backend="codex", config=cfg,
                cwd=self.tmp.name, model="m", request=TurnRequest(prompt="hi"),
            )]

        first = await asyncio.wait_for(turn(), timeout=1.0)
        self.assertEqual(first[-1].type, EventType.TURN_COMPLETED)
        f.runtimes[0].chat_error = TransportClosedError("transport closed")
        with self.assertRaises(TransportClosedError):
            await asyncio.wait_for(turn(), timeout=1.0)
        f.runtimes[0].chat_error = None
        recovered = await asyncio.wait_for(turn(), timeout=1.0)
        self.assertEqual(recovered[-1].type, EventType.TURN_COMPLETED)
        self.assertEqual(len(f.runtimes), 2)
        self.assertEqual(f.runtimes[0].closed, 1)
        await asyncio.wait_for(pool.close_all(), timeout=1.0)
        self.assertEqual(f.runtimes[1].closed, 1)

    async def test_different_owners_concurrent_and_same_key_serial(self) -> None:
        f = _Factory()
        pool = RuntimePool(lambda owner, key: SessionManager(InMemorySessionStore(), registry=f.reg))
        cfg = {"model_source": "native", "codex_home": "C:/shared"}
        active = 0
        max_active = 0

        async def use(owner):
            nonlocal active, max_active
            async with pool.session(owner=owner, key="same", backend="codex", config=cfg) as lease:
                active += 1
                max_active = max(max_active, active)
                await lease.manager.resume_detailed(
                    "same", backend="codex", config=cfg, cwd=self.tmp.name, model="m",
                )
                await asyncio.sleep(0.01)
                active -= 1

        await asyncio.wait_for(asyncio.gather(use("u1"), use("u2")), timeout=1.0)
        self.assertEqual(max_active, 2)
        self.assertEqual(len(f.runtimes), 2)
        await asyncio.wait_for(pool.close_all(), timeout=1.0)
        self.assertEqual([rt.closed for rt in f.runtimes], [1, 1])

    async def test_native_custom_sequential_switch_and_same_home_identity_switch(self) -> None:
        f = _Factory()
        async with TaskAgentScope(registry=f.reg) as scope:
            a = await scope.get("codex", config={"model_source": "custom", "model": "m"})
            b = await scope.get("codex", config={"model_source": "native", "codex_home": "C:/A"})
            self.assertIsNot(a, b)
            self.assertEqual(a.closed, 1)
            c = await scope.get("codex", config={"model_source": "native", "codex_home": "C:/A"},
                                runtime_identity="acc-2")
            self.assertIsNot(b, c)
            self.assertEqual(b.closed, 1)
        self.assertEqual(c.closed, 1)
        self.assertEqual([rt.started for rt in f.runtimes], [1, 1, 1])
        self.assertEqual([rt.closed for rt in f.runtimes], [1, 1, 1])


if __name__ == "__main__":
    unittest.main()
