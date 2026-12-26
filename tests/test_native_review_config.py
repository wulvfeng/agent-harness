"""1.8.0 第一轮审核：P1-2 环境变量保护 / P1-3 Home 统一 / P2-1 指纹等价。"""

from __future__ import annotations

import copy
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_harness import (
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
    config_fingerprint,
    create_extended_registry,
    resolve_pool_fingerprint,
    resolve_runtime_identity,
)
from agent_harness.backends.dsh import DshRuntime, _Slot, build_dsh_agent
from agent_harness.model_source import (
    effective_native_codex_home,
    effective_native_dsh_home,
    reserved_native_env_names,
)
from tests.test_native_model_source import _FakeCodexSdk, _fake_dsh_sdk


def _build_codex(config):
    with _FakeCodexSdk():
        from agent_harness.backends.codex import build_codex_agent

        return build_codex_agent(config=config)


def _spawn_dsh(rt, slot):
    fake = _fake_dsh_sdk()
    with mock.patch.dict(sys.modules, {"deepseek_harness": fake}):
        return rt._spawn_blocking(slot)


class NativeEnvGuardCodexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-review-env-codex-")
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(
            os.environ,
            {"CODEX_HOME": "", "AGENT_HARNESS_CACHE_DIR": self.tmp.name},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def test_native_codex_mcp_env_reserved_names_rejected(self) -> None:
        cases = (
            "CODEX_HOME", "codex_home", "OPENAI_API_KEY", "openai_api_key",
            "OPENAI_BASE_URL", "CODEX_USER_API_KEY", "CODEX_API_KEY",
            "CODEX_ACCESS_TOKEN", "OPENAI_ORGANIZATION",
        )
        for name in cases:
            with self.subTest(name=name):
                with self.assertRaises(HarnessConfigError) as ctx:
                    _build_codex({
                        "model_source": "native",
                        "mcp_env": {name: "super-secret-value"},
                    })
                self.assertIn("mcp_env.", str(ctx.exception))
                self.assertNotIn("super-secret-value", str(ctx.exception))

    def test_native_codex_cli_route_reserved_names_rejected(self) -> None:
        # 覆盖 openai-codex==0.179.0 CLI 实际读取的附加认证/路由变量；
        # 正常 MCP 凭据仍可并存，不按 KEY/TOKEN 子串粗暴拦截。
        cases = (
            "CODEX_URL", "codex_oss_port", "CODEX_AUTHAPI_BASE_URL",
            "CODEX_AGENT_IDENTITY_JWKS_BASE_URL",
            "CODEX_APP_SERVER_LOGIN_CLIENT_ID", "OPENAI_IDENTITY_TOKEN_SOURCE",
        )
        for name in cases:
            with self.subTest(name=name):
                with self.assertRaises(HarnessConfigError) as ctx:
                    _build_codex({
                        "model_source": "native",
                        "mcp_env": {name: "secret-do-not-leak", "DOCS_TOKEN": "ok"},
                    })
                self.assertIn(f"mcp_env.{name}", str(ctx.exception))
                self.assertNotIn("secret-do-not-leak", str(ctx.exception))

    def test_native_codex_mcp_env_keeps_normal_mcp_credentials(self) -> None:
        values = {
            "DOCS_TOKEN": "d", "GITHUB_PAT": "g",
            "DATABASE_PASSWORD": "p", "SEARCH_SERVICE_API_KEY": "s",
        }
        agent = _build_codex({"model_source": "native", "mcp_env": values})
        for key, value in values.items():
            self.assertEqual((agent._config.env or {}).get(key), value)
        self.assertNotIn("CODEX_USER_API_KEY", agent._config.env or {})

    def test_custom_codex_mcp_env_reserved_names_still_pass(self) -> None:
        env = {"CODEX_HOME": "C:/custom-home", "OPENAI_API_KEY": "custom-key"}
        agent = _build_codex({"mcp_env": env})
        for key, value in env.items():
            self.assertEqual((agent._config.env or {}).get(key), value)

    def test_native_codex_inherits_host_codex_home(self) -> None:
        with mock.patch.dict(os.environ, {"CODEX_HOME": "C:/host-codex-home"}, clear=False):
            agent = _build_codex({"model_source": "native"})
            self.assertEqual(
                os.path.normcase(agent._config.env["CODEX_HOME"]),
                os.path.normcase(os.path.abspath("C:/host-codex-home")),
            )
            self.assertEqual(
                os.path.normcase(agent._codex_home),
                os.path.normcase(os.path.abspath("C:/host-codex-home")),
            )
            self.assertEqual(os.environ.get("CODEX_HOME"), "C:/host-codex-home")

    def test_two_native_codex_runtimes_do_not_pollute_each_other(self) -> None:
        before = os.environ.get("CODEX_HOME")
        a_home = str(Path(self.tmp.name) / "home-a")
        b_home = str(Path(self.tmp.name) / "home-b")
        a = _build_codex({
            "model_source": "native", "codex_home": a_home,
            "mcp_env": {"DOCS_TOKEN": "a"},
        })
        b = _build_codex({
            "model_source": "native", "codex_home": b_home,
            "mcp_env": {"DOCS_TOKEN": "b"},
        })
        self.assertIsNot(a._config.env, b._config.env)
        self.assertNotEqual(a._config.env["CODEX_HOME"], b._config.env["CODEX_HOME"])
        self.assertEqual(a._config.env["DOCS_TOKEN"], "a")
        self.assertEqual(b._config.env["DOCS_TOKEN"], "b")
        self.assertEqual(os.environ.get("CODEX_HOME"), before)


class NativeEnvGuardDshTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-review-env-dsh-")
        self.addCleanup(self.tmp.cleanup)
        self.home = str(Path(self.tmp.name) / "dsh-home")
        env = mock.patch.dict(
            os.environ,
            {"DSH_HOME": "", "AGENT_HARNESS_CACHE_DIR": self.tmp.name},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def test_native_dsh_mcp_env_and_extra_env_reserved_names_rejected(self) -> None:
        names = (
            "DSH_HOME", "deepseek_api_key", "DEEPSEEK_BASE_URL",
            "DEEPSEEK_SEARCH_BASE_URL", "GEN_ENDPOINT_API_KEY",
        )
        for field in ("mcp_env", "extra_env"):
            for name in names:
                with self.subTest(field=field, name=name):
                    with self.assertRaises(HarnessConfigError) as ctx:
                        build_dsh_agent(config={
                            "model_source": "native", "dsh_home": self.home,
                            field: {name: "super-secret-value"},
                        })
                    self.assertIn(field + ".", str(ctx.exception))
                    self.assertNotIn("super-secret-value", str(ctx.exception))

    def test_native_dsh_normal_mcp_credentials_reach_final_sdk_env(self) -> None:
        values = {
            "DOCS_TOKEN": "d", "GITHUB_PAT": "g",
            "DATABASE_PASSWORD": "p", "SEARCH_SERVICE_API_KEY": "s",
        }
        rt = build_dsh_agent(config={
            "model_source": "native", "dsh_home": self.home,
            "mcp_servers": [],
            "mcp_env": values,
        })
        slot = _Slot(cwd=self.tmp.name, permission_mode="danger-full-access")
        harness = _spawn_dsh(rt, slot)
        env = harness.config.kwargs["env"]
        for key, value in values.items():
            self.assertEqual(env.get(key), value)
        self.assertNotIn("DEEPSEEK_API_KEY", env)
        self.assertNotIn("GEN_ENDPOINT_API_KEY", env)

    def test_native_dsh_extra_env_reserved_rejected_and_normal_allowed(self) -> None:
        rt = build_dsh_agent(config={"model_source": "native", "dsh_home": self.home})
        cfg = dict(rt._config)
        bad = dict(cfg, extra_env={"DEEPSEEK_API_KEY": "secret-value"})
        with self.assertRaises(HarnessConfigError) as ctx:
            DshRuntime(bad)
        self.assertIn("extra_env.", str(ctx.exception))
        self.assertNotIn("secret-value", str(ctx.exception))

        good = dict(cfg, extra_env={"CUSTOM_FLAG": "1", "DOCS_TOKEN": "d"})
        rt2 = DshRuntime(good)
        slot = _Slot(cwd=self.tmp.name, permission_mode="danger-full-access")
        harness = _spawn_dsh(rt2, slot)
        env = harness.config.kwargs["env"]
        self.assertEqual(env.get("CUSTOM_FLAG"), "1")
        self.assertEqual(env.get("DOCS_TOKEN"), "d")

    def test_custom_dsh_mcp_env_reserved_names_still_pass(self) -> None:
        rt = build_dsh_agent(config={
            "mcp_servers": [],
            "mcp_env": {"DEEPSEEK_API_KEY": "custom-key", "DEEPSEEK_BASE_URL": "https://x"},
            "extra": {"dsh_home": self.home},
        })
        slot = _Slot(cwd=self.tmp.name, permission_mode="danger-full-access")
        harness = _spawn_dsh(rt, slot)
        env = harness.config.kwargs["env"]
        self.assertEqual(env.get("DEEPSEEK_API_KEY"), "custom-key")
        self.assertEqual(env.get("DEEPSEEK_BASE_URL"), "https://x")

    def test_host_dsh_api_env_is_not_injected_or_deleted(self) -> None:
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "host-key"}, clear=False):
            rt = build_dsh_agent(config={"model_source": "native", "dsh_home": self.home})
            slot = _Slot(cwd=self.tmp.name, permission_mode="danger-full-access")
            harness = _spawn_dsh(rt, slot)
            self.assertEqual(os.environ.get("DEEPSEEK_API_KEY"), "host-key")
            # 本包不把宿主 key 复制进显式 env；SDK 会自行继承 os.environ（官方机制）
            self.assertNotIn("DEEPSEEK_API_KEY", harness.config.kwargs["env"])


class NativeEnvGuardAcpTests(unittest.TestCase):
    def test_reserved_env_names_are_backend_specific(self) -> None:
        codex = reserved_native_env_names("codex")
        self.assertIn("CODEX_HOME", codex)
        self.assertIn("OPENAI_API_KEY", codex)
        self.assertEqual(reserved_native_env_names("codex-acp"), codex)
        dsh = reserved_native_env_names("dsh")
        self.assertIn("DSH_HOME", dsh)
        self.assertIn("DEEPSEEK_API_KEY", dsh)
        self.assertIn("GEN_ENDPOINT_API_KEY", dsh)
        self.assertEqual(reserved_native_env_names("dsh-acp"), dsh)
        self.assertEqual(reserved_native_env_names("acp"), frozenset())
        self.assertEqual(reserved_native_env_names("llm"), frozenset())
        for name in ("DOCS_TOKEN", "GITHUB_PAT", "DATABASE_PASSWORD", "SEARCH_SERVICE_API_KEY"):
            self.assertNotIn(name, codex)
            self.assertNotIn(name, dsh)

    def test_generic_acp_native_allows_normal_agent_and_mcp_env(self) -> None:
        from agent_harness.backends.acp.presets import resolve_launch_env

        values = {
            "GEMINI_API_KEY": "agent-key", "GEMINI_CLI_HOME": "C:/gemini-home",
            "DOCS_TOKEN": "d", "GITHUB_PAT": "g",
            "DATABASE_PASSWORD": "p", "SEARCH_SERVICE_API_KEY": "s",
        }
        env = resolve_launch_env("acp", {
            "model_source": "native",
            "acp": {"command": "fake-agent", "env": values},
        })
        for key, value in values.items():
            self.assertEqual(env.get(key), value)

    def test_codex_acp_native_injects_unified_codex_home(self) -> None:
        from agent_harness.backends.acp.presets import resolve_launch_env

        env_patch = mock.patch.dict(os.environ, {"CODEX_HOME": ""}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        cfg = {
            "model_source": "native",
            "acp": {"command": "fake", "codex_home": "C:/acp-codex-home"},
        }
        env = resolve_launch_env("codex-acp", cfg)
        self.assertEqual(
            os.path.normcase(env["CODEX_HOME"]),
            os.path.normcase(os.path.abspath("C:/acp-codex-home")),
        )

    def test_dsh_acp_native_env_matches_unified_home(self) -> None:
        from agent_harness.backends.acp.presets import resolve_launch_env

        env_patch = mock.patch.dict(os.environ, {"DSH_HOME": ""}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        cfg = {
            "model_source": "native",
            "acp": {"dsh_command": "dsh", "dsh_home": "C:/acp-dsh-home"},
        }
        env = resolve_launch_env("dsh-acp", cfg)
        self.assertEqual(
            os.path.normcase(env["DSH_HOME"]),
            os.path.normcase(os.path.abspath("C:/acp-dsh-home")),
        )


class NativeHomeResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-review-home-")
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(
            os.environ,
            {"CODEX_HOME": "", "DSH_HOME": "", "AGENT_HARNESS_CACHE_DIR": self.tmp.name},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def test_codex_str_and_path_home_reach_sdk_env_and_identity(self) -> None:
        for raw in ("review-codex-rel", Path("review-codex-rel")):
            with self.subTest(raw=type(raw).__name__):
                cfg = {"model_source": "native", "codex_home": raw}
                agent = _build_codex(cfg)
                expected = os.path.abspath(os.fspath(raw))
                self.assertEqual(
                    os.path.normcase(agent._config.env["CODEX_HOME"]),
                    os.path.normcase(expected),
                )
                self.assertEqual(os.path.normcase(agent._codex_home), os.path.normcase(expected))
        id_str = resolve_runtime_identity("codex", {"model_source": "native", "codex_home": "review-codex-rel"})
        id_path = resolve_runtime_identity("codex", {"model_source": "native", "codex_home": Path("review-codex-rel")})
        self.assertEqual(id_str, id_path)

    def test_dsh_str_and_path_home_match_identity_and_runtime_config(self) -> None:
        for raw in ("review-dsh-rel", Path("review-dsh-rel")):
            with self.subTest(raw=type(raw).__name__):
                cfg = {"model_source": "native", "dsh_home": raw}
                expected = os.path.abspath(os.fspath(raw))
                rt = build_dsh_agent(config=cfg)
                self.assertEqual(
                    os.path.normcase(rt._config["dsh_home"]), os.path.normcase(expected),
                )
                self.assertEqual(
                    os.path.normcase(effective_native_dsh_home(cfg)),
                    os.path.normcase(expected),
                )
        id_str = resolve_runtime_identity("dsh", {"model_source": "native", "dsh_home": "review-dsh-rel"})
        id_path = resolve_runtime_identity("dsh", {"model_source": "native", "dsh_home": Path("review-dsh-rel")})
        self.assertEqual(id_str, id_path)

    def test_dsh_top_and_extra_home_same_accepted_different_rejected(self) -> None:
        same = {
            "model_source": "native", "dsh_home": "review-shared-home",
            "extra": {"dsh_home": os.path.abspath("review-shared-home")},
        }
        rt = build_dsh_agent(config=same)
        self.assertEqual(
            os.path.normcase(rt._config["dsh_home"]),
            os.path.normcase(os.path.abspath("review-shared-home")),
        )
        diff = {
            "model_source": "native", "dsh_home": "review-home-a",
            "extra": {"dsh_home": "review-home-b"},
        }
        with self.assertRaises(HarnessConfigError) as ctx:
            build_dsh_agent(config=diff)
        self.assertIn("dsh_home", str(ctx.exception))
        self.assertIn("extra.dsh_home", str(ctx.exception))

    def test_acp_home_sources_conflict_rejected(self) -> None:
        from agent_harness.backends.acp.runtime import AcpRuntime

        with self.assertRaises(HarnessConfigError):
            AcpRuntime("dsh-acp", config={
                "model_source": "native", "dsh_home": "C:/acp-home-a",
                "acp": {"dsh_home": "C:/acp-home-b"},
            })
        # 第二轮审核：显式 Home 优先于宿主环境变量，不再报冲突。
        with mock.patch.dict(os.environ, {"CODEX_HOME": "C:/env-codex-a"}, clear=False):
            from agent_harness.backends.acp.presets import resolve_launch_env

            AcpRuntime("codex-acp", config={
                "model_source": "native", "acp": {"codex_home": "C:/acp-codex-b"},
            })
            env = resolve_launch_env("codex-acp", {
                "model_source": "native", "acp": {"codex_home": "C:/acp-codex-b"},
            })
            self.assertEqual(
                os.path.normcase(env["CODEX_HOME"]),
                os.path.normcase(os.path.abspath("C:/acp-codex-b")),
            )

    def test_env_and_default_home_resolution(self) -> None:
        with mock.patch.dict(os.environ, {"CODEX_HOME": "C:/env-codex", "DSH_HOME": "C:/env-dsh"}, clear=False):
            self.assertEqual(
                os.path.normcase(effective_native_codex_home({"model_source": "native"})),
                os.path.normcase(os.path.abspath("C:/env-codex")),
            )
            self.assertEqual(
                os.path.normcase(effective_native_dsh_home({"model_source": "native"})),
                os.path.normcase(os.path.abspath("C:/env-dsh")),
            )
        with mock.patch.dict(os.environ, {
            "HOME": self.tmp.name, "USERPROFILE": self.tmp.name,
            "CODEX_HOME": "", "DSH_HOME": "",
        }, clear=False):
            self.assertEqual(
                os.path.normcase(effective_native_codex_home({})),
                os.path.normcase(os.path.join(self.tmp.name, ".codex")),
            )
            self.assertEqual(
                os.path.normcase(effective_native_dsh_home({})),
                os.path.normcase(os.path.join(self.tmp.name, ".dsh")),
            )

    @unittest.skipUnless(os.name == "nt", "Windows 路径大小写/分隔符语义")
    def test_windows_path_equivalence_accepted(self) -> None:
        cfg = {
            "model_source": "native", "dsh_home": "C:/Account-A",
            "extra": {"dsh_home": "c:\\account-a"},
        }
        rt = build_dsh_agent(config=cfg)
        self.assertEqual(os.path.normcase(rt._config["dsh_home"]), os.path.normcase("C:/Account-A"))

    def test_direct_dsh_runtime_uses_unified_home_everywhere(self) -> None:
        # 直接构造 DshRuntime（不经 build_dsh_agent）时，Session Home /
        # _validate_environment / patch 目录 / spawn 参数必须与有效 Home 一致。
        extra_home = str(Path(self.tmp.name) / "extra-home")
        env_home = str(Path(self.tmp.name) / "env-home")
        with mock.patch.dict(os.environ, {"DSH_HOME": ""}, clear=False):
            rt = DshRuntime({
                "model_source": "native",
                "extra": {"dsh_home": extra_home},
                "initialize_timeout": 30.0,
                "shutdown_timeout": 1.0,
            })
            expected = os.path.normcase(os.path.abspath(extra_home))
            self.assertEqual(os.path.normcase(str(rt._session_home())), expected)
            self.assertEqual(os.path.normcase(rt._effective_home()), expected)
            self.assertIn(
                hashlib.sha256(expected.encode("utf-8")).hexdigest()[:12],
                str(rt._patch_dir()),
            )
            rt._validate_environment()
            self.assertTrue(Path(extra_home).is_dir())
            self.assertFalse(Path(env_home).exists())
            captured = _spawn_dsh(rt, _Slot(cwd=self.tmp.name))
            self.assertEqual(
                os.path.normcase(str(captured.config.kwargs["dsh_home"])), expected,
            )

        with mock.patch.dict(os.environ, {"DSH_HOME": env_home}, clear=False):
            rt_env = DshRuntime({"model_source": "native"})
            expected_env = os.path.normcase(os.path.abspath(env_home))
            self.assertEqual(os.path.normcase(str(rt_env._session_home())), expected_env)
            self.assertEqual(os.path.normcase(rt_env._effective_home()), expected_env)
            rt_env._validate_environment()
            self.assertTrue(Path(env_home).is_dir())

        # custom 模式 Home 选择行为不变
        custom_home = str(Path(self.tmp.name) / "custom-home")
        custom = DshRuntime({"dsh_home": custom_home})
        self.assertEqual(os.path.normcase(str(custom._session_home())),
                         os.path.normcase(os.path.abspath(custom_home)))
        self.assertEqual(os.path.normcase(custom._effective_home()),
                         os.path.normcase(os.path.abspath(custom_home)))

    def test_build_native_does_not_create_or_modify_official_home(self) -> None:
        home = Path(self.tmp.name) / "official-home"
        home.mkdir()
        _build_codex({"model_source": "native", "codex_home": str(home)})
        self.assertEqual(list(home.iterdir()), [])
        build_dsh_agent(config={"model_source": "native", "dsh_home": str(home)})
        self.assertEqual(list(home.iterdir()), [])


class _MiniRuntime:
    def __init__(self):
        self.started = 0
        self.closed = 0

    async def start(self):
        self.started += 1

    async def close(self):
        self.closed += 1

    def session(self, **kwargs):
        raise NotImplementedError

    def session_home_exists(self, session_id: str) -> bool:
        return True


class CustomFingerprintEquivalenceTests(unittest.TestCase):
    def _configs(self):
        return {
            "codex": {
                "provider_id": "gw", "protocol": "openai-chat",
                "base_url": "https://gw.example/v1", "api_key": "sk-x",
                "model": "m-codex", "model_context_window": 100000,
            },
            "dsh": {
                "provider_id": "gw", "protocol": "openai-chat",
                "base_url": "https://gw.example/v1", "api_key": "sk-x",
                "model": "m-dsh",
            },
            "acp": {
                "acp": {"command": "fake-acp", "args": ["--stdio"], "env": {"TOKEN": "v"}, "timeout": 12},
            },
            "codex-acp": {
                "acp": {"codex_acp_command": "fake-codex-acp", "codex_acp_args": ["x"], "env": {"TOKEN": "v"}},
            },
            "dsh-acp": {
                "acp": {"dsh_command": "dsh", "dsh_home": "C:/dsh-review", "dsh_acp_args": ["--profile", "acp"]},
            },
            "llm": {
                "protocol": "openai-chat", "base_url": "https://api.example/v1",
                "api_key": "sk-x", "model": "m-llm",
            },
        }

    def test_omit_and_explicit_custom_have_equal_identity_and_pool_fp(self) -> None:
        for backend, cfg in self._configs().items():
            with self.subTest(backend=backend):
                original = copy.deepcopy(cfg)
                explicit = dict(cfg, model_source="custom")
                enum = dict(cfg, model_source=ModelSource.CUSTOM)
                self.assertEqual(
                    resolve_runtime_identity(backend, cfg),
                    resolve_runtime_identity(backend, explicit),
                )
                self.assertEqual(
                    resolve_runtime_identity(backend, cfg),
                    resolve_runtime_identity(backend, enum),
                )
                self.assertEqual(
                    resolve_pool_fingerprint(backend, cfg),
                    resolve_pool_fingerprint(backend, explicit),
                )
                self.assertEqual(cfg, original)  # 不修改调用方 config
                if backend == "acp":
                    nested = {"acp": dict(cfg["acp"], model_source="custom")}
                    self.assertEqual(
                        resolve_runtime_identity(backend, cfg),
                        resolve_runtime_identity(backend, nested),
                    )
                    both = dict(nested, model_source="custom")
                    self.assertEqual(
                        resolve_runtime_identity(backend, cfg),
                        resolve_runtime_identity(backend, both),
                    )

    def test_native_and_custom_identity_stay_different(self) -> None:
        env_patch = mock.patch.dict(
            os.environ, {"CODEX_HOME": "", "DSH_HOME": ""}, clear=False,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        cases = [
            ("codex", {"codex_home": "C:/review-native-a"}),
            ("dsh", {"dsh_home": "C:/review-native-a"}),
            ("acp", {"acp": {"command": "fake-acp"}}),
            ("codex-acp", {"acp": {"codex_acp_command": "fake-codex-acp"}}),
            ("dsh-acp", {"acp": {"dsh_command": "dsh", "dsh_home": "C:/review-native-a"}}),
        ]
        for backend, base in cases:
            with self.subTest(backend=backend):
                self.assertNotEqual(
                    resolve_runtime_identity(backend, base),
                    resolve_runtime_identity(backend, dict(base, model_source="native")),
                )

    def test_actual_connection_changes_still_change_identity(self) -> None:
        for backend, cfg in self._configs().items():
            with self.subTest(backend=backend):
                changed = copy.deepcopy(cfg)
                if backend in ("codex", "dsh", "llm"):
                    changed["model"] = "another-model"
                elif backend == "acp":
                    changed["acp"]["args"] = ["--other"]
                elif backend == "codex-acp":
                    changed["acp"]["codex_acp_command"] = "other-command"
                else:  # dsh-acp
                    changed["acp"]["dsh_home"] = "C:/other-dsh"
                self.assertNotEqual(
                    resolve_runtime_identity(backend, cfg),
                    resolve_runtime_identity(backend, changed),
                )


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


class _MiniSessionRuntime(_MiniRuntime):
    def session(self, **kwargs):
        return _MiniChat(kwargs.get("thread_id") or "th-1")


class NoRebuildOnExplicitCustomTests(unittest.IsolatedAsyncioTestCase):
    def _registry(self, names):
        reg = HarnessRegistry()
        created: list[_MiniSessionRuntime] = []

        def factory(*, config=None, logger=None, **kw):
            rt = _MiniSessionRuntime()
            created.append(rt)
            return rt

        for name in names:
            reg.register(HarnessSpec(
                name, factory,
                capabilities=HarnessCapabilities(
                    resume=True, resume_scope="session",
                    resume_requires=("session_id",),
                    supported_model_sources=("custom", "native"),
                    native_model_override=False,
                ),
            ))
        return reg, created

    async def test_scope_and_pool_do_not_rebuild_between_omit_and_explicit_custom(self) -> None:
        configs = CustomFingerprintEquivalenceTests()._configs()
        reg, created = self._registry(list(configs))
        explicit = {name: dict(cfg, model_source="custom") for name, cfg in configs.items()}
        async with TaskAgentScope(registry=reg) as scope:
            for name, cfg in configs.items():
                a = await scope.get(name, config=cfg)
                b = await scope.get(name, config=explicit[name])
                c = await scope.get(name, config=cfg)
                self.assertIs(a, b)
                self.assertIs(a, c)
        self.assertEqual(len(created), len(configs))
        self.assertTrue(all(rt.started == 1 for rt in created))

        made = []
        pool = RuntimePool(
            lambda owner, key: made.append(1) or SessionManager(InMemorySessionStore()),
        )
        self.addAsyncCleanup(pool.close_all)
        for name, cfg in configs.items():
            async with pool.session(
                owner=name, key="k", backend=name, config=cfg,
            ) as first:
                manager = first.manager
            async with pool.session(
                owner=name, key="k", backend=name, config=explicit[name],
            ) as second:
                self.assertIs(second.manager, manager)
                self.assertFalse(second.rebuilt)
        self.assertEqual(len(made), len(configs))

    async def test_old_custom_session_state_without_model_source_still_resumes(self) -> None:
        cfg = {"acp": {"command": "fake-acp"}}
        reg, _created = self._registry(["acp"])
        store = InMemorySessionStore()
        rid = resolve_runtime_identity("acp", cfg)
        await store.save("k", SessionState(
            backend="acp", session_id="th-1", model="m", cwd="/w",
            runtime_identity=rid,  # 1.7.0 存档无 model_source，默认 custom
        ))
        mgr = SessionManager(store, registry=reg)
        self.addAsyncCleanup(mgr.close_all)
        res = await mgr.resume_detailed(
            "k", backend="acp", config=cfg, cwd="/w", model="m",
        )
        self.assertTrue(res.resumed)
