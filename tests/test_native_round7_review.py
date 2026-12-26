"""1.8.0 第七轮独立审核回归：默认 Runtime 创建时的有效配置身份快照。

只引用当前已存在的公开/内部接口，不依赖任何本轮新增内部函数。
所有环境变量变化均通过 mock.patch.dict 上下文临时生效并自动恢复；
凭据只用虚构 dummy-A / dummy-B / dummy-C，不启动真实子进程、不访问网络。
"""

from __future__ import annotations

import asyncio
import copy
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_harness.errors import HarnessError
from agent_harness.model_source import ModelSource
from agent_harness.scope import TaskAgentScope, build_agent
from agent_harness.backends.dsh import DshRuntime, build_dsh_agent


def _clean_env(extra: dict | None = None) -> dict:
    """保留运行必需的系统变量并去除宿主 GEN_DSH_* 噪声，生成确定性测试环境。"""
    keep = ("PATH", "SYSTEMROOT", "SystemRoot", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")
    base = {k: os.environ[k] for k in keep if k in os.environ}
    base.update({
        "GEN_DSH_API_KEY": "dummy-A",
        "GEN_DSH_MODEL": "model-def-a",
        "GEN_DSH_BASE_URL": "https://default-a.example.invalid/v1",
        "GEN_DSH_PROVIDER": "deepseek-official",
    })
    if extra:
        base.update(extra)
    return base


class _TmpDirMixin:
    def _root_tmp(self) -> str:
        td = tempfile.TemporaryDirectory(prefix=".ah-r7-", dir=os.getcwd())
        self.addCleanup(td.cleanup)
        return td.name

    def _tmp_sub(self, root: str, name: str) -> str:
        return os.path.join(root, name)


class _DshFactoryPatch:
    """真实 DshRuntime 构造，mock start/close 计数、门控与异常钩子。"""

    def __init__(self, start_hook=None) -> None:
        self.created: list[DshRuntime] = []
        self.start_hook = start_hook
        self._patchers: list = []

    def __enter__(self):
        real_init = DshRuntime.__init__
        real_close = DshRuntime.close
        outer = self

        def rec_init(inst, *args, **kwargs):
            real_init(inst, *args, **kwargs)
            inst._r7_start_count = 0
            inst._r7_close_count = 0
            outer.created.append(inst)

        async def fake_start(inst):
            inst._r7_start_count += 1
            if outer.start_hook is not None:
                await outer.start_hook(inst)

        async def fake_close(inst):
            inst._r7_close_count += 1
            await real_close(inst)

        for p in (
            mock.patch.object(DshRuntime, "__init__", rec_init),
            mock.patch.object(DshRuntime, "start", fake_start),
            mock.patch.object(DshRuntime, "close", fake_close),
        ):
            p.start()
            self._patchers.append(p)
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patchers):
            p.stop()
        return False


async def _settle(predicate, rounds: int = 200) -> bool:
    for _ in range(rounds):
        if predicate():
            return True
        await asyncio.sleep(0)
    return predicate()


class DefaultChangeReproductionTests(_TmpDirMixin, unittest.IsolatedAsyncioTestCase):
    async def _run_case(
        self,
        env_a_overrides: dict,
        env_b_overrides: dict,
        request_b,
        check_b,
    ) -> None:
        orig_env = dict(os.environ)
        env_a = _clean_env(env_a_overrides)
        env_b = dict(env_a)
        env_b.update(env_b_overrides)
        scope = TaskAgentScope()
        with _DshFactoryPatch() as p:
            try:
                with mock.patch.dict(os.environ, env_a, clear=True):
                    a = await scope.get("dsh")
                self.assertEqual(len(p.created), 1)
                self.assertIs(scope._agents["dsh"], a)

                with mock.patch.dict(os.environ, env_b, clear=True):
                    b = await asyncio.wait_for(request_b(scope), timeout=2.0)

                self.assertIsNot(a, b, "默认配置已变化，显式新配置请求仍错误复用旧默认实例")
                check_b(b)
                self.assertIs(scope._agents["dsh"], b)
                self.assertEqual(a._r7_start_count, 1)
                self.assertEqual(b._r7_start_count, 1)
                self.assertEqual(a._r7_close_count, 1, "旧实例未恰好关闭一次")
                self.assertEqual(b._r7_close_count, 0)
                self.assertEqual(len(p.created), 2)
            finally:
                await asyncio.wait_for(scope.close(), timeout=2.0)
            self.assertEqual(a._r7_close_count, 1)
            self.assertEqual(b._r7_close_count, 1)
        self.assertEqual(os.environ, orig_env, "测试环境变量未恢复")

    async def test_default_api_key_change_then_kw_api_key(self) -> None:
        await self._run_case(
            {"GEN_DSH_API_KEY": "dummy-A"}, {"GEN_DSH_API_KEY": "dummy-B"},
            lambda scope: scope.get("dsh", api_key="dummy-B"),
            lambda b: self.assertEqual(b._config.get("api_key"), "dummy-B"),
        )

    async def test_default_api_key_change_then_config_api_key(self) -> None:
        await self._run_case(
            {"GEN_DSH_API_KEY": "dummy-A"}, {"GEN_DSH_API_KEY": "dummy-B"},
            lambda scope: scope.get("dsh", config={"api_key": "dummy-B"}),
            lambda b: self.assertEqual(b._config.get("api_key"), "dummy-B"),
        )

    async def test_default_home_change_then_kw_home(self) -> None:
        root = self._root_tmp()
        ha, hb = self._tmp_sub(root, "home-a"), self._tmp_sub(root, "home-b")
        await self._run_case(
            {"GEN_DSH_HOME": ha}, {"GEN_DSH_HOME": hb},
            lambda scope: scope.get("dsh", dsh_home=hb),
            lambda b: self.assertEqual(b._session_home(), Path(hb)),
        )

    async def test_default_home_change_then_config_top_home(self) -> None:
        root = self._root_tmp()
        ha, hb = self._tmp_sub(root, "home-a"), self._tmp_sub(root, "home-b")
        await self._run_case(
            {"GEN_DSH_HOME": ha}, {"GEN_DSH_HOME": hb},
            lambda scope: scope.get("dsh", config={"dsh_home": hb}),
            lambda b: self.assertEqual(b._session_home(), Path(hb)),
        )

    async def test_default_home_change_then_config_extra_home(self) -> None:
        root = self._root_tmp()
        ha, hb = self._tmp_sub(root, "home-a"), self._tmp_sub(root, "home-b")
        await self._run_case(
            {"GEN_DSH_HOME": ha}, {"GEN_DSH_HOME": hb},
            lambda scope: scope.get("dsh", config={"extra": {"dsh_home": hb}}),
            lambda b: self.assertEqual(b._session_home(), Path(hb)),
        )

    async def test_default_key_and_home_both_change_then_explicit_b(self) -> None:
        root = self._root_tmp()
        ha, hb = self._tmp_sub(root, "home-a"), self._tmp_sub(root, "home-b")

        def check(b):
            self.assertEqual(b._config.get("api_key"), "dummy-B")
            self.assertEqual(b._session_home(), Path(hb))
        # 同时验证 kw 入口与 config 入口两种显式 B 给法（各自独立 Scope 子场景）
        await self._run_case(
            {"GEN_DSH_API_KEY": "dummy-A", "GEN_DSH_HOME": ha},
            {"GEN_DSH_API_KEY": "dummy-B", "GEN_DSH_HOME": hb},
            lambda scope: scope.get("dsh", api_key="dummy-B", dsh_home=hb),
            check,
        )
        await self._run_case(
            {"GEN_DSH_API_KEY": "dummy-A", "GEN_DSH_HOME": ha},
            {"GEN_DSH_API_KEY": "dummy-B", "GEN_DSH_HOME": hb},
            lambda scope: scope.get(
                "dsh", config={"api_key": "dummy-B", "dsh_home": hb},
            ),
            check,
        )

    async def test_default_model_change_then_explicit_model(self) -> None:
        await self._run_case(
            {"GEN_DSH_MODEL": "model-a"}, {"GEN_DSH_MODEL": "model-b"},
            lambda scope: scope.get("dsh", config={"model": "model-b"}),
            lambda b: self.assertEqual(b._config.get("model"), "model-b"),
        )

    async def test_default_base_url_change_then_explicit_base_url(self) -> None:
        ua, ub = "https://gw-a.example.invalid/v1", "https://gw-b.example.invalid/v1"
        await self._run_case(
            {"GEN_DSH_BASE_URL": ua}, {"GEN_DSH_BASE_URL": ub},
            lambda scope: scope.get("dsh", base_url=ub),
            lambda b: self.assertEqual(b._config.get("base_url"), ub),
        )

    async def test_multiple_default_fields_change_then_explicit_combo(self) -> None:
        root = self._root_tmp()
        ha, hb = self._tmp_sub(root, "home-a"), self._tmp_sub(root, "home-b")
        env_a = {"GEN_DSH_API_KEY": "dummy-A", "GEN_DSH_MODEL": "m-a", "GEN_DSH_BASE_URL": "https://a.invalid", "GEN_DSH_HOME": ha}
        env_b = {"GEN_DSH_API_KEY": "dummy-B", "GEN_DSH_MODEL": "m-b", "GEN_DSH_BASE_URL": "https://b.invalid", "GEN_DSH_HOME": hb}
        cfg_b = {"api_key": "dummy-B", "model": "m-b", "base_url": "https://b.invalid"}

        def check(b):
            self.assertEqual(b._config.get("api_key"), "dummy-B")
            self.assertEqual(b._config.get("model"), "m-b")
            self.assertEqual(b._config.get("base_url"), "https://b.invalid")
            self.assertEqual(b._session_home(), Path(hb))
        await self._run_case(
            env_a, env_b,
            lambda scope: scope.get("dsh", config=cfg_b, dsh_home=hb),
            check,
        )


class DefaultChangeMatrixAndCompatTests(_TmpDirMixin, unittest.IsolatedAsyncioTestCase):
    async def test_default_A_explicit_A_reuse_and_default_A_explicit_B_rebuild(self) -> None:
        orig_env = dict(os.environ)
        with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
            with _DshFactoryPatch() as p:
                async with TaskAgentScope() as scope:
                    a = await scope.get("dsh")
                    default_again = await scope.get("dsh")
                    self.assertIs(a, default_again)
                    same_kw = await scope.get("dsh", api_key="dummy-A")
                    same_cfg = await scope.get("dsh", config={"api_key": "dummy-A"})
                    self.assertIs(a, same_kw)
                    self.assertIs(a, same_cfg)
                    dyn1 = await scope.get("dsh", user_input_handler=lambda *a: {"x": 1})
                    dyn2 = await scope.get("dsh", user_input_handler=lambda *a: {"x": 2})
                    self.assertIs(a, dyn1)
                    self.assertIs(a, dyn2)
                    self.assertEqual(len(p.created), 1)
                    b = await scope.get("dsh", api_key="dummy-B")
                    self.assertIsNot(a, b)
                    self.assertEqual(b._config.get("api_key"), "dummy-B")
                    self.assertEqual(a._r7_close_count, 1)
        self.assertEqual(os.environ, orig_env)

    async def test_default_A_current_default_B_then_explicit_A_reuses(self) -> None:
        # 矩阵：默认 A | 当前默认 B | 显式 A → 最终配置完全一致时可复用。
        # 让默认模型/地址保持不变，仅默认 key 变化 A→B；显式 A 指定 api_key=dummy-A 后
        # 其完整 merged 配置与原默认实例 A 完全一致，应复用而非误重建。
        orig_env = dict(os.environ)
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
                    a = await scope.get("dsh")
                    self.assertEqual(a._config.get("api_key"), "dummy-A")
                with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-B"}), clear=True):
                    same_a_kw = await scope.get("dsh", api_key="dummy-A")
                    self.assertIs(a, same_a_kw)
                    self.assertEqual(len(p.created), 1)
                    self.assertEqual(a._r7_close_count, 0)
                    # 再显式请求 B 则必须重建
                    b = await scope.get("dsh", api_key="dummy-B")
                    self.assertIsNot(a, b)
                    self.assertEqual(b._config.get("api_key"), "dummy-B")
                    self.assertEqual(a._r7_close_count, 1)
        self.assertEqual(os.environ, orig_env)

    async def test_default_A_current_default_B_unspecified_reuses_compat(self) -> None:
        # 当前默认变化但调用方仍不传任何显式新配置时，保留原有未指定配置兼容复用。
        orig_env = dict(os.environ)
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
                    a = await scope.get("dsh")
                with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-B"}), clear=True):
                    b = await scope.get("dsh")
                    c = await scope.get("dsh", config=None)
                    d = await scope.get("dsh", user_input_handler=lambda *a: {})
                    self.assertIs(a, b)
                    self.assertIs(a, c)
                    self.assertIs(a, d)
                    self.assertEqual(a._config.get("api_key"), "dummy-A")
                    self.assertEqual(len(p.created), 1)
        self.assertEqual(os.environ, orig_env)

    async def test_explicit_A_unspecified_and_explicit_B_sequences(self) -> None:
        orig_env = dict(os.environ)
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
                    a = await scope.get("dsh", config={"api_key": "dummy-A"})
                    n1 = await scope.get("dsh")
                    self.assertIs(a, n1)
                    b = await scope.get("dsh", api_key="dummy-B")
                    self.assertIsNot(a, b)
                    self.assertEqual(a._r7_close_count, 1)
                # 显式 B 存在时，系统默认改为 C 后未传 config 仍复用 B
                with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-C"}), clear=True):
                    still_b = await scope.get("dsh")
                    self.assertIs(b, still_b)
                    # 显式 B 在系统默认 C 下显式给 B 仍复用（有效配置一致）
                    still_b2 = await scope.get("dsh", api_key="dummy-B")
                    self.assertIs(b, still_b2)
                    # 显式给 C 则重建
                    c = await scope.get("dsh", api_key="dummy-C")
                    self.assertIsNot(b, c)
                    self.assertEqual(b._r7_close_count, 1)
        self.assertEqual(os.environ, orig_env)

    async def test_config_none_empty_dict_and_custom_semantics_stable_defaults(self) -> None:
        orig_env = dict(os.environ)
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            with _DshFactoryPatch() as p:
                async with TaskAgentScope() as scope:
                    a = await scope.get("dsh")
                    e = await scope.get("dsh", config={})
                    c = await scope.get("dsh", config={"model_source": "custom"})
                    self.assertIs(a, e)
                    self.assertIs(a, c)
                    self.assertEqual(len(p.created), 1)
        self.assertEqual(os.environ, orig_env)

    async def test_factory_override_hides_low_priority_default_change(self) -> None:
        # 显式固定 override 值覆盖默认 key，默认 key 的变化不改变最终生效 api_key；
        # 但被覆盖的低优先级值之外若 merged 其他字段未变，请求与实例一致时可复用。
        orig_env = dict(os.environ)
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
                    a = await scope.get("dsh", api_key="dummy-FIXED")
                with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-B"}), clear=True):
                    # 第一次显式 api_key 实例 old_fp 非空且 fp 基于完整 merged 投影，
                    # 若 base_url/model 等未变，api_key 固定则最终 merged 完全一致 → 复用。
                    a2 = await scope.get("dsh", api_key="dummy-FIXED")
                    self.assertIs(a, a2)
                    self.assertEqual(a._config.get("api_key"), "dummy-FIXED")
        self.assertEqual(os.environ, orig_env)

    async def test_low_priority_extra_home_covered_by_kw_does_not_rebuild(self) -> None:
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"extra": {"dsh_home": "D:/r7-low-a"}}, dsh_home="D:/r7-top")
                b = await scope.get("dsh", config={"extra": {"dsh_home": "D:/r7-low-b"}}, dsh_home="D:/r7-top")
                self.assertIs(a, b)
                self.assertEqual(len(p.created), 1)

    async def test_custom_and_native_switch_with_default_changes(self) -> None:
        orig_env = dict(os.environ)
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
                    a = await scope.get("dsh")
                with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-B"}), clear=True):
                    n = await scope.get("dsh", config={"model_source": "native"})
                    self.assertIsNot(a, n)
                    self.assertEqual(n._model_source, ModelSource.NATIVE)
                    self.assertEqual(a._r7_close_count, 1)
                    back_c = await scope.get("dsh", config={"model_source": "custom", "api_key": "dummy-C"})
                    self.assertIsNot(n, back_c)
                    self.assertEqual(back_c._model_source, ModelSource.CUSTOM)
        self.assertEqual(os.environ, orig_env)

    async def test_no_plaintext_credentials_in_cached_digests_or_errors(self) -> None:
        orig_env = dict(os.environ)
        with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-SECRET-A"}), clear=True):
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh")
                b = await asyncio.wait_for(scope.get("dsh", api_key="dummy-SECRET-B"), timeout=2.0)
                self.assertIsNot(a, b)
                blobs = []
                for attr in ("_config_fps", "_effective_digests"):
                    d = getattr(scope, attr, {})
                    blobs.append(repr(d))
                    for v in d.values():
                        self.assertIsInstance(v, str)
                        self.assertTrue(all(ch in "0123456789abcdef" for ch in v))
                joined = " ".join(blobs)
                self.assertNotIn("dummy-SECRET-A", joined)
                self.assertNotIn("dummy-SECRET-B", joined)


class SnapshotLifecycleAndTimingTests(_TmpDirMixin, unittest.IsolatedAsyncioTestCase):
    async def test_cached_digest_lifecycle_on_eviction_and_close(self) -> None:
        orig_env = dict(os.environ)
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            with _DshFactoryPatch():
                scope = TaskAgentScope()
                a = await scope.get("dsh")
                d0 = dict(getattr(scope, "_effective_digests", {}))
                self.assertTrue(d0.get("dsh"), "默认实例启动后未登记创建时摘要")
                b = await scope.get("dsh", api_key="dummy-B")
                d1 = dict(getattr(scope, "_effective_digests", {}))
                self.assertNotEqual(d0.get("dsh"), d1.get("dsh"))
                self.assertIn("dsh", scope._config_fps)
                await scope.close()
                self.assertEqual(scope._agents, {})
                self.assertEqual(scope._config_fps, {})
                self.assertEqual(getattr(scope, "_effective_digests", {}), {})
                await scope.close()  # 重复 close 不报错
        self.assertEqual(os.environ, orig_env)

    async def test_start_failure_leaves_no_digest_and_no_agents(self) -> None:
        async def hook(inst):
            if inst._config.get("api_key") == "dummy-B":
                raise RuntimeError("fail-start-B")

        orig_env = dict(os.environ)
        with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
            with _DshFactoryPatch(start_hook=hook) as p:
                scope = TaskAgentScope()
                try:
                    a = await scope.get("dsh")
                    self.assertTrue(getattr(scope, "_effective_digests", {}).get("dsh"))
                    with self.assertRaises(RuntimeError):
                        await asyncio.wait_for(scope.get("dsh", api_key="dummy-B"), timeout=2.0)
                    self.assertEqual(scope._agents, {})
                    self.assertNotIn("dsh", scope._config_fps)
                    self.assertNotIn("dsh", getattr(scope, "_effective_digests", {}))
                    self.assertEqual(a._r7_close_count, 1)
                    self.assertEqual(p.created[-1]._r7_close_count, 1)
                finally:
                    await asyncio.wait_for(scope.close(), timeout=2.0)
                await asyncio.wait_for(scope.close(), timeout=2.0)
        self.assertEqual(os.environ, orig_env)

    async def test_init_cancellation_leaves_no_digest_residue(self) -> None:
        entered = asyncio.Event()
        gate = asyncio.Event()

        async def hook(inst):
            entered.set()
            await gate.wait()

        orig_env = dict(os.environ)
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            with _DshFactoryPatch(start_hook=hook) as p:
                scope = TaskAgentScope()
                try:
                    t = asyncio.create_task(scope.get("dsh"))
                    await asyncio.wait_for(entered.wait(), timeout=2.0)
                    t.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(t, timeout=2.0)
                    gate.set()
                    await _settle(lambda: not scope._bg_tasks and not scope._initializing)
                    self.assertEqual(scope._agents, {})
                    self.assertEqual(getattr(scope, "_effective_digests", {}), {})
                    self.assertEqual(scope._config_fps, {})
                    for inst in p.created:
                        self.assertEqual(inst._r7_close_count, 1)
                finally:
                    gate.set()
                    await asyncio.wait_for(scope.close(), timeout=2.0)
        self.assertEqual(os.environ, orig_env)

    async def test_concurrent_same_identity_share_and_different_conflict(self) -> None:
        entered_b = asyncio.Event()
        gate_b = asyncio.Event()

        async def hook(inst):
            if inst._config.get("api_key") == "dummy-B":
                entered_b.set()
                await gate_b.wait()

        orig_env = dict(os.environ)
        with _DshFactoryPatch(start_hook=hook) as p:
            async with TaskAgentScope() as scope:
                with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
                    a = await scope.get("dsh")
                with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-B"}), clear=True):
                    t1 = asyncio.create_task(scope.get("dsh", api_key="dummy-B"))
                    await asyncio.wait_for(entered_b.wait(), timeout=2.0)
                    t2 = asyncio.create_task(scope.get("dsh", config={"api_key": "dummy-B"}))
                    ok = await _settle(lambda: scope._initializing.get("dsh") is not None and scope._initializing["dsh"].waiters == 2)
                    self.assertTrue(ok)
                    with self.assertRaises(HarnessError) as ctx:
                        await asyncio.wait_for(scope.get("dsh", api_key="dummy-C"), timeout=2.0)
                    self.assertNotIn("dummy-C", str(ctx.exception))
                    gate_b.set()
                    b1, b2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2.0)
                    self.assertIs(b1, b2)
                    self.assertEqual(b1._config.get("api_key"), "dummy-B")
                    self.assertIsNot(a, b1)
                    self.assertEqual(a._r7_close_count, 1)
                    # 并发完成后按 B 再取一次仍复用同一实例（摘要未错位）
                    b3 = await scope.get("dsh", api_key="dummy-B")
                    self.assertIs(b1, b3)
        self.assertEqual(os.environ, orig_env)

    async def test_switch_racing_scope_close_releases_digest_state(self) -> None:
        entered_b = asyncio.Event()
        gate_b = asyncio.Event()

        async def hook(inst):
            if inst._config.get("api_key") == "dummy-B":
                entered_b.set()
                await gate_b.wait()

        orig_env = dict(os.environ)
        with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
            with _DshFactoryPatch(start_hook=hook) as p:
                scope = TaskAgentScope()
                a = await scope.get("dsh")
                w = asyncio.create_task(scope.get("dsh", api_key="dummy-B"))
                try:
                    await asyncio.wait_for(entered_b.wait(), timeout=2.0)
                    cl = asyncio.create_task(scope.close())
                    await asyncio.wait_for(asyncio.gather(w, return_exceptions=True), timeout=2.0)
                    await asyncio.wait_for(cl, timeout=2.0)
                    gate_b.set()
                    await _settle(lambda: all(x._r7_close_count >= 1 for x in p.created))
                    self.assertEqual(scope._agents, {})
                    self.assertEqual(getattr(scope, "_effective_digests", {}), {})
                    for inst in p.created:
                        self.assertEqual(inst._r7_close_count, 1)
                finally:
                    gate_b.set()
                    await asyncio.wait_for(scope.close(), timeout=2.0)
        self.assertEqual(os.environ, orig_env)

    async def test_late_abandoned_init_does_not_overwrite_new_digest(self) -> None:
        # 模拟“忽略取消且延迟完成”的旧初始化 X：取消 w1 后 X 仍卡在内部 event，
        # 随后 Y 初始化成功并写入缓存；最后 X 才完成，不得覆盖 Y 或其摘要。
        x_inner_gate = asyncio.Event()
        x_entered = asyncio.Event()
        y_done_gate = asyncio.Event()
        y_entered = asyncio.Event()
        x_insts: list = []

        async def hook(inst):
            key = inst._config.get("api_key")
            if key == "dummy-X":
                x_insts.append(inst)
                x_entered.set()
                try:
                    await x_inner_gate.wait()
                except asyncio.CancelledError:
                    # 模拟吞掉取消、继续运行的旧 SDK 协程
                    while not x_inner_gate.is_set():
                        try:
                            await asyncio.wait_for(x_inner_gate.wait(), timeout=2.0)
                        except asyncio.TimeoutError:
                            continue
                        except asyncio.CancelledError:
                            continue
            elif key == "dummy-Y":
                y_entered.set()
                await y_done_gate.wait()

        orig_env = dict(os.environ)
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            with _DshFactoryPatch(start_hook=hook) as p:
                scope = TaskAgentScope()
                try:
                    w1 = asyncio.create_task(scope.get("dsh", api_key="dummy-X"))
                    await asyncio.wait_for(x_entered.wait(), timeout=2.0)
                    w1.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(w1, timeout=2.0)
                    await _settle(lambda: scope._initializing.get("dsh") is not None and scope._initializing["dsh"].abandoned)
                    # X 的任务仍在后台挂着（abandoned），立即发起 Y
                    w2 = asyncio.create_task(scope.get("dsh", api_key="dummy-Y"))
                    await asyncio.wait_for(y_entered.wait(), timeout=2.0)
                    y_done_gate.set()
                    ry = await asyncio.wait_for(w2, timeout=2.0)
                    self.assertEqual(ry._config.get("api_key"), "dummy-Y")
                    # 放行迟到的 X 完成：X 因已废弃必须被清理关闭 1 次且绝不写缓存
                    x_inner_gate.set()
                    closed_ok = await _settle(lambda: bool(x_insts) and x_insts[0]._r7_close_count == 1)
                    self.assertTrue(closed_ok, "迟到的废弃 X 实例未被清理关闭")
                    self.assertIs(scope._agents.get("dsh"), ry)
                    # 再取 Y 必须复用 ry（说明摘要仍对应 ry，未被迟到的 X 覆盖）
                    ry_again = await asyncio.wait_for(scope.get("dsh", api_key="dummy-Y"), timeout=2.0)
                    self.assertIs(ry_again, ry)
                finally:
                    x_inner_gate.set()
                    y_done_gate.set()
                    await asyncio.wait_for(scope.close(), timeout=3.0)
        self.assertEqual(os.environ, orig_env)

    async def test_construction_window_default_change_digest_matches_actual_runtime(self) -> None:
        # 5.3 关键时序：get() 进入时按默认 A 计算身份，实际 build_agent 构造前默认变为 B。
        # 用包装 build_agent 在调用真实工厂前切换环境（Event 同步，不靠 sleep），
        # 验证 Scope 记录的创建时摘要来自“实际构造出的 Runtime”，而非请求进入时的旧默认 A。
        orig_env = dict(os.environ)
        real_build_agent = build_agent
        switched_once = {"done": False}

        def wrapper_build_agent(backend, **kwargs):
            if kwargs.get("config") is None and not switched_once["done"]:
                switched_once["done"] = True
                # 模拟异步等待窗口内系统默认 key 从 dummy-A 变成 dummy-B
                self._env_patch = mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-B"}), clear=True)
                self._env_patch.start()
            return real_build_agent(backend, **kwargs)

        with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
            try:
                with mock.patch("agent_harness.scope.build_agent", side_effect=wrapper_build_agent):
                    with _DshFactoryPatch() as p:
                        scope = TaskAgentScope()
                        try:
                            r1 = await asyncio.wait_for(scope.get("dsh"), timeout=2.0)
                            self.assertTrue(switched_once["done"])
                            self.assertEqual(r1._config.get("api_key"), "dummy-B")
                            # 当前进程环境仍停在 dummy-B：显式请求 key B 应与实际创建的 r1 等价 → 复用 r1
                            r_same = await asyncio.wait_for(scope.get("dsh", api_key="dummy-B"), timeout=2.0)
                            self.assertIs(r1, r_same)
                            # 把系统默认恢复回 dummy-A 后显式请求 B 仍必须复用 r1（按创建时快照比较）
                            with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
                                r_b_again = await asyncio.wait_for(scope.get("dsh", api_key="dummy-B"), timeout=2.0)
                                self.assertIs(r1, r_b_again)
                                # 显式请求 A 与 r1 实际配置 B 不同 → 必须重建并真正拿到 A
                                r_a = await asyncio.wait_for(scope.get("dsh", api_key="dummy-A"), timeout=2.0)
                                self.assertIsNot(r1, r_a)
                                self.assertEqual(r_a._config.get("api_key"), "dummy-A")
                                self.assertEqual(r1._r7_close_count, 1)
                        finally:
                            await asyncio.wait_for(scope.close(), timeout=2.0)
            finally:
                if hasattr(self, "_env_patch"):
                    self._env_patch.stop()
        self.assertEqual(os.environ, orig_env)

    async def test_mid_switch_default_change_while_closing_old_instance(self) -> None:
        # 旧默认 A 关闭与新实例 build_agent 之间的确定性缝隙中改变默认 key A→B。
        # 请求显式 model="m-explicit" 触发真实切换（config={} 与默认实例等价会合法复用），
        # api_key 未显式给出：get 入口按旧默认 A 解析，实际构造在默认 B 下完成。
        real_close_old = TaskAgentScope._close_old_on_rebuild
        closed_old = asyncio.Event()
        env_patcher: list = []

        async def wrapped_close_old(self_scope, agent, target):
            await real_close_old(self_scope, agent, target)
            ep = mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-B"}), clear=True)
            ep.start()
            env_patcher.append(ep)
            closed_old.set()

        orig_env = dict(os.environ)
        with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
            try:
                with _DshFactoryPatch():
                    scope = TaskAgentScope()
                    try:
                        with mock.patch.object(TaskAgentScope, "_close_old_on_rebuild", wrapped_close_old):
                            a = await scope.get("dsh")
                            self.assertEqual(a._config.get("api_key"), "dummy-A")
                            b = await asyncio.wait_for(scope.get("dsh", config={"model": "m-explicit"}), timeout=2.0)
                            self.assertTrue(closed_old.is_set())
                            self.assertIsNot(a, b)
                            self.assertEqual(b._config.get("api_key"), "dummy-B")
                            self.assertEqual(b._config.get("model"), "m-explicit")
                            self.assertEqual(a._r7_close_count, 1)
                        # 环境仍是 B：同请求最终 merged 与实际实例 b 完全一致 → 复用 b
                        b_again = await asyncio.wait_for(
                            scope.get("dsh", config={"model": "m-explicit"}), timeout=2.0,
                        )
                        self.assertIs(b, b_again)
                        # 把环境默认恢复为 A：同请求 merged 变为 key A，与 b 实际 key B 不同 → 重建为 A
                        with mock.patch.dict(os.environ, _clean_env({"GEN_DSH_API_KEY": "dummy-A"}), clear=True):
                            c = await asyncio.wait_for(
                                scope.get("dsh", config={"model": "m-explicit"}), timeout=2.0,
                            )
                            self.assertIsNot(b, c)
                            self.assertEqual(c._config.get("api_key"), "dummy-A")
                            self.assertEqual(c._config.get("model"), "m-explicit")
                            self.assertEqual(b._r7_close_count, 1)
                    finally:
                        await asyncio.wait_for(scope.close(), timeout=2.0)
            finally:
                for ep in env_patcher:
                    ep.stop()
        self.assertEqual(os.environ, orig_env)

    async def test_settings_obj_default_change_also_rebuilds(self) -> None:
        # settings_obj 属性作为系统默认值来源变化 A→B，后续显式请求 B 不能错误复用 A。
        settings = SimpleNamespace(
            GEN_DSH_API_KEY="dummy-A",
            GEN_DSH_MODEL="model-def-a",
            GEN_DSH_BASE_URL="https://default-a.example.invalid/v1",
            GEN_DSH_PROVIDER="deepseek-official",
            BASE_DIR=self._root_tmp(),
        )
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", settings_obj=settings)
                self.assertEqual(a._config.get("api_key"), "dummy-A")
                settings.GEN_DSH_API_KEY = "dummy-B"
                b = await asyncio.wait_for(scope.get("dsh", settings_obj=settings, api_key="dummy-B"), timeout=2.0)
                self.assertIsNot(a, b)
                self.assertEqual(b._config.get("api_key"), "dummy-B")
                self.assertEqual(a._r7_close_count, 1)


def _find_locked_dsh_site() -> Path | None:
    """定位锁定 deepseek-harness-sdk==0.3.0rc2 的 site-packages（不污染当前进程模块）。

    顺序：1) AH_LOCKED_DSH_SITE 显式目录；2) 当前 Python 环境正常安装的该锁定版本包；
    3) 用户 uv 缓存目录。均验证包目录与 0.3.0rc2 dist-info（或 metadata 版本）匹配。
    """
    from importlib import metadata as importlib_metadata

    explicit = os.environ.get("AH_LOCKED_DSH_SITE")
    if explicit:
        site = Path(explicit)
        if (site / "deepseek_harness" / "__init__.py").is_file() and list(
            site.glob("deepseek_harness_sdk-0.3.0rc2.dist-info")
        ):
            return site

    try:
        dist = importlib_metadata.distribution("deepseek-harness-sdk")
    except Exception:
        dist = None
    if dist is not None and getattr(dist, "version", "") == "0.3.0rc2":
        site = Path(str(dist.locate_file("")))
        if (site / "deepseek_harness" / "__init__.py").is_file():
            return site

    cache_root = Path.home() / "AppData" / "Local" / "uv" / "cache" / "archive-v0"
    if cache_root.is_dir():
        for archive in cache_root.iterdir():
            for site in (archive / "Lib" / "site-packages", archive):
                if not (site / "deepseek_harness" / "__init__.py").is_file():
                    continue
                if list(site.glob("deepseek_harness_sdk-0.3.0rc2.dist-info")):
                    return site
    return None


class LockedDshDefaultSnapshotSdkTests(unittest.TestCase):
    def test_locked_sdk_default_change_then_explicit_b_rebuilds(self) -> None:
        site = _find_locked_dsh_site()
        self.assertIsNotNone(site, "locked deepseek-harness-sdk==0.3.0rc2 site-packages not found")
        repo_src = str(Path(__file__).resolve().parents[1] / "src")
        script = r'''
import asyncio, importlib.metadata as md, os, tempfile
from pathlib import Path
from unittest import mock

assert md.version("deepseek-harness-sdk") == "0.3.0rc2", md.version("deepseek-harness-sdk")
from deepseek_harness import DeepSeekHarness, DeepSeekHarnessConfig
from agent_harness.backends.dsh import DshRuntime, _Slot, build_dsh_agent
from agent_harness.scope import TaskAgentScope

with tempfile.TemporaryDirectory(prefix="ah-r7-sdk-") as tmp:
    home_a = os.path.join(tmp, "home-a")
    home_b = os.path.join(tmp, "home-b")
    env_a = {
        "GEN_DSH_API_KEY": "dummy-A",
        "GEN_DSH_HOME": home_a,
        "GEN_DSH_MODEL": "model-a",
        "GEN_DSH_BASE_URL": "",
        "GEN_DSH_PROVIDER": "deepseek-official",
        "AGENT_HARNESS_CACHE_DIR": os.path.join(tmp, "cache"),
    }
    env_b = dict(env_a, GEN_DSH_API_KEY="dummy-B", GEN_DSH_HOME=home_b, GEN_DSH_MODEL="model-b")

    captured = []
    def fake_sdk_start(self):
        captured.append(self)  # 阻止真实子进程启动

    with mock.patch.object(DeepSeekHarness, "start", fake_sdk_start):
        async def main():
            scope = TaskAgentScope()
            async def fake_dsh_start(self):
                return self
            try:
                with mock.patch.object(DshRuntime, "start", fake_dsh_start):
                    with mock.patch.dict(os.environ, env_a, clear=True):
                        ra = await scope.get("dsh")
                        assert ra._config["api_key"] == "dummy-A"
                        assert Path(ra._session_home()) == Path(home_a)
                        ha = ra._spawn_blocking(_Slot(cwd=tmp, model="model-a"))
                        assert isinstance(ha, DeepSeekHarness)
                        assert Path(ha.config.dsh_home) == Path(home_a)
                        assert ha.config.api_key == "dummy-A"

                    with mock.patch.dict(os.environ, env_b, clear=True):
                        rb = await scope.get("dsh", api_key="dummy-B", dsh_home=home_b)
                        same = ra is rb
                        print("SCOPE_SAME_INSTANCE", same)
                        assert not same, "默认 A→B 后显式请求 B 仍复用旧实例"
                        hb: DeepSeekHarnessConfig = rb._spawn_blocking(_Slot(cwd=tmp, model="model-b")).config
                        assert Path(hb.dsh_home) == Path(home_b), (hb.dsh_home, home_b)
                        assert hb.api_key == "dummy-B"
                        assert hb.model == "model-b"
                        env_sdk = rb._spawn_blocking(_Slot(cwd=tmp, model="model-b")).client.config.env
                        assert env_sdk.get("DEEPSEEK_API_KEY") == "dummy-B"
                        assert env_sdk.get("GEN_ENDPOINT_API_KEY") == "dummy-B"

                        # 旧实例关闭 1 次、新实例启动 1 次由 Scope 管理；自定义声明式路由凭据位置验证
                        rc = await scope.get(
                            "dsh",
                            config={"model": "m-r", "provider_id": "my-gw", "protocol": "openai-chat"},
                            api_key="dummy-B", dsh_home=home_b,
                        )
                        hc_obj = rc._spawn_blocking(_Slot(cwd=tmp, model="m-r"))
                        assert hc_obj.config.provider == "my-gw"
                        assert Path(hc_obj.config.dsh_home) == Path(home_b)
                        assert hc_obj.client.config.env.get("GEN_ENDPOINT_API_KEY") == "dummy-B"
            finally:
                await scope.close()
        asyncio.run(main())

print("R7_LOCKED_SDK_OK", md.version("deepseek-harness-sdk"))
'''
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([str(site), repo_src])
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, env=env,
        )
        out = proc.stdout or ""
        err = proc.stderr or ""
        self.assertEqual(
            proc.returncode, 0,
            f"locked SDK subprocess failed (exit={proc.returncode}):\n{out[-2000:]}\n{err[-2500:]}",
        )
        self.assertIn("R7_LOCKED_SDK_OK 0.3.0rc2", out)
        self.assertIn("SCOPE_SAME_INSTANCE False", out)


if __name__ == "__main__":
    unittest.main()
