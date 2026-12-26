"""1.8.0 第三轮独立审核回归：工厂 Home / 有界关闭 / 取消来源 / model_source 参数矩阵。"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_harness import (
    HarnessCapabilities,
    HarnessConfigError,
    HarnessError,
    HarnessRegistry,
    HarnessSpec,
    InMemorySessionStore,
    ModelSource,
    RuntimePool,
    SessionManager,
    SessionState,
    TaskAgentScope,
    build_agent,
    create_extended_registry,
    resolve_runtime_identity,
)
from agent_harness.backends.dsh import DshRuntime, build_dsh_agent
from agent_harness.errors import HarnessUnsupportedCapabilityError
from agent_harness.model_source import effective_native_dsh_home
from tests.test_native_model_source import _FakeCodexSdk, _fake_dsh_sdk


class _PathLike:
    def __init__(self, value: str):
        self._value = value

    def __fspath__(self) -> str:
        return self._value


class _Runtime:
    def __init__(self, index: int, *, start=None, close=None, backend: str = "codex"):
        self.index = index
        self.start_fn = start
        self.close_fn = close
        self.backend = backend
        self.started = 0
        self.closed = 0
        self.resources: list[str] = []
        self.home: str = ""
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

    def session(self, **kwargs):
        self.sessions.append(kwargs)
        return _Chat(kwargs.get("thread_id") or "th-1")

    def session_home_exists(self, session_id: str) -> bool:
        return True

    def export_session(self, session_id: str, *, portable: bool = False) -> bytes:
        return b""

    def import_session(self, state) -> None:
        return None


class _Chat:
    def __init__(self, thread_id: str):
        self.thread_id = thread_id
        self._model = "m"
        self._cwd = "/w"
        self._skill_roots = ()
        self._permission_mode = ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None


def _make_registry(*, specs: dict[int, dict] | None = None, backend: str = "codex"):
    reg, grouped = _dual_registry({backend: specs or {}})
    return reg, grouped[backend]


def _dual_registry(specs_by_backend: dict[str, dict[int, dict]]):
    reg = HarnessRegistry()
    grouped: dict[str, list[_Runtime]] = {b: [] for b in specs_by_backend}
    for backend, specs in specs_by_backend.items():
        cap = HarnessCapabilities(
            resume=True, resume_scope="thread", resume_requires=("session_id",),
            supported_model_sources=("custom", "native"), native_model_override=True,
        )

        def factory(*, config=None, logger=None, _backend=backend, _specs=specs, **kw):
            index = len(grouped[_backend])
            rt = _Runtime(index, **_specs.get(index, {}), backend=_backend)
            home = (config or {}).get("dsh_home") or (config or {}).get("codex_home") or ""
            rt.home = str(home)
            grouped[_backend].append(rt)
            return rt

        reg.register(HarnessSpec(backend, factory, capabilities=cap))
    return reg, grouped


class DshFactoryHomeOverrideTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-r3-home-")
        self.addCleanup(self.tmp.cleanup)
        self.host = str(Path(self.tmp.name) / "host-A")
        self.home_b = str(Path(self.tmp.name) / "account-B")
        self.home_c = str(Path(self.tmp.name) / "account-C")
        patch = mock.patch.dict(
            os.environ,
            {"DSH_HOME": self.host, "CODEX_HOME": self.host,
             "AGENT_HARNESS_CACHE_DIR": str(Path(self.tmp.name) / "cache")},
            clear=False,
        )
        patch.start()
        self.addCleanup(patch.stop)

    def _captured_sdk_home(self, config, **overrides) -> str:
        rt = build_dsh_agent(config=config, **overrides)
        fake = _fake_dsh_sdk()
        with mock.patch.dict(sys.modules, {"deepseek_harness": fake}):
            h = rt._spawn_blocking(_Slot(cwd=self.tmp.name))
        return str(h.config.kwargs["dsh_home"])

    def test_factory_override_home_takes_effect_via_build_agent(self) -> None:
        cfg = {"model_source": "native"}
        agent = build_agent("dsh", config=cfg, dsh_home=self.home_b)
        expected = effective_native_dsh_home({"model_source": "native", "dsh_home": self.home_b})
        self.assertEqual(str(agent._session_home()), expected)
        self.assertEqual(agent._config["dsh_home"], expected)
        self.assertEqual(self._captured_sdk_home(cfg, dsh_home=self.home_b), expected)
        self.assertEqual(os.environ["DSH_HOME"], self.host)

    def test_direct_factory_override_home_and_config_home(self) -> None:
        cfg_only = {"model_source": "native", "dsh_home": self.home_b}
        rt = build_dsh_agent(config=cfg_only)
        self.assertEqual(rt._config["dsh_home"], effective_native_dsh_home(cfg_only))
        rt2 = build_dsh_agent(config={"model_source": "native"}, dsh_home=self.home_b)
        self.assertEqual(rt2._config["dsh_home"], effective_native_dsh_home(cfg_only))
        self.assertEqual(str(rt2._session_home()), str(rt._session_home()))
        self.assertEqual(rt2._patch_dir(), rt._patch_dir())

    def test_same_and_conflicting_config_vs_override_home(self) -> None:
        same = build_dsh_agent(
            config={"model_source": "native", "dsh_home": self.home_b},
            dsh_home=self.home_b,
        )
        self.assertEqual(same._config["dsh_home"], effective_native_dsh_home({"dsh_home": self.home_b}))
        with self.assertRaises(HarnessConfigError) as ctx:
            build_dsh_agent(
                config={"model_source": "native", "dsh_home": self.home_b},
                dsh_home=self.home_c,
            )
        self.assertIn("工厂参数.dsh_home", str(ctx.exception))
        self.assertNotIn(self.home_b, str(ctx.exception))
        self.assertNotIn(self.home_c, str(ctx.exception))

    def test_path_str_pathlike_and_relative_equivalence(self) -> None:
        expected = effective_native_dsh_home({"dsh_home": self.home_b})
        for raw in (self.home_b, Path(self.home_b), _PathLike(self.home_b)):
            with self.subTest(raw=type(raw).__name__):
                rt = build_dsh_agent(config={"model_source": "native"}, dsh_home=raw)
                self.assertEqual(rt._config["dsh_home"], expected)
                self.assertEqual(resolve_runtime_identity("dsh", {"model_source": "native", "dsh_home": raw}),
                                 resolve_runtime_identity("dsh", {"model_source": "native", "dsh_home": self.home_b}))
        with mock.patch("os.getcwd", return_value=self.tmp.name):
            rel = os.path.join(os.path.basename(self.tmp.name), "account-B")
            rt_rel = build_dsh_agent(config={"model_source": "native"}, dsh_home=rel)
            self.assertEqual(rt_rel._config["dsh_home"], os.path.abspath(rel))

    def test_nested_home_and_factory_conflict_rejected(self) -> None:
        with self.assertRaises(HarnessConfigError):
            build_dsh_agent(
                config={"model_source": "native", "extra": {"dsh_home": self.home_b}},
                dsh_home=self.home_c,
            )
        same = build_dsh_agent(
            config={"model_source": "native", "extra": {"dsh_home": self.home_b}},
            dsh_home=self.home_b,
        )
        self.assertEqual(same._config["dsh_home"], effective_native_dsh_home({"dsh_home": self.home_b}))

    def test_native_portable_protection_with_factory_home(self) -> None:
        home = Path(self.home_b)
        (home / "profiles").mkdir(parents=True)
        (home / "profiles" / "review.txt").write_text("review-only", encoding="utf-8")
        rt = build_dsh_agent(config={"model_source": "native"}, dsh_home=str(home))
        self.assertEqual(rt.export_session("t", portable=True), b"")
        with self.assertRaises(HarnessConfigError):
            rt.import_session(SessionState(backend="dsh", session_id="t", payload=b"PK\x05\x06"))
        self.assertEqual((home / "profiles" / "review.txt").read_text(encoding="utf-8"), "review-only")

    def test_custom_home_override_compat(self) -> None:
        rt = build_dsh_agent(config={"dsh_home": self.home_b}, dsh_home=self.home_c)
        self.assertEqual(rt._config["dsh_home"], self.home_c)

    def test_llm_rejects_home_kwarg_and_codex_home_kwarg_works(self) -> None:
        reg = create_extended_registry(acp=True, llm=True)
        with self.assertRaises(HarnessConfigError):
            build_agent("llm", config={"model_source": "custom"}, dsh_home=self.home_b, registry=reg)
        with _FakeCodexSdk():
            with self.assertRaises(HarnessConfigError):
                build_agent("codex", config={"model_source": "native", "codex_home": self.home_b},
                            codex_home=self.home_c)
            agent = build_agent("codex", config={"model_source": "native"}, codex_home=self.home_b)
            self.assertEqual(agent._config.env["CODEX_HOME"], os.path.abspath(self.home_b))
            self.assertEqual(agent._codex_home, os.path.abspath(self.home_b))


class ScopeFactoryHomeIdentityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-r3-scope-home-")
        self.addCleanup(self.tmp.cleanup)
        self.host = str(Path(self.tmp.name) / "host-A")
        self.home_b = str(Path(self.tmp.name) / "account-B")
        self.home_c = str(Path(self.tmp.name) / "account-C")
        self.env = mock.patch.dict(os.environ, {"DSH_HOME": self.host}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    async def test_scope_kwargs_home_switch_rebuilds_and_identity_matches(self) -> None:
        reg, rts = _make_registry(backend="dsh")
        cfg = {"model_source": "native"}
        async with TaskAgentScope(registry=reg) as scope:
            a = await scope.get("dsh", config=cfg, dsh_home=self.home_b)
            a2 = await scope.get("dsh", config=cfg, dsh_home=self.home_b)
            self.assertIs(a, a2)
            self.assertEqual(len(rts), 1)
            self.assertEqual(a.home, effective_native_dsh_home({"dsh_home": self.home_b}))
            b = await scope.get("dsh", config=cfg, dsh_home=self.home_c)
            self.assertIsNot(b, a)
            self.assertEqual(len(rts), 2)
            self.assertEqual(rts[0].closed, 1)
            self.assertEqual(b.home, effective_native_dsh_home({"dsh_home": self.home_c}))
        self.assertEqual(rts[1].closed, 1)


class ModelSourceKwargMatrixTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.reg = create_extended_registry(acp=True, llm=True)
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-r3-matrix-")
        self.addCleanup(self.tmp.cleanup)

    def _base_cfg(self, backend: str) -> dict:
        if backend == "llm":
            return {"protocol": "openai-chat", "base_url": "https://example.invalid", "api_key": "k"}
        if backend == "acp":
            return {"acp": {"command": "fake-acp"}}
        return {}

    @staticmethod
    def _source_value(inst) -> str:
        raw = getattr(inst, "_model_source", "custom")
        return str(getattr(raw, "value", raw))

    async def test_all_six_backends_consistent(self) -> None:
        with _FakeCodexSdk():
            for backend in ("codex", "dsh", "codex-acp", "dsh-acp", "acp", "llm"):
                with self.subTest(backend=backend):
                    base = self._base_cfg(backend)
                    native = dict(base, model_source="native")
                    custom = dict(base, model_source="custom")
                    supports_native = backend != "llm"
                    # 1/2/3: omit / explicit custom / custom+custom
                    for kw in ({}, {"model_source": "custom"}, {"model_source": ModelSource.CUSTOM}):
                        if kw:
                            with self.assertRaises(HarnessConfigError):
                                build_agent(backend, config=base, registry=self.reg, **kw)
                        else:
                            inst = build_agent(backend, config=base, registry=self.reg)
                            self.assertEqual(self._source_value(inst), "custom")
                    for kw in ({}, {"model_source": "custom"}, {"model_source": ModelSource.CUSTOM}):
                        inst = build_agent(backend, config=custom, registry=self.reg, **kw)
                        self.assertEqual(self._source_value(inst), "custom")
                    # 4/5/6: native+native, native+custom, custom+native
                    if supports_native:
                        inst = build_agent(backend, config=native, model_source="native", registry=self.reg)
                        self.assertEqual(self._source_value(inst), "native")
                        for cfg, kw in ((native, {"model_source": "custom"}), (custom, {"model_source": "native"})):
                            with self.assertRaises(HarnessConfigError):
                                build_agent(backend, config=cfg, registry=self.reg, **kw)
                    else:
                        with self.assertRaises(HarnessUnsupportedCapabilityError):
                            build_agent(backend, config=native, model_source="native", registry=self.reg)
                        with self.assertRaises(HarnessConfigError):
                            build_agent(backend, config=custom, model_source="native", registry=self.reg)
                    # 7: kwargs-only native never switches mode
                    with self.assertRaises(HarnessConfigError):
                        build_agent(backend, config=base, model_source="native", registry=self.reg)
                    # 8/9: invalid string / enum equivalence
                    with self.assertRaises(HarnessConfigError):
                        build_agent(backend, config=custom, model_source="bogus", registry=self.reg)
                    inst = build_agent(backend, config=custom, model_source=ModelSource.CUSTOM, registry=self.reg)
                    self.assertEqual(self._source_value(inst), "custom")
                    # 10/11: acp.model_source consistency and conflict
                    if backend in ("acp", "codex-acp", "dsh-acp"):
                        nested = dict(base)
                        nested["acp"] = dict(base.get("acp", {}), model_source="custom")
                        inst = build_agent(backend, config=nested, registry=self.reg)
                        self.assertEqual(self._source_value(inst), "custom")
                        with self.assertRaises(HarnessConfigError):
                            build_agent(backend, config=dict(nested, model_source="native"), registry=self.reg)
                    # 12: normal kwargs still forwarded (codex/dsh accept user_input_handler)
                    if backend in ("codex", "dsh"):
                        handler = object()
                        inst = build_agent(backend, config=custom, user_input_handler=handler, registry=self.reg)
                        self.assertIs(getattr(inst, "_user_input_handler", handler), handler)
                    else:
                        inst = build_agent(backend, config=custom, registry=self.reg)
                        self.assertEqual(self._source_value(inst), "custom")

    async def test_third_party_factory_kwargs_untouched(self) -> None:
        seen: list[dict] = []
        reg = HarnessRegistry()

        def factory(*, config=None, logger=None, **kw):
            seen.append(dict(kw))
            return _Runtime(0)

        reg.register(HarnessSpec("third-party", factory, capabilities=HarnessCapabilities(
            supported_model_sources=("custom", "native"),
        )))
        build_agent("third-party", config={"model_source": "custom"},
                    model_source="custom", custom_option="ok", registry=reg)
        self.assertEqual(seen, [{"custom_option": "ok"}])


class ScopeBoundedCloseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.cfg = {"model_source": "native"}

    async def test_stuck_start_close_is_bounded_and_cleans_instance(self) -> None:
        entered = asyncio.Event()

        async def stuck(rt):
            entered.set()
            await asyncio.Event().wait()

        reg, rts = _make_registry(specs={0: {"start": stuck}})
        scope = TaskAgentScope(registry=reg)
        with mock.patch("agent_harness.scope.CLOSE_TIMEOUT", 0.02):
            t = asyncio.create_task(scope.get("codex", config=self.cfg))
            try:
                await asyncio.wait_for(entered.wait(), timeout=1.0)
                c = asyncio.create_task(scope.close())
                await asyncio.wait_for(c, timeout=0.5)
                self.assertEqual(rts[0].closed, 1)
                self.assertEqual(rts[0].resources, [])
                self.assertEqual(len(scope._initializing), 0)
                self.assertEqual(len(scope._bg_tasks), 0)
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(t, timeout=0.5)
            finally:
                t.cancel()
                try:
                    await asyncio.wait_for(t, timeout=0.5)
                except BaseException:
                    pass

    async def test_start_that_ignores_cancel_does_not_block_close(self) -> None:
        entered = asyncio.Event()
        stop = asyncio.Event()

        async def stubborn(rt):
            entered.set()
            while not stop.is_set():
                try:
                    await stop.wait()
                except asyncio.CancelledError:
                    continue

        reg, rts = _make_registry(specs={0: {"start": stubborn}})
        scope = TaskAgentScope(registry=reg)
        with mock.patch("agent_harness.scope.CLOSE_TIMEOUT", 0.02):
            t = asyncio.create_task(scope.get("codex", config=self.cfg))
            try:
                await asyncio.wait_for(entered.wait(), timeout=1.0)
                await asyncio.wait_for(scope.close(), timeout=0.5)
                self.assertEqual(len(scope._agents), 0)
            finally:
                # 该 Fake SDK 忽略取消，测试结束时显式放行其循环避免任务泄漏
                stop.set()
                t.cancel()
                try:
                    await asyncio.wait_for(t, timeout=0.5)
                except BaseException:
                    pass

    async def test_start_cancel_then_returns_success_not_cached(self) -> None:
        entered = asyncio.Event()

        async def cancel_then_ok(rt):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return

        reg, rts = _make_registry(specs={0: {"start": cancel_then_ok}})
        scope = TaskAgentScope(registry=reg)
        t = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        t.cancel()
        with self.assertRaises((asyncio.CancelledError, HarnessError)):
            await asyncio.wait_for(t, timeout=1.0)
        await asyncio.wait_for(scope.close(), timeout=1.0)
        self.assertEqual(len(rts), 1)
        self.assertEqual(rts[0].closed, 1)
        self.assertEqual(scope._agents, {})

    async def test_close_and_start_success_race_no_orphan(self) -> None:
        release = asyncio.Event()
        entered = asyncio.Event()

        async def pausable(rt):
            entered.set()
            await release.wait()

        reg, rts = _make_registry(specs={0: {"start": pausable}})
        scope = TaskAgentScope(registry=reg)
        t = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        close_t = asyncio.create_task(scope.close())
        release.set()
        await asyncio.wait_for(close_t, timeout=1.0)
        try:
            await asyncio.wait_for(t, timeout=1.0)
        except (HarnessError, asyncio.CancelledError):
            pass
        self.assertEqual(len(rts), 1)
        self.assertEqual(rts[0].closed, 1)
        self.assertEqual(scope._agents, {})
        self.assertEqual(len(scope._bg_tasks), 0)

    async def test_same_backend_concurrent_get_and_different_backends(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def pausable(rt):
            entered.set()
            await release.wait()

        reg, grouped = _dual_registry({
            "codex": {0: {"start": pausable}},
            "dsh": {0: {"start": pausable}},
        })
        rts_a, rts_b = grouped["codex"], grouped["dsh"]
        scope = TaskAgentScope(registry=reg)
        tasks = [asyncio.create_task(scope.get("codex", config=self.cfg)) for _ in range(3)]
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        dsh_task = asyncio.create_task(scope.get("dsh", config=self.cfg))
        await asyncio.sleep(0)
        release.set()
        got = await asyncio.wait_for(asyncio.gather(*tasks, dsh_task), timeout=1.0)
        self.assertIs(got[0], got[1])
        self.assertIs(got[1], got[2])
        self.assertIsNot(got[0], got[3])
        self.assertEqual(len(rts_a), 1)
        self.assertEqual(len(rts_b), 1)
        close_tasks = [asyncio.create_task(scope.close()) for _ in range(3)]
        await asyncio.wait_for(asyncio.gather(*close_tasks), timeout=1.0)
        self.assertEqual(rts_a[0].closed, 1)
        self.assertEqual(rts_b[0].closed, 1)
        with self.assertRaises(HarnessError):
            await scope.get("codex", config=self.cfg)

    async def test_one_stuck_backend_does_not_block_other_cleanup(self) -> None:
        entered = asyncio.Event()

        async def stuck(rt):
            entered.set()
            await asyncio.Event().wait()

        reg, grouped = _dual_registry({
            "codex": {0: {"start": stuck}},
            "dsh": {},
        })
        rts_a, rts_b = grouped["codex"], grouped["dsh"]
        scope = TaskAgentScope(registry=reg)
        t = asyncio.create_task(scope.get("codex", config=self.cfg))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        await scope.get("dsh", config=self.cfg)
        self.assertEqual(len(rts_b), 1)
        with mock.patch("agent_harness.scope.CLOSE_TIMEOUT", 0.02):
            await asyncio.wait_for(scope.close(), timeout=0.5)
        self.assertEqual(rts_b[0].closed, 1)
        self.assertEqual(len(scope._agents), 0)
        t.cancel()
        try:
            await asyncio.wait_for(t, timeout=0.5)
        except BaseException:
            pass

    async def test_runtime_pool_releases_initializing_manager(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="ah-r3-pool-")
        self.addCleanup(tmp.cleanup)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def stuck(rt):
            entered.set()
            await release.wait()

        reg, rts = _make_registry(specs={0: {"start": stuck}})
        pool = RuntimePool(lambda owner, key: SessionManager(InMemorySessionStore(), registry=reg))

        async def run():
            async with pool.session(owner="u", key="k", backend="codex", config=self.cfg) as lease:
                await lease.manager.resume_detailed(
                    "k", backend="codex", config=self.cfg, cwd=tmp.name, model="m",
                )

        t = asyncio.create_task(run())
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        await asyncio.wait_for(pool.close_all(), timeout=0.5)
        release.set()
        try:
            await asyncio.wait_for(t, timeout=0.5)
        except BaseException:
            pass
        self.assertEqual(len(rts), 1)
        self.assertEqual(rts[0].closed, 1)


class CleanupCancellationSemanticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.cfg = {"model_source": "native"}
        self.original = ValueError("start failed")

    def _scope(self, specs):
        reg, rts = _make_registry(specs=specs)
        return TaskAgentScope(registry=reg), rts

    async def test_close_ok_keeps_start_exception(self) -> None:
        scope, rts = self._scope({0: {"start": lambda rt: (_ for _ in ()).throw(self.original)}})
        async with scope:
            with self.assertRaises(ValueError) as ctx:
                await scope.get("codex", config=self.cfg)
            self.assertIs(ctx.exception, self.original)
            self.assertEqual((rts[0].started, rts[0].closed), (1, 1))
            self.assertEqual(len(scope._bg_tasks), 0)

    async def test_close_runtime_error_keeps_start_exception(self) -> None:
        async def start(rt):
            raise self.original

        async def close(rt):
            raise RuntimeError("close boom")

        scope, rts = self._scope({0: {"start": start, "close": close}})
        async with scope:
            with self.assertRaises(ValueError) as ctx:
                await scope.get("codex", config=self.cfg)
            self.assertIs(ctx.exception, self.original)
        self.assertEqual((rts[0].started, rts[0].closed), (1, 1))
        self.assertEqual(len(scope._bg_tasks), 0)

    async def test_close_cancelled_error_keeps_start_exception(self) -> None:
        async def start(rt):
            raise self.original

        async def close(rt):
            rt.resources.clear()
            raise asyncio.CancelledError()

        scope, rts = self._scope({0: {"start": start, "close": close}})
        async with scope:
            with self.assertRaises(ValueError) as ctx:
                await scope.get("codex", config=self.cfg)
            self.assertIs(ctx.exception, self.original)
            self.assertEqual(asyncio.current_task().cancelling(), 0)
        self.assertEqual((rts[0].started, rts[0].closed), (1, 1))
        self.assertEqual(rts[0].resources, [])
        self.assertEqual(len(scope._bg_tasks), 0)

    async def test_close_timeout_keeps_start_exception_and_manages_bg(self) -> None:
        async def start(rt):
            raise self.original

        async def close(rt):
            await asyncio.sleep(0.1)
            rt.resources.clear()

        scope, rts = self._scope({0: {"start": start, "close": close}})
        with mock.patch("agent_harness.scope.CLOSE_TIMEOUT", 0.02):
            async with scope:
                with self.assertRaises(ValueError) as ctx:
                    await scope.get("codex", config=self.cfg)
                self.assertIs(ctx.exception, self.original)
            self.assertGreaterEqual(len(scope._bg_tasks), 1)
        for _ in range(30):
            if not rts[0].resources:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(rts[0].resources, [])
        self.assertEqual(len(scope._bg_tasks), 0)

    async def test_start_cancelled_propagates_and_cleans(self) -> None:
        async def start(rt):
            raise asyncio.CancelledError()

        scope, rts = self._scope({0: {"start": start}})
        async with scope:
            with self.assertRaises(asyncio.CancelledError):
                await scope.get("codex", config=self.cfg)
        self.assertEqual((rts[0].started, rts[0].closed), (1, 1))
        self.assertEqual(rts[0].resources, [])

    async def test_external_cancel_during_cleanup_propagates_and_keeps_chain(self) -> None:
        async def start(rt):
            raise self.original

        async def close(rt):
            await asyncio.sleep(0.2)
            rt.resources.clear()

        scope, rts = self._scope({0: {"start": start, "close": close}})
        with mock.patch("agent_harness.scope.CLOSE_TIMEOUT", 5.0):
            async with scope:
                task = asyncio.create_task(scope.get("codex", config=self.cfg))
                await asyncio.sleep(0.02)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertIsInstance(task.cancelling(), int)
        for _ in range(40):
            if not rts[0].resources:
                break
            await asyncio.sleep(0.02)
        self.assertEqual((rts[0].started, rts[0].closed), (1, 1))
        self.assertEqual(rts[0].resources, [])
        self.assertEqual(len(scope._bg_tasks), 0)

    async def test_repeated_cancel_during_cleanup_no_duplicate_close(self) -> None:
        async def start(rt):
            raise self.original

        async def close(rt):
            await asyncio.sleep(0.1)
            rt.resources.clear()

        scope, rts = self._scope({0: {"start": start, "close": close}})
        with mock.patch("agent_harness.scope.CLOSE_TIMEOUT", 5.0):
            async with scope:
                task = asyncio.create_task(scope.get("codex", config=self.cfg))
                await asyncio.sleep(0.01)
                task.cancel()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        for _ in range(30):
            if not rts[0].resources:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(rts[0].closed, 1)
        self.assertEqual(rts[0].resources, [])
        self.assertEqual(len(scope._bg_tasks), 0)


# _Slot 供 _captured_sdk_home 使用（函数内导入避免顶层拉起 DSH SDK 依赖）
from agent_harness.backends.dsh import _Slot  # noqa: E402

if __name__ == "__main__":
    unittest.main()
