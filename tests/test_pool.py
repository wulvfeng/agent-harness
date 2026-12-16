"""RuntimePool（0.5.0）测试 —— 多会话并发池语义。"""

from __future__ import annotations

import asyncio
import unittest

from agent_harness.errors import (
    HarnessError,
    HarnessNotStartedError,
    HarnessTimeoutError,
)
from agent_harness.pool import RuntimePool


class FakeManager:
    _seq = 0

    def __init__(self, owner: str, key: str) -> None:
        FakeManager._seq += 1
        self.id = FakeManager._seq
        self.owner = owner
        self.key = key
        self.closed = False
        self.close_calls = 0

    async def close_all(self) -> None:
        self.closed = True
        self.close_calls += 1


class TransportClosedError(Exception):
    """模拟 codex 子进程断流（名称命中崩溃特征）。"""


class SlowCloseManager(FakeManager):
    async def close_all(self) -> None:
        await asyncio.sleep(0.01)
        await super().close_all()


class PoolTests(unittest.IsolatedAsyncioTestCase):
    def make_pool(self, managers: list[FakeManager], **kwargs):
        def factory(owner: str, key: str) -> FakeManager:
            mgr = FakeManager(owner, key)
            managers.append(mgr)
            return mgr

        defaults = dict(max_per_owner=4, max_entries=8, idle_timeout=1800.0)
        defaults.update(kwargs)
        return RuntimePool(factory, **defaults)

    async def test_same_session_serial_different_sessions_parallel(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers)
        entered_a = asyncio.Event()
        release_a = asyncio.Event()
        order: list[tuple[str, int]] = []

        async def holder_a() -> None:
            async with pool.session(owner="u1", key="s1") as lease:
                order.append(("a1-in", lease.manager.id))
                entered_a.set()
                await release_a.wait()
                order.append(("a1-out", lease.manager.id))

        async def waiter_a() -> None:
            await entered_a.wait()
            async with pool.session(owner="u1", key="s1") as lease:
                order.append(("a2-in", lease.manager.id))

        async def other_b() -> None:
            await entered_a.wait()
            async with pool.session(owner="u1", key="s2") as lease:
                order.append(("b-in", lease.manager.id))

        t1 = asyncio.create_task(holder_a())
        t2 = asyncio.create_task(waiter_a())
        t3 = asyncio.create_task(other_b())
        await asyncio.sleep(0.05)

        names = [name for name, _ in order]
        self.assertIn("a1-in", names)
        # 不同会话（即使同 owner）必须能并行进入
        self.assertIn("b-in", names)
        # 同一会话的第二个请求必须等待
        self.assertNotIn("a2-in", names)
        self.assertEqual(len(managers), 2)

        release_a.set()
        await asyncio.gather(t1, t2, t3)
        names = [name for name, _ in order]
        self.assertLess(names.index("a1-out"), names.index("a2-in"))
        # 同一会话复用同一个 manager
        a_ids = [mid for name, mid in order if name in ("a1-in", "a2-in", "a1-out")]
        self.assertEqual(a_ids[0], a_ids[-1])
        self.assertEqual(len(managers), 2)
        self.assertEqual(pool.stats()["busy"], 0)

    async def test_max_per_owner_evicts_idle_lru(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers, max_per_owner=1, max_entries=8)
        async with pool.session(owner="u1", key="s1"):
            pass
        first = managers[0]
        self.assertFalse(first.closed)

        async with pool.session(owner="u1", key="s2"):
            # 超出每 owner 上限：淘汰空闲的 s1（关闭其 runtime）
            self.assertTrue(first.closed)
            self.assertEqual(pool.stats()["entries"], 1)

    async def test_max_per_owner_waits_when_all_busy(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers, max_per_owner=1)
        hold_s1 = asyncio.Event()
        s2_entered = asyncio.Event()

        async def hold1() -> None:
            async with pool.session(owner="u1", key="s1"):
                hold_s1.set()
                await asyncio.sleep(0.08)

        async def run2() -> None:
            async with pool.session(owner="u1", key="s2"):
                s2_entered.set()

        t1 = asyncio.create_task(hold1())
        await hold_s1.wait()
        t2 = asyncio.create_task(run2())
        await asyncio.sleep(0.02)
        self.assertFalse(s2_entered.is_set())
        await asyncio.gather(t1, t2)
        self.assertTrue(s2_entered.is_set())
        # s1 被淘汰并关闭，只剩 s2
        self.assertTrue(managers[0].closed)
        self.assertEqual(pool.stats()["entries"], 1)

    async def test_max_entries_global(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers, max_per_owner=4, max_entries=1)
        async with pool.session(owner="u1", key="s1"):
            pass
        first = managers[0]
        async with pool.session(owner="u2", key="s2"):
            self.assertTrue(first.closed)
            self.assertEqual(pool.stats()["entries"], 1)

    async def test_config_fp_change_rebuilds_and_closes_old(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers)
        async with pool.session(owner="u1", key="s1", config_fp="f1") as lease:
            first = lease.manager
            self.assertFalse(lease.rebuilt)
        async with pool.session(owner="u1", key="s1", config_fp="f1") as lease:
            self.assertIs(lease.manager, first)
            self.assertFalse(lease.rebuilt)
        async with pool.session(owner="u1", key="s1", config_fp="f2") as lease:
            self.assertTrue(lease.rebuilt)
            self.assertIsNot(lease.manager, first)
            self.assertTrue(first.closed)
            second = lease.manager
        # 空 fp = 不参与判定，沿用已有实例
        async with pool.session(owner="u1", key="s1", config_fp="") as lease:
            self.assertIs(lease.manager, second)
            self.assertFalse(lease.rebuilt)

    async def test_idle_release_skips_busy(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers, idle_timeout=0.05)
        hold = asyncio.Event()
        entered = asyncio.Event()

        async def hold_s1() -> None:
            async with pool.session(owner="u1", key="s1"):
                entered.set()
                await hold.wait()

        t = asyncio.create_task(hold_s1())
        await entered.wait()
        async with pool.session(owner="u1", key="s2"):
            pass
        await asyncio.sleep(0.07)
        released = await pool.release_idle()
        self.assertEqual(released, [("u1", "s2")])
        self.assertTrue(managers[1].closed)
        self.assertEqual(pool.stats()["entries"], 1)  # s1 还在跑

        hold.set()
        await t
        await asyncio.sleep(0.07)
        released = await pool.release_idle()
        self.assertEqual(released, [("u1", "s1")])
        self.assertTrue(managers[0].closed)
        self.assertEqual(pool.stats()["entries"], 0)

    async def test_release_idle_empty_and_disabled(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers)
        self.assertEqual(await pool.release_idle(), [])
        pool2 = self.make_pool(managers, idle_timeout=0)
        async with pool2.session(owner="u", key="k"):
            pass
        self.assertEqual(await pool2.release_idle(), [])

    async def test_invalidate_idle_and_busy(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers)
        async with pool.session(owner="u", key="s1"):
            pass
        self.assertEqual(await pool.invalidate("u", "s1"), 1)
        self.assertTrue(managers[0].closed)
        self.assertEqual(pool.stats()["entries"], 0)

        hold = asyncio.Event()
        entered = asyncio.Event()

        async def hold_s2() -> None:
            async with pool.session(owner="u", key="s2"):
                entered.set()
                await hold.wait()

        t = asyncio.create_task(hold_s2())
        await entered.wait()
        busy_mgr = managers[1]
        self.assertEqual(await pool.invalidate("u", "s2"), 1)
        # 正在跑的不能强杀：关闭发生在释放时
        self.assertFalse(busy_mgr.closed)
        hold.set()
        await t
        self.assertTrue(busy_mgr.closed)
        self.assertEqual(pool.stats()["entries"], 0)
        # 再次使用会新建 runtime
        async with pool.session(owner="u", key="s2") as lease:
            self.assertIsNot(lease.manager, busy_mgr)

    async def test_invalidate_owner_all_keys(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers)
        async with pool.session(owner="u1", key="a"):
            pass
        async with pool.session(owner="u1", key="b"):
            pass
        async with pool.session(owner="u2", key="c"):
            pass
        self.assertEqual(await pool.invalidate("u1"), 2)
        self.assertEqual(pool.stats()["entries"], 1)
        self.assertEqual(pool.stats()["owners"], {"u2": 1})

    async def test_exception_releases_without_destroying(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers)
        with self.assertRaises(ValueError):
            async with pool.session(owner="u", key="s"):
                raise ValueError("业务错误")
        self.assertFalse(managers[0].closed)
        self.assertEqual(pool.stats()["busy"], 0)
        async with pool.session(owner="u", key="s") as lease:
            self.assertIs(lease.manager, managers[0])

    async def test_crash_error_invalidates_runtime(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers)
        with self.assertRaises(TransportClosedError):
            async with pool.session(owner="u", key="s"):
                raise TransportClosedError("pipe closed")
        first = managers[0]
        self.assertTrue(first.closed)
        self.assertEqual(pool.stats()["entries"], 0)
        async with pool.session(owner="u", key="s") as lease:
            self.assertIsNot(lease.manager, first)

        # HarnessNotStartedError 同样按崩溃处理
        with self.assertRaises(HarnessNotStartedError):
            async with pool.session(owner="u", key="s"):
                raise HarnessNotStartedError("not started")
        self.assertTrue(managers[-1].closed)

    async def test_health_check(self) -> None:
        managers: list[FakeManager] = []
        healthy = {"ok": True}
        pool = RuntimePool(
            lambda owner, key: (managers.append(FakeManager(owner, key)) or managers[-1]),
            health_check=lambda m: healthy["ok"],
        )
        async with pool.session(owner="u", key="s"):
            first_id = managers[0].id
        healthy["ok"] = False
        async with pool.session(owner="u", key="s") as lease:
            self.assertNotEqual(lease.manager.id, first_id)
            self.assertTrue(managers[0].closed)
            second_id = lease.manager.id

        def boom(_m) -> bool:
            raise RuntimeError("probe failed")

        pool._health_check = boom
        async with pool.session(owner="u", key="s") as lease:
            self.assertNotEqual(lease.manager.id, second_id)

    async def test_close_all_and_closed_pool(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers)
        async with pool.session(owner="u", key="s1"):
            pass
        hold = asyncio.Event()
        entered = asyncio.Event()

        async def hold_s2() -> None:
            async with pool.session(owner="u", key="s2"):
                entered.set()
                await hold.wait()

        t = asyncio.create_task(hold_s2())
        await entered.wait()
        await pool.close_all()
        self.assertTrue(all(m.closed for m in managers))
        self.assertTrue(pool.stats()["closed"])
        hold.set()
        await t  # 释放路径不应崩
        with self.assertRaises(HarnessError):
            async with pool.session(owner="u", key="s3"):
                pass

    async def test_factory_failure_does_not_leak_capacity(self) -> None:
        managers: list[FakeManager] = []
        fail = {"on": False}

        def factory(owner: str, key: str) -> FakeManager:
            if fail["on"]:
                raise RuntimeError("build failed")
            mgr = FakeManager(owner, key)
            managers.append(mgr)
            return mgr

        pool = RuntimePool(factory, max_entries=1, max_per_owner=1)
        async with pool.session(owner="u1", key="s1"):
            pass
        first = managers[0]
        fail["on"] = True
        with self.assertRaises(RuntimeError):
            async with pool.session(owner="u2", key="s2"):
                pass
        self.assertTrue(first.closed)  # 淘汰的空闲槽位已关闭
        self.assertEqual(pool.stats()["entries"], 0)
        fail["on"] = False
        async with pool.session(owner="u2", key="s2") as lease:
            self.assertIs(lease.manager, managers[1])

    async def test_rebuild_factory_failure_cleans_entry(self) -> None:
        managers: list[FakeManager] = []
        fail = {"on": False}

        def factory(owner: str, key: str) -> FakeManager:
            if fail["on"]:
                raise RuntimeError("rebuild failed")
            mgr = FakeManager(owner, key)
            managers.append(mgr)
            return mgr

        pool = RuntimePool(factory)
        async with pool.session(owner="u", key="s", config_fp="f1"):
            pass
        fail["on"] = True
        with self.assertRaises(RuntimeError):
            async with pool.session(owner="u", key="s", config_fp="f2"):
                pass
        self.assertEqual(pool.stats()["entries"], 0)
        self.assertEqual(pool.stats()["busy"], 0)
        fail["on"] = False
        async with pool.session(owner="u", key="s", config_fp="f2") as lease:
            self.assertIs(lease.manager, managers[-1])

    async def test_touch_delays_idle_release_and_stats(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers, idle_timeout=0.05)
        async with pool.session(owner="u", key="s"):
            pass
        await asyncio.sleep(0.03)
        self.assertEqual(pool.touch("u"), 1)
        self.assertEqual(pool.touch("u", "missing"), 0)
        await asyncio.sleep(0.03)
        self.assertEqual(await pool.release_idle(), [])  # 刚被 touch，未超时
        await asyncio.sleep(0.04)
        self.assertEqual(await pool.release_idle(), [("u", "s")])
        stats = pool.stats()
        self.assertEqual(stats["entries"], 0)
        self.assertEqual(stats["max_entries"], 8)
        self.assertEqual(stats["max_per_owner"], 4)

    async def test_constructor_validation(self) -> None:
        with self.assertRaises(TypeError):
            RuntimePool("not-callable")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            RuntimePool(lambda o, k: FakeManager(o, k), max_entries=-1)

    async def test_eviction_uses_slow_close_without_deadlock(self) -> None:
        managers: list[SlowCloseManager] = []

        def factory(owner: str, key: str) -> SlowCloseManager:
            mgr = SlowCloseManager(owner, key)
            managers.append(mgr)
            return mgr

        pool = RuntimePool(factory, max_per_owner=1)
        async with pool.session(owner="u", key="s1"):
            pass
        async with pool.session(owner="u", key="s2") as lease:
            self.assertIs(lease.manager, managers[1])
        self.assertTrue(managers[0].closed)


    async def test_cancel_during_rebuild_does_not_leak_busy_slot(self) -> None:
        """配置变更重建期间取消（关旧 runtime 时被 cancel）不得让槽位永久 busy。"""
        started = asyncio.Event()
        never = asyncio.Event()

        class BlockingCloseManager(FakeManager):
            async def close_all(self) -> None:
                started.set()
                await never.wait()
                await super().close_all()

        managers: list[FakeManager] = []

        def factory(owner: str, key: str) -> FakeManager:
            # 只让首个 manager 关闭时阻塞（模拟重建期关旧基座）；其余正常关闭
            mgr = BlockingCloseManager(owner, key) if not managers else FakeManager(owner, key)
            managers.append(mgr)
            return mgr

        pool = RuntimePool(factory, max_per_owner=4, max_entries=8)
        async with pool.session(owner="u", key="s", config_fp="fp1") as lease:
            self.assertIs(lease.manager, managers[0])

        async def rebuild() -> None:
            async with pool.session(owner="u", key="s", config_fp="fp2"):
                pass

        task = asyncio.create_task(rebuild())
        await asyncio.wait_for(started.wait(), 1.0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        stats = pool.stats()
        self.assertEqual(stats["busy"], 0)
        self.assertEqual(stats["entries"], 0)

        async def reacquire() -> object:
            async with pool.session(owner="u", key="s", config_fp="fp3") as lease:
                return lease.manager

        got = await asyncio.wait_for(reacquire(), 1.0)
        self.assertIsNot(got, managers[0])
        self.assertEqual(pool.stats()["entries"], 1)
        self.assertEqual(pool.stats()["busy"], 0)
        await pool.close_all()

    async def test_acquire_timeout_raises_and_records_metrics(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers)
        hold = asyncio.Event()
        entered = asyncio.Event()

        async def holder() -> None:
            async with pool.session(owner="u", key="s"):
                entered.set()
                await hold.wait()

        task = asyncio.create_task(holder())
        await entered.wait()

        async def wait_with_timeout() -> None:
            async with pool.session(owner="u", key="s", timeout=0.05):
                pass

        waiter = asyncio.create_task(wait_with_timeout())
        await asyncio.sleep(0.01)
        stats_while_waiting = pool.stats()
        self.assertEqual(stats_while_waiting["waiting"], 1)
        with self.assertRaises(HarnessTimeoutError):
            await asyncio.wait_for(waiter, 1.0)
        stats = pool.stats()
        self.assertEqual(stats["metrics"]["acquire_timeouts"], 1)
        self.assertEqual(stats["waiting"], 0)
        self.assertEqual(stats["busy"], 1)

        hold.set()
        await task
        # 超时只是放弃本次等待，不影响槽位与后续请求
        async with pool.session(owner="u", key="s", timeout=1.0) as lease:
            self.assertIs(lease.manager, managers[0])
        self.assertEqual(pool.stats()["metrics"]["acquires"], 2)  # holder + 后续成功
        self.assertGreaterEqual(pool.stats()["metrics"]["avg_acquire_wait_ms"], 0.0)
        await pool.close_all()

    async def test_pool_metrics_track_rebuild_and_evictions(self) -> None:
        managers: list[FakeManager] = []
        pool = self.make_pool(managers, max_per_owner=1, max_entries=8)
        async with pool.session(owner="u", key="s1", config_fp="f1"):
            pass
        async with pool.session(owner="u", key="s1", config_fp="f2") as lease:
            self.assertTrue(lease.rebuilt)
        metrics = pool.stats()["metrics"]
        self.assertEqual(metrics["rebuilds"], 1)
        self.assertEqual(metrics["rebuild_reasons"], {"config_changed": 1})
        self.assertEqual(metrics["factory_calls"], 2)
        self.assertGreaterEqual(metrics["avg_factory_ms"], 0.0)
        self.assertEqual(metrics["acquires"], 2)

        # max_per_owner=1：新会话淘汰空闲的 s1
        async with pool.session(owner="u", key="s2"):
            pass
        metrics = pool.stats()["metrics"]
        self.assertEqual(metrics["evictions"], 1)
        self.assertEqual(pool.stats()["idle"], 1)
        self.assertEqual(metrics["acquire_timeouts"], 0)
        self.assertNotIn("owners", pool.stats(include_owners=False))

        # 空闲回收计数
        pool._idle_timeout = 0.01
        await asyncio.sleep(0.02)
        released = await pool.release_idle()
        self.assertEqual(len(released), 1)
        self.assertEqual(pool.stats()["metrics"]["idle_releases"], 1)
        await pool.close_all()


if __name__ == "__main__":
    unittest.main()
