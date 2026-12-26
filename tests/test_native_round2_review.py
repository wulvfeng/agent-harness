"""1.8.0 第二轮独立审核回归：工厂覆盖 / Home 优先级 / 启动清理 / 池身份语义。"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from agent_harness import (
    AgentEvent,
    ConversationRunner,
    EventType,
    HarnessCapabilities,
    HarnessConfigError,
    HarnessRegistry,
    HarnessSpec,
    InMemorySessionStore,
    ModelSource,
    RuntimePool,
    SessionManager,
    SessionState,
    TaskAgentScope,
    TurnRequest,
    build_agent,
    config_fingerprint,
    create_extended_registry,
    resolve_pool_fingerprint,
    resolve_runtime_identity,
)
from agent_harness.backends.dsh import DshRuntime, build_dsh_agent
from agent_harness.backends.acp.presets import resolve_launch_env
from agent_harness.errors import HarnessError
from agent_harness.identity import (
    ResolvedIdentity,
    effective_runtime_identity,
    make_resolved_identity,
)
from agent_harness.model_source import (
    effective_native_codex_home,
    effective_native_dsh_home,
    has_explicit_native_home,
)
from tests.test_native_model_source import _FakeCodexSdk, _fake_dsh_sdk


class _CountingRuntime:
    def __init__(self, index: int, *, start_error=None, close_error=None,
                 close_delay=0.0, cancel_on_cleanup=False, close_timeout=0.0):
        self.index = index
        self.start_error = start_error
        self.close_error = close_error
        self.close_delay = close_delay
        self.cancel_on_cleanup = cancel_on_cleanup
        self.close_timeout = close_timeout
        self.started = 0
        self.closed = 0
        self.close_completed = 0
        self.resources: list[str] = []
        self.sessions: list[dict] = []

    async def start(self):
        self.started += 1
        self.resources.append("partial-resource")
        if self.start_error is not None:
            raise self.start_error

    async def close(self):
        self.closed += 1
        if self.close_delay:
            await asyncio.sleep(self.close_delay)
        if self.cancel_on_cleanup:
            raise asyncio.CancelledError()
        if self.close_timeout:
            await asyncio.sleep(self.close_timeout)
        if self.close_error is not None:
            raise self.close_error
        self.resources.clear()
        self.close_completed += 1

    def session(self, **kwargs):
        self.sessions.append(kwargs)
        return _MiniChat(kwargs.get("thread_id") or "th-1")

    def session_home_exists(self, session_id: str) -> bool:
        return True

    def export_session(self, session_id: str, *, portable: bool = False) -> bytes:
        return b""

    def import_session(self, state) -> None:
        return None


class _MiniChat:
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

    async def apply_skills(self, roots):
        return {"supported": True, "enabled": [], "changed": 0}

    async def enforce_skill_selection(self, roots, *, keep_system_skills=False):
        return {"supported": True, "enabled": [], "changed": 0}

    async def stream_events(self, prompt: str, **kwargs):
        yield AgentEvent(
            type=EventType.TURN_COMPLETED,
            session_id=self.thread_id,
            backend="codex",
            sequence=1,
            data={"text": "ok"},
        )


def _make_registry(specs: dict[int, dict] | None = None, *, backend: str = "codex"):
    cap = HarnessCapabilities(
        resume=True, resume_scope="thread", resume_requires=("session_id",),
        supported_model_sources=("custom", "native"), native_model_override=True,
    )
    reg = HarnessRegistry()
    runtimes: list[_CountingRuntime] = []

    def factory(*, config=None, logger=None, **kw):
        index = len(runtimes)
        rt = _CountingRuntime(index, **(specs or {}).get(index, {}))
        runtimes.append(rt)
        return rt

    reg.register(HarnessSpec(backend, factory, capabilities=cap))
    return reg, runtimes


class DshFactoryOverrideGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-r2-factory-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "native-home"
        (self.home / "profiles").mkdir(parents=True)
        (self.home / "profiles" / "review.txt").write_text("review-only", encoding="utf-8")
        self.cfg = {"model_source": "native", "dsh_home": str(self.home)}
        patch = mock.patch.dict(
            os.environ,
            {"DSH_HOME": "", "CODEX_HOME": "", "AGENT_HARNESS_CACHE_DIR": str(Path(self.tmp.name) / "cache")},
            clear=False,
        )
        patch.start()
        self.addCleanup(patch.stop)

    def _snapshot(self) -> set[str]:
        return {p.relative_to(self.home).as_posix() for p in self.home.rglob("*")}

    def test_build_agent_rejects_native_to_custom_override(self) -> None:
        before = self._snapshot()
        with mock.patch.object(DshRuntime, "_validate_environment", side_effect=AssertionError("SDK must not start")):
            with self.assertRaises(HarnessConfigError) as ctx:
                build_agent("dsh", config=self.cfg, model_source="custom")
        self.assertIn("model_source", str(ctx.exception))
        self.assertNotIn("review-only", str(ctx.exception))
        self.assertEqual(self._snapshot(), before)

    def test_build_dsh_agent_direct_rejects_mode_override(self) -> None:
        with self.assertRaises(HarnessConfigError):
            build_dsh_agent(config=self.cfg, model_source="custom")

    def test_custom_to_native_override_rejected(self) -> None:
        with self.assertRaises(HarnessConfigError):
            build_agent("dsh", config={"model_source": "custom"}, model_source="native")
        with self.assertRaises(HarnessConfigError):
            build_dsh_agent(config={}, model_source="native")

    def test_same_model_source_repeated_allowed_and_protected(self) -> None:
        agent = build_agent("dsh", config=self.cfg, model_source="native")
        self.assertEqual(agent._model_source, ModelSource.NATIVE)
        self.assertEqual(agent.export_session("test", portable=True), b"")

    def test_invalid_model_source_rejected_early(self) -> None:
        for value in ("bogus", 123, "NATIVE_TOO"):
            with self.subTest(value=value):
                with self.assertRaises(HarnessConfigError):
                    build_agent("dsh", config=self.cfg, model_source=value)

    def test_home_config_and_override_conflict_rejected(self) -> None:
        other = str(Path(self.tmp.name) / "other-home")
        with self.assertRaises(HarnessConfigError) as ctx:
            build_agent("dsh", config=self.cfg, dsh_home=other)
        self.assertIn("工厂参数.dsh_home", str(ctx.exception))
        self.assertNotIn(other, str(ctx.exception))
        # extra.dsh_home 嵌套冲突也必须拒绝
        with self.assertRaises(HarnessConfigError):
            build_dsh_agent(config=self.cfg, extra={"dsh_home": other})

    def test_native_rejects_model_auth_overrides(self) -> None:
        cases = [
            {"api_key": "sk-secret"},
            {"base_url": "https://example.invalid"},
            {"provider": "custom-provider"},
            {"provider_id": "custom-provider", "protocol": "openai-chat"},
            {"model_catalog": [{"id": "x"}]},
            {"extra_env": {"DEEPSEEK_API_KEY": "sk-secret"}},
            {"mcp_env": {"DEEPSEEK_BASE_URL": "https://example.invalid"}},
            {"mcp_env": {"DOCS_TOKEN": "ok", "DSH_HOME": "C:/other"}},
        ]
        for override in cases:
            with self.subTest(override=list(override)):
                with self.assertRaises(HarnessConfigError) as ctx:
                    build_dsh_agent(config=self.cfg, **override)
                self.assertNotIn("sk-secret", str(ctx.exception))
                self.assertNotIn("example.invalid", str(ctx.exception))

    def test_native_portable_export_and_import_protected(self) -> None:
        agent = build_dsh_agent(config=self.cfg)
        self.assertEqual(agent._session_home(), self.home)
        self.assertEqual(agent.export_session("test", portable=True), b"")
        state = SessionState(
            backend="dsh", session_id="test", cwd="/w",
            payload=b"PK\x05\x06" + b"\x00" * 18,
        )
        with self.assertRaises(HarnessConfigError):
            agent.import_session(state)
        self.assertEqual(self._snapshot(), {"profiles", "profiles/review.txt"})

    def test_custom_portable_import_export_unchanged(self) -> None:
        custom_home = Path(self.tmp.name) / "custom-home"
        custom_home.mkdir()
        agent = build_dsh_agent(config={"extra": {"dsh_home": str(custom_home)}})
        (custom_home / "profiles").mkdir()
        (custom_home / "profiles" / "info.txt").write_text("custom-data", encoding="utf-8")
        payload = agent.export_session("test", portable=True)
        self.assertTrue(payload)
        with zipfile.ZipFile(__import__("io").BytesIO(payload)) as zf:
            self.assertIn("profiles/info.txt", zf.namelist())
        agent.import_session(SessionState(backend="dsh", session_id="test", payload=payload))
        self.assertEqual((custom_home / "profiles" / "info.txt").read_text(encoding="utf-8"), "custom-data")

    def test_other_factory_entries_reject_mode_override(self) -> None:
        reg = create_extended_registry(acp=True, llm=True)
        with self.assertRaises(HarnessConfigError):
            build_agent("llm", registry=reg, config={"model_source": "custom"}, model_source="native")
        with self.assertRaises(HarnessConfigError):
            build_agent("acp", registry=reg, config={"acp": {"command": "fake"}, "model_source": "custom"},
                        model_source="native")
        with _FakeCodexSdk():
            with self.assertRaises(HarnessConfigError):
                build_agent("codex", config={"model_source": "native", "codex_home": str(Path(self.tmp.name) / "ch")},
                            model_source="custom")


class NativeHomePriorityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-r2-home-")
        self.addCleanup(self.tmp.cleanup)
        self.host_a = str(Path(self.tmp.name) / "host-A")
        self.host_c = str(Path(self.tmp.name) / "host-C")
        self.explicit_b = str(Path(self.tmp.name) / "explicit-B")
        patch = mock.patch.dict(
            os.environ,
            {"CODEX_HOME": self.host_a, "DSH_HOME": self.host_a,
             "AGENT_HARNESS_CACHE_DIR": str(Path(self.tmp.name) / "cache")},
            clear=False,
        )
        patch.start()
        self.addCleanup(patch.stop)

    def test_explicit_home_overrides_host_env_for_codex_and_dsh(self) -> None:
        cfg_c = {"model_source": "native", "codex_home": self.explicit_b}
        cfg_d = {"model_source": "native", "dsh_home": self.explicit_b}
        self.assertEqual(effective_native_codex_home(cfg_c), os.path.abspath(self.explicit_b))
        self.assertEqual(effective_native_dsh_home(cfg_d), os.path.abspath(self.explicit_b))
        self.assertTrue(has_explicit_native_home("codex", cfg_c))
        self.assertTrue(has_explicit_native_home("dsh", cfg_d))
        with _FakeCodexSdk():
            from agent_harness.backends.codex import build_codex_agent

            agent = build_codex_agent(config=cfg_c)
            self.assertEqual(agent._config.env["CODEX_HOME"], os.path.abspath(self.explicit_b))
            self.assertEqual(agent._codex_home, os.path.abspath(self.explicit_b))
            self.assertEqual(effective_native_codex_home(cfg_c), agent._codex_home)
        dsh = build_dsh_agent(config=cfg_d)
        self.assertEqual(dsh._config["dsh_home"], os.path.abspath(self.explicit_b))
        self.assertEqual(str(dsh._session_home()), os.path.abspath(self.explicit_b))
        self.assertEqual(os.environ["CODEX_HOME"], self.host_a)
        self.assertEqual(os.environ["DSH_HOME"], self.host_a)

    def test_acp_explicit_home_overrides_host_env(self) -> None:
        env_c = resolve_launch_env("codex-acp", {
            "model_source": "native", "acp": {"codex_home": self.explicit_b},
        })
        env_d = resolve_launch_env("dsh-acp", {
            "model_source": "native", "acp": {"dsh_home": self.explicit_b},
        })
        self.assertEqual(os.path.normcase(env_c["CODEX_HOME"]), os.path.normcase(os.path.abspath(self.explicit_b)))
        self.assertEqual(os.path.normcase(env_d["DSH_HOME"]), os.path.normcase(os.path.abspath(self.explicit_b)))

    def test_host_env_and_official_default_fallback(self) -> None:
        self.assertEqual(effective_native_codex_home({"model_source": "native"}), os.path.abspath(self.host_a))
        self.assertEqual(effective_native_dsh_home({"model_source": "native"}), os.path.abspath(self.host_a))
        with mock.patch.dict(os.environ, {
            "CODEX_HOME": "", "DSH_HOME": "", "HOME": self.tmp.name, "USERPROFILE": self.tmp.name,
        }, clear=False):
            self.assertEqual(
                os.path.normcase(effective_native_codex_home({"model_source": "native"})),
                os.path.normcase(os.path.join(self.tmp.name, ".codex")),
            )
            self.assertEqual(
                os.path.normcase(effective_native_dsh_home({"model_source": "native"})),
                os.path.normcase(os.path.join(self.tmp.name, ".dsh")),
            )

    def test_multiple_explicit_homes_conflict_still_rejected(self) -> None:
        with self.assertRaises(HarnessConfigError):
            effective_native_dsh_home({
                "model_source": "native", "dsh_home": self.explicit_b,
                "extra": {"dsh_home": self.host_a},
            })
        with self.assertRaises(HarnessConfigError):
            effective_native_codex_home({
                "model_source": "native", "codex_home": self.explicit_b,
                "acp": {"codex_home": self.host_a},
            })
        same = {"model_source": "native", "dsh_home": self.explicit_b,
                "extra": {"dsh_home": os.path.abspath(self.explicit_b)}}
        self.assertEqual(effective_native_dsh_home(same), os.path.abspath(self.explicit_b))

    def test_unused_host_home_change_does_not_change_identity(self) -> None:
        cfg_c = {"model_source": "native", "codex_home": self.explicit_b}
        cfg_d = {"model_source": "native", "dsh_home": self.explicit_b}
        id_c1, id_d1 = resolve_runtime_identity("codex", cfg_c), resolve_runtime_identity("dsh", cfg_d)
        fp_c1, fp_d1 = resolve_pool_fingerprint("codex", cfg_c), resolve_pool_fingerprint("dsh", cfg_d)
        with mock.patch.dict(os.environ, {"CODEX_HOME": self.host_c, "DSH_HOME": self.host_c}, clear=False):
            self.assertEqual(resolve_runtime_identity("codex", cfg_c), id_c1)
            self.assertEqual(resolve_runtime_identity("dsh", cfg_d), id_d1)
            self.assertEqual(resolve_pool_fingerprint("codex", cfg_c), fp_c1)
            self.assertEqual(resolve_pool_fingerprint("dsh", cfg_d), fp_d1)
        self.assertNotEqual(resolve_runtime_identity("codex", dict(cfg_c, codex_home=self.host_c)), id_c1)
        self.assertNotEqual(resolve_runtime_identity("dsh", dict(cfg_d, dsh_home=self.host_c)), id_d1)

    def test_concurrent_runtimes_use_distinct_homes(self) -> None:
        a = str(Path(self.tmp.name) / "acct-A")
        b = str(Path(self.tmp.name) / "acct-B")
        with _FakeCodexSdk():
            from agent_harness.backends.codex import build_codex_agent

            ra = build_codex_agent(config={"model_source": "native", "codex_home": a})
            rb = build_codex_agent(config={"model_source": "native", "codex_home": b})
        self.assertEqual(ra._config.env["CODEX_HOME"], os.path.abspath(a))
        self.assertEqual(rb._config.env["CODEX_HOME"], os.path.abspath(b))
        da = build_dsh_agent(config={"model_source": "native", "dsh_home": a})
        db = build_dsh_agent(config={"model_source": "native", "dsh_home": b})
        self.assertEqual(str(da._session_home()), os.path.abspath(a))
        self.assertEqual(str(db._session_home()), os.path.abspath(b))
        self.assertNotEqual(da._patch_dir(), db._patch_dir())
        self.assertEqual(self._snapshot_unchanged(os.environ), (self.host_a, self.host_a))

    @staticmethod
    def _snapshot_unchanged(env):
        return env.get("CODEX_HOME"), env.get("DSH_HOME")


class ScopeStartupCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.cfg = {"model_source": "native", "codex_home": "C:/r2-startup-home"}
        self.exc = RuntimeError("start boom")

    async def test_first_start_failure_closes_instance(self) -> None:
        reg, rts = _make_registry({0: {"start_error": self.exc}})
        async with TaskAgentScope(registry=reg) as scope:
            with self.assertRaises(RuntimeError) as ctx:
                await scope.get("codex", config=self.cfg)
            self.assertIs(ctx.exception, self.exc)
            self.assertEqual(len(rts), 1)
            self.assertEqual(rts[0].started, 1)
            self.assertEqual(rts[0].closed, 1)
            self.assertEqual(rts[0].close_completed, 1)
            self.assertEqual(rts[0].resources, [])
            self.assertEqual(scope._agents, {})

    async def test_account_switch_start_failure_closes_failed_instance_and_no_fallback(self) -> None:
        reg, rts = _make_registry({1: {"start_error": self.exc}})
        async with TaskAgentScope(registry=reg) as scope:
            first = await scope.get("codex", config=self.cfg, runtime_identity="a")
            with self.assertRaises(RuntimeError) as ctx:
                await scope.get("codex", config=self.cfg, runtime_identity="b")
            self.assertIs(ctx.exception, self.exc)
            # 账号切换时旧账号 Runtime 按生命周期关闭；新实例启动失败也被清理。
            self.assertEqual(rts[0].closed, 1)
            self.assertIsNone(scope._agents.get("codex"))
            self.assertEqual(rts[1].closed, 1)
            self.assertEqual(rts[1].resources, [])
            again = await scope.get("codex", config=self.cfg, runtime_identity="b")
            self.assertIsNot(again, first)
            self.assertEqual(len(rts), 3)
            self.assertEqual(rts[2].started, 1)
        self.assertEqual([(rt.started, rt.closed) for rt in rts], [(1, 1), (1, 1), (1, 1)])

    async def test_start_cancelled_cleans_resources_and_propagates_cancel(self) -> None:
        class CancelOnStart(_CountingRuntime):
            async def start(self):
                self.started += 1
                self.resources.append("partial-resource")
                raise asyncio.CancelledError()

        reg = HarnessRegistry()
        rts = []

        def factory(*, config=None, logger=None, **kw):
            rt = CancelOnStart(len(rts))
            rts.append(rt)
            return rt

        reg.register(HarnessSpec("codex", factory, capabilities=HarnessCapabilities(
            supported_model_sources=("custom", "native"), native_model_override=True,
        )))
        async with TaskAgentScope(registry=reg) as scope:
            with self.assertRaises(asyncio.CancelledError):
                await scope.get("codex", config=self.cfg)
        self.assertEqual(len(rts), 1)
        self.assertEqual(rts[0].closed, 1)
        self.assertEqual(rts[0].resources, [])
        self.assertEqual(scope._agents, {})

    async def test_close_error_preserves_original_start_exception(self) -> None:
        reg, rts = _make_registry({0: {"start_error": self.exc, "close_error": RuntimeError("close boom")}})
        async with TaskAgentScope(registry=reg) as scope:
            with self.assertRaises(RuntimeError) as ctx:
                await scope.get("codex", config=self.cfg)
            self.assertIs(ctx.exception, self.exc)
        self.assertEqual(rts[0].closed, 1)

    async def test_close_timeout_does_not_block_and_preserves_exception(self) -> None:
        reg, rts = _make_registry({0: {"start_error": self.exc, "close_timeout": 0.3}})
        async with TaskAgentScope(registry=reg) as scope:
            with mock.patch("agent_harness.scope.CLOSE_TIMEOUT", 0.02):
                with self.assertRaises(RuntimeError) as ctx:
                    await scope.get("codex", config=self.cfg)
                self.assertIs(ctx.exception, self.exc)
                self.assertEqual(rts[0].closed, 1)
                self.assertEqual(scope._agents, {})
        # 后台清理任务在 patch 退出后完成并释放资源
        for _ in range(30):
            if not rts[0].resources:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(rts[0].resources, [])

    async def test_re_cancel_during_cleanup_propagates_cancel_and_detaches(self) -> None:
        reg, rts = _make_registry({0: {"start_error": self.exc, "close_delay": 0.15}})
        async with TaskAgentScope(registry=reg) as scope:
            task = asyncio.create_task(scope.get("codex", config=self.cfg))
            await asyncio.sleep(0.02)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(rts[0].closed, 1)
            self.assertEqual(scope._agents, {})
        for _ in range(30):
            if not rts[0].resources:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(rts[0].close_completed, 1)
        self.assertEqual(rts[0].resources, [])

    async def test_scope_close_during_startup_leaves_no_orphan(self) -> None:
        reg, rts = _make_registry({0: {"close_delay": 0.05}})
        scope = TaskAgentScope(registry=reg)
        task = asyncio.create_task(scope.get("codex", config=self.cfg))
        # 确定性等待 get() 完成启动交付后再 close()（原 sleep(0.02) 与任务恢复顺序存在竞态，
        # 本夹具 start 立即完成而 close_delay 作用于 close；原断言一字不减）。
        instance = await asyncio.wait_for(task, timeout=2.0)
        await scope.close()
        self.assertEqual(instance.closed, 1)
        self.assertEqual(instance.resources, [])


class PoolIdentityFieldSemanticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-r2-pool-")
        self.addCleanup(self.tmp.cleanup)
        self.cfg = {"model_source": "native", "codex_home": "C:/r2-identity-home"}

    def test_all_collision_pairs_produce_distinct_pool_fingerprints(self) -> None:
        cases = [
            ("same", "same"), ("same", ""), ("", "same"),
            ("a", "b"), ("b", "a"),
            ("a|b", "c"), ("a", "b|c"),
            ("a|a", ""), ("a", ""),
        ]
        fps = [resolve_pool_fingerprint("codex", self.cfg, c, runtime_identity=r) for c, r in cases]
        self.assertEqual(len(set(fps)), len(cases))
        self.assertTrue(all(fp.startswith("pool2:") for fp in fps))
        # 同一配置重复计算完全确定
        self.assertEqual(
            resolve_pool_fingerprint("codex", self.cfg, "a|b", runtime_identity="c"),
            resolve_pool_fingerprint("codex", self.cfg, "a|b", runtime_identity="c"),
        )

    def test_external_value_equal_to_auto_and_resolved_identity_idempotent(self) -> None:
        auto = resolve_runtime_identity("codex", self.cfg)
        resolved = make_resolved_identity("codex", self.cfg, runtime_identity="acct", config_fp="ext")
        self.assertIsInstance(resolved, ResolvedIdentity)
        self.assertEqual(resolved.as_text(), effective_runtime_identity("codex", self.cfg, "acct"))
        fp1 = resolve_pool_fingerprint("codex", self.cfg, auto, runtime_identity=auto)
        fp2 = resolve_pool_fingerprint("codex", self.cfg, auto, runtime_identity="")
        self.assertNotEqual(fp1, fp2)
        self.assertEqual(
            resolve_pool_fingerprint("codex", self.cfg, runtime_identity=resolved),
            resolved.pool_fingerprint(),
        )
        self.assertEqual(
            effective_runtime_identity("codex", self.cfg, resolved),
            resolved.as_text(),
        )

    def test_custom_legacy_fingerprint_unchanged(self) -> None:
        custom = {"model": "m", "provider_id": "p", "api_key": "k"}
        expected = config_fingerprint(custom)
        self.assertEqual(resolve_runtime_identity("codex", custom), expected)
        self.assertEqual(resolve_pool_fingerprint("codex", custom), expected)
        self.assertEqual(resolve_pool_fingerprint("codex", custom, "external-fp"), "external-fp")
        self.assertEqual(resolve_pool_fingerprint("codex", custom, "external-fp", runtime_identity="acct"), "external-fp")
        for backend in ("acp", "codex-acp", "dsh-acp", "llm"):
            base = {"acp": {"command": "fake"}}
            self.assertEqual(
                resolve_runtime_identity(backend, base),
                resolve_runtime_identity(backend, dict(base, model_source="custom")),
            )
            self.assertEqual(
                resolve_pool_fingerprint(backend, base),
                resolve_pool_fingerprint(backend, dict(base, model_source="custom")),
            )

    async def test_direct_pool_session_rebuilds_on_field_change(self) -> None:
        reg, rts = _make_registry()
        pool = RuntimePool(lambda owner, key: SessionManager(InMemorySessionStore(), registry=reg))
        self.addAsyncCleanup(pool.close_all)
        async def use(config_fp: str, runtime_identity: str):
            async with pool.session(
                owner="u", key="k", backend="codex", config=self.cfg,
                config_fp=config_fp, runtime_identity=runtime_identity,
            ) as lease:
                res = await lease.manager.resume_detailed(
                    "k", backend="codex", config=self.cfg, cwd=self.tmp.name,
                    model="m", runtime_identity=runtime_identity,
                )
                return lease.manager, lease.rebuilt, res.chat

        first, _, chat1 = await use("same", "same")
        second, rebuilt, chat2 = await use("same", "")
        self.assertIsNot(second, first)
        self.assertTrue(rebuilt)
        self.assertIsNot(chat2, chat1)
        third, rebuilt2, _ = await use("same", "")
        self.assertIs(third, second)
        self.assertFalse(rebuilt2)
        # 实际 Runtime 实例也已重建并关闭旧实例
        self.assertEqual(len(rts), 2)
        self.assertEqual(rts[0].closed, 1)
        await pool.close_all()
        self.assertEqual(rts[1].closed, 1)

    async def test_conversation_runner_rebuilds_on_field_change(self) -> None:
        reg, rts = _make_registry()
        pool = RuntimePool(lambda owner, key: SessionManager(InMemorySessionStore(), registry=reg))
        self.addAsyncCleanup(pool.close_all)
        runner = ConversationRunner(pool, sweep_idle=False)

        async def run(config_fp: str, runtime_identity: str):
            return [
                ev async for ev in runner.stream(
                    owner="u", key="k", backend="codex", config=self.cfg,
                    cwd=self.tmp.name, model="m", config_fp=config_fp,
                    request=TurnRequest(prompt="hi", runtime_identity=runtime_identity),
                )
            ]

        await run("same", "same")
        await run("same", "same")
        self.assertEqual(len(rts), 1)
        await run("same", "")
        self.assertEqual(len(rts), 2)
        self.assertEqual(rts[0].closed, 1)
        await run("", "same")
        self.assertEqual(len(rts), 3)
        await pool.close_all()
        self.assertEqual([(rt.started, rt.closed) for rt in rts], [(1, 1), (1, 1), (1, 1)])

    async def test_pool_without_backend_compat_and_mode_switch(self) -> None:
        reg, rts = _make_registry()
        pool = RuntimePool(lambda owner, key: SessionManager(InMemorySessionStore(), registry=reg))
        self.addAsyncCleanup(pool.close_all)
        async with pool.session(owner="u", key="k", config_fp="same", runtime_identity="acct") as l1:
            first = l1.manager
        async with pool.session(owner="u", key="k", config_fp="same", runtime_identity="acct") as l2:
            self.assertIs(l2.manager, first)
        async with pool.session(owner="u", key="k", backend="codex", config=self.cfg) as l3:
            self.assertIsNot(l3.manager, first)
            self.assertTrue(l3.rebuilt)
        self.assertNotEqual(
            resolve_pool_fingerprint("codex", self.cfg),
            resolve_pool_fingerprint("codex", dict(self.cfg, model_source="custom")),
        )


if __name__ == "__main__":
    unittest.main()
