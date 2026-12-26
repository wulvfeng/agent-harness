"""1.8.0 第八轮独立审核回归：DSH Native 完整身份与配置快照共存（P1）+ Windows SDK 子进程编码兼容（P2）。

全部 P1 测试使用默认 HarnessRegistry 的真实内置 DSH 工厂实际构造 DshRuntime，
只 mock DshRuntime.start / close（close 仍调用真实实现以保持 _closed 语义）；
SessionManager 测试额外 mock DshRuntime._acquire / _release 槽位层以避免拉起真实子进程。
本文件只引用当前已存在的公开/内部接口，确保在修复前源码上因真实行为失败。
"""

from __future__ import annotations

import asyncio
import importlib.metadata as importlib_metadata
import locale
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_harness.errors import HarnessError
from agent_harness.identity import make_resolved_identity
from agent_harness.model_source import ModelSource
from agent_harness.scope import TaskAgentScope
from agent_harness.session import SessionManager
from agent_harness.session_store import InMemorySessionStore
from agent_harness.backends.dsh import DshRuntime
import tests.test_native_round7_review as r7_tests


class _RealBuiltinDshPatch:
    """保留默认注册表与真实 DshRuntime 构造，统计 start/close 并支持 start 钩子。"""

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
            inst._r8_start_count = 0
            inst._r8_close_count = 0
            outer.created.append(inst)

        async def fake_start(inst):
            inst._r8_start_count += 1
            if outer.start_hook is not None:
                await outer.start_hook(inst)

        async def tracked_close(inst):
            inst._r8_close_count += 1
            await real_close(inst)

        for p in (
            mock.patch.object(DshRuntime, "__init__", rec_init),
            mock.patch.object(DshRuntime, "start", fake_start),
            mock.patch.object(DshRuntime, "close", tracked_close),
        ):
            p.start()
            self._patchers.append(p)
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patchers):
            p.stop()
        return False


class _TmpRootMixin:
    def _tmp(self, name: str) -> str:
        td = tempfile.TemporaryDirectory(prefix=".ah-r8-", dir=os.getcwd())
        self.addCleanup(td.cleanup)
        return os.path.join(td.name, name)


async def _settle(predicate, rounds: int = 200) -> bool:
    for _ in range(rounds):
        if predicate():
            return True
        await asyncio.sleep(0)
    return predicate()


class DshNativeIdentityFactoryTests(_TmpRootMixin, unittest.IsolatedAsyncioTestCase):
    async def test_same_home_same_runtime_identity_reuses(self) -> None:
        home = self._tmp("home")
        cfg = {"model_source": "native", "dsh_home": home}
        with _RealBuiltinDshPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config=cfg, runtime_identity="account-A")
                b = await scope.get("dsh", config=cfg, runtime_identity="account-A")
                c = await scope.get("dsh", config=dict(cfg), runtime_identity="account-A")
                self.assertIs(a, b)
                self.assertIs(a, c)
                self.assertEqual(len(p.created), 1)
                self.assertEqual(a._r8_start_count, 1)
                self.assertEqual(a._r8_close_count, 0)
                self.assertFalse(a._closed)
                self.assertIs(scope._agents["dsh"], a)
                self.assertTrue(scope._effective_digests.get("dsh"))
            self.assertEqual(a._r8_close_count, 1)

    async def test_runtime_identity_A_B_and_A_B_A_rebuilds(self) -> None:
        home = self._tmp("home")
        cfg = {"model_source": "native", "dsh_home": home}
        with _RealBuiltinDshPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config=cfg, runtime_identity="account-A")
                b = await scope.get("dsh", config=cfg, runtime_identity="account-B")
                c = await scope.get("dsh", config=cfg, runtime_identity="account-A")
                self.assertIsNot(a, b)
                self.assertIsNot(b, c)
                self.assertIsNot(a, c)
                self.assertEqual(a._r8_start_count, 1)
                self.assertEqual(b._r8_start_count, 1)
                self.assertEqual(c._r8_start_count, 1)
                self.assertTrue(a._closed)
                self.assertTrue(b._closed)
                self.assertFalse(c._closed)
                self.assertEqual(a._r8_close_count, 1)
                self.assertEqual(b._r8_close_count, 1)
                self.assertIs(scope._agents["dsh"], c)
                self.assertEqual(len(p.created), 3)
            self.assertTrue(c._closed)
            self.assertEqual(c._r8_close_count, 1)

    async def test_native_identity_A_B_rebuilds(self) -> None:
        home = self._tmp("home")
        cfg_a = {"model_source": "native", "dsh_home": home, "native_identity": "account-A"}
        cfg_b = {"model_source": "native", "dsh_home": home, "native_identity": "account-B"}
        with _RealBuiltinDshPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config=cfg_a)
                b = await scope.get("dsh", config=cfg_b)
                self.assertIsNot(a, b)
                self.assertTrue(a._closed)
                self.assertEqual(a._r8_close_count, 1)
                self.assertIs(scope._agents["dsh"], b)
                self.assertEqual(len(p.created), 2)
                # cfg_digest 快照因 native_identity 不在 SDK 参数里而相同，但账号 fp 必须不同
                self.assertTrue(scope._config_fps.get("dsh"))

    async def test_combined_rt_and_ni_fields_never_mask_each_other(self) -> None:
        home = self._tmp("home")
        with _RealBuiltinDshPatch() as p:
            async with TaskAgentScope() as scope:
                base = {"model_source": "native", "dsh_home": home}
                # 组合1：rt A->B，ni 保持 X → 重建
                r1 = await scope.get("dsh", config=dict(base, native_identity="X"), runtime_identity="rt-A")
                r2 = await scope.get("dsh", config=dict(base, native_identity="X"), runtime_identity="rt-B")
                self.assertIsNot(r1, r2)
                # 组合2：rt 保持 A（先用 rt-A），ni X->Y → 重建
                r3 = await scope.get("dsh", config=dict(base, native_identity="Y"), runtime_identity="rt-B")
                self.assertIsNot(r2, r3)
                # 相同组合再请求 → 复用 r3
                r4 = await scope.get("dsh", config=dict(base, native_identity="Y"), runtime_identity="rt-B")
                self.assertIs(r3, r4)
                self.assertEqual(len(p.created), 3)
                self.assertEqual([r._r8_close_count for r in p.created], [1, 1, 0])

    async def test_same_explicit_identity_different_home_rebuilds(self) -> None:
        h1, h2 = self._tmp("h1"), self._tmp("h2")
        with _RealBuiltinDshPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config={"model_source": "native", "dsh_home": h1}, runtime_identity="acct")
                b = await scope.get("dsh", config={"model_source": "native", "dsh_home": h2}, runtime_identity="acct")
                self.assertIsNot(a, b)
                self.assertEqual(b._session_home(), Path(h2))
                self.assertTrue(a._closed)
                self.assertEqual(len(p.created), 2)

    async def test_same_home_and_identity_diff_runtime_config_rebuilds(self) -> None:
        home = self._tmp("home")
        with _RealBuiltinDshPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get(
                    "dsh",
                    config={"model_source": "native", "dsh_home": home, "model": "m-one"},
                    runtime_identity="acct",
                )
                b = await scope.get(
                    "dsh",
                    config={"model_source": "native", "dsh_home": home, "model": "m-two"},
                    runtime_identity="acct",
                )
                self.assertIsNot(a, b)
                self.assertEqual(b._config.get("model"), "m-two")
                self.assertTrue(a._closed)
                self.assertEqual(len(p.created), 2)

    async def test_native_custom_native_switch_rebuilds(self) -> None:
        home = self._tmp("home")
        with _RealBuiltinDshPatch() as p:
            async with TaskAgentScope() as scope:
                n1 = await scope.get("dsh", config={"model_source": "native", "dsh_home": home}, runtime_identity="A")
                c = await scope.get("dsh", config={"model": "m", "api_key": "dummy-C", "dsh_home": home})
                n2 = await scope.get("dsh", config={"model_source": "native", "dsh_home": home}, runtime_identity="A")
                self.assertEqual(n1._model_source, ModelSource.NATIVE)
                self.assertEqual(c._model_source, ModelSource.CUSTOM)
                self.assertEqual(n2._model_source, ModelSource.NATIVE)
                self.assertIsNot(n1, c)
                self.assertIsNot(c, n2)
                self.assertIsNot(n1, n2)
                self.assertTrue(n1._closed and c._closed)
                self.assertFalse(n2._closed)
                self.assertEqual(len(p.created), 3)

    async def test_explicit_identity_value_to_empty_and_empty_to_value(self) -> None:
        home = self._tmp("home")
        cfg = {"model_source": "native", "dsh_home": home}
        with _RealBuiltinDshPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config=cfg, runtime_identity="has-value")
                b = await scope.get("dsh", config=cfg, runtime_identity="")
                c = await scope.get("dsh", config=cfg, runtime_identity="")
                d = await scope.get("dsh", config=cfg, runtime_identity="new-value")
                self.assertIsNot(a, b)
                self.assertIs(b, c)
                self.assertIsNot(b, d)
                self.assertEqual(len(p.created), 3)

    async def test_resolved_identity_object_supported(self) -> None:
        home = self._tmp("home")
        cfg = {"model_source": "native", "dsh_home": home}
        ri_a = make_resolved_identity("dsh", cfg, runtime_identity="ri-A")
        ri_b = make_resolved_identity("dsh", cfg, runtime_identity="ri-B")
        with _RealBuiltinDshPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config=cfg, runtime_identity=ri_a)
                a2 = await scope.get("dsh", config=cfg, runtime_identity=ri_a)
                b = await scope.get("dsh", config=cfg, runtime_identity=ri_b)
                self.assertIs(a, a2)
                self.assertIsNot(a, b)
                self.assertTrue(a._closed)
                self.assertIs(scope._agents["dsh"], b)
                self.assertEqual(len(p.created), 2)


class _SessionSlotPatch(_RealBuiltinDshPatch):
    """在真实 DshRuntime 上额外 mock 槽位 _acquire/_release，避免 session 进入时拉起子进程。"""

    def __enter__(self):
        super().__enter__()
        fake_slot = object()

        async def fake_acquire(self_rt, *a, **kw):
            return fake_slot

        async def fake_release(self_rt, *a, **kw):
            return None

        for p in (
            mock.patch.object(DshRuntime, "_acquire", fake_acquire),
            mock.patch.object(DshRuntime, "_release", fake_release),
        ):
            p.start()
            self._patchers.append(p)
        return self


class DshNativeSessionManagerIntegrationTests(_TmpRootMixin, unittest.IsolatedAsyncioTestCase):
    async def test_runtime_identity_switch_and_same_account_resume(self) -> None:
        home = self._tmp("home")
        cwd = self._tmp("cwd")
        os.makedirs(cwd, exist_ok=True)
        cfg = {"model_source": "native", "dsh_home": home}
        store = InMemorySessionStore()
        with _SessionSlotPatch() as p:
            scope = TaskAgentScope()
            manager = SessionManager(store, scope=scope)
            try:
                r1 = await manager.resume_detailed("k", backend="dsh", config=cfg, cwd=cwd, model="", runtime_identity="account-A")
                rt_a = r1.chat._runtime
                r1.chat.thread_id = "native-thread-A"
                st1 = await manager.checkpoint("k", r1.chat)
                self.assertEqual(st1.runtime_identity, (await self._expected_live_rt_id(manager, "k")))

                # 相同账号连续恢复 → 同一底层 Runtime，不关闭
                r_again = await manager.resume_detailed("k", backend="dsh", config=cfg, cwd=cwd, model="", runtime_identity="account-A")
                self.assertIs(r_again.chat._runtime, rt_a)
                self.assertFalse(rt_a._closed)
                self.assertEqual(len(p.created), 1)

                # 切到 account-B → 底层 Runtime 真正重建，旧 A 关闭 1 次
                r2 = await manager.resume_detailed("k", backend="dsh", config=cfg, cwd=cwd, model="", runtime_identity="account-B")
                rt_b = r2.chat._runtime
                self.assertIsNot(rt_b, rt_a)
                self.assertTrue(rt_a._closed)
                self.assertEqual(rt_a._r8_close_count, 1)
                self.assertIs(scope._agents["dsh"], rt_b)
                self.assertIs(manager._live["k"].runtime, rt_b)
                self.assertEqual(rt_b._model_source, ModelSource.NATIVE)
                await manager.checkpoint("k", r2.chat)
                st2 = await store.load("k")
                self.assertNotEqual(st2.runtime_identity, st1.runtime_identity)
                self.assertEqual(st2.runtime_identity, manager._live["k"].runtime_identity)
                self.assertEqual(len(p.created), 2)
            finally:
                await manager.close_all()
                await asyncio.wait_for(scope.close(), timeout=2.0)

    async def _expected_live_rt_id(self, manager: SessionManager, key: str) -> str:
        return manager._live[key].runtime_identity

    async def test_native_identity_switch_and_no_wrong_official_session_resume(self) -> None:
        home = self._tmp("home")
        cwd = self._tmp("cwd")
        os.makedirs(cwd, exist_ok=True)
        cfg_a = {"model_source": "native", "dsh_home": home, "native_identity": "account-A"}
        cfg_b = {"model_source": "native", "dsh_home": home, "native_identity": "account-B"}
        store = InMemorySessionStore()
        with _SessionSlotPatch() as p:
            scope = TaskAgentScope()
            manager = SessionManager(store, scope=scope)
            try:
                r1 = await manager.resume_detailed("k", backend="dsh", config=cfg_a, cwd=cwd, model="")
                rt_a = r1.chat._runtime
                r1.chat.thread_id = "official-session-A-only"
                await manager.checkpoint("k", r1.chat)
                st_before = await store.load("k")

                r2 = await manager.resume_detailed("k", backend="dsh", config=cfg_b, cwd=cwd, model="")
                rt_b = r2.chat._runtime
                # 核心：底层 Runtime 真正切换且旧实例关闭，而不只是 resumed=False
                self.assertIsNot(rt_b, rt_a)
                self.assertTrue(rt_a._closed)
                self.assertEqual(rt_a._r8_close_count, 1)
                self.assertIs(scope._agents["dsh"], rt_b)
                # 不把 A 的官方 thread id 交给 B 的新 Runtime 会话句柄复用
                self.assertIs(r2.chat._runtime, rt_b)
                self.assertNotEqual(r2.chat.thread_id, "official-session-A-only")
                await manager.checkpoint("k", r2.chat)
                st_after = await store.load("k")
                self.assertNotEqual(st_after.runtime_identity, st_before.runtime_identity)
                self.assertNotEqual(st_after.session_id, "official-session-A-only")
            finally:
                await manager.close_all()
                await asyncio.wait_for(scope.close(), timeout=2.0)

    async def test_switch_account_start_failure_does_not_fallback_to_old_account(self) -> None:
        home = self._tmp("home")
        cwd = self._tmp("cwd")
        os.makedirs(cwd, exist_ok=True)
        cfg = {"model_source": "native", "dsh_home": home}
        fail_second = {"on": True}

        # 用实例启动顺序精确控制第二次构造启动失败
        calls = {"n": 0}

        async def fail_on_second(inst):
            calls["n"] += 1
            if calls["n"] == 2 and fail_second["on"]:
                raise RuntimeError("native-B-start-failed")

        store = InMemorySessionStore()
        with _SessionSlotPatch(start_hook=fail_on_second) as p:
            scope = TaskAgentScope()
            manager = SessionManager(store, scope=scope)
            try:
                r1 = await manager.resume_detailed("k", backend="dsh", config=cfg, cwd=cwd, model="", runtime_identity="A")
                rt_a = r1.chat._runtime
                r1.chat.thread_id = "sess-A"
                await manager.checkpoint("k", r1.chat)

                with self.assertRaises(RuntimeError):
                    await asyncio.wait_for(
                        manager.resume_detailed("k", backend="dsh", config=cfg, cwd=cwd, model="", runtime_identity="B"),
                        timeout=2.0,
                    )
                self.assertTrue(rt_a._closed, "旧 A 已切换淘汰，不应继续作为缓存账号存在")
                self.assertIsNone(scope._agents.get("dsh"), "新身份启动失败不得回退缓存旧账号")
                self.assertNotIn("dsh", scope._effective_digests)

                fail_second["on"] = False
                r2 = await manager.resume_detailed("k", backend="dsh", config=cfg, cwd=cwd, model="", runtime_identity="B")
                self.assertIsNot(r2.chat._runtime, rt_a)
                self.assertEqual(r2.chat._runtime._model_source, ModelSource.NATIVE)
                self.assertIs(scope._agents["dsh"], r2.chat._runtime)
            finally:
                await manager.close_all()
                await asyncio.wait_for(scope.close(), timeout=2.0)


class DshNativeConcurrencyAndLifecycleTests(_TmpRootMixin, unittest.IsolatedAsyncioTestCase):
    async def test_same_native_identity_concurrent_share(self) -> None:
        home = self._tmp("home")
        cfg = {"model_source": "native", "dsh_home": home}
        entered = asyncio.Event()
        gate = asyncio.Event()

        async def hook(inst):
            entered.set()
            await gate.wait()

        with _RealBuiltinDshPatch(start_hook=hook) as p:
            async with TaskAgentScope() as scope:
                tasks = [asyncio.create_task(scope.get("dsh", config=cfg, runtime_identity="same-acct")) for _ in range(3)]
                await asyncio.wait_for(entered.wait(), timeout=2.0)
                ok = await _settle(lambda: scope._initializing.get("dsh") is not None and scope._initializing["dsh"].waiters == 3)
                self.assertTrue(ok)
                gate.set()
                rs = await asyncio.wait_for(asyncio.gather(*tasks), timeout=2.0)
                self.assertIs(rs[0], rs[1])
                self.assertIs(rs[0], rs[2])
                self.assertEqual(len(p.created), 1)
                self.assertEqual(rs[0]._r8_start_count, 1)
                self.assertEqual(rs[0]._r8_close_count, 0)
            self.assertEqual(rs[0]._r8_close_count, 1)

    async def test_different_native_accounts_concurrent_conflict(self) -> None:
        for mode in ("runtime_identity", "native_identity"):
            with self.subTest(mode=mode):
                home = self._tmp("home")
                base = {"model_source": "native", "dsh_home": home}
                entered = asyncio.Event()
                gate = asyncio.Event()

                async def hook(inst):
                    entered.set()
                    await gate.wait()

                with _RealBuiltinDshPatch(start_hook=hook) as p:
                    async with TaskAgentScope() as scope:
                        if mode == "runtime_identity":
                            t1 = asyncio.create_task(scope.get("dsh", config=base, runtime_identity="A"))
                            other_kw = {"config": base, "runtime_identity": "B"}
                        else:
                            t1 = asyncio.create_task(scope.get("dsh", config=dict(base, native_identity="X")))
                            other_kw = {"config": dict(base, native_identity="Y")}
                        await asyncio.wait_for(entered.wait(), timeout=2.0)
                        with self.assertRaises(HarnessError):
                            await asyncio.wait_for(scope.get("dsh", **other_kw), timeout=2.0)
                        self.assertFalse(t1.done())
                        gate.set()
                        a = await asyncio.wait_for(t1, timeout=2.0)
                        self.assertIs(scope._agents["dsh"], a)
                        self.assertEqual(len(p.created), 1)

    async def test_identity_switch_with_shared_old_close_and_join(self) -> None:
        home = self._tmp("home")
        cfg = {"model_source": "native", "dsh_home": home}
        with _RealBuiltinDshPatch() as p:
            async with TaskAgentScope() as scope:
                a = await scope.get("dsh", config=cfg, runtime_identity="A")
                # 并发进入两个相同的身份 B 请求（A 尚在缓存或刚切换，按实际实现最终都得到同一 B）
                b1, b2 = await asyncio.wait_for(asyncio.gather(
                    scope.get("dsh", config=cfg, runtime_identity="B"),
                    scope.get("dsh", config=cfg, runtime_identity="B"),
                ), timeout=2.0)
                self.assertIs(b1, b2)
                self.assertIsNot(a, b1)
                self.assertTrue(a._closed)
                self.assertEqual(a._r8_close_count, 1)
                self.assertEqual(b1._r8_start_count, 1)
                self.assertEqual(b1._r8_close_count, 0)

    async def test_identity_switch_waiter_cancellation_isolated(self) -> None:
        home = self._tmp("home")
        cfg = {"model_source": "native", "dsh_home": home}
        b_entered = asyncio.Event()
        b_gate = asyncio.Event()

        async def hook(inst):
            if inst._config.get("model_source") == "native":
                b_entered.set()
                await b_gate.wait()

        first = {"done": False}

        async def hook_only_second(inst):
            # 仅对第二个 Runtime（切换到 B）加门控
            if not first["done"]:
                first["done"] = True
                return
            b_entered.set()
            await b_gate.wait()

        with _RealBuiltinDshPatch(start_hook=hook_only_second) as p:
            scope = TaskAgentScope()
            try:
                a = await scope.get("dsh", config=cfg, runtime_identity="A")
                w1 = asyncio.create_task(scope.get("dsh", config=cfg, runtime_identity="B"))
                await asyncio.wait_for(b_entered.wait(), timeout=2.0)
                w2 = asyncio.create_task(scope.get("dsh", config=cfg, runtime_identity="B"))
                ok = await _settle(lambda: scope._initializing.get("dsh") is not None and scope._initializing["dsh"].waiters == 2)
                self.assertTrue(ok)
                w1.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await w1
                b_gate.set()
                b = await asyncio.wait_for(w2, timeout=2.0)
                self.assertIs(scope._agents["dsh"], b)
                self.assertTrue(a._closed)
            finally:
                b_gate.set()
                await asyncio.wait_for(scope.close(), timeout=2.0)

    async def test_identity_switch_racing_scope_close(self) -> None:
        home = self._tmp("home")
        cfg = {"model_source": "native", "dsh_home": home}
        b_entered = asyncio.Event()
        b_gate = asyncio.Event()
        count = {"n": 0}

        async def hook(inst):
            count["n"] += 1
            if count["n"] >= 2:
                b_entered.set()
                await b_gate.wait()

        with _RealBuiltinDshPatch(start_hook=hook) as p:
            scope = TaskAgentScope()
            try:
                a = await scope.get("dsh", config=cfg, runtime_identity="A")
                w = asyncio.create_task(scope.get("dsh", config=cfg, runtime_identity="B"))
                await asyncio.wait_for(b_entered.wait(), timeout=2.0)
                cl = asyncio.create_task(scope.close())
                await asyncio.wait_for(asyncio.gather(w, return_exceptions=True), timeout=2.0)
                await asyncio.wait_for(cl, timeout=2.0)
                b_gate.set()
                await _settle(lambda: all(x._r8_close_count >= 1 for x in p.created))
                self.assertEqual(scope._agents, {})
                self.assertEqual(scope._effective_digests, {})
                self.assertEqual(scope._native_base_fps, {})
            finally:
                b_gate.set()
                await asyncio.wait_for(scope.close(), timeout=2.0)

    async def test_identity_switch_start_failure_leaves_clean_internal_state(self) -> None:
        home = self._tmp("home")
        cfg = {"model_source": "native", "dsh_home": home}
        fail_next = {"on": True}
        first = {"done": False}

        async def hook(inst):
            if not first["done"]:
                first["done"] = True
                return
            if fail_next["on"]:
                raise RuntimeError("switch-start-boom")

        with _RealBuiltinDshPatch(start_hook=hook):
            scope = TaskAgentScope()
            try:
                a = await scope.get("dsh", config=cfg, runtime_identity="A")
                self.assertTrue(scope._effective_digests.get("dsh"))
                with self.assertRaises(RuntimeError):
                    await asyncio.wait_for(scope.get("dsh", config=cfg, runtime_identity="B"), timeout=2.0)
                self.assertEqual(scope._agents, {})
                self.assertNotIn("dsh", scope._config_fps)
                self.assertNotIn("dsh", scope._effective_digests)
                self.assertNotIn("dsh", scope._native_base_fps)
                self.assertTrue(a._closed)
            finally:
                await asyncio.wait_for(scope.close(), timeout=2.0)

    async def test_late_old_native_identity_init_cannot_overwrite_new(self) -> None:
        home = self._tmp("home")
        cfg = {"model_source": "native", "dsh_home": home}
        x_gate = asyncio.Event()
        x_entered = asyncio.Event()
        x_inst: list = []

        first_seen = {"rt": None}

        async def start_hook(inst):
            if first_seen["rt"] is None:
                first_seen["rt"] = inst
                x_inst.append(inst)
                x_entered.set()
                try:
                    await x_gate.wait()
                except asyncio.CancelledError:
                    while not x_gate.is_set():
                        try:
                            await asyncio.wait_for(x_gate.wait(), timeout=2.0)
                        except asyncio.TimeoutError:
                            continue
                        except asyncio.CancelledError:
                            continue

        with _RealBuiltinDshPatch(start_hook=start_hook) as p:
            scope = TaskAgentScope()
            try:
                w1 = asyncio.create_task(scope.get("dsh", config=cfg, runtime_identity="old-X"))
                await asyncio.wait_for(x_entered.wait(), timeout=2.0)
                w1.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(w1, timeout=2.0)
                await _settle(lambda: scope._initializing.get("dsh") is not None and scope._initializing["dsh"].abandoned)
                w2 = asyncio.create_task(scope.get("dsh", config=cfg, runtime_identity="new-Y"))
                y = await asyncio.wait_for(w2, timeout=2.0)
                x_gate.set()
                await _settle(lambda: x_inst[0]._r8_close_count == 1)
                self.assertIs(scope._agents.get("dsh"), y)
                # 同身份 Y 后续请求仍复用 y；身份 X 到来则必须另建新实例（不与迟到 X 混淆）
                y_again = await asyncio.wait_for(scope.get("dsh", config=cfg, runtime_identity="new-Y"), timeout=2.0)
                self.assertIs(y_again, y)
                x_again = await asyncio.wait_for(scope.get("dsh", config=cfg, runtime_identity="old-X"), timeout=2.0)
                self.assertIsNot(x_again, x_inst[0])
                self.assertIsNot(x_again, y)
            finally:
                x_gate.set()
                await asyncio.wait_for(scope.close(), timeout=3.0)

    async def test_different_scopes_native_identities_independent(self) -> None:
        home = self._tmp("home")
        cfg = {"model_source": "native", "dsh_home": home}
        with _RealBuiltinDshPatch():
            s1 = TaskAgentScope()
            s2 = TaskAgentScope()
            try:
                r1 = await s1.get("dsh", config=cfg, runtime_identity="scope-1-A")
                r2 = await s2.get("dsh", config=cfg, runtime_identity="scope-2-B")
                self.assertIsNot(r1, r2)
                await s1.close()
                self.assertTrue(r1._closed)
                self.assertFalse(r2._closed)
                r2_check = await s2.get("dsh", config=cfg, runtime_identity="scope-2-B")
                self.assertIs(r2, r2_check)
            finally:
                await s1.close()
                await asyncio.wait_for(s2.close(), timeout=2.0)


def _run_child_utf8(code: str, *, extra_env: dict | None = None, timeout: int = 60, pass_explicit_utf8: bool = True) -> subprocess.CompletedProcess:
    """统一子进程调用：明确 UTF-8 输出、编码与 replace、None 安全由调用方负责。"""
    env = dict(os.environ)
    if pass_explicit_utf8:
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=env,
    )


def _format_proc_diag(proc: object) -> str:
    rc = getattr(proc, "returncode", None)
    out = (getattr(proc, "stdout", None) or "")[-2000:]
    err = (getattr(proc, "stderr", None) or "")[-2000:]
    return f"exit_code={rc}\nstdout:\n{out}\nstderr:\n{err}"


class WindowsSdkSubprocessEncodingTests(unittest.TestCase):
    def test_r7_sdk_test_uses_explicit_utf8_encoding_in_subprocess_run(self) -> None:
        real_run = subprocess.run
        seen_kwargs: list[dict] = []

        def spy_run(*args, **kwargs):
            seen_kwargs.append(dict(kwargs))
            return real_run(*args, **kwargs)

        with mock.patch.object(r7_tests.subprocess, "run", side_effect=spy_run):
            r7_tests.LockedDshDefaultSnapshotSdkTests(
                "test_locked_sdk_default_change_then_explicit_b_rebuilds"
            ).test_locked_sdk_default_change_then_explicit_b_rebuilds()
        self.assertTrue(seen_kwargs, "未调用 subprocess.run")
        for kw in seen_kwargs:
            self.assertEqual(kw.get("encoding"), "utf-8", f"subprocess.run 未显式指定 encoding='utf-8': {kw}")

    def test_r7_sdk_test_safe_error_report_on_none_streams_and_nonzero(self) -> None:
        case = r7_tests.LockedDshDefaultSnapshotSdkTests(
            "test_locked_sdk_default_change_then_explicit_b_rebuilds"
        )
        # None 流 + 非零退出：必须抛 AssertionError（不能是 TypeError）
        with mock.patch.object(
            r7_tests.subprocess, "run",
            return_value=SimpleNamespace(returncode=7, stdout=None, stderr=None),
        ):
            with self.assertRaises(AssertionError) as ctx:
                case.test_locked_sdk_default_change_then_explicit_b_rebuilds()
            self.assertIn("7", str(ctx.exception))
        # 空流 + 非零退出：同样安全
        with mock.patch.object(
            r7_tests.subprocess, "run",
            return_value=subprocess.CompletedProcess(args=["x"], returncode=3, stdout="", stderr=""),
        ):
            with self.assertRaises(AssertionError):
                case.test_locked_sdk_default_change_then_explicit_b_rebuilds()

    def test_r7_sdk_test_nonzero_with_chinese_diagnostics_preserves_text_and_fails(self) -> None:
        case = r7_tests.LockedDshDefaultSnapshotSdkTests(
            "test_locked_sdk_default_change_then_explicit_b_rebuilds"
        )
        proc = subprocess.CompletedProcess(args=["x"], returncode=5, stdout="部分输出", stderr="子进程真实失败：中文诊断详情")
        with mock.patch.object(r7_tests.subprocess, "run", return_value=proc):
            with self.assertRaises(AssertionError) as ctx:
                case.test_locked_sdk_default_change_then_explicit_b_rebuilds()
        self.assertIn("5", str(ctx.exception))
        self.assertIn("中文诊断详情", str(ctx.exception))

    def test_sdk_test_passes_in_three_windows_env_modes(self) -> None:
        # 1) Windows 默认解码环境（去掉 PYTHONUTF8 与 PYTHONIOENCODING）
        base_env = dict(os.environ)
        base_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        default_env = dict(base_env)
        default_env.pop("PYTHONUTF8", None)
        default_env.pop("PYTHONIOENCODING", None)

        # 先确认子进程确实处于非 UTF-8 模式的默认编码（本机预期 gbk 或系统 ANSI）
        info_proc = subprocess.run(
            [sys.executable, "-B", "-c", "import sys, locale; print(sys.flags.utf8_mode, locale.getpreferredencoding(False))"],
            env=default_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        info = (info_proc.stdout or "").strip()
        self.assertTrue(info.startswith("0 "), f"默认解码环境子进程意外处于 utf8_mode: {info}")

        envs = {
            "windows-default-decoding": default_env,
            "pyioencoding-utf8-only": dict(default_env, PYTHONIOENCODING="utf-8"),
            "pythonutf8-1": dict(default_env, PYTHONUTF8="1"),
        }
        for label, env in envs.items():
            with self.subTest(mode=label):
                proc = subprocess.run(
                    [
                        sys.executable, "-B", "-m", "unittest",
                        "tests.test_native_round7_review.LockedDshDefaultSnapshotSdkTests.test_locked_sdk_default_change_then_explicit_b_rebuilds",
                    ],
                    env=env, cwd=str(Path(__file__).resolve().parents[1]),
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                )
                out = proc.stdout or ""
                err = proc.stderr or ""
                diag = _format_proc_diag(proc)
                self.assertEqual(proc.returncode, 0, diag)
                self.assertIn("Ran 1 test", err + out, diag)
                self.assertIn("OK", err + out, diag)

    def test_utf8_chinese_child_output_and_empty_streams(self) -> None:
        # 子进程直接写 UTF-8 中文字节（模拟真实工具输出 UTF-8 诊断）
        p_ok = _run_child_utf8(
            "import sys; sys.stdout.buffer.write('中文输出诊断✓\\n'.encode('utf-8')); "
            "sys.stderr.buffer.write('中文错误流诊断\\n'.encode('utf-8'))"
        )
        self.assertEqual(p_ok.returncode, 0, _format_proc_diag(p_ok))
        self.assertIn("中文输出诊断✓", p_ok.stdout or "")
        self.assertIn("中文错误流诊断", p_ok.stderr or "")

        p_stdout_empty = _run_child_utf8("pass")
        self.assertEqual((p_stdout_empty.stdout or ""), "")
        self.assertEqual((p_stdout_empty.stderr or ""), "")

        p_stderr_empty = _run_child_utf8("print('only-stdout')")
        self.assertIn("only-stdout", p_stderr_empty.stdout or "")
        self.assertEqual(p_stderr_empty.stderr or "", "")

        # 非零退出 + 中文输出：returncode 必须如实非零，错误格式化安全
        p_fail = _run_child_utf8(
            "import sys; sys.stderr.buffer.write('真实非零失败原因'.encode('utf-8')); sys.exit(4)"
        )
        self.assertEqual(p_fail.returncode, 4)
        self.assertIn("真实非零失败原因", p_fail.stderr or "")
        self.assertIn("exit_code=4", _format_proc_diag(p_fail))

    def test_locked_site_discovery_priority_and_version_filter(self) -> None:
        with tempfile.TemporaryDirectory(prefix=".ah-r8-site-", dir=os.getcwd()) as root:
            root_p = Path(root)
            explicit_site = root_p / "explicit"
            env_site = root_p / "envsite"
            for s in (explicit_site, env_site):
                (s / "deepseek_harness").mkdir(parents=True)
                (s / "deepseek_harness" / "__init__.py").write_text("", encoding="utf-8")
                (s / "deepseek_harness_sdk-0.3.0rc2.dist-info").mkdir()

            # 1) AH_LOCKED_DSH_SITE 优先
            with mock.patch.dict(os.environ, {"AH_LOCKED_DSH_SITE": str(explicit_site)}):
                self.assertEqual(r7_tests._find_locked_dsh_site(), explicit_site)

            # 2) 无显式变量时，支持正常安装到当前环境的锁定版本（mock 当前环境 distribution）
            fake_dist = SimpleNamespace(
                version="0.3.0rc2",
                locate_file=lambda rel: str(env_site / rel),
            )
            empty_home = root_p / "empty-home"
            empty_home.mkdir()
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AH_LOCKED_DSH_SITE", None)
                with mock.patch("pathlib.Path.home", return_value=empty_home):
                    with mock.patch("importlib.metadata.distribution", return_value=fake_dist):
                        got = r7_tests._find_locked_dsh_site()
                        self.assertEqual(got, env_site)

                    # 3) 当前环境版本不匹配（如 0.2.1rc2）时不得误用（隔离了 home，无缓存可回退）
                    bad_dist = SimpleNamespace(
                        version="0.2.1rc2",
                        locate_file=lambda rel: str(env_site / rel),
                    )
                    with mock.patch("importlib.metadata.distribution", return_value=bad_dist):
                        self.assertIsNone(r7_tests._find_locked_dsh_site())


if __name__ == "__main__":
    unittest.main()
