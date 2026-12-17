"""契约测试工具自测（0.9.1）—— 验证 BackendContract 真能区分合规与违规后端。

不跑真实模型：用一个合规假后端应当全绿，用违规假后端（多终态 / 序号倒退 /
usage 不可解析 / 无 cancel）应当被对应用例抓出来。

⚠️ 契约子类一律在工厂函数里动态创建：模块级的 ``TestCase`` 子类会被 unittest
自动收集并直接跑（此时 ``create_backend`` 未实现 → 全红）。
"""

from __future__ import annotations

import asyncio
import unittest
from typing import Any

from agent_harness import AgentEvent, EventType


def _ev(etype: EventType, sequence: int, **data: Any) -> AgentEvent:
    return AgentEvent(
        type=etype, backend="fake", sequence=sequence, turn_id="t1", data=data,
    )


class _CompliantSession:
    """合规会话：单终态、序号递增、usage 可解析、有 cancel。"""

    thread_id = "th-contract"
    last_record = None

    def __init__(self) -> None:
        self.closed = False
        self.stream_closed = False
        self.cancel_calls: list[str] = []

    def _events(self) -> list[AgentEvent]:
        return [
            _ev(EventType.TURN_STARTED, 1),
            _ev(EventType.TEXT_DELTA, 2, text="pong"),
            _ev(EventType.TOOL_COMPLETED, 3, kind="command", title="ls", ok=True),
            _ev(EventType.USAGE_UPDATED, 4, usage={"total_tokens": 3}),
            _ev(
                EventType.TURN_COMPLETED, 5, text="pong", status="completed",
                usage={"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
            ),
        ]

    async def __aenter__(self) -> "_CompliantSession":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.closed = True

    async def stream_events(self, prompt: str, **kwargs: Any):
        try:
            for ev in self._events():
                yield ev
        finally:
            self.stream_closed = True

    async def ask(self, prompt: str, **kwargs: Any) -> Any:
        return {"text": "pong"}

    async def cancel(self, reason: str = "user") -> None:
        self.cancel_calls.append(reason)


class _CompliantRuntime:
    def __init__(self, session: _CompliantSession) -> None:
        self._session = session
        self.started = False
        self.closed = False

    async def start(self) -> None:
        self.started = True

    async def close(self) -> None:
        self.closed = True

    def session(self, **kwargs: Any) -> _CompliantSession:
        return self._session


# ---- 违规会话 -----------------------------------------------------------


class _MultiTerminalSession(_CompliantSession):
    async def stream_events(self, prompt: str, **kwargs: Any):
        try:
            yield _ev(EventType.TURN_COMPLETED, 1, text="a", status="completed")
            yield _ev(EventType.TURN_FAILED, 2, error="boom")
        finally:
            self.stream_closed = True


class _RegressedSequenceSession(_CompliantSession):
    async def stream_events(self, prompt: str, **kwargs: Any):
        try:
            yield _ev(EventType.TEXT_DELTA, 5, text="a")
            yield _ev(EventType.TEXT_DELTA, 2, text="b")
            yield _ev(EventType.TURN_COMPLETED, 3, text="ab", status="completed")
        finally:
            self.stream_closed = True


class _BadUsageSession(_CompliantSession):
    async def stream_events(self, prompt: str, **kwargs: Any):
        try:
            yield _ev(
                EventType.TURN_COMPLETED, 1, text="a", status="completed",
                usage={"total_tokens": "不是数字"},
            )
        finally:
            self.stream_closed = True


class _NoCancelSession(_CompliantSession):
    cancel = None  # type: ignore[assignment] - 故意不实现 cancel

    async def stream_events(self, prompt: str, **kwargs: Any):
        try:
            for ev in self._events():
                yield ev
        finally:
            self.stream_closed = True


class _BlockingAfterTerminalSession(_CompliantSession):
    """终态后阻塞：契约测试必须**快速失败**而不是挂死。"""

    async def stream_events(self, prompt: str, **kwargs: Any):
        try:
            yield _ev(EventType.TURN_COMPLETED, 1, text="a", status="completed")
            await asyncio.sleep(3600)
        finally:
            self.stream_closed = True


# ---- 动态构造契约子类 ---------------------------------------------------


def _make_contract(session_cls: type, *, name: str, **attrs: Any) -> type:
    """动态造一个 BackendContract 子类（避免模块级被自动收集）。"""
    from agent_harness.testing import BackendContract

    def create_backend(self: Any) -> Any:
        return _CompliantRuntime(session_cls())

    return type(
        name, (BackendContract,),
        {"backend_name": name, "create_backend": create_backend, **attrs},
    )


def _run(case: type) -> unittest.TestResult:
    suite = unittest.TestLoader().loadTestsFromTestCase(case)
    result = unittest.TestResult()
    suite.run(result)
    return result


def _problems(result: unittest.TestResult) -> list[str]:
    """用例名 + 完整失败原因（只匹配用例名会掩盖「因别的原因失败」的假绿灯）。"""
    return [f"{t}\n{tb}" for t, tb in result.failures + result.errors]


class BackendContractSelfTests(unittest.TestCase):

    def test_no_first_event_respects_timeout_in_all_policy_tests(self) -> None:
        class Silent(_CompliantSession):
            async def stream_events(self, *args, **kwargs):
                await asyncio.sleep(1)
                yield _ev(EventType.TURN_COMPLETED, 1, text="late")

        case = _make_contract(Silent, name="silent", raw_stream_timeout=0.03)
        for method in (
            "test_terminal_policy_stops_at_first_terminal",
            "test_early_exit_closes_upstream",
            "test_usage_is_parseable",
            "test_tool_events_are_well_formed",
        ):
            with self.subTest(method=method):
                result = unittest.TestResult()
                case(method).run(result)
                self.assertEqual(len(result.failures), 1, _problems(result))
                self.assertIn("未结束", result.failures[0][1])

    def test_contract_bounds_ask_and_cleanup(self) -> None:
        class Slow(_CompliantSession):
            async def ask(self, *args, **kwargs):
                await asyncio.sleep(1)

            async def __aexit__(self, *args):
                await asyncio.sleep(1)

        case = _make_contract(Slow, name="slow", raw_stream_timeout=0.03, check_ask=True)
        result = unittest.TestResult()
        case("test_ask_returns_result").run(result)
        failures = " ".join(_problems(result))
        self.assertIn("调用 ask超过", failures)
        self.assertIn("退出会话超过", failures)

    """验证契约工具本身：合规后端全绿，违规后端被对应用例抓出。"""

    def test_compliant_backend_passes_all(self) -> None:
        case = _make_contract(
            _CompliantSession, name="compliant", check_ask=True,
        )
        result = _run(case)
        self.assertEqual(
            _problems(result), [], f"合规后端不应有失败: {_problems(result)}",
        )
        self.assertGreater(result.testsRun, 0)

    def test_multi_terminal_is_caught(self) -> None:
        result = _run(_make_contract(_MultiTerminalSession, name="multi-terminal"))
        self.assertTrue(
            any("at_most_one_terminal" in p for p in _problems(result)),
            f"多终态必须被抓出: {_problems(result)}",
        )

    def test_regressed_sequence_is_caught(self) -> None:
        result = _run(_make_contract(_RegressedSequenceSession, name="regressed"))
        self.assertTrue(
            any("follow_protocol" in p for p in _problems(result)),
            f"序号倒退必须被抓出: {_problems(result)}",
        )

    def test_unparseable_usage_is_caught(self) -> None:
        result = _run(_make_contract(_BadUsageSession, name="bad-usage"))
        self.assertTrue(
            any("usage_is_parseable" in p for p in _problems(result)),
            f"usage 不可解析必须被抓出: {_problems(result)}",
        )

    def test_missing_cancel_is_caught(self) -> None:
        result = _run(_make_contract(_NoCancelSession, name="no-cancel"))
        self.assertTrue(
            any("cancel_is_available" in p for p in _problems(result)),
            f"缺少 cancel 必须被抓出: {_problems(result)}",
        )

    def test_blocking_after_terminal_fails_fast(self) -> None:
        """终态后阻塞的后端：契约用例必须快速失败，绝不能把测试挂死。"""
        import time

        case = _make_contract(
            _BlockingAfterTerminalSession, name="blocking", raw_stream_timeout=0.3,
        )
        started = time.monotonic()
        result = _run(case)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 10.0, f"契约测试挂住了（耗时 {elapsed:.1f}s）")
        problems = _problems(result)
        # 必须是因为「超时未结束」失败，而不是别的原因为真
        self.assertTrue(
            any("未结束" in p for p in problems),
            f"终态后阻塞必须以超时原因被抓出: {problems}",
        )
        self.assertTrue(
            any("at_most_one_terminal" in p for p in problems),
            f"应由直读原始流的用例抓出: {problems}",
        )

    def test_early_exit_close_is_enforced(self) -> None:
        """提前退出必须显式关闭上游（契约用例断言 ag_frame 为 None）。"""
        result = _run(_make_contract(_CompliantSession, name="close-check"))
        self.assertEqual(
            [p for p in _problems(result) if "early_exit" in p], [],
            f"合规后端的提前退出用例不应失败: {_problems(result)}",
        )

    def test_create_backend_must_be_implemented(self) -> None:
        from agent_harness.testing import BackendContract

        class Incomplete(BackendContract):
            pass

        with self.assertRaises(NotImplementedError):
            Incomplete("test_runtime_starts_and_closes").create_backend()


if __name__ == "__main__":
    unittest.main()
