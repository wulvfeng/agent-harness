"""1.8.0 Native 模型来源模式：核心解析 / 能力 / 身份 / DSH 配置 / 池与恢复。

全部零 SDK / 零网络：DSH 用注入的假 deepseek_harness 模块捕获构造参数；
Codex 用假 openai_codex 模块；ACP 只构造 AcpRuntime 不启动子进程。
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_harness import (
    AuthCheckResult,
    AuthStatus,
    FileSystemSessionStore,
    HarnessCapabilities,
    HarnessConfigError,
    HarnessRegistry,
    HarnessSpec,
    HarnessUnsupportedCapabilityError,
    InMemorySessionStore,
    ModelSource,
    RuntimePool,
    SessionManager,
    SessionState,
    TaskAgentScope,
    build_agent,
    check_auth,
    config_fingerprint,
    create_default_registry,
    create_extended_registry,
    effective_runtime_identity,
    effective_capabilities,
    resolve_pool_fingerprint,
    resolve_runtime_identity,
)
from agent_harness.backends.dsh import DshRuntime, _Slot, build_dsh_agent
from agent_harness.model_source import (
    effective_native_codex_home,
    effective_native_dsh_home,
    model_source_from_config,
    parse_model_source,
    validate_model_source,
    validate_native_conflicts,
)


class ModelSourceParsingTests(unittest.TestCase):
    def test_default_is_custom(self) -> None:
        self.assertIs(model_source_from_config(None), ModelSource.CUSTOM)
        self.assertIs(model_source_from_config({}), ModelSource.CUSTOM)
        self.assertIs(model_source_from_config({"model_source": None}), ModelSource.CUSTOM)
        self.assertIs(model_source_from_config({"model_source": "  "}), ModelSource.CUSTOM)
        self.assertIs(parse_model_source(None), ModelSource.CUSTOM)

    def test_explicit_enum_and_string_forms(self) -> None:
        for raw in ("custom", "CUSTOM", " custom ", ModelSource.CUSTOM):
            self.assertIs(parse_model_source(raw), ModelSource.CUSTOM)
        for raw in ("native", "Native", " native ", ModelSource.NATIVE):
            self.assertIs(parse_model_source(raw), ModelSource.NATIVE)
        self.assertIs(model_source_from_config({"model_source": "native"}), ModelSource.NATIVE)
        self.assertIs(
            model_source_from_config({"acp": {"model_source": "native"}}),
            ModelSource.NATIVE,
        )

    def test_invalid_values_raise_not_fallback(self) -> None:
        for raw in ("auto", "natives", 1, 0, [], {}, True):
            with self.subTest(raw=raw):
                with self.assertRaises(HarnessConfigError):
                    parse_model_source(raw)
                with self.assertRaises(HarnessConfigError):
                    model_source_from_config({"model_source": raw})

    def test_top_level_and_acp_source_conflict(self) -> None:
        with self.assertRaises(HarnessConfigError):
            model_source_from_config({
                "model_source": "custom", "acp": {"model_source": "native"},
            })
        same = {"model_source": "native", "acp": {"model_source": "native"}}
        self.assertIs(model_source_from_config(same), ModelSource.NATIVE)

    def test_capabilities_default_custom_only_and_query(self) -> None:
        cap = HarnessCapabilities()
        self.assertEqual(cap.supported_model_sources, ("custom",))
        self.assertFalse(cap.native_model_override)
        self.assertFalse(cap.auth_status_check)
        self.assertTrue(cap.supports_model_source("custom"))
        self.assertTrue(cap.supports_model_source(ModelSource.CUSTOM))
        self.assertFalse(cap.supports_model_source("native"))
        self.assertFalse(cap.supports_model_source("bogus"))

        default = create_default_registry()
        self.assertEqual(default.capabilities("codex").supported_model_sources, ("custom", "native"))
        self.assertTrue(default.capabilities("codex").native_model_override)
        self.assertTrue(default.capabilities("codex").auth_status_check)
        self.assertEqual(default.capabilities("dsh").supported_model_sources, ("custom", "native"))
        self.assertTrue(default.capabilities("dsh").native_model_override)
        self.assertFalse(default.capabilities("dsh").auth_status_check)
        ext = create_extended_registry(acp=True, llm=True)
        for name in ("acp", "codex-acp", "dsh-acp"):
            self.assertEqual(ext.capabilities(name).supported_model_sources, ("custom", "native"))
            self.assertFalse(ext.capabilities(name).native_model_override)
        self.assertEqual(ext.capabilities("llm").supported_model_sources, ("custom",))
        declared = HarnessCapabilities(
            supported_model_sources=("custom", "native"),
            native_model_override=True, auth_status_check=True,
        )
        eff = effective_capabilities(declared, None)
        self.assertEqual(eff.supported_model_sources, ("custom", "native"))
        self.assertTrue(eff.native_model_override)
        self.assertTrue(eff.auth_status_check)

    def test_build_agent_validates_before_factory(self) -> None:
        with self.assertRaises(HarnessConfigError):
            build_agent("codex", config={"model_source": "auto"})
        # 冲突在 build 之前拒绝，不需要安装 openai_codex。
        with self.assertRaises(HarnessConfigError):
            build_agent("codex", config={"model_source": "native", "api_key": "sk-x"})
        with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx:
            build_agent(
                "llm", registry=create_extended_registry(llm=True),
                config={"model_source": "native", "base_url": "https://x", "api_key": "k"},
            )
        self.assertEqual(ctx.exception.capability, "model_source")

    def test_third_party_adapter_still_custom_only(self) -> None:
        calls: list[object] = []
        reg = HarnessRegistry()
        reg.register(HarnessSpec(
            "third-party", lambda *, config=None, logger=None, **kw: calls.append((config, kw)) or object(),
            capabilities=HarnessCapabilities(),
        ))
        with self.assertRaises(HarnessUnsupportedCapabilityError):
            build_agent("third-party", registry=reg, config={"model_source": "native"})
        self.assertEqual(calls, [])
        self.assertIsInstance(build_agent("third-party", registry=reg, config={}), object)
        self.assertEqual(len(calls), 1)

    def test_validate_native_conflicts_field_names_only(self) -> None:
        with self.assertRaises(HarnessConfigError) as ctx:
            validate_native_conflicts(
                "codex", {"api_key": "super-secret", "base_url": "https://x", "protocol": "openai-chat"},
                allow_model=True,
            )
        text = str(ctx.exception)
        self.assertIn("api_key", text)
        self.assertIn("base_url", text)
        self.assertNotIn("super-secret", text)
        validate_native_conflicts("codex", {"model": "gpt-5"}, allow_model=True)
        with self.assertRaises(HarnessConfigError):
            validate_native_conflicts("codex", {"model": "gpt-5"}, allow_model=False)

    def test_validate_model_source_unsupported(self) -> None:
        with self.assertRaises(HarnessUnsupportedCapabilityError):
            validate_model_source("fake", {"model_source": "native"}, HarnessCapabilities())
        self.assertIs(
            validate_model_source("fake", {"model_source": "custom"}, HarnessCapabilities()),
            ModelSource.CUSTOM,
        )


class NativeIdentityTests(unittest.TestCase):
    def test_custom_identity_and_pool_fingerprint_unchanged(self) -> None:
        cfg = {
            "provider_id": "p", "protocol": "openai-chat", "base_url": "https://x",
            "api_key": "sk-old", "model": "m", "extra": {"reasoning_effort": "high"},
        }
        expected = config_fingerprint(cfg)
        self.assertEqual(resolve_runtime_identity("codex", cfg), expected)
        self.assertEqual(resolve_runtime_identity("codex", dict(cfg, model_source="custom")), expected)
        self.assertEqual(resolve_pool_fingerprint("codex", cfg, "ext"), "ext")
        self.assertEqual(effective_runtime_identity("codex", cfg, "ext"), "ext")
        # 旧配置（无 model_source）与显式 custom 指纹相同
        self.assertEqual(config_fingerprint({"model": "m"}), config_fingerprint({"model": "m", "model_source": "custom"}))

    def test_native_identity_differs_and_includes_home_env_model(self) -> None:
        base = {"model_source": "native", "codex_home": "C:/codex-a"}
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-env-a", "CODEX_HOME": ""}, clear=False):
            a = resolve_runtime_identity("codex", base)
            a_again = resolve_runtime_identity("codex", dict(base))
            b = resolve_runtime_identity("codex", dict(base, codex_home="C:/codex-b"))
            c = resolve_runtime_identity("codex", dict(base, model="gpt-native"))
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-env-b", "CODEX_HOME": ""}, clear=False):
            d = resolve_runtime_identity("codex", base)
        self.assertNotEqual(a, config_fingerprint(base))
        self.assertEqual(a, a_again)
        self.assertNotEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertNotEqual(a, d)
        self.assertNotIn("sk-env", a)
        self.assertEqual(len(a), 16)
        # 显式非敏感配置身份（文档约定）参与 native 自动身份
        self.assertNotEqual(
            resolve_runtime_identity("codex", dict(base, native_identity="account-a")),
            resolve_runtime_identity("codex", dict(base, native_identity="account-b")),
        )

    def test_native_dsh_identity_home_and_env(self) -> None:
        base = {"model_source": "native"}
        with mock.patch.dict(os.environ, {"DSH_HOME": "C:/env-a", "DEEPSEEK_API_KEY": "sk-a"}, clear=False):
            a = resolve_runtime_identity("dsh", base)
        with mock.patch.dict(os.environ, {"DSH_HOME": "C:/env-a", "DEEPSEEK_API_KEY": "sk-b"}, clear=False):
            b = resolve_runtime_identity("dsh", base)
        with mock.patch.dict(os.environ, {"DSH_HOME": "C:/env-b", "DEEPSEEK_API_KEY": "sk-a"}, clear=False):
            c = resolve_runtime_identity("dsh", base)
        self.assertNotEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertNotEqual(a, config_fingerprint(base))

    def test_effective_identity_merges_extra_for_native_only(self) -> None:
        cfg = {"model_source": "native", "codex_home": "C:/codex-a"}
        auto = resolve_runtime_identity("codex", cfg)
        self.assertEqual(effective_runtime_identity("codex", cfg, ""), auto)
        self.assertEqual(effective_runtime_identity("codex", cfg, "account-b"), f"account-b|{auto}")
        # 幂等：传回已合并值不会重复追加
        merged = effective_runtime_identity("codex", cfg, "account-b")
        self.assertEqual(effective_runtime_identity("codex", cfg, merged), merged)
        # 第二轮审核：池指纹改为结构化表达，config_fp 与 runtime_identity 字段独立，
        # 同字符串出现在不同字段不再被当作重复字段删除。
        pool_fp = resolve_pool_fingerprint("codex", cfg, "account-b")
        self.assertTrue(pool_fp.startswith("pool2:"))
        self.assertNotEqual(pool_fp, "account-b")
        self.assertEqual(pool_fp, resolve_pool_fingerprint("codex", cfg, "account-b"))
        self.assertNotEqual(
            pool_fp, resolve_pool_fingerprint("codex", cfg, "", runtime_identity="account-b"),
        )

    def test_native_home_helpers(self) -> None:
        with mock.patch.dict(os.environ, {"CODEX_HOME": "C:/env-codex"}, clear=False):
            self.assertEqual(Path(effective_native_codex_home({"model_source": "native"})), Path("C:/env-codex").resolve())
        with mock.patch.dict(os.environ, {"CODEX_HOME": ""}, clear=False):
            self.assertEqual(
                Path(effective_native_codex_home({"codex_home": "C:/explicit-codex"})),
                Path("C:/explicit-codex").resolve(),
            )
        with mock.patch.dict(os.environ, {"DSH_HOME": "C:/env-dsh"}, clear=False):
            self.assertEqual(Path(effective_native_dsh_home({"model_source": "native"})), Path("C:/env-dsh").resolve())
        with mock.patch.dict(os.environ, {"DSH_HOME": ""}, clear=False):
            self.assertEqual(
                Path(effective_native_dsh_home({"extra": {"dsh_home": "C:/extra-dsh"}})),
                Path("C:/extra-dsh").resolve(),
            )

    def test_session_state_model_source_roundtrip_and_old_default(self) -> None:
        s = SessionState(backend="codex", session_id="t", model_source="native")
        self.assertEqual(SessionState.from_dict(s.to_dict()).model_source, "native")
        old = SessionState.from_dict({"backend": "codex", "session_id": "t"})
        self.assertEqual(old.model_source, "custom")
        self.assertEqual(SessionState().model_source, "custom")


class _CapturingHarness:
    def __init__(self, config):
        self.config = config
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def close(self):
        self.closed = True


class _CapturingHarnessConfig:
    def __init__(self, **kwargs):
        self.kwargs = dict(kwargs)


def _fake_dsh_sdk():
    mod = types.ModuleType("deepseek_harness")
    mod.DeepSeekHarness = _CapturingHarness
    mod.DeepSeekHarnessConfig = _CapturingHarnessConfig
    return mod


class DshNativeConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-native-dsh-")
        self.addCleanup(self.tmp.cleanup)
        self.home = str(Path(self.tmp.name) / "dsh-home")
        os.makedirs(self.home, exist_ok=True)
        self.cache = str(Path(self.tmp.name) / "cache")
        self._env = mock.patch.dict(
            os.environ,
            {
                "DSH_HOME": self.home,
                "AGENT_HARNESS_CACHE_DIR": self.cache,
                "GEN_DSH_MODEL": "pkg-model",
                "GEN_DSH_PROVIDER": "pkg-provider",
                "GEN_DSH_API_KEY": "pkg-secret",
                "GEN_DSH_BASE_URL": "https://pkg.example/v1",
            },
            clear=False,
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_native_ignores_package_default_model_and_connection_fields(self) -> None:
        rt = build_dsh_agent(config={"model_source": "native"})
        cfg = rt._config
        self.assertEqual(cfg["model_source"], "native")
        self.assertEqual(Path(cfg["dsh_home"]).resolve(), Path(self.home).resolve())
        for key in ("provider", "model", "api_key", "base_url", "api", "provider_name"):
            self.assertIsNone(cfg.get(key), key)
        self.assertEqual(cfg["model_catalog"], [])
        # 非模型连接项保持原有默认值
        self.assertEqual(cfg["profile"], "sdk")
        self.assertEqual(cfg["permission_mode"], "danger-full-access")
        self.assertIsNotNone(rt)

    def test_custom_mode_still_uses_package_defaults(self) -> None:
        rt = build_dsh_agent(config={})
        cfg = rt._config
        self.assertEqual(cfg["provider"], "pkg-provider")
        self.assertEqual(cfg["model"], "pkg-model")
        self.assertEqual(cfg["api_key"], "pkg-secret")
        self.assertEqual(cfg["base_url"], "https://pkg.example/v1")
        self.assertNotEqual(cfg.get("model_source"), "native")

    def test_native_allows_explicit_native_model_only(self) -> None:
        rt = build_dsh_agent(config={"model_source": "native", "model": "deepseek-v5-native"})
        self.assertEqual(rt._config["model"], "deepseek-v5-native")
        self.assertIsNone(rt._config.get("provider"))

    def test_native_rejects_custom_connection_conflicts(self) -> None:
        cases = [
            {"api_key": "sk-x"},
            {"base_url": "https://x"},
            {"provider_id": "my-provider", "protocol": "openai-chat"},
            {"protocol": "openai-chat"},
            {"model_context_window": 1000},
            {"model_max_output_tokens": 1000},
            {"extra_env": {"DEEPSEEK_API_KEY": "sk-x"}},
            {"extra_env": {"DEEPSEEK_BASE_URL": "https://x"}},
        ]
        for extra in cases:
            with self.subTest(extra=extra):
                with self.assertRaises(HarnessConfigError):
                    build_dsh_agent(config={"model_source": "native", **extra})

    def test_native_patch_dir_is_package_cache_not_official_home(self) -> None:
        rt = build_dsh_agent(config={"model_source": "native"})
        patch_dir = rt._patch_dir()
        self.assertNotEqual(Path(patch_dir).resolve(), (Path(self.home) / "patches").resolve())
        self.assertTrue(str(patch_dir).startswith(self.cache))
        self.assertFalse((Path(self.home) / "patches").exists())

    def test_native_spawn_omits_custom_model_config_but_keeps_other_env(self) -> None:
        rt = build_dsh_agent(config={
            "model_source": "native",
            "mcp_servers": [{"name": "docs", "transport": "http", "url": "https://mcp.example/mcp"}],
            "mcp_env": {"DOCS_TOKEN": "mcp-secret"},
        })
        slot = _Slot(cwd=self.tmp.name, permission_mode="workspace-write")
        fake = _fake_dsh_sdk()
        with mock.patch.dict(sys.modules, {"deepseek_harness": fake}):
            harness = rt._spawn_blocking(slot)
        kw = harness.config.kwargs
        self.assertNotIn("provider", kw)
        self.assertNotIn("model", kw)
        self.assertNotIn("api_key", kw)
        self.assertNotIn("base_url", kw)
        self.assertEqual(Path(kw["dsh_home"]).resolve(), Path(self.home).resolve())
        self.assertEqual(kw["env"]["DSH_PERMISSION_MODE"], "workspace-write")
        self.assertNotIn("DEEPSEEK_API_KEY", kw["env"])
        self.assertNotIn("DEEPSEEK_BASE_URL", kw["env"])
        self.assertNotIn("GEN_ENDPOINT_API_KEY", kw["env"])
        self.assertEqual(kw["env"]["DOCS_TOKEN"], "mcp-secret")
        self.assertTrue(kw["patches"])
        for p in kw["patches"]:
            self.assertTrue(Path(p).exists(), p)
            self.assertFalse(str(Path(p).resolve()).lower().startswith(str(Path(self.home).resolve()).lower()), p)
        self.assertTrue(any(Path(p).name.startswith("mcp-") for p in kw["patches"]))
        self.assertTrue(harness.started)

    def test_native_spawn_passes_explicit_model_only(self) -> None:
        rt = build_dsh_agent(config={"model_source": "native"})
        slot = _Slot(cwd=self.tmp.name, model="native-model-x", permission_mode="danger-full-access")
        fake = _fake_dsh_sdk()
        with mock.patch.dict(sys.modules, {"deepseek_harness": fake}):
            harness = rt._spawn_blocking(slot)
        kw = harness.config.kwargs
        self.assertEqual(kw.get("model"), "native-model-x")
        self.assertNotIn("provider", kw)

    def test_native_spawn_still_injects_skills_patch(self) -> None:
        skill_dir = Path(self.tmp.name) / "skill-a"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("---\nname: a\ndescription: d\n---\n", "utf-8")
        rt = build_dsh_agent(config={"model_source": "native"})
        slot = _Slot(
            cwd=self.tmp.name, permission_mode="danger-full-access",
            skill_roots=(str(skill_dir),),
        )
        fake = _fake_dsh_sdk()
        with mock.patch.dict(sys.modules, {"deepseek_harness": fake}):
            harness = rt._spawn_blocking(slot)
        kw = harness.config.kwargs
        self.assertTrue(any(Path(p).name.startswith("skills-") for p in kw["patches"]))
        for p in kw["patches"]:
            self.assertFalse(str(Path(p).resolve()).lower().startswith(str(Path(self.home).resolve()).lower()), p)

    def test_custom_spawn_still_injects_connection_config(self) -> None:
        rt = build_dsh_agent(config={})
        slot = _Slot(cwd=self.tmp.name, permission_mode="danger-full-access")
        fake = _fake_dsh_sdk()
        with mock.patch.dict(sys.modules, {"deepseek_harness": fake}):
            harness = rt._spawn_blocking(slot)
        kw = harness.config.kwargs
        self.assertEqual(kw["provider"], "pkg-provider")
        self.assertEqual(kw["model"], "pkg-model")
        self.assertEqual(kw["api_key"], "pkg-secret")
        self.assertEqual(kw["base_url"], "https://pkg.example/v1")
        self.assertEqual(kw["env"]["GEN_ENDPOINT_API_KEY"], "pkg-secret")

    def test_native_blocks_portable_export_and_import(self) -> None:
        rt = build_dsh_agent(config={"model_source": "native"})
        self.assertEqual(rt.export_session("sid", portable=True), b"")
        with self.assertRaises(HarnessConfigError):
            rt.import_session(SimpleNamespace(payload=b"zip"))

    def test_dsh_check_auth_is_unsupported(self) -> None:
        rt = build_dsh_agent(config={"model_source": "native"})
        result = asyncio.run(rt.check_auth())
        self.assertIs(result.status, AuthStatus.UNSUPPORTED)
        self.assertEqual(result.backend, "dsh")
        self.assertEqual(result.model_source, "native")



class _FakeCodexSdk:
    """把 openai_codex 的假模块装进 sys.modules，退出时恢复原状。"""

    _NAMES = (
        "openai_codex", "openai_codex.generated", "openai_codex.generated.v2_all",
        "agent_harness.codex", "agent_harness.codex.service",
        "agent_harness.codex.consumer", "agent_harness.backends.codex",
    )

    def __enter__(self):
        self._saved = {name: sys.modules.get(name) for name in self._NAMES}
        for name in self._NAMES:
            sys.modules.pop(name, None)
        root = types.ModuleType("openai_codex")
        root.__path__ = []  # type: ignore[attr-defined]
        generated = types.ModuleType("openai_codex.generated")
        generated.__path__ = []  # type: ignore[attr-defined]
        v2 = types.ModuleType("openai_codex.generated.v2_all")

        class Dummy:
            def __init__(self, *args, **kwargs):
                pass

        def v2_getattr(name):
            if name.startswith("__"):
                raise AttributeError(name)
            return Dummy

        v2.__getattr__ = v2_getattr  # type: ignore[attr-defined]

        class ReasoningEffort:
            def __init__(self, value):
                self.value = value

        ReasoningEffort.medium = ReasoningEffort("medium")  # type: ignore[attr-defined]
        ReasoningEffort.low = ReasoningEffort("low")  # type: ignore[attr-defined]
        v2.ReasoningEffort = ReasoningEffort

        class Sandbox:
            def __init__(self, value):
                self.value = value

        Sandbox.read_only = Sandbox("read_only")
        Sandbox.workspace_write = Sandbox("workspace_write")
        Sandbox.full_access = Sandbox("full_access")

        class ApprovalMode:
            def __init__(self, value):
                self.value = value

        ApprovalMode.deny_all = ApprovalMode("deny_all")
        ApprovalMode.auto_review = ApprovalMode("auto_review")

        @dataclasses.dataclass
        class CodexConfig:
            config_overrides: tuple = ()
            env: dict | None = None
            cwd: str | None = None
            codex_bin: str | None = None
            launch_args_override: tuple | None = None

        class AsyncCodex:
            def __init__(self, config=None):
                self.config = config

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return None

            async def account(self, *, refresh_token=False):
                raise RuntimeError("fake account not configured")

        root.CodexConfig = CodexConfig
        root.AsyncCodex = AsyncCodex
        root.Sandbox = Sandbox
        root.ApprovalMode = ApprovalMode
        root.generated = generated
        generated.v2_all = v2
        sys.modules.update({
            "openai_codex": root,
            "openai_codex.generated": generated,
            "openai_codex.generated.v2_all": v2,
        })
        return self

    def __exit__(self, *exc):
        for name in self._NAMES:
            sys.modules.pop(name, None)
        for name, module in self._saved.items():
            if module is not None:
                sys.modules[name] = module
        return False


class _AccountClient:
    """Codex AsyncCodex.account() 的假实现（记录调用，不登录/不发模型请求）。"""

    def __init__(self, *, response=None, exc: BaseException | None = None, delay: float = 0.0):
        self.response = response
        self.exc = exc
        self.delay = delay
        self.account_calls = 0
        self.login_calls = 0

    async def account(self, *, refresh_token: bool = False):
        self.account_calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.response

    async def login_api_key(self, *a, **k):
        self.login_calls += 1
        raise AssertionError("check_auth must never login")

    async def login_chatgpt(self, *a, **k):
        self.login_calls += 1
        raise AssertionError("check_auth must never login")

    async def logout(self, *a, **k):
        self.login_calls += 1
        raise AssertionError("check_auth must never logout")


class CodexNativeSdkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ah-native-codex-")
        self.addCleanup(self.tmp.cleanup)
        self.home = str(Path(self.tmp.name) / "codex-home")
        # 隔离宿主环境里的 CODEX_HOME，避免与测试显式 codex_home 产生真实冲突。
        env_patch = mock.patch.dict(os.environ, {"CODEX_HOME": ""}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _build(self, config):
        from agent_harness.backends.codex import build_codex_agent

        return build_codex_agent(config=config)

    async def test_native_codex_omits_custom_provider_and_api_key_keeps_mcp(self) -> None:
        cfg = {
            "model_source": "native",
            "model": "gpt-native",
            "codex_home": self.home,
            "extra": {"reasoning_effort": "high"},
            "mcp_servers": [{"name": "docs", "transport": "http", "url": "https://mcp.example/mcp"}],
            "mcp_env": {"DOCS_TOKEN": "mcp-secret"},
        }
        with _FakeCodexSdk():
            agent = self._build(cfg)
            ov = list(agent._config.config_overrides)
            env = agent._config.env or {}
        self.assertIn("model=gpt-native", ov)
        self.assertIn("sandbox_mode=danger-full-access", ov)
        self.assertIn("web_search=disabled", ov)
        self.assertFalse([x for x in ov if x.startswith("model_provider=")])
        self.assertFalse([x for x in ov if x.startswith("model_providers.")])
        self.assertFalse([x for x in ov if x.startswith("model_context_window=")])
        self.assertFalse([x for x in ov if x.startswith("model_max_output_tokens=")])
        self.assertTrue([x for x in ov if x.startswith("mcp_servers.docs.")], ov)
        self.assertNotIn("CODEX_USER_API_KEY", env)
        self.assertEqual(env.get("DOCS_TOKEN"), "mcp-secret")
        self.assertEqual(Path(env["CODEX_HOME"]).resolve(), Path(self.home).resolve())
        self.assertEqual(agent._model_source, "native")
        self.assertEqual(Path(agent._codex_home).resolve(), Path(self.home).resolve())
        self.assertFalse(any("mcp-secret" in str(x) for x in ov))

    async def test_native_codex_without_model_does_not_inject_package_default(self) -> None:
        with _FakeCodexSdk():
            agent = self._build({"model_source": "native", "codex_home": self.home})
            ov = list(agent._config.config_overrides)
            env = agent._config.env
        self.assertFalse([x for x in ov if x.startswith("model=")])
        self.assertFalse([x for x in ov if x.startswith("model_provider=")])
        self.assertNotIn("CODEX_USER_API_KEY", env or {})
        # 未显式给 codex_home 时也注入统一解析出的官方默认 Home，保证身份与启动一致
        with _FakeCodexSdk():
            agent2 = self._build({"model_source": "native"})
        self.assertEqual(
            Path((agent2._config.env or {})["CODEX_HOME"]).resolve(),
            Path(effective_native_codex_home({"model_source": "native"})).resolve(),
        )

    async def test_custom_codex_overrides_unchanged(self) -> None:
        cfg = {
            "provider_id": "gw", "protocol": "openai-responses",
            "base_url": "https://gw.example/v1", "api_key": "sk-custom",
            "model": "m-custom", "model_context_window": 200000,
            "model_max_output_tokens": 8000,
        }
        with _FakeCodexSdk():
            agent = self._build(cfg)
            ov = list(agent._config.config_overrides)
            env = agent._config.env or {}
        self.assertIn("model=m-custom", ov)
        self.assertIn("model_provider=gw", ov)
        self.assertIn("model_providers.gw.name=gw", ov)
        self.assertIn("model_providers.gw.wire_api=responses", ov)
        self.assertIn("model_providers.gw.base_url=https://gw.example/v1", ov)
        self.assertIn("model_providers.gw.env_key=CODEX_USER_API_KEY", ov)
        self.assertIn("model_context_window=200000", ov)
        self.assertIn("model_max_output_tokens=8000", ov)
        self.assertEqual(env.get("CODEX_USER_API_KEY"), "sk-custom")
        self.assertEqual(agent._model_source, "custom")

    async def test_native_codex_conflicts_rejected(self) -> None:
        with _FakeCodexSdk():
            for extra in (
                {"api_key": "sk-x"}, {"base_url": "https://x"},
                {"provider_id": "gw"}, {"protocol": "openai-chat"},
                {"model_context_window": 10}, {"model_max_output_tokens": 10},
            ):
                with self.subTest(extra=extra):
                    with self.assertRaises(HarnessConfigError):
                        self._build({"model_source": "native", **extra})

    async def test_native_codex_export_import_guards(self) -> None:
        with _FakeCodexSdk():
            agent = self._build({"model_source": "native", "codex_home": self.home})
            self.assertEqual(agent.export_session("thread-1", portable=True), b"")
            with self.assertRaises(HarnessConfigError):
                agent.import_session(SimpleNamespace(payload=b"zip"))

    async def test_codex_check_auth_authenticated_chatgpt_and_no_email(self) -> None:
        resp = SimpleNamespace(
            account=SimpleNamespace(root=SimpleNamespace(
                type="chatgpt", email="secret@example.com", plan_type="plus",
            )),
            requires_openai_auth=True,
        )
        client = _AccountClient(response=resp)
        with _FakeCodexSdk():
            agent = self._build({"model_source": "native", "codex_home": self.home})
        agent._codex = client
        result = await agent.check_auth()
        self.assertIs(result.status, AuthStatus.AUTHENTICATED)
        self.assertEqual(result.auth_method, "chatgpt")
        self.assertEqual(result.backend, "codex")
        self.assertEqual(result.model_source, "native")
        self.assertIsNone(result.message)
        d = result.to_dict()
        self.assertEqual(d["status"], "authenticated")
        self.assertNotIn("secret@example.com", repr(d))
        self.assertEqual(client.account_calls, 1)
        self.assertEqual(client.login_calls, 0)
        # 顶层 helper 等价
        again = await check_auth(agent)
        self.assertIs(again.status, AuthStatus.AUTHENTICATED)
        self.assertEqual(client.account_calls, 2)

    async def test_codex_check_auth_unauthenticated_and_unknown(self) -> None:
        with _FakeCodexSdk():
            agent = self._build({"model_source": "native", "codex_home": self.home})
        for resp, expected in (
            (SimpleNamespace(account=None, requires_openai_auth=True), AuthStatus.UNAUTHENTICATED),
            (SimpleNamespace(account=None, requires_openai_auth=False), AuthStatus.UNKNOWN),
            (SimpleNamespace(account=SimpleNamespace(root=SimpleNamespace(type="apiKey")), requires_openai_auth=True), AuthStatus.AUTHENTICATED),
        ):
            agent._codex = _AccountClient(response=resp)
            result = await agent.check_auth()
            self.assertIs(result.status, expected)
        agent._codex = _AccountClient(response=SimpleNamespace(
            account=SimpleNamespace(root=SimpleNamespace(type="apiKey")),
            requires_openai_auth=True,
        ))
        result = await agent.check_auth()
        self.assertEqual(result.auth_method, "api_key")

    async def test_codex_check_auth_failure_timeout_and_secret_redaction(self) -> None:
        with _FakeCodexSdk():
            agent = self._build({"model_source": "native", "codex_home": self.home})
        agent._codex = _AccountClient(exc=RuntimeError("failed with token sk-super-secret"))
        failed = await agent.check_auth()
        self.assertIs(failed.status, AuthStatus.UNKNOWN)
        self.assertNotIn("sk-super-secret", repr(failed.to_dict()))
        self.assertIn("RuntimeError", failed.message or "")

        agent._codex = _AccountClient(delay=0.2, response=SimpleNamespace(account=None, requires_openai_auth=True))
        timed = await agent.check_auth(timeout=0.01)
        self.assertIs(timed.status, AuthStatus.UNKNOWN)
        self.assertIn("超时", timed.message or "")

        # 顶层 helper 的异常 / 超时同样返回 unknown，而不是抛错
        class Boom:
            backend = "x"
            async def check_auth(self):
                raise RuntimeError("secret sk-abc")

        class Slow:
            backend = "y"
            async def check_auth(self):
                await asyncio.sleep(1)
                return AuthCheckResult(backend="y", status=AuthStatus.AUTHENTICATED)

        self.assertIs((await check_auth(Boom())).status, AuthStatus.UNKNOWN)
        self.assertNotIn("sk-abc", repr((await check_auth(Boom())).to_dict()))
        self.assertIs((await check_auth(Slow(), timeout=0.01)).status, AuthStatus.UNKNOWN)

        class NoAuth:
            backend = "z"

        missing = await check_auth(NoAuth())
        self.assertIs(missing.status, AuthStatus.UNSUPPORTED)
        self.assertEqual(missing.backend, "z")

        class DictAuth:
            backend = "d"
            async def check_auth(self):
                return {"status": "authenticated", "auth_method": "x"}

        coerced = await check_auth(DictAuth())
        self.assertIs(coerced.status, AuthStatus.AUTHENTICATED)
        self.assertEqual(coerced.auth_method, "x")
