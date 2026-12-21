"""第三方后端契约测试工具（0.9.1）。

为什么需要它
-------------------------------------------------------------------
本包在元数据上支持第三方后端扩展（``HarnessRegistry`` / ``HarnessSpec``），
但「接入一个自己的 Agent SDK」到底要满足哪些行为，此前只能靠读源码 + 抄
内置基座的测试。行为漂移往往要到线上才暴露（例如终态发两条、事件流没关、
usage 解析不出来）。

:class:`BackendContract` 把这些隐含要求变成可执行断言：第三方只需实现
``create_backend()``，继承后跑一遍 unittest 即可自验。

用法::

    from agent_harness.testing import BackendContract

    class TestMyBackend(BackendContract):
        backend_name = "my-backend"

        def create_backend(self):
            return MyRuntime()

    # python -m unittest test_my_backend.py

覆盖范围
-------------------------------------------------------------------
- 运行时：正常启动与关闭、会话是异步上下文管理器。
- 事件协议：每条事件是 :class:`AgentEvent`、类型合法、序号递增。
- 终态：至多一个终态事件；缺失终态必须被 strict 契约拒绝；
  :class:`TerminalPolicy` 在首个终态处停止。
- 资源：消费方提前退出后上游流被显式关闭。
- 用量：``usage`` 可被 :func:`normalize_usage` 解析成扁平整数 dict。
- 工具：工具事件结构合法（无工具事件时自动跳过）。
- 取消：``cancel()`` 存在且调用不抛（本包不校验取消后的续用语义，
  各基座降级方式不同）。
- 1.4 opt-in：原生 ``stream_events`` 通道（require_native_event_stream=True）
  与能力声明一致性（expected_capabilities）—— 默认关闭，老第三方零影响。
"""

from __future__ import annotations

import asyncio
import inspect
import unittest
from typing import Any

from .events import (
    AgentEvent,
    EventType,
    iter_session_events,
    normalize_usage,
)
from .terminal import TERMINAL_EVENT_TYPES, TerminalStream

__all__ = ["BackendContract"]

#: 已知 token 字段（用于判断「原始 usage 里有字段却解析不出来」）。
_TOKEN_KEYS = (
    "input_tokens", "output_tokens", "total_tokens",
    "cached_input_tokens", "model_context_window",
)


class BackendContract(unittest.IsolatedAsyncioTestCase):
    """第三方后端契约测试基类。

    子类必须实现 :meth:`create_backend`；其余属性按需覆盖。

    Attributes:
        backend_name: 写入事件的 ``backend`` 字段（同时用于日志）。
        prompt: 契约测试用的提示词。**要求后端能对它正常完成一轮**，
            不需要特定输出内容——契约只校验协议，不校验模型输出。
        session_kwargs: 传给 ``backend.session(**session_kwargs)`` 的参数。
        raw_stream_timeout: 各阶段调用与事件流读取的超时（秒）。终态后阻塞的后端会让
            契约测试**快速失败**而不是挂死。
        check_ask: 是否额外校验 ``AgentSession.ask()``（会多一次真实调用，
            默认关闭）。
        check_cancel: 是否校验 ``cancel()`` 存在且可调用（默认开启）。
    """

    backend_name: str = "custom"
    prompt: str = "Reply with exactly one word: pong"
    session_kwargs: dict[str, Any] = {}
    raw_stream_timeout: float = 30.0
    check_ask: bool = False
    check_cancel: bool = True
    # 1.4：后端声明的能力（按能力测试；None = 不校验能力声明）。
    # 子类可设为 HarnessCapabilities 实例，契约会校验 MCP 承载位置声明与
    # placement_supported 一致、以及未声明能力保守默认。
    expected_capabilities: Any = None
    # 1.4：是否要求原生 stream_events 通道。新后端（ACP/LLM）必须暴露；
    # 老第三方只实现旧 stream() 时可设 False（契约仍走归一化，不算放宽）。
    require_native_event_stream: bool = False

    # ---- 子类实现 ------------------------------------------------------

    def create_backend(self) -> Any:
        """返回一个新的运行时实例（需满足 ``AgentRuntime`` 协议）。"""
        raise NotImplementedError("子类必须实现 create_backend()")

    # ---- 夹具 ----------------------------------------------------------

    async def _open_session(self) -> Any:
        backend = self.create_backend()
        await self._with_raw_timeout(backend.start(), "启动基座")
        self.addAsyncCleanup(self._close_backend, backend)
        return await self._enter_session(backend)

    async def _enter_session(self, backend: Any) -> Any:
        chat = backend.session(**self.session_kwargs)
        entered = await self._with_raw_timeout(chat.__aenter__(), "进入会话")
        self.addAsyncCleanup(self._exit_session, chat)
        return entered if entered is not None else chat

    async def _close_backend(self, backend: Any) -> None:
        await self._with_raw_timeout(backend.close(), "关闭基座")

    async def _exit_session(self, chat: Any) -> None:
        await self._with_raw_timeout(chat.__aexit__(None, None, None), "退出会话")

    def _raw_stream(self, chat: Any) -> Any:
        """取后端的原始事件流（优先 ``stream_events``，否则归一化旧 ``stream``）。"""
        method = getattr(chat, "stream_events", None)
        if callable(method):
            return method(self.prompt)
        return iter_session_events(chat, self.prompt, backend=self.backend_name)

    async def _with_raw_timeout(self, coro: Any, what: str) -> Any:
        deadline = asyncio.timeout(self.raw_stream_timeout)
        try:
            async with deadline:
                result = await coro
        except TimeoutError:
            if not deadline.expired():
                raise
        if deadline.expired():
            self.fail(f"{what}超过 {self.raw_stream_timeout}s 未结束")
        return result

    # ---- 运行时 --------------------------------------------------------

    async def test_runtime_starts_and_closes(self) -> None:
        backend = self.create_backend()
        await self._with_raw_timeout(backend.start(), "启动基座")
        await self._close_backend(backend)

    async def test_session_is_async_context_manager(self) -> None:
        chat = await self._open_session()
        self.assertTrue(
            isinstance(getattr(chat, "thread_id", ""), str),
            "AgentSession.thread_id 必须是 str（可为空串）",
        )

    # ---- 事件协议 ------------------------------------------------------

    async def test_events_follow_protocol(self) -> None:
        """每条事件是 AgentEvent、类型合法、序号为正且递增。"""
        chat = await self._open_session()
        last_seq = 0
        count = 0

        async def _read() -> None:
            nonlocal last_seq, count
            async for ev in self._raw_stream(chat):
                count += 1
                self.assertIsInstance(ev, AgentEvent, "事件必须是 AgentEvent")
                self.assertIsInstance(
                    ev.type, EventType, f"事件类型非法: {ev.type!r}",
                )
                self.assertIsInstance(ev.sequence, int, "sequence 必须是 int")
                if ev.sequence > 0:
                    self.assertGreater(
                        ev.sequence, last_seq,
                        f"sequence 必须递增: {last_seq} -> {ev.sequence}",
                    )
                    last_seq = ev.sequence
                self.assertIsInstance(ev.data, dict, "data 必须是 dict")

        await self._with_raw_timeout(_read(), "读取原始事件流")
        self.assertGreater(count, 0, "事件流不能为空")

    async def test_at_most_one_terminal_event(self) -> None:
        """原始流至多一个终态事件——多终态会让「首个终态生效」之外的语义歧义。"""
        chat = await self._open_session()
        terminals: list[EventType] = []

        async def _read() -> None:
            async for ev in self._raw_stream(chat):
                if ev.type in TERMINAL_EVENT_TYPES:
                    terminals.append(ev.type)

        await self._with_raw_timeout(_read(), "读取原始事件流")
        self.assertLessEqual(
            len(terminals), 1,
            f"原始流出现了多个终态事件: {[t.value for t in terminals]}",
        )

    async def test_strict_contract_rejects_missing_terminal(self) -> None:
        """strict 契约下：要么正常完成，要么抛 HarnessError，不能静默无终态。"""
        chat = await self._open_session()
        seen_terminal = False

        async def _read() -> None:
            nonlocal seen_terminal
            async for ev in iter_session_events(
                chat, self.prompt, backend=self.backend_name, strict=True,
            ):
                if ev.type in TERMINAL_EVENT_TYPES:
                    seen_terminal = True

        try:
            await self._with_raw_timeout(_read(), "strict 契约读取事件流")
        except AssertionError:
            raise  # 超时等断言失败直接上抛，不被下面的分支吞掉
        except Exception as exc:  # noqa: BLE001 - 契约允许抛 HarnessError 子类
            self.assertTrue(
                seen_terminal or type(exc).__name__.startswith("Harness"),
                f"未产出终态却抛了非 Harness 异常: {type(exc).__name__}: {exc}",
            )
            return
        self.assertTrue(seen_terminal, "strict 契约下流结束必须有终态事件")

    async def test_terminal_policy_stops_at_first_terminal(self) -> None:
        """经 TerminalStream 消费：只产出首个终态及其之前的事件，且显式关闭上游。"""
        chat = await self._open_session()
        stream = self._raw_stream(chat)
        seen: list[AgentEvent] = []

        async def _read() -> None:
            async with TerminalStream(stream, drain_timeout=1.0) as events:
                async for ev in events:
                    seen.append(ev)

        await self._with_raw_timeout(_read(), "读取终态策略事件流")
        self.assertGreater(len(seen), 0, "事件流不能为空")
        terminals = [e for e in seen if e.type in TERMINAL_EVENT_TYPES]
        self.assertLessEqual(len(terminals), 1, "策略只应交付首个终态")
        if terminals:
            self.assertIs(seen[-1], terminals[0], "首个终态之后不得再有事件")

    # ---- 1.4：原生事件通道 / 能力声明（按能力 opt-in）------------------

    async def test_native_event_stream_channel(self) -> None:
        """新后端必须暴露原生 stream_events()（否则 Runner 会误走 legacy 归一化）。

        默认关闭（require_native_event_stream=False），老第三方只实现 stream()
        仍合规；ACP/LLM 等新后端在子类里开启。
        """
        if not self.require_native_event_stream:
            self.skipTest("require_native_event_stream=False")
        chat = await self._open_session()
        method = getattr(chat, "stream_events", None)
        self.assertTrue(
            callable(method),
            "后端必须暴露 stream_events() 原生事件通道，"
            "否则 ConversationRunner/StepRunner 会把 AgentEvent 当 legacy chunk 归一化",
        )

    async def test_capabilities_declaration_is_consistent(self) -> None:
        """能力声明与凭据承载判定一致（按能力 opt-in，不放宽旧契约）。"""
        if self.expected_capabilities is None:
            self.skipTest("expected_capabilities 未设置")
        from .mcp import placement_supported

        cap = self.expected_capabilities
        for loc in ("header", "query", "env"):
            declared = cap.supports_mcp_carrier(loc)
            actual = placement_supported(
                self.backend_name, loc, capabilities=cap,
            )
            # 内置 codex/dsh 用硬编码矩阵；扩展后端用声明，二者应一致
            self.assertEqual(
                actual, declared,
                f"backend={self.backend_name} location={loc}: "
                f"placement_supported={actual} 但能力声明={declared}",
            )

    # ---- 资源 ----------------------------------------------------------

    async def test_early_exit_closes_upstream(self) -> None:
        """消费方提前退出后，上游流必须被**显式**关闭（不依赖 GC 时机）。"""
        chat = await self._open_session()
        stream = self._raw_stream(chat)

        async def _read() -> None:
            async with TerminalStream(stream, drain_timeout=1.0) as events:
                async for _event in events:
                    break

        await self._with_raw_timeout(_read(), "读取终态策略事件流")
        # 异步生成器被 aclose() 后 ag_frame 变 None；未被关闭则仍持有栈帧。
        if inspect.isasyncgen(stream):
            self.assertIsNone(
                getattr(stream, "ag_frame", None),
                "上游生成器未被显式关闭（清理时机将取决于 GC）",
            )

    # ---- 用量 / 工具 ---------------------------------------------------

    async def test_usage_is_parseable(self) -> None:
        """成功终态的 usage 必须能被 normalize_usage 解析成扁平正整数 dict。"""
        chat = await self._open_session()
        usage_raw: Any = None

        async def _read() -> None:
            nonlocal usage_raw
            async with TerminalStream(
                self._raw_stream(chat), drain_timeout=1.0,
            ) as events:
                async for ev in events:
                    if ev.type is EventType.TURN_COMPLETED:
                        usage_raw = ev.data.get("usage")

        await self._with_raw_timeout(_read(), "读取终态策略事件流")
        if usage_raw is None:
            self.skipTest("本轮未产出 usage（部分基座不提供）")
        flat = normalize_usage(usage_raw)
        self.assertIsInstance(flat, dict)
        for key, value in flat.items():
            self.assertIsInstance(key, str)
            self.assertIsInstance(value, int, f"usage 字段 {key} 必须是 int")
            self.assertGreater(value, 0, f"usage 字段 {key} 不应为 0")
        # 原始 usage 里出现了已知 token 字段，就必须能解析出至少一个——
        # 否则说明字段名或类型不对（例如值是字符串）。
        if isinstance(usage_raw, dict):
            present = [k for k in _TOKEN_KEYS if k in usage_raw]
            if present:
                self.assertTrue(
                    flat,
                    f"usage 含 {present} 但 normalize_usage 解析不出任何字段"
                    f"（检查字段类型是否为 int）",
                )

    async def test_tool_events_are_well_formed(self) -> None:
        """工具事件结构合法（无工具事件时自动跳过）。"""
        chat = await self._open_session()
        tool_events: list[AgentEvent] = []

        async def _read() -> None:
            async with TerminalStream(
                self._raw_stream(chat), drain_timeout=1.0,
            ) as events:
                async for ev in events:
                    if ev.type in (EventType.TOOL_COMPLETED, EventType.TOOL_FAILED):
                        tool_events.append(ev)

        await self._with_raw_timeout(_read(), "读取终态策略事件流")
        if not tool_events:
            self.skipTest("本轮未产出工具事件")
        for ev in tool_events:
            self.assertIsInstance(ev.data, dict)
            if ev.type is EventType.TOOL_FAILED:
                self.assertIs(
                    ev.data.get("ok"), False,
                    "tool.failed 事件的 data.ok 必须是 False",
                )

    # ---- 取消 / ask ----------------------------------------------------

    async def test_cancel_is_available(self) -> None:
        """``cancel()`` 存在且调用不抛（取消后的续用语义各基座不同，不在此校验）。"""
        if not self.check_cancel:
            self.skipTest("check_cancel=False")
        chat = await self._open_session()
        cancel = getattr(chat, "cancel", None)
        self.assertTrue(
            callable(cancel),
            "AgentSession 必须实现 cancel(reason=...)（可用 hasattr 兜底）",
        )
        await self._with_raw_timeout(cancel(reason="contract-test"), "取消轮次")

    async def test_ask_returns_result(self) -> None:
        """``ask()`` 可用（默认关闭：会多一次真实调用）。"""
        if not self.check_ask:
            self.skipTest("check_ask=False")
        chat = await self._open_session()
        ask = getattr(chat, "ask", None)
        self.assertTrue(callable(ask), "AgentSession 必须实现 ask()")
        result = await self._with_raw_timeout(ask(self.prompt), "调用 ask")
        self.assertIsNotNone(result, "ask() 不应返回 None")
