"""1.8.0 Native：ACP 配置边界、SessionManager / RuntimePool / TaskAgentScope 模式切换。"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_harness import (
    AuthStatus,
    HarnessCapabilities,
    HarnessConfigError,
    HarnessRegistry,
    HarnessSpec,
    HarnessUnsupportedCapabilityError,
    InMemorySessionStore,
    RuntimePool,
    SessionManager,
    SessionState,
    TaskAgentScope,
    build_agent,
    create_extended_registry,
    resolve_runtime_identity,
)


class AcpNativeTests(unittest.TestCase):
    def test_native_env_allowlist_expands_custom_unchanged(self) -> None:
        from agent_harness.backends.acp.presets import resolve_launch_env

        env = {
            "GEMINI_CLI_HOME": "C:/gemini-home",
            "APPDATA": "C:/appdata",
            "OPENAI_API_KEY": "sk-host-should-not-leak",
            "PATH": "C:/bin",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            custom = resolve_launch_env("acp", {"acp": {"command": "fake-agent"}})
            native = resolve_launch_env(
                "acp", {"model_source": "native", "acp": {"command": "fake-agent"}},
            )
        self.assertNotIn("GEMINI_CLI_HOME", custom)
        self.assertNotIn("APPDATA", custom)
        self.assertEqual(native.get("GEMINI_CLI_HOME"), "C:/gemini-home")
        self.assertEqual(native.get("APPDATA"), "C:/appdata")
        self.assertNotIn("OPENAI_API_KEY", native)

    def test_native_explicit_env_allowlist_is_respected(self) -> None:
        from agent_harness.backends.acp.presets import resolve_launch_env

        with mock.patch.dict(os.environ, {"GEMINI_CLI_HOME": "C:/gemini-home", "PATH": "C:/bin"}, clear=False):
            env = resolve_launch_env("acp", {
                "model_source": "native",
                "acp": {"command": "fake-agent", "env_allowlist": ["PATH"]},
            })
        self.assertEqual(env.get("PATH"), "C:/bin")
        self.assertNotIn("GEMINI_CLI_HOME", env)

    def test_native_dsh_acp_defaults_to_official_dsh_home(self) -> None:
        from agent_harness.backends.acp.presets import resolve_launch_env

        with tempfile.TemporaryDirectory(prefix="ah-acp-home-") as tmp:
            with mock.patch.dict(os.environ, {"HOME": tmp, "USERPROFILE": tmp, "PATH": "x"}, clear=True):
                env = resolve_launch_env("dsh-acp", {
                    "model_source": "native", "acp": {"dsh_command": "dsh"},
                })
                explicit = resolve_launch_env("dsh-acp", {
                    "model_source": "native",
                    "acp": {"dsh_command": "dsh", "dsh_home": str(Path(tmp) / "custom-dsh")},
                })
                custom = resolve_launch_env("dsh-acp", {
                    "acp": {"dsh_command": "dsh"},
                })
            self.assertEqual(Path(env["DSH_HOME"]).resolve(), (Path(tmp) / ".dsh").resolve())
            self.assertEqual(Path(explicit["DSH_HOME"]).resolve(), (Path(tmp) / "custom-dsh").resolve())
            self.assertNotIn("DSH_HOME", custom)

    def test_acp_native_rejects_custom_model_connection_config(self) -> None:
        from agent_harness.backends.acp.runtime import AcpRuntime

        with self.assertRaises(HarnessConfigError):
            AcpRuntime("acp", config={
                "model_source": "native", "model": "gpt-x", "acp": {"command": "fake-agent"},
            })
        with self.assertRaises(HarnessConfigError):
            AcpRuntime("acp", config={
                "model_source": "native", "api_key": "sk-x", "acp": {"command": "fake-agent"},
            })
        # 通用 ACP：未知第三方 Agent 的官方启动 env（如 Gemini CLI 的 API Key /
        # 配置目录）允许；auth_method_id 仍可显式选择官方认证方法。
        rt = AcpRuntime("acp", config={
            "model_source": "native",
            "acp": {
                "command": "fake-agent", "auth_method_id": "oauth",
                "env": {
                    "GEMINI_CLI_HOME": "C:/gemini-home",
                    "GEMINI_API_KEY": "gemini-official-key",
                },
            },
        })
        self.assertEqual(rt._model_source.value, "native")
        self.assertEqual(rt.config["acp"]["auth_method_id"], "oauth")

    def test_builtin_acp_presets_reject_reserved_env_names(self) -> None:
        from agent_harness.backends.acp.runtime import AcpRuntime

        cases = [
            ("codex-acp", {"OPENAI_API_KEY": "sk-x"}),
            ("codex-acp", {"openai_api_key": "sk-x"}),
            ("codex-acp", {"CODEX_HOME": "C:/other-home"}),
            ("dsh-acp", {"DEEPSEEK_API_KEY": "sk-x"}),
            ("dsh-acp", {"deepseek_base_url": "https://x"}),
            ("dsh-acp", {"DSH_HOME": "C:/other-home"}),
            ("dsh-acp", {"GEN_ENDPOINT_API_KEY": "sk-x"}),
        ]
        for backend, env in cases:
            with self.subTest(backend=backend, env=list(env)):
                with self.assertRaises(HarnessConfigError) as ctx:
                    AcpRuntime(backend, config={"model_source": "native", "acp": {"env": env}})
                self.assertIn("acp.env.", str(ctx.exception))
                self.assertNotIn("sk-x", str(ctx.exception))

    def test_acp_native_rejected_via_build_agent(self) -> None:
        reg = create_extended_registry(acp=True)
        # 通用 ACP 的正常官方 env 不报错；内置 ACP 预设的保留变量报错。
        generic = build_agent("acp", registry=reg, config={
            "model_source": "native",
            "acp": {"command": "fake-agent", "env": {"GEMINI_API_KEY": "k"}},
        })
        self.assertEqual(generic._model_source.value, "native")
        with self.assertRaises(HarnessConfigError):
            build_agent("codex-acp", registry=reg, config={
                "model_source": "native", "acp": {"env": {"OPENAI_API_KEY": "k"}},
            })

    def test_acp_check_auth_is_unsupported(self) -> None:
        from agent_harness.backends.acp.runtime import AcpRuntime

        rt = AcpRuntime("acp", config={"model_source": "native", "acp": {"command": "fake-agent"}})
        result = asyncio.run(rt.check_auth())
        self.assertIs(result.status, AuthStatus.UNSUPPORTED)
        self.assertEqual(result.backend, "acp")
        self.assertEqual(result.model_source, "native")


class _FakeNativeChat:
    def __init__(self, thread_id: str, **ctx):
        self.thread_id = thread_id
        self._model = ctx.get("model", "")
        self._cwd = ctx.get("cwd", "")
        self._skill_roots = ctx.get("skills", ())
        self._permission_mode = ctx.get("sandbox", "")
        self.entered = False
        self.exited = False

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, *exc):
        self.exited = True


class _FakeNativeRuntime:
    def __init__(self):
        self.sessions: list[dict] = []
        self.started = 0
        self.closed = 0
        self.imported: list = []

    async def start(self) -> None:
        self.started += 1

    async def close(self) -> None:
        self.closed += 1

    def session(self, **kwargs):
        self.sessions.append(kwargs)
        tid = kwargs.get("thread_id") or "th-1"
        return _FakeNativeChat(
            tid,
            model=kwargs.get("model") or "",
            cwd=kwargs.get("cwd") or "",
            skills=kwargs.get("skills") or (),
            sandbox=kwargs.get("sandbox") or "",
        )

    def session_home_exists(self, session_id: str) -> bool:
        return True

    def export_session(self, session_id: str, *, portable: bool = False) -> bytes:
        return b"PK-fake" if portable else b""

    def import_session(self, state) -> None:
        self.imported.append(state)


def _native_registry(capabilities: HarnessCapabilities | None = None):
    cap = capabilities or HarnessCapabilities(
        resume=True, resume_scope="thread", resume_requires=("session_id",),
        portable_export=True, supported_model_sources=("custom", "native"),
        native_model_override=True, auth_status_check=True,
    )
    reg = HarnessRegistry()
    runtimes: list[_FakeNativeRuntime] = []

    def factory(*, config=None, logger=None, **kw):
        rt = _FakeNativeRuntime()
        runtimes.append(rt)
        return rt

    reg.register(HarnessSpec("codex", factory, capabilities=cap))
    return reg, runtimes


class NativeSessionManagerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.store = InMemorySessionStore()
        self.reg, self.rts = _native_registry()
        self.mgr = SessionManager(self.store, registry=self.reg)
        self.addAsyncCleanup(self.mgr.close_all)
        self.cfg = {"model_source": "native", "codex_home": "C:/native-codex-a"}

    async def test_native_fresh_then_resume_and_mode_switch(self) -> None:
        r1 = await self.mgr.resume_detailed("k", backend="codex", config=self.cfg, cwd="/w", model="m")
        self.assertFalse(r1.resumed)
        state = await self.mgr.checkpoint("k", r1.chat)
        self.assertEqual(state.model_source, "native")
        self.assertEqual(state.model, "m")
        self.assertEqual(state.runtime_identity, resolve_runtime_identity("codex", self.cfg))

        r2 = await self.mgr.resume_detailed("k", backend="codex", config=self.cfg, cwd="/w", model="m")
        self.assertTrue(r2.resumed)
        self.assertEqual(r2.chat.thread_id, "th-1")
        self.assertEqual(self.rts[-1].sessions[-1].get("thread_id"), "th-1")

        # native -> custom：不得复用 native 会话
        r3 = await self.mgr.resume_detailed(
            "k", backend="codex", config={"model_source": "custom"}, cwd="/w", model="m",
        )
        self.assertFalse(r3.resumed)
        self.assertIn("model_source", r3.reason)
        custom_state = await self.mgr.checkpoint("k", r3.chat)
        self.assertEqual(custom_state.model_source, "custom")
        # custom -> native：同样不得复用
        r4 = await self.mgr.resume_detailed("k", backend="codex", config=self.cfg, cwd="/w", model="m")
        self.assertFalse(r4.resumed)
        self.assertIn("model_source", r4.reason)

    async def test_native_requires_matching_runtime_identity(self) -> None:
        auto = resolve_runtime_identity("codex", self.cfg)
        await self.store.save("k", SessionState(
            backend="codex", session_id="th-1", model="m", cwd="/w",
            model_source="native", runtime_identity=auto,
        ))
        ok = await self.mgr.resume_detailed("k", backend="codex", config=self.cfg, cwd="/w", model="m")
        self.assertTrue(ok.resumed)

        # 不同原生 home / 认证环境 → 新会话（不向新账号发送旧 thread_id）
        other = {"model_source": "native", "codex_home": "C:/native-codex-b"}
        fresh = await self.mgr.resume_detailed("k", backend="codex", config=other, cwd="/w", model="m")
        self.assertFalse(fresh.resumed)
        self.assertIn("runtime_identity", fresh.reason)
        self.assertNotIn("th-1", [s.get("thread_id") for s in self.rts[-1].sessions if s.get("thread_id")])

    async def test_native_state_missing_identity_is_fresh(self) -> None:
        await self.store.save("k", SessionState(
            backend="codex", session_id="th-1", model="m", cwd="/w",
            model_source="native", runtime_identity="",
        ))
        r = await self.mgr.resume_detailed("k", backend="codex", config=self.cfg, cwd="/w", model="m")
        self.assertFalse(r.resumed)
        self.assertEqual(r.reason, "runtime_identity_missing")

    async def test_old_custom_state_cannot_resume_native(self) -> None:
        await self.store.save("k", SessionState(
            backend="codex", session_id="th-1", model="m", cwd="/w",
        ))
        r = await self.mgr.resume_detailed("k", backend="codex", config=self.cfg, cwd="/w", model="m")
        self.assertFalse(r.resumed)
        self.assertIn("model_source", r.reason)
        # 同一份旧存档在 custom 下仍按旧行为可续接
        r2 = await self.mgr.resume_detailed(
            "k", backend="codex", config={"model_source": "custom"}, cwd="/w", model="m",
        )
        self.assertTrue(r2.resumed)

    async def test_native_identity_extra_forces_fresh(self) -> None:
        r1 = await self.mgr.resume_detailed(
            "k", backend="codex", config=self.cfg, cwd="/w", model="m", runtime_identity="account-a",
        )
        await self.mgr.checkpoint("k", r1.chat)
        same = await self.mgr.resume_detailed(
            "k", backend="codex", config=self.cfg, cwd="/w", model="m", runtime_identity="account-a",
        )
        self.assertTrue(same.resumed)
        changed = await self.mgr.resume_detailed(
            "k", backend="codex", config=self.cfg, cwd="/w", model="m", runtime_identity="account-b",
        )
        self.assertFalse(changed.resumed)
        self.assertIn("runtime_identity", changed.reason)

    async def test_native_unsupported_or_model_override_rejected_early(self) -> None:
        reg, rts = _native_registry(HarnessCapabilities(
            resume=True, resume_scope="thread", resume_requires=("session_id",),
        ))
        mgr = SessionManager(InMemorySessionStore(), registry=reg)
        with self.assertRaises(HarnessUnsupportedCapabilityError):
            await mgr.resume_detailed("k", backend="codex", config=self.cfg, cwd="/w")
        self.assertEqual(rts, [])

        reg2, rts2 = _native_registry(HarnessCapabilities(
            resume=True, resume_scope="thread", resume_requires=("session_id",),
            supported_model_sources=("custom", "native"), native_model_override=False,
        ))
        mgr2 = SessionManager(InMemorySessionStore(), registry=reg2)
        with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx:
            await mgr2.resume_detailed("k", backend="codex", config=self.cfg, cwd="/w", model="m")
        self.assertEqual(ctx.exception.capability, "model")
        self.assertEqual(rts2, [])


class NativePoolAndScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_pool_rebuilds_on_native_custom_switch_even_without_fp(self) -> None:
        made = []

        def factory(owner, key):
            made.append((owner, key))
            return SessionManager(InMemorySessionStore())

        pool = RuntimePool(factory)
        self.addAsyncCleanup(pool.close_all)
        async with pool.session(owner="u", key="k", backend="codex", config=None) as l1:
            m1 = l1.manager
        async with pool.session(owner="u", key="k", backend="codex", config=None) as l2:
            self.assertIs(l2.manager, m1)
        native = {"model_source": "native", "codex_home": "C:/a"}
        async with pool.session(owner="u", key="k", backend="codex", config=native) as l3:
            self.assertIsNot(l3.manager, m1)
            self.assertTrue(l3.rebuilt)
            m3 = l3.manager
        async with pool.session(owner="u", key="k", backend="codex", config=native) as l4:
            self.assertIs(l4.manager, m3)
        async with pool.session(owner="u", key="k", backend="codex", config=None) as l5:
            self.assertIsNot(l5.manager, m3)
            self.assertTrue(l5.rebuilt)
        self.assertEqual(len(made), 3)

    async def test_scope_rebuilds_on_mode_switch_and_reuses_same_native(self) -> None:
        reg, rts = _native_registry()
        async with TaskAgentScope(registry=reg) as scope:
            a = await scope.get("codex", config={"model_source": "native", "codex_home": "C:/a"})
            b = await scope.get("codex", config={"model_source": "native", "codex_home": "C:/a"})
            self.assertIs(a, b)
            c = await scope.get("codex", config={"model_source": "custom"})
            self.assertIsNot(a, c)
            self.assertGreaterEqual(a.closed, 1)
            d = await scope.get("codex", config=None)
            self.assertIs(d, c)  # custom 无配置不重建（旧行为）
            e = await scope.get("codex", config={"model_source": "native", "codex_home": "C:/a"})
            self.assertIsNot(e, d)
        self.assertEqual(len(rts), 3)
