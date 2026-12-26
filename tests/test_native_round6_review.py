"""1.8.0 第六轮独立审核回归：默认实例空指纹方向性复用（P1-1）与 DSH Custom 工厂 Home 优先级（P1-2）。

本文件只调用当前已存在的公开/内部接口，不引用任何本轮新增内部函数，确保在修复前
代码上失败的原因是真实行为缺陷而非导入错误。全部使用虚构凭据 dummy-A / dummy-B，
不启动真实子进程（真实 DshRuntime 工厂构造，仅 mock start/close 统计或 mock SDK start）。
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_harness.capabilities import HarnessCapabilities
from agent_harness.errors import (
    HarnessConfigError,
    HarnessError,
    HarnessUnsupportedCapabilityError,
)
from agent_harness.model_source import ModelSource
from agent_harness.registry import HarnessRegistry, HarnessSpec, create_default_registry
from agent_harness.scope import TaskAgentScope, build_agent
from agent_harness.backends.dsh import DshRuntime, build_dsh_agent


class _PathLike:
    def __init__(self, p: str) -> None:
        self._p = str(p)

    def __fspath__(self) -> str:
        return self._p


class _DshFactoryPatch:
    """真实 DshRuntime 构造，mock start/close 计数与门控。"""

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
            inst._r6_start_count = 0
            inst._r6_close_count = 0
            outer.created.append(inst)

        async def fake_start(inst):
            inst._r6_start_count += 1
            if outer.start_hook is not None:
                await outer.start_hook(inst)

        async def fake_close(inst):
            inst._r6_close_count += 1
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


class _TmpDirMixin:
    def _tmp(self, label: str = "d") -> str:
        td = tempfile.TemporaryDirectory(prefix=".ah-r6-", dir=os.getcwd())
        self.addCleanup(td.cleanup)
        return os.path.join(td.name, label)


async def _settle(predicate, rounds: int = 200) -> bool:
    """用事件循环让出（非固定 sleep）等待确定状态收敛。"""
    for _ in range(rounds):
        if predicate():
            return True
        await asyncio.sleep(0)
    return predicate()


class DefaultToExplicitSwitchTests(_TmpDirMixin, unittest.IsolatedAsyncioTestCase):
    async def test_none_to_factory_api_key(self) -> None:
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh")
                self.assertIsNone(a._config.get("api_key"))
                b = await scope.get("dsh", api_key="dummy-B")
                self.assertIsNot(a, b)
                self.assertEqual(b._config.get("api_key"), "dummy-B")
                self.assertIs(scope._agents["dsh"], b)
                self.assertEqual(a._r6_start_count, 1)
                self.assertEqual(b._r6_start_count, 1)
                self.assertEqual(a._r6_close_count, 1)
                self.assertEqual(len(p.created), 2)
            self.assertEqual(a._r6_close_count, 1)
            self.assertEqual(b._r6_close_count, 1)

    async def test_none_to_config_api_key(self) -> None:
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh")
                b = await scope.get("dsh", config={"api_key": "dummy-B"})
                self.assertIsNot(a, b)
                self.assertEqual(b._config.get("api_key"), "dummy-B")
                self.assertEqual(a._r6_close_count, 1)
                self.assertEqual(len(p.created), 2)
            self.assertEqual(a._r6_close_count, 1)
            self.assertEqual(b._r6_close_count, 1)

    async def test_none_to_model_and_base_url(self) -> None:
        for cfg, key, expected in (
            ({"model": "m-explicit"}, "model", "m-explicit"),
            ({"base_url": "https://example.invalid/v1"}, "base_url", "https://example.invalid/v1"),
        ):
            with self.subTest(cfg=cfg):
                with _DshFactoryPatch() as p:
                    async with TaskAgentScope() as scope:
                        a = await scope.get("dsh")
                        b = await scope.get("dsh", config=cfg)
                        self.assertIsNot(a, b)
                        self.assertEqual(b._config.get(key), expected)
                        self.assertEqual(a._r6_close_count, 1)
                        self.assertEqual(len(p.created), 2)

    async def test_none_to_valid_provider_config(self) -> None:
        with _DshFactoryPatch():
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh")
                b = await scope.get(
                    "dsh",
                    config={"model": "m", "provider_id": "my-gw", "protocol": "openai-chat"},
                )
                self.assertIsNot(a, b)
                self.assertEqual(b._config.get("provider"), "my-gw")
                self.assertEqual(b._config.get("api"), "openai-completions")

    async def test_none_to_dsh_home_kw(self) -> None:
        home = self._tmp("kw-home")
        with _DshFactoryPatch():
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh")
                b = await scope.get("dsh", dsh_home=home)
                self.assertIsNot(a, b)
                self.assertEqual(b._session_home(), Path(home))
                self.assertEqual(Path(str(b._config["dsh_home"])), Path(home))
                self.assertEqual(a._r6_close_count, 1)

    async def test_none_to_extra_dsh_home_and_top_home(self) -> None:
        for make in (
            lambda h: {"extra": {"dsh_home": h}},
            lambda h: {"dsh_home": h},
        ):
            home = self._tmp("cfg-home")
            with self.subTest(make=make):
                with _DshFactoryPatch():
                    async with TaskAgentScope() as scope:
                        a = await scope.get("dsh")
                        b = await scope.get("dsh", config=make(home))
                        self.assertIsNot(a, b)
                        self.assertEqual(b._session_home(), Path(home))
                        self.assertEqual(a._r6_close_count, 1)

    async def test_none_to_combined_model_home_key(self) -> None:
        home = self._tmp("combo-home")
        with _DshFactoryPatch():
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh")
                b = await scope.get(
                    "dsh",
                    config={"model": "m-combo"},
                    dsh_home=home,
                    api_key="dummy-B",
                )
                self.assertIsNot(a, b)
                self.assertEqual(b._config.get("api_key"), "dummy-B")
                self.assertEqual(b._config.get("model"), "m-combo")
                self.assertEqual(b._session_home(), Path(home))
                self.assertEqual(a._r6_close_count, 1)

    async def test_none_to_effective_env_config(self) -> None:
        with _DshFactoryPatch():
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh")
                b = await scope.get("dsh", extra_env={"R6_TEST_FLAG": "yes"})
                self.assertIsNot(a, b)
                self.assertEqual((b._config.get("extra_env") or {}).get("R6_TEST_FLAG"), "yes")
                self.assertEqual(a._r6_close_count, 1)

    async def test_none_to_native(self) -> None:
        with _DshFactoryPatch():
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh")
                self.assertEqual(a._model_source, ModelSource.CUSTOM)
                b = await scope.get("dsh", config={"model_source": "native"})
                self.assertIsNot(a, b)
                self.assertEqual(b._model_source, ModelSource.NATIVE)
                self.assertEqual(a._r6_close_count, 1)

    async def test_dynamic_only_params_do_not_rebuild_default(self) -> None:
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh")
                b = await scope.get("dsh", user_input_handler=lambda *a: {})
                c = await scope.get("dsh", logger_=None, callback=lambda *a: None)
                self.assertIs(a, b)
                self.assertIs(a, c)
                self.assertEqual(len(p.created), 1)
                self.assertEqual(a._r6_close_count, 0)


class DirectionalCompatibilityTests(_TmpDirMixin, unittest.IsolatedAsyncioTestCase):
    async def test_none_to_none_and_default_custom_equivalents_reuse(self) -> None:
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh")
                b = await scope.get("dsh", config=None)
                c = await scope.get("dsh", config={"model_source": "custom"})
                d = await scope.get("dsh", config={"model_source": ModelSource.CUSTOM})
                e = await scope.get("dsh", config={})
                self.assertIs(a, b)
                self.assertIs(a, c)
                self.assertIs(a, d)
                self.assertIs(a, e)
                self.assertEqual(len(p.created), 1)

    async def test_explicit_a_to_unspecified_reuses(self) -> None:
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"api_key": "dummy-A", "model": "m"})
                b = await scope.get("dsh")
                c = await scope.get("dsh", config=None)
                self.assertIs(a, b)
                self.assertIs(a, c)
                self.assertEqual(a._config.get("api_key"), "dummy-A")
                self.assertEqual(len(p.created), 1)
                self.assertEqual(a._r6_close_count, 0)

    async def test_explicit_a_to_dynamic_handler_only_reuses(self) -> None:
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"api_key": "dummy-A"})
                b = await scope.get("dsh", user_input_handler=lambda *a: {})
                self.assertIs(a, b)
                self.assertEqual(len(p.created), 1)

    async def test_explicit_a_to_same_and_different_config(self) -> None:
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"api_key": "dummy-A"})
                same = await scope.get("dsh", config={"api_key": "dummy-A"})
                self.assertIs(a, same)
                b = await scope.get("dsh", config={"api_key": "dummy-B"})
                self.assertIsNot(a, b)
                self.assertEqual(b._config.get("api_key"), "dummy-B")
                self.assertEqual(a._r6_close_count, 1)
                self.assertEqual(b._r6_close_count, 0)
                self.assertEqual(len(p.created), 2)
            self.assertEqual(a._r6_close_count, 1)
            self.assertEqual(b._r6_close_count, 1)

    async def test_explicit_a_unspecified_then_explicit_b(self) -> None:
        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"api_key": "dummy-A"})
                mid = await scope.get("dsh")
                b = await scope.get("dsh", api_key="dummy-B")
                self.assertIs(a, mid)
                self.assertIsNot(a, b)
                self.assertEqual(b._config.get("api_key"), "dummy-B")
                self.assertEqual(a._r6_close_count, 1)
                self.assertEqual(len(p.created), 2)

    async def test_config_none_and_empty_dict_boundaries(self) -> None:
        gate = asyncio.Event()
        entered = asyncio.Event()

        async def hook(inst):
            entered.set()
            await gate.wait()

        # config=None 与 config={} 在并发初始化身份上仍保持区分（第五轮既有契约）
        with _DshFactoryPatch(start_hook=hook) as p:
            scope = TaskAgentScope()
            try:
                t1 = asyncio.create_task(scope.get("dsh", config=None))
                await asyncio.wait_for(entered.wait(), timeout=2.0)
                t2 = asyncio.create_task(scope.get("dsh", config={}))
                # t1 仍被 gate 阻塞期间，不同身份 t2 必须立即冲突拒绝（零固定 sleep）
                with self.assertRaises(HarnessError):
                    await asyncio.wait_for(t2, timeout=2.0)
                self.assertFalse(t1.done(), "不同身份冲突不应取消首个默认初始化")
                gate.set()
                a = await asyncio.wait_for(t1, timeout=2.0)
                self.assertIs(a, scope._agents["dsh"])
                self.assertEqual(len(p.created), 1)
            finally:
                gate.set()
                await asyncio.wait_for(scope.close(), timeout=2.0)

        with _DshFactoryPatch() as p:
            async with TaskAgentScope() as scope:
                e = await scope.get("dsh", config={})
                self.assertTrue(scope._config_fps.get("dsh"))
                same = await scope.get("dsh", config={"model_source": "custom"})
                self.assertIs(e, same)
                # config={} 是显式空配置实例，后续未传 config 不顶掉它
                n = await scope.get("dsh")
                self.assertIs(e, n)
                self.assertEqual(len(p.created), 1)

    async def test_other_backends_and_third_party_default_then_explicit(self) -> None:
        # 用与后端同名的假工厂验证 Scope 通用缓存逻辑：None -> 显式 config 不能被空 fp 吞掉；
        # 显式 A -> None 必须保留复用。
        for backend in ("codex", "codex-acp", "dsh-acp", "acp", "llm", "third-party"):
            with self.subTest(backend=backend):
                cap = HarnessCapabilities(supported_model_sources=("custom",))

                class _R:
                    def __init__(self, config, kw):
                        self.config = config
                        self.kw = kw
                        self.closed = 0
                        self.started = 0

                    async def start(self):
                        self.started += 1

                    async def close(self):
                        self.closed += 1

                created: list[_R] = []

                def factory(*, config=None, logger=None, logger_=None, **kw):
                    rt = _R(config, kw)
                    created.append(rt)
                    return rt

                # 直接注册到全新 registry 避免覆盖受保护的内置名
                r2 = HarnessRegistry()
                r2.register(HarnessSpec(backend, factory, capabilities=cap))
                async with TaskAgentScope(registry=r2) as scope:
                    a = await scope.get(backend)
                    b = await scope.get(backend, config={"model": "m-explicit"})
                    self.assertIsNot(a, b, f"{backend}: None 默认实例吞掉了后续显式 config")
                    self.assertEqual(b.config, {"model": "m-explicit"})
                    self.assertEqual(a.closed, 1)
                    c = await scope.get(backend)
                    self.assertIs(b, c, f"{backend}: 显式实例后续未传 config 未复用")
                    self.assertEqual(b.closed, 0)


class DefaultSwitchLifecycleAndConcurrencyTests(_TmpDirMixin, unittest.IsolatedAsyncioTestCase):
    async def test_switch_start_failure_no_fallback_and_recovers(self) -> None:
        fail_flag = {"on": True}

        async def hook(inst):
            if inst._config.get("api_key") == "dummy-B" and fail_flag["on"]:
                raise RuntimeError("boom-start-B")

        with _DshFactoryPatch(start_hook=hook) as p:
            scope = TaskAgentScope()
            try:
                a = await scope.get("dsh")
                with self.assertRaises(RuntimeError):
                    await asyncio.wait_for(scope.get("dsh", api_key="dummy-B"), timeout=2.0)
                self.assertNotIn("dsh", scope._agents)
                self.assertEqual(a._r6_close_count, 1)
                # 失败的 B 实例也应被清理关闭一次
                b_failed = p.created[-1]
                self.assertIsNot(b_failed, a)
                self.assertEqual(b_failed._r6_close_count, 1)

                fail_flag["on"] = False
                b_ok = await asyncio.wait_for(scope.get("dsh", api_key="dummy-B"), timeout=2.0)
                self.assertEqual(b_ok._config.get("api_key"), "dummy-B")
                self.assertIs(scope._agents["dsh"], b_ok)
                self.assertEqual(a._r6_close_count, 1)
            finally:
                await asyncio.wait_for(scope.close(), timeout=2.0)
            self.assertEqual(a._r6_close_count, 1)
            self.assertEqual(b_ok._r6_close_count, 1)

    async def test_switch_cancellation_keeps_sibling_waiter(self) -> None:
        entered_b = asyncio.Event()
        gate_b = asyncio.Event()

        async def hook(inst):
            if inst._config.get("api_key") == "dummy-B":
                entered_b.set()
                await gate_b.wait()

        with _DshFactoryPatch(start_hook=hook) as p:
            scope = TaskAgentScope()
            try:
                a = await scope.get("dsh")
                w1 = asyncio.create_task(scope.get("dsh", api_key="dummy-B"))
                await asyncio.wait_for(entered_b.wait(), timeout=2.0)
                w2 = asyncio.create_task(scope.get("dsh", api_key="dummy-B"))
                ok = await _settle(lambda: scope._initializing.get("dsh") is not None and scope._initializing["dsh"].waiters == 2)
                self.assertTrue(ok, "第二个同身份等待者未加入共享初始化")

                w1.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await w1
                self.assertFalse(w2.done(), "取消 w1 不应取消共享初始化或 w2")

                gate_b.set()
                b = await asyncio.wait_for(w2, timeout=2.0)
                self.assertEqual(b._config.get("api_key"), "dummy-B")
                self.assertIs(scope._agents["dsh"], b)
                self.assertEqual(len(p.created), 2)
                self.assertEqual(a._r6_close_count, 1)
            finally:
                gate_b.set()
                await asyncio.wait_for(scope.close(), timeout=2.0)
            self.assertEqual(b._r6_close_count, 1)

    async def test_default_init_in_progress_rejects_different_explicit_and_shares_same(self) -> None:
        entered = asyncio.Event()
        gate = asyncio.Event()

        async def hook(inst):
            entered.set()
            await gate.wait()

        with _DshFactoryPatch(start_hook=hook) as p:
            scope = TaskAgentScope()
            try:
                t1 = asyncio.create_task(scope.get("dsh"))
                await asyncio.wait_for(entered.wait(), timeout=2.0)
                # 同身份请求加入默认初始化
                t2 = asyncio.create_task(scope.get("dsh"))
                ok = await _settle(lambda: scope._initializing.get("dsh") is not None and scope._initializing["dsh"].waiters == 2)
                self.assertTrue(ok)

                # 默认初始化尚未完成时收到不同显式身份 -> 明确并发冲突，不取消默认任务
                with self.assertRaises(HarnessError):
                    await asyncio.wait_for(scope.get("dsh", api_key="dummy-B"), timeout=2.0)
                self.assertFalse(t1.done())
                gate.set()
                a1, a2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2.0)
                self.assertIs(a1, a2)
                self.assertIs(scope._agents["dsh"], a1)
                self.assertEqual(len(p.created), 1)

                # 默认初始化完成后，顺序显式请求仍必须正确切换
                b = await asyncio.wait_for(scope.get("dsh", api_key="dummy-B"), timeout=2.0)
                self.assertIsNot(a1, b)
                self.assertEqual(b._config.get("api_key"), "dummy-B")
            finally:
                gate.set()
                await asyncio.wait_for(scope.close(), timeout=2.0)

    async def test_new_identity_requests_concurrent_share_or_conflict(self) -> None:
        entered = asyncio.Event()
        gate = asyncio.Event()

        async def hook(inst):
            if inst._config.get("api_key") == "dummy-A":
                entered.set()
                await gate.wait()

        with _DshFactoryPatch(start_hook=hook) as p:
            scope = TaskAgentScope()
            try:
                t1 = asyncio.create_task(scope.get("dsh", api_key="dummy-A"))
                await asyncio.wait_for(entered.wait(), timeout=2.0)
                t2 = asyncio.create_task(scope.get("dsh", config={"api_key": "dummy-A"}))
                ok = await _settle(lambda: scope._initializing.get("dsh") is not None and scope._initializing["dsh"].waiters == 2)
                self.assertTrue(ok)
                with self.assertRaises(HarnessError):
                    await asyncio.wait_for(scope.get("dsh", api_key="dummy-B"), timeout=2.0)
                gate.set()
                a1, a2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2.0)
                self.assertIs(a1, a2)
                self.assertEqual(a1._config.get("api_key"), "dummy-A")
            finally:
                gate.set()
                await asyncio.wait_for(scope.close(), timeout=2.0)

    async def test_switch_racing_scope_close_leaves_no_unclosed_instances(self) -> None:
        entered_b = asyncio.Event()
        gate_b = asyncio.Event()

        async def hook(inst):
            if inst._config.get("api_key") == "dummy-B":
                entered_b.set()
                await gate_b.wait()

        with _DshFactoryPatch(start_hook=hook) as p:
            scope = TaskAgentScope()
            try:
                a = await scope.get("dsh")
                w = asyncio.create_task(scope.get("dsh", api_key="dummy-B"))
                await asyncio.wait_for(entered_b.wait(), timeout=2.0)
                cl = asyncio.create_task(scope.close())
                await asyncio.wait_for(asyncio.gather(w, return_exceptions=True), timeout=2.0)
                await asyncio.wait_for(cl, timeout=2.0)
                gate_b.set()
                await _settle(lambda: all(getattr(x, "_r6_close_count", 0) >= 1 for x in p.created))
                self.assertEqual(scope._agents, {})
                self.assertEqual(a._r6_close_count, 1)
                for inst in p.created:
                    self.assertEqual(inst._r6_close_count, 1, f"实例未恰好关闭一次: {inst._config}")
            finally:
                gate_b.set()
                await asyncio.wait_for(scope.close(), timeout=2.0)

    async def test_different_backends_independent_during_default_switch(self) -> None:
        # DSH 默认实例切换到显式 B 时，同 Scope 内另一个 backend 的缓存实例不受影响。
        gate_b = asyncio.Event()
        entered_b = asyncio.Event()

        async def hook(inst):
            if inst._config.get("api_key") == "dummy-B":
                entered_b.set()
                await gate_b.wait()

        r2 = create_default_registry()
        cap = HarnessCapabilities(supported_model_sources=("custom",))
        other_created: list = []

        class _Other:
            def __init__(self, kw):
                self.closed = 0

            async def start(self):
                return None

            async def close(self):
                self.closed += 1

        def other_factory(*, config=None, logger=None, **kw):
            rt = _Other(kw)
            other_created.append(rt)
            return rt

        r2.register(HarnessSpec("third-party", other_factory, capabilities=cap))
        with _DshFactoryPatch(start_hook=hook):
            scope = TaskAgentScope(registry=r2)
            try:
                a_dsh = await scope.get("dsh")
                a_other = await scope.get("third-party", config={"x": 1})
                w = asyncio.create_task(scope.get("dsh", api_key="dummy-B"))
                await asyncio.wait_for(entered_b.wait(), timeout=2.0)
                # 切换期间另一个 backend 的 get 不被 DSH 的锁阻塞且复用原实例
                still_other = await asyncio.wait_for(scope.get("third-party", config={"x": 1}), timeout=2.0)
                self.assertIs(a_other, still_other)
                gate_b.set()
                b_dsh = await asyncio.wait_for(w, timeout=2.0)
                self.assertIsNot(a_dsh, b_dsh)
                self.assertEqual(len(other_created), 1)
                self.assertEqual(other_created[0].closed, 0)
            finally:
                gate_b.set()
                await asyncio.wait_for(scope.close(), timeout=2.0)


class _HomeSpec:
    """路径辅助：每个值都是独立真实临时子目录路径。"""

    def __init__(self, root: str) -> None:
        self.root = root
        self.a = os.path.join(root, "home-a")
        self.b = os.path.join(root, "home-b")
        self.c = os.path.join(root, "home-c")


class DshCustomHomePriorityTests(_TmpDirMixin, unittest.IsolatedAsyncioTestCase):
    def _cases(self, hs: _HomeSpec):
        dft = "<default>"
        return [
            (None, None, None, dft),
            (hs.a, None, None, hs.a),
            (None, hs.b, None, hs.b),
            (None, None, hs.c, hs.c),
            (hs.a, hs.b, None, hs.b),
            (hs.a, None, hs.c, hs.c),
            (None, hs.b, hs.c, hs.c),
            (hs.a, hs.b, hs.c, hs.c),
            (hs.a, hs.a, hs.a, hs.a),
        ]

    @staticmethod
    def _cfg_and_kw(top, extra_h, kw_h):
        cfg: dict = {"model": "m"}
        if top is not None:
            cfg["dsh_home"] = top
        if extra_h is not None:
            cfg["extra"] = {"dsh_home": extra_h, "profile": "sdk"}
        kw = {}
        if kw_h is not None:
            kw["dsh_home"] = kw_h
        return cfg, kw

    async def test_nine_row_home_matrix_via_build_agent_and_direct_factory(self) -> None:
        with tempfile.TemporaryDirectory(prefix=".ah-r6-matrix-", dir=os.getcwd()) as root:
            hs = _HomeSpec(root)
            default_home = build_dsh_agent(config={"model": "m"})._session_home()
            for idx, (top, eh, kh, expected) in enumerate(self._cases(hs)):
                with self.subTest(idx=idx, top=top, extra=eh, kw=kh):
                    cfg, kw = self._cfg_and_kw(top, eh, kh)
                    exp = default_home if expected == "<default>" else Path(expected)
                    r1 = build_agent("dsh", config=copy.deepcopy(cfg), **dict(kw))
                    r2 = build_dsh_agent(config=copy.deepcopy(cfg), **dict(kw))
                    try:
                        self.assertEqual(r1._session_home(), exp)
                        self.assertEqual(r2._session_home(), exp)
                        self.assertEqual(r1._session_home(), r2._session_home())
                        self.assertEqual(Path(str(r1._config["dsh_home"])), exp)
                        self.assertEqual(Path(str(r2._config["dsh_home"])), exp)
                    finally:
                        await r1.close()
                        await r2.close()

    async def test_nine_row_home_matrix_via_scope(self) -> None:
        with tempfile.TemporaryDirectory(prefix=".ah-r6-mscope-", dir=os.getcwd()) as root:
            hs = _HomeSpec(root)
            default_home = build_dsh_agent(config={"model": "m"})._session_home()
            for idx, (top, eh, kh, expected) in enumerate(self._cases(hs)):
                with self.subTest(idx=idx):
                    cfg, kw = self._cfg_and_kw(top, eh, kh)
                    exp = default_home if expected == "<default>" else Path(expected)
                    with _DshFactoryPatch() as p:
                        async with TaskAgentScope() as scope:
                            rt = await scope.get("dsh", config=copy.deepcopy(cfg), **kw)
                            self.assertEqual(rt._session_home(), exp)
                            self.assertEqual(Path(str(rt._config["dsh_home"])), exp)
                            self.assertIs(scope._agents["dsh"], rt)
                            self.assertEqual(len(p.created), 1)
                        self.assertEqual(rt._r6_close_count, 1)

    async def test_factory_home_str_path_pathlike_types(self) -> None:
        with tempfile.TemporaryDirectory(prefix=".ah-r6-htype-", dir=os.getcwd()) as root:
            target = os.path.join(root, "h-target")
            low = os.path.join(root, "h-low")
            with _DshFactoryPatch() as p:
                async with TaskAgentScope() as scope:
                    a = await scope.get("dsh", config={"extra": {"dsh_home": low}}, dsh_home=target)
                    b = await scope.get("dsh", config={"extra": {"dsh_home": low}}, dsh_home=Path(target))
                    c = await scope.get("dsh", config={"extra": {"dsh_home": low}}, dsh_home=_PathLike(target))
                    self.assertIs(a, b)
                    self.assertIs(a, c)
                    self.assertIsInstance(a._config["dsh_home"], str)
                    self.assertEqual(a._session_home(), Path(target))
                    self.assertEqual(len(p.created), 1)
            for raw in (Path(target), _PathLike(target)):
                rt = build_agent("dsh", config={"extra": {"dsh_home": low}}, dsh_home=raw)
                self.assertEqual(rt._session_home(), Path(target))
                await rt.close()

    async def test_relative_absolute_and_windows_case_equivalence_reuse(self) -> None:
        with tempfile.TemporaryDirectory(prefix=".ah-r6-heq-", dir=os.getcwd()) as root:
            target = os.path.join(root, "h-rel")
            rel = os.path.relpath(target, os.getcwd())
            # Windows 盘符/目录大小写变体（normcase 等价）
            upper = target.upper()
            with _DshFactoryPatch() as p:
                async with TaskAgentScope() as scope:
                    a = await scope.get("dsh", dsh_home=target)
                    b = await scope.get("dsh", dsh_home=rel)
                    c = await scope.get("dsh", dsh_home=Path(target))
                    if os.name == "nt":
                        d = await scope.get("dsh", dsh_home=upper)
                        self.assertIs(a, d)
                    self.assertIs(a, b)
                    self.assertIs(a, c)
                    self.assertEqual(len(p.created), 1)
                    self.assertEqual(a._session_home().resolve(), Path(target).resolve())

    async def test_low_priority_home_change_with_fixed_factory_home_reuses(self) -> None:
        with tempfile.TemporaryDirectory(prefix=".ah-r6-hlow-", dir=os.getcwd()) as root:
            hs = _HomeSpec(root)
            with _DshFactoryPatch() as p:
                async with TaskAgentScope() as scope:
                    a = await scope.get(
                        "dsh",
                        config={"model": "m", "dsh_home": hs.a, "extra": {"dsh_home": hs.a}},
                        dsh_home=hs.c,
                    )
                    b = await scope.get(
                        "dsh",
                        config={"model": "m", "dsh_home": hs.b, "extra": {"dsh_home": hs.b}},
                        dsh_home=hs.c,
                    )
                    self.assertIs(a, b)
                    self.assertEqual(a._session_home(), Path(hs.c))
                    self.assertEqual(len(p.created), 1)
                    self.assertEqual(a._r6_close_count, 0)

    async def test_factory_home_change_with_fixed_low_priority_rebuilds(self) -> None:
        with tempfile.TemporaryDirectory(prefix=".ah-r6-hkw-", dir=os.getcwd()) as root:
            hs = _HomeSpec(root)
            with _DshFactoryPatch() as p:
                async with TaskAgentScope() as scope:
                    a = await scope.get(
                        "dsh", config={"model": "m", "extra": {"dsh_home": hs.a}}, dsh_home=hs.b,
                    )
                    b = await scope.get(
                        "dsh", config={"model": "m", "extra": {"dsh_home": hs.a}}, dsh_home=hs.c,
                    )
                    self.assertIsNot(a, b)
                    self.assertEqual(a._session_home(), Path(hs.b))
                    self.assertEqual(b._session_home(), Path(hs.c))
                    self.assertEqual(a._r6_close_count, 1)
                    self.assertEqual(len(p.created), 2)

    async def test_cross_entry_same_effective_home_reuses(self) -> None:
        with tempfile.TemporaryDirectory(prefix=".ah-r6-hx-", dir=os.getcwd()) as root:
            hs = _HomeSpec(root)
            with _DshFactoryPatch() as p:
                async with TaskAgentScope() as scope:
                    a = await scope.get("dsh", config={"model": "m", "extra": {"dsh_home": hs.a}}, dsh_home=hs.c)
                    b = await scope.get("dsh", config={"model": "m", "dsh_home": hs.a, "extra": {"dsh_home": hs.c}})
                    c = await scope.get("dsh", config={"model": "m", "extra": {"dsh_home": hs.c}})
                    d = await scope.get("dsh", config={"model": "m"}, dsh_home=hs.c)
                    self.assertIs(a, b)
                    self.assertIs(a, c)
                    self.assertIs(a, d)
                    self.assertEqual(len(p.created), 1)

    async def test_same_and_different_effective_home_concurrent(self) -> None:
        with tempfile.TemporaryDirectory(prefix=".ah-r6-hconc-", dir=os.getcwd()) as root:
            hs = _HomeSpec(root)
            entered = asyncio.Event()
            gate = asyncio.Event()

            async def hook(inst):
                entered.set()
                await gate.wait()

            with _DshFactoryPatch(start_hook=hook) as p:
                scope = TaskAgentScope()
                try:
                    t1 = asyncio.create_task(
                        scope.get("dsh", config={"extra": {"dsh_home": hs.a}}, dsh_home=hs.c)
                    )
                    await asyncio.wait_for(entered.wait(), timeout=2.0)
                    t2 = asyncio.create_task(
                        scope.get("dsh", config={"extra": {"dsh_home": hs.b}}, dsh_home=hs.c)
                    )
                    ok = await _settle(lambda: scope._initializing.get("dsh") is not None and scope._initializing["dsh"].waiters == 2)
                    self.assertTrue(ok, "相同有效 Home C 的不同入口并发请求未共享初始化")

                    with self.assertRaises(HarnessError):
                        await asyncio.wait_for(
                            scope.get("dsh", config={"extra": {"dsh_home": hs.a}}, dsh_home=hs.b),
                            timeout=2.0,
                        )
                    gate.set()
                    r1, r2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2.0)
                    self.assertIs(r1, r2)
                    self.assertEqual(r1._session_home(), Path(hs.c))
                    self.assertEqual(len(p.created), 1)
                finally:
                    gate.set()
                    await asyncio.wait_for(scope.close(), timeout=2.0)

    async def test_caller_config_and_extra_not_mutated(self) -> None:
        with tempfile.TemporaryDirectory(prefix=".ah-r6-hmut-", dir=os.getcwd()) as root:
            hs = _HomeSpec(root)
            cfg = {"model": "m", "dsh_home": hs.a, "extra": {"dsh_home": hs.a, "keep": 1}}
            orig = copy.deepcopy(cfg)
            kw = {"dsh_home": hs.c}
            orig_kw = dict(kw)

            r1 = build_agent("dsh", config=cfg, **kw)
            r2 = build_dsh_agent(config=cfg, **kw)
            self.assertEqual(r1._session_home(), Path(hs.c))
            self.assertEqual(r2._session_home(), Path(hs.c))
            self.assertEqual(cfg, orig)
            self.assertEqual(cfg["extra"]["dsh_home"], hs.a)
            self.assertEqual(kw, orig_kw)
            await r1.close()
            await r2.close()

            with _DshFactoryPatch():
                async with TaskAgentScope() as scope:
                    await scope.get("dsh", config=cfg, **kw)
                    self.assertEqual(cfg, orig)
                    self.assertEqual(kw, orig_kw)

    async def test_native_home_conflict_and_equivalence_rules_preserved(self) -> None:
        with tempfile.TemporaryDirectory(prefix=".ah-r6-nat-", dir=os.getcwd()) as root:
            hs = _HomeSpec(root)
            # Native：工厂与 config.extra 冲突仍拒绝（不因 Custom 优先级修复而放宽）
            for fn in (
                lambda: build_agent("dsh", config={"model_source": "native", "extra": {"dsh_home": hs.a}}, dsh_home=hs.b),
                lambda: build_dsh_agent(config={"model_source": "native", "extra": {"dsh_home": hs.a}}, dsh_home=hs.b),
            ):
                with self.assertRaises(HarnessConfigError):
                    fn()

            with _DshFactoryPatch() as p:
                async with TaskAgentScope() as scope:
                    with self.assertRaises(HarnessConfigError):
                        await scope.get(
                            "dsh",
                            config={"model_source": "native", "extra": {"dsh_home": hs.a}},
                            dsh_home=hs.b,
                        )
            self.assertNotIn("dsh", getattr(scope, "_agents", {}))

            # Native：同路径不同表达（Path/相对路径/嵌套 extra）仍接受并解析到同一目录
            rel_a = os.path.relpath(hs.a, os.getcwd())
            r1 = build_agent(
                "dsh",
                config={"model_source": "native", "extra": {"dsh_home": Path(hs.a)}},
                dsh_home=rel_a,
            )
            self.assertEqual(Path(r1._session_home()), Path(hs.a))
            await r1.close()

    async def test_custom_default_discovery_portable_and_env_untouched(self) -> None:
        class _Settings:
            GEN_DSH_HOME = self._tmp("settings-dsh-home")
            GEN_DSH_MODEL = "m"

        env_before = dict(os.environ)
        rt = build_dsh_agent(config={"model": "m"}, settings_obj=_Settings)
        try:
            self.assertEqual(rt._session_home(), Path(_Settings.GEN_DSH_HOME))
        finally:
            await rt.close()

        # Custom portable 原有行为保留；Native portable 保护继续生效
        home_c = self._tmp("portable-c")
        rc = build_dsh_agent(config={"extra": {"dsh_home": home_c}})
        sess_dir = Path(rc._session_home()) / "sessions" / "s1"
        sess_dir.mkdir(parents=True, exist_ok=True)
        (sess_dir / "meta.json").write_text('{"ok": true}', encoding="utf-8")
        payload = rc.export_session("s1", portable=True)
        self.assertIsInstance(payload, (bytes, bytearray))
        self.assertTrue(payload)
        await rc.close()

        rn = build_dsh_agent(config={"model_source": "native", "dsh_home": self._tmp("portable-n")})
        self.assertEqual(rn.export_session("s1", portable=True), b"")
        from agent_harness.session_state import SessionState
        st = SessionState(session_id="s1", backend="dsh", payload=payload)
        with self.assertRaises(HarnessConfigError):
            rn.import_session(st)
        await rn.close()
        self.assertEqual(dict(os.environ), env_before)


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
        if list(site.glob("deepseek_harness_sdk-0.3.0rc2.dist-info")):
            return site
    return None


class LockedDshHomeSdkContractTests(unittest.TestCase):
    def test_locked_sdk_home_matrix_and_auth_env(self) -> None:
        site = _find_locked_dsh_site()
        self.assertIsNotNone(site, "locked deepseek-harness-sdk==0.3.0rc2 site-packages not found")
        repo_src = str(Path(__file__).resolve().parents[1] / "src")
        script = r'''
import asyncio, importlib.metadata as md, json, os, sys, tempfile
from pathlib import Path
from unittest import mock

assert md.version("deepseek-harness-sdk") == "0.3.0rc2", md.version("deepseek-harness-sdk")
from deepseek_harness import DeepSeekHarness, DeepSeekHarnessConfig
from agent_harness.backends.dsh import DshRuntime, _Slot, build_dsh_agent
from agent_harness.scope import TaskAgentScope, build_agent

results = []
with tempfile.TemporaryDirectory(prefix="ah-r6-sdk-") as tmp:
    default_home_dir = os.path.join(tmp, "default-home")
    os.environ["GEN_DSH_HOME"] = default_home_dir  # 仅子进程环境，子进程退出即销毁
    cache_dir = os.path.join(tmp, "cache")
    os.environ["AGENT_HARNESS_CACHE_DIR"] = cache_dir
    a = os.path.join(tmp, "home-a")
    b = os.path.join(tmp, "home-b")
    c = os.path.join(tmp, "home-c")

    cases = [
        (None, None, None),
        (a, None, None),
        (None, b, None),
        (None, None, c),
        (a, b, None),
        (a, None, c),
        (None, b, c),
        (a, b, c),
        (a, a, a),
    ]
    expected_map = {
        0: None, 1: a, 2: b, 3: c, 4: b, 5: c, 6: c, 7: c, 8: a,
    }

    captured = []
    def fake_start(self):
        captured.append(self)

    with mock.patch.object(DeepSeekHarness, "start", fake_start):
        for idx, (top, eh, kh) in enumerate(cases):
            cfg = {"model": "m"}
            if top is not None:
                cfg["dsh_home"] = top
            if eh is not None:
                cfg["extra"] = {"dsh_home": eh}
            kw = {"patch_dir": os.path.join(tmp, f"patches-{idx}")}
            if kh is not None:
                kw["dsh_home"] = kh
            exp = Path(expected_map[idx]) if expected_map[idx] is not None else build_dsh_agent(config={"model": "m"})._session_home()

            rt1 = build_agent("dsh", config=json.loads(json.dumps(cfg)), **dict(kw))
            rt2 = build_dsh_agent(config=json.loads(json.dumps(cfg)), **dict(kw))
            assert rt1._session_home() == exp, (idx, rt1._session_home(), exp)
            assert rt2._session_home() == exp, (idx, rt2._session_home(), exp)

            h = rt1._spawn_blocking(_Slot(cwd=tmp, model="m"))
            assert isinstance(h, DeepSeekHarness)
            scfg: DeepSeekHarnessConfig = h.config
            assert Path(scfg.dsh_home) == exp, (idx, scfg.dsh_home, exp)

        # 认证传递位置与 Home 同时验证：override B 覆盖低优先级，SDK 配置与 env 同步
        rt_key = build_agent(
            "dsh",
            config={"model": "m", "api_key": "dummy-A", "extra": {"dsh_home": a}},
            dsh_home=c, api_key="dummy-B",
            patch_dir=os.path.join(tmp, "patches-key"),
        )
        hk = rt_key._spawn_blocking(_Slot(cwd=tmp, model="m"))
        assert hk.config.dsh_home == c, hk.config.dsh_home
        assert hk.config.api_key == "dummy-B"
        assert hk.client.config.env.get("DEEPSEEK_API_KEY") == "dummy-B"
        assert hk.client.config.env.get("GEN_ENDPOINT_API_KEY") == "dummy-B"

        # Scope 层：被覆盖的 extra.dsh_home 变化不重建，工厂 Home 变化重建
        from unittest.mock import patch as _p
        async def scope_check():
            rt_scope_patch = _p.object(DshRuntime, "start", lambda self: asyncio.sleep(0))
            with rt_scope_patch:
                async with TaskAgentScope() as scope:
                    s1 = await scope.get("dsh", config={"model": "m", "extra": {"dsh_home": a}}, dsh_home=c)
                    s2 = await scope.get("dsh", config={"model": "m", "extra": {"dsh_home": b}}, dsh_home=c)
                    assert s1 is s2
                    assert s1._session_home() == Path(c)
                    # Scope 内直接验证 _spawn_blocking 用的最终 Home
                    assert Path(s1._config["dsh_home"]) == Path(c)
        asyncio.run(scope_check())

print("ROUND6_LOCKED_SDK_OK", md.version("deepseek-harness-sdk"))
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
        self.assertEqual(proc.returncode, 0, f"locked SDK subprocess failed (exit={proc.returncode}):\n{out[-2000:]}\n{err[-2000:]}")
        self.assertIn("ROUND6_LOCKED_SDK_OK 0.3.0rc2", out)


if __name__ == "__main__":
    unittest.main()
