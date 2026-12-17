"""终态策略（0.9.0）—— :class:`ConversationRunner` 与 :class:`StepRunner` 共用的
**唯一终态真相源**。

为什么需要它
-------------------------------------------------------------------
0.8.x 时终态处理分散在三处，各自维护一部分规则，改一处另一处就漏：

- ``events.py``：SDK 原始事件归一化 + strict 校验（以**最后一个**终态为准）；
- ``conversation.py``：首个终态、异常恢复、终态记账；
- ``steps.py``：结果提取 + 成功终态截断。

由此产生过三类真实故障：

1. 底层先发 ``turn.failed`` 又发 ``turn.completed`` 时，StepRunner 把**失败执行
   当成成功返回**（``iter_session_events`` 以最后一个终态为准，不抛异常）。
2. 底层先 ``turn.failed`` 又 ``turn.cancelled`` 时，ConversationRunner 抛出
   ``HarnessCancelledError``，而 Journal 记的是 ``failed``——调用方按异常类型
   判断结果会与 Journal 冲突。
3. ``break`` 退出异步迭代后上游生成器没有显式关闭，清理时机由 GC 决定。

本模块把规则收成一处，两个 Runner 共用：

1. **首个终态生效**：第一个 ``turn.completed / failed / cancelled`` 即定案，
   其后的事件一律拒收（不再外发、不再记账、不再污染结果）。
2. **异常与终态一致**：终态后按限定时间把上游流走完取回原始异常；类型与已
   提交终态一致就**原样抛出**（保留 ``TimeoutError`` /
   ``HarnessIncompleteTurnError`` 等原始分类），冲突则抛「与终态一致的异常」
   并用异常链保留原始诊断信息。
3. **缺失终态**：流结束仍无终态 → :class:`HarnessIncompleteTurnError`。
4. **显式关闭**：退出前显式 ``aclose()`` 上游流，不依赖 GC 时机。

用法
-------------------------------------------------------------------
简单消费方（StepRunner）用 :class:`TerminalStream`::

    async with TerminalStream(source, drain_timeout=5.0) as events:
        async for event in events:
            ...

需要自己控制取数方式（如 ConversationRunner 的可取消取数）用
:class:`TerminalPolicy`::

    policy = TerminalPolicy(drain_timeout=5.0)
    while not policy.settled:
        event = await my_next()
        if not policy.accept(event):
            break
    err = await policy.resolve(stream_iter)
    if err is not None:
        raise err
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator

from .errors import (
    HarnessCancelledError,
    HarnessError,
    HarnessIncompleteTurnError,
    HarnessTurnFailedError,
)
from .events import AgentEvent, EventType

logger = logging.getLogger(__name__)

__all__ = [
    "TERMINAL_EVENT_TYPES",
    "TerminalPolicy",
    "TerminalStream",
    "DEFAULT_DRAIN_TIMEOUT",
]

#: 终态后等待上游抛出原始异常的最长宽限（秒）。
DEFAULT_DRAIN_TIMEOUT = 5.0
DEFAULT_CLOSE_TIMEOUT = 5.0
_MAX_DRAIN_EVENTS = 256

#: 三种终态事件类型。与 ``events._TERMINAL_EVENTS`` 保持一致（有测试防漂移）。
TERMINAL_EVENT_TYPES = frozenset({
    EventType.TURN_COMPLETED,
    EventType.TURN_FAILED,
    EventType.TURN_CANCELLED,
})

_KIND_COMPLETED = "completed"
_KIND_FAILED = "failed"
_KIND_CANCELLED = "cancelled"


def _exception_kind(exc: BaseException) -> str:
    """把异常粗分为「取消类 / 失败类」，用于与已提交终态做一致性比对。"""
    if isinstance(exc, (asyncio.CancelledError, HarnessCancelledError)):
        return _KIND_CANCELLED
    return _KIND_FAILED


class TerminalPolicy:
    """终态策略：首个终态生效 + 事件过滤 + 一致异常 + 显式关闭。

    典型流程::

        policy = TerminalPolicy(drain_timeout=5.0)
        while not policy.settled:
            event = await next_event()
            if not policy.accept(event):
                break          # 终态之后的事件：拒收
            handle(event)
        err = await policy.resolve(stream_iter)
        if err is not None:
            raise err
    """

    def __init__(
        self, *, drain_timeout: float = DEFAULT_DRAIN_TIMEOUT,
        close_timeout: float = DEFAULT_CLOSE_TIMEOUT,
    ) -> None:
        self.drain_timeout = float(drain_timeout)
        self.close_timeout = float(close_timeout)
        self.close_failed = False
        self.terminal: AgentEvent | None = None

    # ---- 状态 ----------------------------------------------------------

    @property
    def settled(self) -> bool:
        """是否已经见到第一个终态。"""
        return self.terminal is not None

    @property
    def kind(self) -> str:
        """已提交终态的类别：``completed`` / ``failed`` / ``cancelled`` / ``""``。"""
        term = self.terminal
        if term is None:
            return ""
        if term.type is EventType.TURN_COMPLETED:
            return _KIND_COMPLETED
        if term.type is EventType.TURN_CANCELLED:
            return _KIND_CANCELLED
        return _KIND_FAILED

    @property
    def succeeded(self) -> bool:
        return self.kind == _KIND_COMPLETED

    # ---- 事件接入 ------------------------------------------------------

    def accept(self, event: AgentEvent) -> bool:
        """是否接受该事件。

        首个终态之前的事件一律接受；第一个终态事件本身也接受（并定案）；
        终态之后的任何事件一律拒收——调用方据此 ``break``，不再外发、不再记账。
        """
        if self.terminal is not None:
            return False
        if event.type in TERMINAL_EVENT_TYPES:
            self.terminal = event
        return True

    # ---- 异常归集 ------------------------------------------------------

    def expected_exception(self) -> HarnessError | None:
        """按已提交终态构造「应当抛出」的异常；成功终态 / 未定案返回 ``None``。"""
        term = self.terminal
        if term is None or term.type is EventType.TURN_COMPLETED:
            return None
        if term.type is EventType.TURN_CANCELLED:
            reason = str(term.data.get("reason") or "cancelled")
            return HarnessCancelledError(f"turn cancelled: {reason}")
        err = str(
            term.data.get("error") or term.data.get("error_type") or "turn failed"
        )
        return HarnessTurnFailedError(
            err, error=err, error_type=str(term.data.get("error_type") or ""),
        )

    async def resolve(self, stream_iter: Any) -> BaseException | None:
        """终态后收尾：drain 取回原始异常 → 按一致性规则给出最终异常 → 显式关闭。

        返回 ``None`` 表示本轮成功（终态是 ``turn.completed``）。

        一致性规则：

        ==================  ==========================  ====================
        已提交终态          上游异常                    处理
        ==================  ==========================  ====================
        failed              TimeoutError / 各类失败     原样抛出（保留分类）
        failed              HarnessCancelledError       抛 failed 异常并 from 链接
        cancelled           HarnessCancelledError       原样抛出
        cancelled           HarnessTurnFailedError 等   抛 cancelled 异常并 from 链接
        ==================  ==========================  ====================

        外部任务取消（``asyncio.CancelledError``）**直接从本方法抛出**，不经过
        返回值——取消不是上游的终态决策，必须尊重取消信号。
        """
        if self.terminal is None:
            await self.close(stream_iter)
            return HarnessIncompleteTurnError(
                "事件流结束但未收到终态事件（turn.completed / turn.failed / "
                "turn.cancelled），按执行中断处理"
            )

        expected = self.expected_exception()
        if expected is None:
            # 成功终态：不再 drain（行为异常的 SDK 可能在 done 后阻塞），
            # 直接显式关闭即可。
            await self.close(stream_iter)
            return None

        upstream: BaseException | None = None
        try:
            upstream = await self._drain(stream_iter)
        finally:
            # 必须放在 finally：外部任务在 drain 期间取消时 _drain 会直接抛
            # CancelledError，若不兜住就会跳过关闭——上游生成器的 finally（释放
            # 锁 / 后台任务 / SDK 资源）只能等 GC，时机不可控。
            await self.close(stream_iter)
        if upstream is None:
            # 上游没有抛（行为异常的 SDK）：按已交付的终态兜底构造。
            return expected
        if _exception_kind(upstream) == self.kind:
            # 类型一致：保留原始异常类型与异常链。
            return upstream
        # 冲突：抛与已提交终态一致的异常，用异常链保留原始诊断信息，
        # 保证调用方按异常类型判断结果时与 Journal / 指标一致。
        expected.__cause__ = upstream
        expected.__suppress_context__ = True
        return expected

    # ---- 上游流收尾 ----------------------------------------------------

    async def _drain(self, stream_iter: Any) -> BaseException | None:
        """把上游流走完（丢弃事件），返回它自己抛出的终态异常。

        超过 ``drain_timeout`` 仍未结束则放弃（返回 ``None``），由调用方按已
        交付的终态兜底——绝不让行为异常的 SDK 把本轮挂死。
        """

        async def _run() -> BaseException | None:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.drain_timeout
            # Immediately ready events can starve the wait_for timer.
            for count in range(_MAX_DRAIN_EVENTS):
                if count and count % 32 == 0:
                    await asyncio.sleep(0)
                if loop.time() >= deadline:
                    logger.warning("终态后等待上游异常超时")
                    return None
                try:
                    await stream_iter.__anext__()
                except StopAsyncIteration:
                    return None
                except asyncio.CancelledError:
                    # 必须放行：wait_for 超时取消 / 外部任务取消都靠它感知，
                    # 吞掉会把「超时」误当成上游抛出的终态异常。
                    raise
                except BaseException as exc:  # noqa: BLE001 - 交给调用方决定
                    return exc

            logger.warning("终态后丢弃事件达到上限 %d", _MAX_DRAIN_EVENTS)
            return None

        try:
            return await asyncio.wait_for(_run(), timeout=self.drain_timeout)
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                "终态后等待上游异常超时（%.1fs），按已交付终态兜底",
                self.drain_timeout,
            )
            return None

    async def close(self, stream_iter: Any) -> None:
        """显式关闭上游异步迭代器（触发其 ``finally`` 收尾）。

        只吞 ``Exception``：取消类 ``BaseException`` 仍向上传播，避免掩盖取消。
        重复关闭是安全的（已耗尽的生成器 ``aclose()`` 是空操作）。
        """
        aclose = getattr(stream_iter, "aclose", None)
        if not callable(aclose):
            return
        try:
            async with asyncio.timeout(self.close_timeout) as deadline:
                await aclose()
            # Some adapters suppress cancellation in their own finally blocks.
            if deadline.expired():
                self.close_failed = True
                logger.warning("关闭上游事件流超时")
        except asyncio.CancelledError:
            self.close_failed = True
            raise
        except TimeoutError:
            self.close_failed = True
            logger.warning("关闭上游事件流超时")
        except Exception:  # noqa: BLE001 - 收尾失败不覆盖主流程
            self.close_failed = True
            logger.warning("关闭上游事件流失败", exc_info=True)


class TerminalStream:
    """:class:`TerminalPolicy` 的即用封装。

    ``async for`` 只产出**首个终态及其之前**的事件；退出上下文时完成
    drain + 一致性异常 + 显式关闭，异常从 ``async with`` 块向外抛::

        async with TerminalStream(source, drain_timeout=5.0) as events:
            async for event in events:
                ...

    需要自己控制取数方式（如可取消取数）的消费方请直接用
    :class:`TerminalPolicy`。
    """

    def __init__(
        self,
        source: Any,
        *,
        drain_timeout: float = DEFAULT_DRAIN_TIMEOUT,
        close_timeout: float = DEFAULT_CLOSE_TIMEOUT,
    ) -> None:
        self._source = source
        self._policy = TerminalPolicy(drain_timeout=drain_timeout, close_timeout=close_timeout)
        self._it: Any = None
        self._exhausted = False

    @property
    def policy(self) -> TerminalPolicy:
        return self._policy

    async def __aenter__(self) -> "TerminalStream":
        self._it = self._source.__aiter__()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        if exc_type is not None:
            # 消费方自己抛了异常，或所在的异步生成器被关闭（GeneratorExit）：
            # 只负责显式关闭，不覆盖原异常，也**不在 GeneratorExit 处理期间再抛
            # 新异常**（那会让生成器报 "ignored GeneratorExit"）。
            await self._policy.close(self._it)
            return False
        if not self._policy.settled and not self._exhausted:
            # 消费方**主动**提前退出（上游并未耗尽）：只负责显式关闭，不抛
            # 「缺失终态」——放弃本轮是消费方的选择，不该被当成契约违反。
            await self._policy.close(self._it)
            return False
        err = await self._policy.resolve(self._it)
        if err is not None:
            raise err
        return False

    def __aiter__(self) -> AsyncIterator[AgentEvent]:
        return self

    async def __anext__(self) -> AgentEvent:
        if self._policy.settled:
            # 首个终态已定案：不再消费上游（drain 交给 __aexit__）。
            raise StopAsyncIteration
        try:
            event = await self._it.__anext__()
        except StopAsyncIteration:
            self._exhausted = True
            raise
        self._policy.accept(event)
        return event
