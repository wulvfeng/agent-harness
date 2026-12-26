"""1.8.0 第五轮独立审核回归：工厂有效配置身份与模型来源语义等价。

P1：DSH 工厂 kwargs（api_key 等）未参与缓存/并发初始化身份，导致跨账号错误复用。
P2：默认 Custom 与显式 Custom（含枚举 / acp 嵌套等价形式）在并发初始化时误判冲突。

本文件不导入第 5 轮新增的内部辅助函数：修复前失败应直接暴露真实行为错误。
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
from unittest import mock

from agent_harness import (
    HarnessCapabilities,
    HarnessConfigError,
    HarnessError,
    HarnessRegistry,
    HarnessSpec,
    HarnessUnsupportedCapabilityError,
    ModelSource,
    TaskAgentScope,
    build_agent,
    create_extended_registry,
)
from agent_harness.backends.dsh import DshRuntime, build_dsh_agent
from agent_harness.identity import (
    resolve_pool_fingerprint,
    resolve_runtime_identity,
    runtime_cache_identity,
)

SIX_BACKENDS = ("codex", "dsh", "codex-acp", "dsh-acp", "acp", "llm")
NON_LLM_BACKENDS = ("codex", "dsh", "codex-acp", "dsh-acp", "acp")


class _Gate:
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def wait(self) -> None:
        self.entered.set()
        await self.release.wait()


def _find_locked_dsh_site() -> Path | None:
    """定位本机缓存中的 deepseek-harness-sdk==0.3.0rc2（不污染当前进程模块）。"""
    candidates: list[Path] = []
    explicit = os.environ.get("AH_LOCKED_DSH_SITE")
    if explicit:
        candidates.append(Path(explicit))
    cache_root = Path.home() / "AppData" / "Local" / "uv" / "cache" / "archive-v0"
    if cache_root.is_dir():
        for archive in cache_root.iterdir():
            candidates.append(archive / "Lib" / "site-packages")
            candidates.append(archive)
    for site in candidates:
        if not (site / "deepseek_harness" / "__init__.py").is_file():
            continue
        infos = list(site.glob("deepseek_harness_sdk-0.3.0rc2.dist-info"))
        if infos:
            return site
    return None


class _RealDshPatch:
    """真实 build_dsh_agent + DshRuntime 构造，仅替换 start/close 统计与门控。"""

    def __init__(self, gate_selector=None, before_gate=None) -> None:
        self.created: list[DshRuntime] = []
        self.gate_selector = gate_selector
        self.before_gate = before_gate
        self._patchers: list = []

    def __enter__(self):
        real_init = DshRuntime.__init__
        real_close = DshRuntime.close
        outer = self

        def rec_init(inst, *args, **kwargs):
            real_init(inst, *args, **kwargs)
            inst._r5_start_count = 0
            inst._r5_close_count = 0
            outer.created.append(inst)

        async def fake_start(inst):
            inst._r5_start_count += 1
            if outer.before_gate is not None:
                await outer.before_gate(inst)
            gate = outer.gate_selector(inst, len(outer.created)) if outer.gate_selector else None
            if gate is not None:
                await gate.wait()

        async def fake_close(inst):
            inst._r5_close_count += 1
            await real_close(inst)

        p1 = mock.patch.object(DshRuntime, "__init__", rec_init)
        p2 = mock.patch.object(DshRuntime, "start", fake_start)
        p3 = mock.patch.object(DshRuntime, "close", fake_close)
        for p in (p1, p2, p3):
            p.start()
            self._patchers.append(p)
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patchers):
            p.stop()
        return False


def _assert_key_is(test: unittest.TestCase, runtime: DshRuntime, expected: str | None) -> None:
    actual = runtime._config.get("api_key")
    test.assertTrue(actual == expected, "runtime effective api_key mismatch (value redacted)")


class DshKwargsSequentialTests(unittest.IsolatedAsyncioTestCase):
    def _tmp_home(self) -> str:
        td = tempfile.TemporaryDirectory(prefix=".ah-r5-home-", dir=os.getcwd())
        self.addCleanup(td.cleanup)
        return td.name

    async def test_same_api_key_kwarg_reuses_instance(self) -> None:
        with _RealDshPatch() as patcher:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"model": "m"}, dsh_home=self._tmp_home(), api_key="dummy-A")
                # 第二次用同一个 home
                home = a._config["dsh_home"]
                b = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A")
                self.assertIs(a, b)
                self.assertIs(scope._agents["dsh"], a)
                self.assertEqual(len(patcher.created), 1)
                self.assertEqual(a._r5_start_count, 1)
                self.assertEqual(a._r5_close_count, 0)
                _assert_key_is(self, b, "dummy-A")
            self.assertEqual(a._r5_close_count, 1)
        self.assertEqual(patcher.created[0]._r5_close_count, 1)

    async def test_api_key_kwarg_switch_a_b_a_closes_old_and_rebuilds(self) -> None:
        home = self._tmp_home()
        with _RealDshPatch() as patcher:
            async with TaskAgentScope() as scope:
                a1 = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A")
                b = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-B")
                self.assertIsNot(a1, b)
                self.assertEqual(a1._r5_close_count, 1)
                self.assertEqual(a1._r5_start_count, 1)
                self.assertIs(scope._agents["dsh"], b)
                _assert_key_is(self, b, "dummy-B")
                a2 = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A")
                self.assertIsNot(a2, a1)
                self.assertIsNot(a2, b)
                self.assertEqual(b._r5_close_count, 1)
                self.assertEqual(len(patcher.created), 3)
                _assert_key_is(self, a2, "dummy-A")
                self.assertIs(scope._agents["dsh"], a2)
            self.assertEqual(a2._r5_close_count, 1)
        self.assertEqual(sum(r._r5_start_count for r in patcher.created), 3)
        self.assertEqual(sum(r._r5_close_count for r in patcher.created), 3)

    async def test_override_priority_and_suppressed_low_priority_change(self) -> None:
        home = self._tmp_home()
        with _RealDshPatch() as patcher:
            async with TaskAgentScope() as scope:
                first = await scope.get(
                    "dsh", config={"model": "m", "api_key": "dummy-A"}, dsh_home=home, api_key="dummy-B",
                )
                _assert_key_is(self, first, "dummy-B")
                # config 层 A -> C 被 override B 覆盖，最终 SDK 配置一致，不应重建
                second = await scope.get(
                    "dsh", config={"model": "m", "api_key": "dummy-C"}, dsh_home=home, api_key="dummy-B",
                )
                self.assertIs(first, second)
                self.assertEqual(len(patcher.created), 1)
                # config 直接给 B（无 override）与上面最终有效值一致，也可复用
                third = await scope.get("dsh", config={"model": "m", "api_key": "dummy-B"}, dsh_home=home)
                self.assertIs(first, third)
                self.assertEqual(len(patcher.created), 1)
                # 纯 config 入口与纯 kwargs 入口给出同一 api_key 也应复用
                pure_kw = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-B")
                self.assertIs(first, pure_kw)
                self.assertEqual(len(patcher.created), 1)
            self.assertEqual(first._r5_close_count, 1)

    async def test_base_url_and_effective_provider_changes_rebuild(self) -> None:
        home = self._tmp_home()
        with _RealDshPatch() as patcher:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="k", base_url="https://one.example/v1")
                b = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="k", base_url="https://two.example/v1")
                self.assertIsNot(a, b)
                self.assertEqual(a._r5_close_count, 1)
                self.assertEqual(b._config["base_url"], "https://two.example/v1")
                # overrides.provider 直接覆盖 merged.provider，改变有效 provider 必须重建
                c = await scope.get(
                    "dsh", config={"model": "m", "base_url": "https://two.example/v1"},
                    dsh_home=home, api_key="k", provider="route-two",
                )
                self.assertIsNot(b, c)
                self.assertEqual(b._r5_close_count, 1)
                self.assertEqual(c._config["provider"], "route-two")
                # config.provider_id + protocol 转成声明式路由 provider/api
                d = await scope.get(
                    "dsh",
                    config={"model": "m", "provider_id": "my-gw", "protocol": "openai-chat", "base_url": "https://gw.example/v1"},
                    dsh_home=home, api_key="k",
                )
                self.assertEqual(d._config["provider"], "my-gw")
                self.assertEqual(d._config["api"], "openai-completions")
            self.assertEqual(c._r5_close_count, 1)
            self.assertEqual(d._r5_close_count, 1)

    async def test_model_and_reasoning_effort_overrides_follow_effective_config(self) -> None:
        home = self._tmp_home()
        with _RealDshPatch() as patcher:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"model": "m1"}, dsh_home=home, model="m1")
                # config.model 不同但被 override model 覆盖，实际生效 model 不变
                b = await scope.get("dsh", config={"model": "m-other"}, dsh_home=home, model="m1")
                self.assertIs(a, b)
                self.assertEqual(len(patcher.created), 1)
                c = await scope.get("dsh", config={"model": "m1"}, dsh_home=home, model="m2")
                self.assertIsNot(a, c)
                self.assertEqual(c._config["model"], "m2")
                # reasoning_effort 作为工厂 override 直接进入 merged
                d = await scope.get("dsh", config={"model": "m2"}, dsh_home=home, reasoning_effort="high")
                self.assertIsNot(c, d)
                self.assertEqual(d._config["reasoning_effort"], "high")

    async def test_auth_removal_and_home_and_env_changes(self) -> None:
        home_a = self._tmp_home()
        home_b = self._tmp_home()
        with _RealDshPatch() as patcher:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"model": "m"}, dsh_home=home_a, api_key="dummy-A")
                # 移除 api_key override 恢复默认（无 key），必须重建而不是保留 A 的 key
                b = await scope.get("dsh", config={"model": "m"}, dsh_home=home_a)
                self.assertIsNot(a, b)
                self.assertIsNone(b._config.get("api_key"))
                # Home 变化必须重建（即使 config_fingerprint 不含 dsh_home）
                c = await scope.get("dsh", config={"model": "m"}, dsh_home=home_b)
                self.assertIsNot(b, c)
                self.assertEqual(b._r5_close_count, 1)
                # extra_env 认证环境变化必须区分
                d = await scope.get("dsh", config={"model": "m"}, dsh_home=home_b, extra_env={"DEEPSEEK_API_KEY": "dummy-E1"})
                e = await scope.get("dsh", config={"model": "m"}, dsh_home=home_b, extra_env={"DEEPSEEK_API_KEY": "dummy-E2"})
                self.assertIsNot(d, e)
                self.assertEqual(d._r5_close_count, 1)

    async def test_unrelated_callback_objects_do_not_rebuild(self) -> None:
        home = self._tmp_home()

        def handler_one(*a, **k):
            return None

        def handler_two(*a, **k):
            return None

        with _RealDshPatch() as patcher:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A", user_input_handler=handler_one)
                b = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A", user_input_handler=handler_two)
                self.assertIs(a, b)
                self.assertEqual(len(patcher.created), 1)
                # DshRuntime 不读取的 callback 依赖对象也不应触发账号 Runtime 重建
                c = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A", callback=object())
                self.assertIs(a, c)
                self.assertEqual(len(patcher.created), 1)

    async def test_inert_provider_id_kwarg_override_does_not_trigger_route_change(self) -> None:
        # 源码核实：merged.update(overrides) 在路由转换之后执行，override provider_id/protocol
        # 不会改变 merged.provider / merged.api；身份应按最终生效路由字段而非这两个残留键判断。
        home = self._tmp_home()
        direct = build_dsh_agent(config={"model": "m", "dsh_home": home}, provider_id="r-two", protocol="openai-chat")
        self.assertEqual(direct._config["provider"], "deepseek-official")
        with _RealDshPatch() as patcher:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"model": "m"}, dsh_home=home)
                b = await scope.get("dsh", config={"model": "m"}, dsh_home=home, provider_id="r-two", protocol="openai-chat")
                self.assertIs(a, b)
                self.assertEqual(len(patcher.created), 1)

    async def test_new_start_failure_does_not_fall_back_to_old_account(self) -> None:
        home = self._tmp_home()
        state = {"fail_b": True}

        async def maybe_fail(inst):
            if inst._config.get("api_key") == "dummy-B" and state["fail_b"]:
                state["fail_b"] = False
                raise RuntimeError("start failed for B")

        with _RealDshPatch(before_gate=maybe_fail) as patcher:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A")
                with self.assertRaises(RuntimeError):
                    await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-B")
                self.assertEqual(a._r5_close_count, 1)
                self.assertNotIn("dsh", scope._agents)
                # 失败后重试 A：必须是新实例，不能复活已关闭旧对象
                a2 = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A")
                self.assertIsNot(a2, a)
                self.assertEqual(a2._r5_close_count, 0)
                _assert_key_is(self, a2, "dummy-A")
                self.assertIs(scope._agents["dsh"], a2)

    async def test_custom_extra_and_top_and_kw_dsh_home_forms_reuse_real_factory(self) -> None:
        home = self._tmp_home()
        with _RealDshPatch() as patcher:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"model": "m", "dsh_home": home})
                b = await scope.get("dsh", config={"model": "m", "extra": {"dsh_home": Path(home)}})
                c = await scope.get("dsh", config={"model": "m"}, dsh_home=Path(home))
                self.assertIs(a, b)
                self.assertIs(a, c)
                self.assertEqual(len(patcher.created), 1)

    async def test_config_and_kwargs_and_caller_objects_not_mutated(self) -> None:
        home = self._tmp_home()
        cfg = {"model": "m", "api_key": "dummy-A"}
        orig_cfg = copy.deepcopy(cfg)
        kw = {"dsh_home": Path(home), "api_key": "dummy-B"}
        orig_kw = dict(kw)
        with _RealDshPatch():
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config=cfg, **kw)
                _assert_key_is(self, a, "dummy-B")
        self.assertEqual(cfg, orig_cfg)
        self.assertEqual(kw, orig_kw)
        self.assertIsInstance(kw["dsh_home"], Path)


class DshKwargsConcurrentTests(unittest.IsolatedAsyncioTestCase):
    def _tmp_home(self) -> str:
        td = tempfile.TemporaryDirectory(prefix=".ah-r5-conc-", dir=os.getcwd())
        self.addCleanup(td.cleanup)
        return td.name

    def _gate_by_key(self, key_field: str = "api_key"):
        gates: dict[str, _Gate] = {}

        def selector(inst, _idx):
            value = str(inst._config.get(key_field) or "")
            gate = gates.get(value)
            if gate is None:
                gate = _Gate()
                gates[value] = gate
            return gate
        return gates, selector

    async def test_same_api_key_concurrent_shares_one_runtime(self) -> None:
        home = self._tmp_home()
        shared_gate = _Gate()

        with _RealDshPatch(lambda inst, _i: shared_gate) as patcher:
            async with TaskAgentScope() as scope:
                t1 = asyncio.create_task(scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A"))
                await asyncio.wait_for(shared_gate.entered.wait(), timeout=2.0)
                t2 = asyncio.create_task(scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A"))
                t3 = asyncio.create_task(scope.get("dsh", config={"model": "m", "api_key": "dummy-A"}, dsh_home=home))
                await asyncio.sleep(0.02)
                self.assertFalse(t2.done() or t3.done())
                shared_gate.release.set()
                got = await asyncio.wait_for(asyncio.gather(t1, t2, t3), timeout=2.0)
                self.assertIs(got[0], got[1])
                self.assertIs(got[1], got[2])
                self.assertEqual(len(patcher.created), 1)

    async def test_different_api_key_concurrent_rejected_and_first_unharmed(self) -> None:
        for first_key, second_key in (("dummy-A", "dummy-B"), ("dummy-B", "dummy-A")):
            with self.subTest(order=(first_key, second_key)):
                home = self._tmp_home()
                first_gate = _Gate()

                def selector(inst, _idx, _fg=first_gate, _fk=first_key):
                    return _fg if inst._config.get("api_key") == _fk else None

                with _RealDshPatch(selector) as patcher:
                    async with TaskAgentScope() as scope:
                        t1 = asyncio.create_task(scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key=first_key))
                        await asyncio.wait_for(first_gate.entered.wait(), timeout=2.0)
                        t2 = asyncio.create_task(scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key=second_key))
                        # 给 B 充分进入锁的机会，然后释放 A
                        await asyncio.sleep(0.02)
                        first_gate.release.set()
                        a = await asyncio.wait_for(t1, timeout=2.0)
                        with self.assertRaises(HarnessError) as ctx:
                            await asyncio.wait_for(t2, timeout=2.0)
                        self.assertNotIn("dummy-", str(ctx.exception))
                        _assert_key_is(self, a, first_key)
                        self.assertEqual(a._r5_close_count, 0)
                        self.assertIs(scope._agents["dsh"], a)
                        self.assertEqual(len(patcher.created), 1)
                    self.assertEqual(a._r5_close_count, 1)

    async def test_config_entry_vs_kwarg_entry_same_auth_concurrent_shares(self) -> None:
        home = self._tmp_home()
        gate = _Gate()
        with _RealDshPatch(lambda inst, _i: gate) as patcher:
            async with TaskAgentScope() as scope:
                t1 = asyncio.create_task(scope.get("dsh", config={"model": "m", "api_key": "dummy-A"}, dsh_home=home))
                await asyncio.wait_for(gate.entered.wait(), timeout=2.0)
                t2 = asyncio.create_task(scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A"))
                t3 = asyncio.create_task(scope.get("dsh", config={"model": "m", "api_key": "dummy-X"}, dsh_home=home, api_key="dummy-A"))
                await asyncio.sleep(0.01)
                gate.release.set()
                got = await asyncio.wait_for(asyncio.gather(t1, t2, t3), timeout=2.0)
                self.assertIs(got[0], got[1])
                self.assertIs(got[1], got[2])
                self.assertEqual(len(patcher.created), 1)

    async def test_base_url_and_provider_concurrent_conflict(self) -> None:
        cases = [
            ({"base_url": "https://a.example/v1"}, {"base_url": "https://b.example/v1"}),
            ({"provider": "route-a"}, {"provider": "route-b"}),
        ]
        for kw_a, kw_b in cases:
            with self.subTest(kw_a=kw_a):
                home = self._tmp_home()
                gate = _Gate()
                with _RealDshPatch(lambda inst, _i: gate) as patcher:
                    async with TaskAgentScope() as scope:
                        base = {"model": "m", "api_key": "dummy-A"}
                        t1 = asyncio.create_task(scope.get("dsh", config=base, dsh_home=home, **kw_a))
                        await asyncio.wait_for(gate.entered.wait(), timeout=2.0)
                        t2 = asyncio.create_task(scope.get("dsh", config=base, dsh_home=home, **kw_b))
                        await asyncio.sleep(0.01)
                        gate.release.set()
                        a = await asyncio.wait_for(t1, timeout=2.0)
                        with self.assertRaises(HarnessError):
                            await asyncio.wait_for(t2, timeout=2.0)
                        self.assertEqual(len(patcher.created), 1)
                        self.assertIs(scope._agents["dsh"], a)

    async def test_failed_init_then_other_identity_retry_succeeds(self) -> None:
        home = self._tmp_home()
        attempts = {"n": 0}

        async def flaky_start(inst):
            inst._r5_start_count += 1
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("first identity boom")

        with _RealDshPatch() as patcher, mock.patch.object(DshRuntime, "start", flaky_start):
            scope = TaskAgentScope()
            try:
                with self.assertRaises(RuntimeError):
                    await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A")
                b = await asyncio.wait_for(
                    scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-B"), timeout=2.0,
                )
                _assert_key_is(self, b, "dummy-B")
                self.assertEqual(len(patcher.created), 2)
                self.assertEqual(patcher.created[0]._r5_close_count, 1)
                self.assertIs(scope._agents["dsh"], b)
            finally:
                await asyncio.wait_for(scope.close(), timeout=2.0)
        self.assertEqual(b._r5_close_count, 1)

    async def test_config_switch_with_waiter_cancellation_and_same_identity_join(self) -> None:
        home = self._tmp_home()
        gate = _Gate()
        with _RealDshPatch(lambda inst, _i: gate) as patcher:
            scope = TaskAgentScope()
            try:
                t1 = asyncio.create_task(scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A"))
                await asyncio.wait_for(gate.entered.wait(), timeout=2.0)
                t2 = asyncio.create_task(scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A"))
                t3 = asyncio.create_task(scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A"))
                t2.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(t2, timeout=2.0)
                # 仍有有效等待者，初始化不被废弃；新同身份请求加入
                gate.release.set()
                a1, a3 = await asyncio.wait_for(asyncio.gather(t1, t3), timeout=2.0)
                self.assertIs(a1, a3)
                self.assertEqual(len(patcher.created), 1)
            finally:
                await asyncio.wait_for(scope.close(), timeout=2.0)
        self.assertEqual(patcher.created[0]._r5_close_count, 1)

    async def test_switch_and_scope_close_racing_clean_all_resources(self) -> None:
        home = self._tmp_home()
        gate = _Gate()
        with _RealDshPatch(lambda inst, _i: gate) as patcher:
            scope = TaskAgentScope()
            t1 = asyncio.create_task(scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-A"))
            await asyncio.wait_for(gate.entered.wait(), timeout=2.0)
            t_close = asyncio.create_task(scope.close())
            t2 = asyncio.create_task(scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-B"))
            gate.release.set()
            results = await asyncio.wait_for(asyncio.gather(t1, t2, t_close, return_exceptions=True), timeout=3.0)
            for item in results[:2]:
                if isinstance(item, BaseException):
                    self.assertIsInstance(item, (HarnessError, asyncio.CancelledError))
            self.assertEqual(scope._agents, {})
            self.assertEqual(scope._initializing, {})
            for inst in patcher.created:
                self.assertEqual(inst._r5_close_count, 1)

    async def test_sensitive_values_never_in_fingerprints_or_errors(self) -> None:
        secret_key = "sk-super-secret-should-never-leak-9f8e"
        home = self._tmp_home()
        with _RealDshPatch():
            scope = TaskAgentScope()
            try:
                rt = await scope.get("dsh", config={"model": "m"}, dsh_home=home, api_key=secret_key)
                fp = scope._config_fps["dsh"]
                self.assertNotIn(secret_key, fp)
                self.assertNotIn(secret_key, runtime_cache_identity("dsh", rt._config))
                self.assertNotIn(secret_key, resolve_runtime_identity("dsh", rt._config))
                try:
                    await scope.get("dsh", config={"model_source": "native", "model": "m", "api_key": secret_key})
                except HarnessConfigError as exc:
                    self.assertNotIn(secret_key, str(exc))
                    self.assertIn("api_key", str(exc))
            finally:
                await asyncio.wait_for(scope.close(), timeout=2.0)


class _MatrixRuntime:
    def __init__(self, backend: str, config, kwargs: dict, gate: _Gate | None = None) -> None:
        self.backend = backend
        self.config = config
        self.kwargs = kwargs
        self.gate = gate
        self.started = 0
        self.closed = 0

    async def start(self) -> None:
        self.started += 1
        if self.gate is not None:
            await self.gate.wait()

    async def close(self) -> None:
        self.closed += 1


class SixBackendEquivalenceMatrixTests(unittest.IsolatedAsyncioTestCase):
    """六后端语义等价矩阵：顺序正反、双向初始化中进入、池指纹、Runtime 身份、不改原配置。"""

    def setUp(self) -> None:
        self.real_caps_reg = create_extended_registry(acp=True, llm=True)

    def _base_configs(self, backend: str, home: str, native: bool) -> dict:
        if native:
            if backend == "codex":
                return {"model_source": "native", "model": "m", "codex_home": home}
            if backend == "dsh":
                return {"model_source": "native", "model": "m", "dsh_home": home}
            if backend == "codex-acp":
                return {"model_source": "native", "acp": {"codex_home": home}}
            if backend == "dsh-acp":
                return {"model_source": "native", "acp": {"dsh_home": home}}
            if backend == "acp":
                return {"model_source": "native", "acp": {"command": "fake-acp"}}
        else:
            if backend == "codex":
                return {"model": "m", "api_key": "dummy-A"}
            if backend == "dsh":
                return {"model": "m", "api_key": "dummy-A"}
            if backend == "codex-acp":
                return {"model": "m", "acp": {"codex_acp_command": "fake-codex-acp"}}
            if backend == "dsh-acp":
                return {"model": "m", "acp": {"dsh_command": "dsh"}}
            if backend == "acp":
                return {"model": "m", "acp": {"command": "fake-acp"}}
            if backend == "llm":
                return {"model": "m", "base_url": "https://api.example.com/v1", "api_key": "dummy-A"}
        raise ValueError(backend)

    def _make_registry(self, backend: str, created: list, gates: list[_Gate]):
        cap: HarnessCapabilities = self.real_caps_reg.capabilities(backend)
        reg = HarnessRegistry()

        def factory(*, config=None, logger=None, **kw):
            gate = gates.pop(0) if gates else None
            rt = _MatrixRuntime(backend, config, kw, gate=gate)
            created.append(rt)
            return rt

        reg.register(HarnessSpec(backend, factory, capabilities=cap))
        return reg

    def _custom_variants(self, backend: str, base: dict, model_source_values: list) -> list[tuple[dict, dict]]:
        variants: list[tuple[dict, dict]] = []
        for ms in model_source_values:
            variants.append(({**base, "model_source": ms}, {}))
        # acp.model_source 合法嵌套表达（与已有 acp 段合并）
        nested_acp = dict(base.get("acp") or {})
        nested_acp["model_source"] = "custom"
        variants.append(({**base, "acp": nested_acp}, {}))
        variants.append(({**base, "model_source": "custom", "acp": dict(nested_acp)}, {}))
        return variants

    def _native_variants(self, base: dict) -> list[tuple[dict, dict]]:
        def with_acp_ms(ms_value):
            out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
            sec = dict(out.get("acp") or {})
            sec["model_source"] = ms_value
            out["acp"] = sec
            return out

        return [
            (base, {}),
            ({**base, "model_source": ModelSource.NATIVE}, {}),
            ({**base, "model_source": "  NATIVE  "}, {}),
            (with_acp_ms("native"), {}),
            (with_acp_ms(ModelSource.NATIVE), {}),
            ({**base, "model_source": "native", **{k: v for k, v in with_acp_ms("native").items() if k == "acp"}}, {}),
        ]

    async def _assert_pair_equivalent(
        self, backend: str, pair_a: tuple[dict, dict], pair_b: tuple[dict, dict], label: str,
        *, check_public_identity: bool = True,
    ) -> None:
        cfg_a, kw_a = pair_a
        cfg_b, kw_b = pair_b
        orig_a, orig_kw_a = copy.deepcopy(cfg_a), dict(kw_a)
        orig_b, orig_kw_b = copy.deepcopy(cfg_b), dict(kw_b)

        # 1) 正向顺序 + 5) 已缓存复用
        created: list = []
        reg = self._make_registry(backend, created, [])
        async with TaskAgentScope(registry=reg) as scope:
            a = await asyncio.wait_for(scope.get(backend, config=cfg_a, **kw_a), timeout=2.0)
            b = await asyncio.wait_for(scope.get(backend, config=cfg_b, **kw_b), timeout=2.0)
            self.assertIs(a, b, f"forward sequential not shared: {backend} {label}")
            self.assertIs(await scope.get(backend, config=cfg_a, **kw_a), a)
        self.assertEqual(len(created), 1, f"forward created != 1: {backend} {label}")
        self.assertEqual(created[0].closed, 1)

        # 2) 反向顺序
        created = []
        reg = self._make_registry(backend, created, [])
        async with TaskAgentScope(registry=reg) as scope:
            b = await asyncio.wait_for(scope.get(backend, config=cfg_b, **kw_b), timeout=2.0)
            a = await asyncio.wait_for(scope.get(backend, config=cfg_a, **kw_a), timeout=2.0)
            self.assertIs(a, b, f"reverse sequential not shared: {backend} {label}")
        self.assertEqual(len(created), 1, f"reverse created != 1: {backend} {label}")

        # 3) 与 4) 双向初始化中进入
        for first_pair, second_pair in ((pair_a, pair_b), (pair_b, pair_a)):
            created = []
            gate = _Gate()
            reg = self._make_registry(backend, created, [gate, gate])
            scope = TaskAgentScope(registry=reg)
            try:
                t1 = asyncio.create_task(scope.get(backend, config=first_pair[0], **first_pair[1]))
                await asyncio.wait_for(gate.entered.wait(), timeout=2.0)
                t2 = asyncio.create_task(scope.get(backend, config=second_pair[0], **second_pair[1]))
                await asyncio.sleep(0.01)
                gate.release.set()
                got = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2.0)
                self.assertIs(got[0], got[1], f"concurrent init not shared: {backend} {label}")
                self.assertEqual(len(created), 1, f"concurrent created != 1: {backend} {label}")
            finally:
                await asyncio.wait_for(scope.close(), timeout=2.0)
            self.assertTrue(all(rt.closed == 1 for rt in created))

        # 6) RuntimePool 指纹 + 7) Runtime Identity。
        # 历史公共 resolve_runtime_identity 对扩展后端 Home 字符串写法不改写（1.7.0 兼容边界），
        # 这类纯路径表达变体在 Scope 身份层比较，其余等价形式同时校验公共身份/池指纹。
        from agent_harness.model_source import consume_framework_kwargs
        eff_a, _ = consume_framework_kwargs(backend, cfg_a, kw_a, capabilities=self.real_caps_reg.capabilities(backend))
        eff_b, _ = consume_framework_kwargs(backend, cfg_b, kw_b, capabilities=self.real_caps_reg.capabilities(backend))
        if check_public_identity:
            self.assertEqual(
                resolve_pool_fingerprint(backend, eff_a), resolve_pool_fingerprint(backend, eff_b),
                f"pool fp mismatch: {backend} {label}",
            )
            self.assertEqual(
                resolve_runtime_identity(backend, eff_a), resolve_runtime_identity(backend, eff_b),
                f"runtime identity mismatch: {backend} {label}",
            )
        # 8) 不修改调用方原始 config / kwargs
        self.assertEqual(cfg_a, orig_a)
        self.assertEqual(cfg_b, orig_b)
        self.assertEqual(kw_a, orig_kw_a)
        self.assertEqual(kw_b, orig_kw_b)

    async def test_custom_equivalence_matrix_all_six_backends(self) -> None:
        forms = ["custom", ModelSource.CUSTOM, None, "", "  CuStOm  "]
        for backend in SIX_BACKENDS:
            with self.subTest(backend=backend):
                td = tempfile.TemporaryDirectory(prefix=".ah-r5-eq-", dir=os.getcwd())
                self.addCleanup(td.cleanup)
                base = self._base_configs(backend, td.name, native=False)
                variants = self._custom_variants(backend, base, forms)
                for idx, variant in enumerate(variants):
                    await self._assert_pair_equivalent(backend, (base, {}), variant, f"custom[{idx}]")

    async def test_native_equivalence_matrix_five_backends(self) -> None:
        for backend in NON_LLM_BACKENDS:
            with self.subTest(backend=backend):
                td = tempfile.TemporaryDirectory(prefix=".ah-r5-neq-", dir=os.getcwd())
                self.addCleanup(td.cleanup)
                base = self._base_configs(backend, td.name, native=True)
                variants = self._native_variants(base)
                for idx, variant in enumerate(variants):
                    await self._assert_pair_equivalent(backend, (base, {}), variant, f"native[{idx}]")

    async def test_home_path_forms_and_factory_home_kwarg_equivalence(self) -> None:
        cases = [
            ("codex", "codex_home", True),
            ("dsh", "dsh_home", True),
            ("dsh", "dsh_home", False),
            ("codex-acp", "codex_home", True),
            ("dsh-acp", "dsh_home", True),
            ("acp", "dsh_home", True),
        ]
        for backend, field, native in cases:
            with self.subTest(backend=backend, field=field, native=native):
                td = tempfile.TemporaryDirectory(prefix=".ah-r5-home-eq-", dir=os.getcwd())
                self.addCleanup(td.cleanup)
                home_abs = os.path.normcase(os.path.abspath(td.name))
                rel = os.path.relpath(home_abs, os.getcwd())
                base = dict(self._base_configs(backend, home_abs, native=native))
                base[field] = home_abs
                if isinstance(base.get("acp"), dict):
                    base["acp"] = {k: v for k, v in base["acp"].items() if k not in ("dsh_home", "codex_home")}
                base_nohome = {k: v for k, v in base.items() if k != field}
                p = Path(home_abs)
                upper_path = home_abs.upper() if os.name == "nt" else home_abs
                slash_variant = home_abs.replace("\\", "/")
                variants = [
                    ((base_nohome, {field: home_abs}), (base, {})),
                    ((base_nohome, {field: p}), ({**base_nohome, field: home_abs}, {})),
                    (({**base_nohome, field: rel}, {}), ({**base_nohome, field: home_abs}, {})),
                    (({**base_nohome, field: upper_path}, {}), ({**base_nohome, field: home_abs}, {})),
                    (({**base_nohome, field: slash_variant}, {}), ({**base_nohome, field: home_abs}, {})),
                ]
                if native:
                    # native 统一 Home 解析器接受顶层 / acp 嵌套 Home，dsh 额外接受 extra.dsh_home。
                    containers = ("acp", "extra") if field == "dsh_home" else ("acp",)
                    for container in containers:
                        nested_home_cfg = copy.deepcopy(base_nohome)
                        nested_home_cfg[container] = {**dict(nested_home_cfg.get(container) or {}), field: home_abs}
                        variants.append(((nested_home_cfg, {}), ({**base_nohome, field: home_abs}, {})))
                for idx, (pa, pb) in enumerate(variants):
                    await self._assert_pair_equivalent(
                        backend, pa, pb, f"home[{field},{native},{idx}]", check_public_identity=False,
                    )
                # config 顶层 Home 与工厂 Home kwarg 等价
                await self._assert_pair_equivalent(
                    backend, (base, {}), (base_nohome, {field: home_abs}), f"home-cfg-vs-kw-{field}",
                )

    async def test_native_and_custom_still_never_share(self) -> None:
        for backend in NON_LLM_BACKENDS:
            with self.subTest(backend=backend):
                td = tempfile.TemporaryDirectory(prefix=".ah-r5-nmix-", dir=os.getcwd())
                self.addCleanup(td.cleanup)
                nc = self._base_configs(backend, td.name, native=True)
                cc = self._base_configs(backend, td.name, native=False)
                created = []
                gate = _Gate()
                reg = self._make_registry(backend, created, [gate])
                scope = TaskAgentScope(registry=reg)
                try:
                    t1 = asyncio.create_task(scope.get(backend, config=nc))
                    await asyncio.wait_for(gate.entered.wait(), timeout=2.0)
                    t2 = asyncio.create_task(scope.get(backend, config=cc))
                    await asyncio.sleep(0.01)
                    gate.release.set()
                    await asyncio.wait_for(t1, timeout=2.0)
                    with self.assertRaises(HarnessError):
                        await asyncio.wait_for(t2, timeout=2.0)
                    self.assertEqual(len(created), 1)
                    self.assertIs(scope._agents[backend], t1.result())
                finally:
                    await asyncio.wait_for(scope.close(), timeout=2.0)

    async def test_invalid_and_conflicting_model_source_fail_early(self) -> None:
        bad_configs = [
            {"model": "m", "model_source": "bogus"},
            {"model": "m", "model_source": "custom", "acp": {"model_source": "native"}},
            {"model_source": ModelSource.NATIVE, "acp": {"model_source": "custom"}},
        ]
        for backend in SIX_BACKENDS:
            for cfg in bad_configs:
                with self.subTest(backend=backend, cfg_keys=list(cfg)):
                    created = []
                    reg = self._make_registry(backend, created, [])
                    async with TaskAgentScope(registry=reg) as scope:
                        with self.assertRaises(HarnessConfigError):
                            await asyncio.wait_for(scope.get(backend, config=cfg), timeout=2.0)
                    self.assertEqual(created, [])

    async def test_llm_native_capability_rejected_in_all_forms(self) -> None:
        for ms in ("native", ModelSource.NATIVE, " NATIVE "):
            with self.subTest(ms=ms):
                reg = self._make_registry("llm", [], [])
                async with TaskAgentScope(registry=reg) as scope:
                    with self.assertRaises(HarnessUnsupportedCapabilityError):
                        await asyncio.wait_for(scope.get("llm", config={"model_source": ms, "model": "m"}), timeout=2.0)

    async def test_config_none_and_empty_config_keep_distinct_concurrent_identity(self) -> None:
        created = []
        gate = _Gate()
        reg = self._make_registry("acp", created, [gate, gate])
        scope = TaskAgentScope(registry=reg)
        try:
            t1 = asyncio.create_task(scope.get("acp", config=None))
            await asyncio.wait_for(gate.entered.wait(), timeout=2.0)
            t2 = asyncio.create_task(scope.get("acp", config={}))
            await asyncio.sleep(0.01)
            gate.release.set()
            a = await asyncio.wait_for(t1, timeout=2.0)
            with self.assertRaises(HarnessError):
                await asyncio.wait_for(t2, timeout=2.0)
            self.assertEqual(len(created), 1)
            self.assertIs(a, scope._agents["acp"])
        finally:
            await asyncio.wait_for(scope.close(), timeout=2.0)


class OtherBackendsAndThirdPartyKwargsTests(unittest.IsolatedAsyncioTestCase):
    async def test_codex_connection_kwargs_fail_fast_instead_of_wrong_reuse(self) -> None:
        # CodexAgent.__init__ 不接受 api_key 形参（连接参数走 config）。用与真实工厂
        # 同样透传 overrides 的假 Codex 工厂（严格关键字签名）验证：Scope 不得静默
        # 复用旧缓存把 api_key kw 吞掉。不导入真实 openai_codex，避免可选依赖与模块污染。
        reg = HarnessRegistry()
        cap = HarnessCapabilities(supported_model_sources=("custom", "native"), native_model_override=True)
        seen_overrides: list[dict] = []
        instances: list = []

        class _R:
            def __init__(self, **kw):
                def _strict_codex_init(*, default_model=None, start_timeout=None):
                    return default_model
                _strict_codex_init(**kw)
                self.kw = kw
                self.closed = 0

            async def start(self):
                return None

            async def close(self):
                self.closed += 1

        def factory(*, config=None, logger=None, user_input_handler=None, **kw):
            seen_overrides.append(dict(kw))
            rt = _R(**kw)
            instances.append(rt)
            return rt

        reg.register(HarnessSpec("codex", factory, capabilities=cap))
        async with TaskAgentScope(registry=reg) as scope:
            a = await scope.get("codex", config={"model": "m", "api_key": "dummy-A"}, user_input_handler=lambda *a: {})
            # api_key kw 参与稳定 kwargs 身份 -> 触发重建并真正进入工厂 -> TypeError，
            # 而不是静默复用旧缓存 a；失败后缓存槽位干净、可继续重建。
            with self.assertRaises(TypeError):
                await asyncio.wait_for(scope.get("codex", config={"model": "m", "api_key": "dummy-A"}, api_key="dummy-B"), timeout=2.0)
            self.assertNotIn("codex", scope._agents)
            self.assertEqual(seen_overrides[0], {})
            self.assertEqual(seen_overrides[1], {"api_key": "dummy-B"})
            self.assertEqual(len(instances), 1)
            b = await asyncio.wait_for(scope.get("codex", config={"model": "m", "api_key": "dummy-B"}), timeout=2.0)
            self.assertIsNot(a, b)
            self.assertIs(scope._agents["codex"], b)
            self.assertEqual(a.closed, 1)

    async def test_acp_and_llm_connection_kwargs_fail_fast(self) -> None:
        reg = create_extended_registry(acp=True, llm=True)
        async with TaskAgentScope(registry=reg) as scope:
            with self.assertRaises(TypeError):
                await scope.get("acp", config={"acp": {"command": "fake"}}, api_key="dummy-B")
            with self.assertRaises(TypeError):
                await scope.get("llm", config={"model": "m", "api_key": "dummy-A"}, api_key="dummy-B")

    async def test_third_party_kwargs_passthrough_and_identity_boundary(self) -> None:
        reg = HarnessRegistry()
        cap = HarnessCapabilities(supported_model_sources=("custom",))
        seen: list[dict] = []
        objs: list = []

        class _R:
            def __init__(self, kw):
                self.kw = kw
                self.closed = 0

            async def start(self):
                return None

            async def close(self):
                self.closed += 1

        def factory(*, config=None, logger=None, **kw):
            seen.append(kw)
            rt = _R(kw)
            objs.append(rt)
            return rt

        reg.register(HarnessSpec("third-party", factory, capabilities=cap))
        o1, o2 = object(), object()
        async with TaskAgentScope(registry=reg) as scope:
            a = await scope.get("third-party", config={"model": "m"}, custom_obj=o1, dsh_home="D:/custom-home")
            b = await scope.get("third-party", config={"model": "m", "model_source": "custom"}, custom_obj=o2, dsh_home="D:/custom-home")
            # 第三方适配器：kwargs 原样透传（Home 不被框架吞掉），且不盲目摘要任意 kwargs 对象
            self.assertIs(a, b)
            self.assertIn("dsh_home", seen[0])
            self.assertIs(seen[0]["custom_obj"], o1)
            self.assertEqual(seen[0]["dsh_home"], "D:/custom-home")
        self.assertEqual(objs[0].closed, 1)


class LockedDshSdkContractTests(unittest.TestCase):
    """在独立子进程用锁定 deepseek-harness-sdk==0.3.0rc2 验证最终 SDK 配置与环境传递。"""

    def test_locked_sdk_deepseek_harness_config_and_env_paths(self) -> None:
        site = _find_locked_dsh_site()
        self.assertIsNotNone(site, "locked deepseek-harness-sdk==0.3.0rc2 site-packages not found")
        repo_src = str(Path(__file__).resolve().parents[1] / "src")
        script = r'''
import os, sys, tempfile
from pathlib import Path
from unittest import mock

import deepseek_harness as sdk
from deepseek_harness import DeepSeekHarness, DeepSeekHarnessConfig
import importlib.metadata as md
assert md.version("deepseek-harness-sdk") == "0.3.0rc2", md.version("deepseek-harness-sdk")

from agent_harness.backends.dsh import DshRuntime, _Slot, build_dsh_agent
from agent_harness.scope import build_agent

import atexit
_tmp_obj = tempfile.TemporaryDirectory(prefix="ah-r5-sdk-")
atexit.register(_tmp_obj.cleanup)
tmp = _tmp_obj.name
home = str(Path(tmp) / "dsh-home")

# 1) 工厂 kwargs api_key 在合并后生效
rt = build_agent("dsh", config={"model": "m"}, dsh_home=home, api_key="dummy-B")
assert isinstance(rt, DshRuntime)
assert rt._config["api_key"] == "dummy-B"
cfg_kw = rt._config

captured = []
real_start = DeepSeekHarness.start
def fake_start(self):
    captured.append(self)
    # 不启动子进程、不读账号：仅验证对象已就绪

with mock.patch.object(DeepSeekHarness, "start", fake_start):
    # 内置路由：SDK 会把 config.api_key / base_url 转成 DEEPSEEK_API_KEY / DEEPSEEK_BASE_URL
    h_builtin = rt._spawn_blocking(_Slot(cwd=tmp, model="m"))
    assert isinstance(h_builtin, DeepSeekHarness)
    c1: DeepSeekHarnessConfig = h_builtin.config
    assert c1.api_key == "dummy-B", "builtin api_key config field mismatch"
    assert c1.model == "m"
    assert c1.dsh_home == home
    env1 = h_builtin.client.config.env
    assert env1.get("DEEPSEEK_API_KEY") == "dummy-B", "builtin DEEPSEEK_API_KEY env mismatch"
    assert env1.get("GEN_ENDPOINT_API_KEY") == "dummy-B", "builtin GEN_ENDPOINT_API_KEY env mismatch"

    # 自定义声明式路由：provider_id/protocol -> provider/api + route patch；key 走 apiKeyEnv
    rt_route = build_agent(
        "dsh",
        config={"model": "m", "provider_id": "my-gw", "protocol": "openai-chat"},
        dsh_home=home, api_key="dummy-A", base_url="https://gw.example/v1",
    )
    h_route = rt_route._spawn_blocking(_Slot(cwd=tmp, model="m"))
    c2: DeepSeekHarnessConfig = h_route.config
    assert c2.provider == "my-gw", c2.provider
    assert c2.model == "m"
    env2 = h_route.client.config.env
    assert env2.get("GEN_ENDPOINT_API_KEY") == "dummy-A", "route apiKeyEnv mismatch"
    # 不同 api_key 的 Runtime 生成的子进程环境确实不同
    assert env1.get("GEN_ENDPOINT_API_KEY") != env2.get("GEN_ENDPOINT_API_KEY")

    # 工厂 override 覆盖 config 后，最终 SDK config 反映 override
    rt_ov = build_agent("dsh", config={"model": "m", "api_key": "dummy-A"}, dsh_home=home, api_key="dummy-B")
    h_ov = rt_ov._spawn_blocking(_Slot(cwd=tmp, model="m"))
    assert h_ov.config.api_key == "dummy-B"
    assert h_ov.client.config.env.get("DEEPSEEK_API_KEY") == "dummy-B"
print("LOCKED_SDK_CONTRACT_OK", md.version("deepseek-harness-sdk"))
'''
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([str(site), repo_src])
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, env=env,
        )
        out = proc.stdout or ""
        err = proc.stderr or ""
        self.assertEqual(proc.returncode, 0, f"SDK contract subprocess failed (exit={proc.returncode}):\n{out[-2000:]}\n{err[-2000:]}")
        self.assertIn("LOCKED_SDK_CONTRACT_OK 0.3.0rc2", out)


if __name__ == "__main__":
    unittest.main()
