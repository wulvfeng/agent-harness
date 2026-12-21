"""第三轮 P1-1 / P2-3 回归：直接 SessionManager 身份隔离 + 有效环境身份。

使用真实假 ACP Agent 子进程与 FAKE_ACP_LOG 断言：换账号 / 换程序时，
错误账号的子进程**不会**收到旧原生 ID 的 load 请求；相同配置正常原生恢复。
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest

from agent_harness import (
    HarnessCapabilities,
    HarnessRegistry,
    HarnessSpec,
    SessionManager,
    SessionState,
    StepRequest,
    StepRunner,
    TaskAgentScope,
    effective_runtime_identity,
    resolve_runtime_identity,
)

_FAKE_AGENT = str(pathlib.Path(__file__).with_name("_fake_acp_agent.py").resolve())
_HAS_ACP = importlib.util.find_spec("acp") is not None


def _read_log(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


def _acp_registry() -> HarnessRegistry:
    from agent_harness.backends.acp import build_acp_agent
    from agent_harness.backends.acp.capabilities import default_acp_capabilities

    reg = HarnessRegistry()
    reg.register(HarnessSpec(
        "acp",
        lambda *, config=None, logger=None, **kw: build_acp_agent(
            config=config, logger=logger, **kw,
        ),
        capabilities=default_acp_capabilities(),
    ))
    return reg


class EffectiveEnvIdentityTests(unittest.TestCase):
    """P2-3：实际继承/注入的有效环境变量参与身份；噪声变量不触发重建。"""

    def setUp(self) -> None:
        self._saved = {
            k: os.environ.get(k)
            for k in ("CODEX_HOME", "DSH_HOME", "PATH", "MY_TENANT_TOKEN")
        }

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_inherited_codex_home_changes_identity_path_does_not(self) -> None:
        cfg = {"acp": {"command": "codex-acp"}}
        os.environ["CODEX_HOME"] = "C:/tmp/codex-A"
        a = resolve_runtime_identity("codex-acp", cfg)
        os.environ["CODEX_HOME"] = "C:/tmp/codex-B"
        b = resolve_runtime_identity("codex-acp", cfg)
        self.assertNotEqual(a, b, "继承的 CODEX_HOME 变化必须改变运行时身份")
        os.environ["PATH"] = (os.environ.get("PATH") or "") + os.pathsep + "C:/tmp/bin"
        c = resolve_runtime_identity("codex-acp", cfg)
        self.assertEqual(b, c, "PATH 等噪声环境变量不应导致频繁重建")

    def test_dsh_home_and_explicit_allowlist_auth_env(self) -> None:
        cfg_a = {"acp": {"dsh_home": "H-A"}}
        cfg_b = {"acp": {"dsh_home": "H-B"}}
        self.assertNotEqual(
            resolve_runtime_identity("dsh-acp", cfg_a),
            resolve_runtime_identity("dsh-acp", cfg_b),
        )
        cfg = {"acp": {"command": "x", "env_allowlist": ["MY_TENANT_TOKEN"]}}
        os.environ["MY_TENANT_TOKEN"] = "tenant-A"
        a = resolve_runtime_identity("acp", cfg)
        os.environ["MY_TENANT_TOKEN"] = "tenant-B"
        b = resolve_runtime_identity("acp", cfg)
        self.assertNotEqual(a, b, "用户显式允许继承的认证环境变量必须参与身份")

    def test_scope_rebuilds_when_inherited_env_changes(self) -> None:
        class _RT:
            def __init__(self):
                self.closed = False

            async def start(self):
                pass

            async def close(self):
                self.closed = True

        reg = HarnessRegistry()
        reg.register(HarnessSpec("acp", lambda *, config=None, logger=None, **kw: _RT()))
        os.environ["CODEX_HOME"] = "C:/tmp/scope-A"
        import asyncio

        async def run():
            async with TaskAgentScope(registry=reg) as scope:
                cfg = {"acp": {"command": "x"}}
                a = await scope.get("acp", config=cfg)
                os.environ["CODEX_HOME"] = "C:/tmp/scope-B"
                b = await scope.get("acp", config=cfg)
                self.assertIsNot(a, b)
                self.assertTrue(a.closed)

        asyncio.run(run())

    def test_native_fingerprint_unchanged(self) -> None:
        from agent_harness import config_fingerprint

        cfg = {"protocol": "openai-chat", "api_key": "k", "model": "m"}
        self.assertEqual(resolve_runtime_identity("codex", cfg), config_fingerprint(cfg))
        self.assertEqual(resolve_runtime_identity("dsh", cfg), config_fingerprint(cfg))


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class DirectSessionManagerIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="ah_id_direct_")
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))
        self.mgr = SessionManager(root=self.root, registry=_acp_registry())
        self.addAsyncCleanup(self.mgr.close_all)
        self.log_a = os.path.join(self.root, "a.log")
        self.log_b = os.path.join(self.root, "b.log")

    def _cfg(self, log: str, *, account: str = "A", extra_args: list[str] | None = None,
             model: str = "same-model") -> dict:
        return {
            "model": model,
            "acp": {
                "command": sys.executable,
                "args": [_FAKE_AGENT, *(extra_args or [])],
                "timeout": 5.0,
                "env": {"FAKE_ACP_LOG": log, "FAKE_ACP_ACCOUNT": account},
            },
        }

    async def _close_chat(self, chat) -> None:
        await chat.__aexit__(None, None, None)

    async def test_direct_resume_isolates_accounts_and_restores_same_account(self) -> None:
        cfg_a = self._cfg(self.log_a, account="A")
        cfg_b = self._cfg(self.log_b, account="B")

        r1 = await self.mgr.resume_detailed("k", backend="acp", config=cfg_a, cwd=".")
        self.assertFalse(r1.resumed)
        sid_a = r1.chat.thread_id
        state1 = await self.mgr.checkpoint("k", r1.chat)
        self.assertEqual(
            state1.runtime_identity, effective_runtime_identity("acp", cfg_a, ""),
        )
        await self._close_chat(r1.chat)

        # 账号 B（相同 key、相同模型、不手填 runtime_identity）→ 绝不加载旧 ID
        r2 = await self.mgr.resume_detailed("k", backend="acp", config=cfg_b, cwd=".")
        self.assertFalse(r2.resumed)
        self.assertIn("runtime_identity", r2.reason)
        self.assertNotEqual(r2.chat.thread_id, sid_a)
        await self.mgr.checkpoint("k", r2.chat)
        await self._close_chat(r2.chat)
        log_b_events = [e["event"] for e in _read_log(self.log_b)]
        self.assertIn("new", log_b_events)
        self.assertNotIn("load", log_b_events, "账号 B 收到了旧原生 ID 的 load 请求")
        self.assertNotIn(
            sid_a,
            [e["detail"] for e in _read_log(self.log_b) if e["event"] == "load"],
        )

        # 相同账号/配置 → 正常原生恢复
        r3 = await self.mgr.resume_detailed("k", backend="acp", config=cfg_b, cwd=".")
        self.assertTrue(r3.resumed, r3.reason)
        self.assertEqual(r3.chat.thread_id, r2.chat.thread_id)
        await self._close_chat(r3.chat)
        self.assertIn("load", [e["event"] for e in _read_log(self.log_b)])

    async def test_external_old_runtime_identity_cannot_override_auto_identity(self) -> None:
        cfg_a = self._cfg(self.log_a, account="A")
        cfg_b = self._cfg(self.log_b, account="B")
        r1 = await self.mgr.resume_detailed(
            "k", backend="acp", config=cfg_a, cwd=".", runtime_identity="old-fp",
        )
        self.assertFalse(r1.resumed)
        await self.mgr.checkpoint("k", r1.chat)
        await self._close_chat(r1.chat)

        # 外部旧 runtime_identity 相同，但实际配置（账号）变了 → 仍必须隔离
        r2 = await self.mgr.resume_detailed(
            "k", backend="acp", config=cfg_b, cwd=".", runtime_identity="old-fp",
        )
        self.assertFalse(r2.resumed)
        self.assertIn("runtime_identity", r2.reason)
        log_b_events = [e["event"] for e in _read_log(self.log_b)]
        self.assertNotIn("load", log_b_events)
        await self._close_chat(r2.chat)

    async def test_same_account_different_program_params_isolated(self) -> None:
        cfg_1 = self._cfg(self.log_a, account="A")
        cfg_2 = self._cfg(self.log_a, account="A", extra_args=["--variant-b"])
        r1 = await self.mgr.resume_detailed("k", backend="acp", config=cfg_1, cwd=".")
        self.assertFalse(r1.resumed)
        sid1 = r1.chat.thread_id
        await self.mgr.checkpoint("k", r1.chat)
        await self._close_chat(r1.chat)

        r2 = await self.mgr.resume_detailed("k", backend="acp", config=cfg_2, cwd=".")
        self.assertFalse(r2.resumed)
        self.assertIn("runtime_identity", r2.reason)
        self.assertNotEqual(r2.chat.thread_id, sid1)
        # 旧 ID 未被加载
        self.assertNotIn(
            sid1,
            [e["detail"] for e in _read_log(self.log_a) if e["event"] == "load"],
        )
        await self._close_chat(r2.chat)

    async def test_legacy_archive_without_identity_is_not_resumed(self) -> None:
        cfg_a = self._cfg(self.log_a, account="A")
        await self.mgr._store.save("legacy", SessionState(
            backend="acp", session_id="old-native-id", model="", cwd=".",
        ))
        r = await self.mgr.resume_detailed(
            "legacy", backend="acp", config=cfg_a, cwd=".",
        )
        self.assertFalse(r.resumed)
        self.assertEqual(r.reason, "runtime_identity_missing")
        events = [e["event"] for e in _read_log(self.log_a)]
        self.assertNotIn("load", events)
        await self._close_chat(r.chat)

    async def test_step_runner_switch_account_uses_new_runtime(self) -> None:
        """StepRunner + TaskAgentScope：换账号重建运行时，不向新账号发旧 ID load。"""
        reg = _acp_registry()
        cfg_a = self._cfg(self.log_a, account="A")
        cfg_b = self._cfg(self.log_b, account="B")
        async with TaskAgentScope(registry=reg) as scope:
            runner = StepRunner(scope)
            out1 = await runner.run(
                StepRequest(prompt="first", backend="acp", cwd="."), config=cfg_a,
            )
            self.assertEqual(out1.status, "completed")
            out2 = await runner.run(
                StepRequest(prompt="second", backend="acp", cwd="."), config=cfg_b,
            )
            self.assertEqual(out2.status, "completed")
        log_b_events = [e["event"] for e in _read_log(self.log_b)]
        self.assertIn("new", log_b_events)
        self.assertNotIn("load", log_b_events)


if __name__ == "__main__":
    unittest.main()
