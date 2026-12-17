"""ConversationRunner（0.7.0）—— 对话轮次的统一编排（本地 / 远程共用）。

为什么需要它
-------------------------------------------------------------------
0.6.x 时本地聊天（Django）与容器聊天（executor_server）各自复制了一遍同样的
生命周期：取池租约 → resume_detailed → 注入上下文（历史回放 / 滚动摘要）→
技能注入与收敛 → 流式事件 → 终态检查 → checkpoint → done 顺序。任何一处
策略调整都要改两个文件，且两边容易漂移（例如历史回放识别曾靠中文字符串匹配）。

本模块把这段编排收进包内，业务层只做「参数来源 + 传输」：

    runner = ConversationRunner(pool, handoff_chars=4000)
    async for ev in runner.stream(
        owner=user_id, key=session_key, backend="codex",
        config=endpoint_cfg, cwd=workspace, model=model, sandbox=sandbox,
        request=TurnRequest(prompt=prompt, history=replay, skills=roots),
    ):
        ...  # ev 是统一 AgentEvent；wire 格式由业务层按前端协议转

关键保证
-------------------------------------------------------------------
- **结构化输入**：``prompt`` 是用户原文，``history`` 是独立参数；包内自己拼
  提示词，不再依赖「用户提示词里是否含某段中文标记」来猜有没有回放。
- **done 顺序**：checkpoint 成功后才发 ``session.checkpointed``，最后才发
  ``turn.completed``（业务层据此再发前端 ``done``）—— 生成完成 ≠ 会话已保存。
- **终态严格**：底层 ``iter_session_events(strict=True)``；失败 / 取消 / 缺失终态
  都会抛异常，不会进入 checkpoint。
- **技能收敛**：每轮无条件 ``apply_skills``（空列表也调，清残留）+ 逐轮
  ``enforce_skill_selection``；失败只告警不中断。
- **上下文交接**：新建会话（换基座 / 换模型 / home 丢失）时，按
  「结构化任务上下文 → 历史回放 / 滚动摘要」顺序注入；续接时只用原生上下文
  （历史回放不重复注入，但仍在结果里确认已处理，供主机清除快照）。
- **可观测**：``stats()`` 汇总池指标与对话指标（恢复成功率、首 token 耗时、
  上下文交接次数、checkpoint 失败率、取消次数等）。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, AsyncIterator

from .config import config_fingerprint
from .errors import (
    DuplicateTurnError,
    HarnessCancelledError,
    HarnessIncompleteTurnError,
    HarnessTurnFailedError,
)
from .events import AgentEvent, EventType, iter_session_events
from .handoff import TaskContext, append_turn
from .journal import TurnJournal
from .pool import RuntimePool

logger = logging.getLogger(__name__)

__all__ = [
    "ConversationMetrics",
    "ConversationRunner",
    "DuplicateTurnError",
    "ExecutionPhase",
    "TurnRequest",
    "SUMMARY_PREFIX",
    "SUMMARY_SUFFIX",
]

SUMMARY_PREFIX = (
    "【上一会话的上下文摘要（会话已切换到新基座或原生上下文已丢失，"
    "请据此继续；回复不要重复这些内容）】\n"
)
SUMMARY_SUFFIX = "\n【上下文摘要结束，下面是用户的新消息】"


class ExecutionPhase(str, Enum):
    """轮次执行阶段（0.8.4）。

    写进失败 / 取消终态事件的 ``data["phase"]``，让消费方能区分
    「模型本身执行失败」与「模型已生成完但状态保存失败」等不同阶段的问题。
    """

    ACQUIRE = "acquire"
    STARTUP = "startup"
    RESUME = "resume"
    SKILLS = "skills"
    STREAMING = "streaming"
    CHECKPOINT = "checkpoint"
    CLEANUP = "cleanup"


class _UserCancelled(Exception):
    """内部信号：``ConversationRunner.cancel(turn_id)`` 要求中止当前轮。"""


#: 终态事件交付后，把上游流走完以取回原始异常的最长宽限（秒）。
#: 正常上游在终态后立刻抛异常；行为异常的 SDK 若在终态后阻塞，超时后按已交付
#: 的终态事件兜底构造异常，绝不让本轮无限期挂住。
TERMINAL_DRAIN_GRACE = 5.0


async def _drain_stream(
    stream_iter: Any, *, grace: float = TERMINAL_DRAIN_GRACE,
) -> BaseException | None:
    """把上游事件流走完（丢弃事件），返回它自己抛出的终态异常。

    终态事件已由 Runner 记录并交付，这里**不再接受**任何增量 / 工具 / 重复
    终态事件，只为取回上游的原始异常——保留它的类型与异常链，避免调用方
    想 ``except TimeoutError`` / ``except HarnessIncompleteTurnError`` 时拿到
    一个被统一重构成 ``HarnessTurnFailedError`` 的壳。

    超过 ``grace`` 仍未结束则放弃（返回 ``None``），由调用方按已交付的终态
    事件兜底构造异常；上游流随后由 ``finally`` 统一关闭。
    """
    async def _run() -> BaseException | None:
        while True:
            try:
                await stream_iter.__anext__()
            except StopAsyncIteration:
                return None
            except asyncio.CancelledError:
                # 必须放行：wait_for 超时取消 / 外部任务取消都靠它感知，
                # 吞掉会把「超时」误当成上游抛出的终态异常。
                raise
            except BaseException as exc:  # noqa: BLE001 - 交给调用方决定如何抛出
                return exc

    try:
        return await asyncio.wait_for(_run(), timeout=grace)
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning("终态后等待上游异常超时（%.1fs），按已交付终态兜底", grace)
        return None


async def _next_cancellable(stream_iter: Any, cancel_event: asyncio.Event) -> Any:
    """取下一事件，同时监听取消信号；取消优先并抛 ``_UserCancelled``。"""
    next_task = asyncio.ensure_future(stream_iter.__anext__())
    cancel_task = asyncio.ensure_future(cancel_event.wait())
    try:
        done, _pending = await asyncio.wait(
            {next_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED,
        )
    except BaseException:
        next_task.cancel()
        cancel_task.cancel()
        await asyncio.gather(next_task, cancel_task, return_exceptions=True)
        raise
    if cancel_event.is_set() and cancel_task in done:
        next_task.cancel()
        try:
            await next_task
        except BaseException:  # noqa: BLE001 - 丢弃被取消任务的任何结果
            pass
        raise _UserCancelled()
    cancel_task.cancel()
    try:
        await cancel_task
    except BaseException:  # noqa: BLE001
        pass
    return next_task.result()


@dataclass
class TurnRequest:
    """一轮对话的结构化输入（业务层只组装字段，不拼提示词）。"""

    prompt: str
    # 历史回放（换基座 / 换模型 / 压缩换线程时由业务层准备的历史正文）。
    # 与 prompt 分离传入：用户原文保持原样，不需要靠标记字符串反解析。
    history: str = ""
    skills: tuple[str, ...] = ()
    timeout: float | None = None
    # 结构化任务上下文（可选）：合并后随 checkpoint 持久化；新建会话时注入。
    task_context: TaskContext | dict[str, Any] | None = None
    # 轮次 ID（0.8.0）：由调用方（网页/任务系统）生成并贯穿全链路，用于
    # 主动取消与事件回放；留空时 runner 自动生成一个仅本进程可见的 ID。
    turn_id: str = ""


@dataclass
class ConversationMetrics:
    """对话编排的可观测计数（进程内累计；``snapshot()`` 返回展示用快照）。"""

    turns_started: int = 0
    turns_completed: int = 0
    turns_failed: int = 0
    turns_cancelled: int = 0
    turns_interrupted: int = 0
    resumed: int = 0
    fresh: int = 0
    handoff_injected: int = 0
    history_injected: int = 0
    task_context_injected: int = 0
    checkpoint_failures: int = 0
    skill_apply_failures: int = 0
    resume_reasons: dict[str, int] = field(default_factory=dict)
    first_token_samples: int = 0
    first_token_ms_total: float = 0.0
    first_token_ms_max: float = 0.0
    turn_ms_total: float = 0.0
    turn_ms_max: float = 0.0

    def snapshot(self) -> dict[str, Any]:
        resumes_total = self.resumed + self.fresh
        return {
            "turns_started": self.turns_started,
            "turns_completed": self.turns_completed,
            "turns_failed": self.turns_failed,
            "turns_cancelled": self.turns_cancelled,
            "turns_interrupted": self.turns_interrupted,
            "resumed": self.resumed,
            "fresh": self.fresh,
            "resume_rate": round(self.resumed / resumes_total, 4) if resumes_total else None,
            "resume_reasons": dict(self.resume_reasons),
            "handoff_injected": self.handoff_injected,
            "history_injected": self.history_injected,
            "task_context_injected": self.task_context_injected,
            "checkpoint_failures": self.checkpoint_failures,
            "skill_apply_failures": self.skill_apply_failures,
            "avg_first_token_ms": round(
                self.first_token_ms_total / self.first_token_samples, 2
            ) if self.first_token_samples else None,
            "max_first_token_ms": round(self.first_token_ms_max, 2),
            "avg_turn_ms": round(
                self.turn_ms_total / self.turns_completed, 2
            ) if self.turns_completed else None,
            "max_turn_ms": round(self.turn_ms_max, 2),
        }




def _discard_task(task: "asyncio.Future[Any]") -> None:
    """丢弃辅助任务（取走异常，避免 “exception was never retrieved”）。"""
    if not task.done():
        task.cancel()
    task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)


async def _release_acquire_task(
    cm: Any, enter_task: "asyncio.Future[Any]",
) -> None:
    """在取消 / 外部异常路径上回收 ``cm.__aenter__`` 可能已拿到的租约。

    即使外层任务被取消，只要 enter 任务已完成（或取消前恰好返回了租约），
    也必须调用 ``cm.__aexit__`` 释放池槽位，否则该会话会永久卡在 busy。
    """
    lease = None
    if enter_task.done():
        try:
            lease = enter_task.result()
        except BaseException:  # noqa: BLE001 - 获取失败没有租约
            lease = None
    else:
        enter_task.cancel()
        try:
            lease = await enter_task
        except BaseException:  # noqa: BLE001
            lease = None
    if lease is not None:
        try:
            await cm.__aexit__(None, None, None)
        except Exception:  # noqa: BLE001 - 释放失败只告警
            logger.warning("取消获取会话时释放租约失败", exc_info=True)


async def _acquire_session(
    stack: AsyncExitStack,
    pool: RuntimePool,
    *,
    owner: str,
    key: str,
    config_fp: str,
    timeout: float | None,
    cancel_event: asyncio.Event,
):
    """获取池租约，同时监听取消信号（排队等待阶段点停止也能立即退出）。"""
    cm = pool.session(
        owner=owner, key=key, config_fp=config_fp, timeout=timeout,
    )
    enter_task = asyncio.ensure_future(cm.__aenter__())
    cancel_task = asyncio.ensure_future(cancel_event.wait())
    try:
        done, _pending = await asyncio.wait(
            {enter_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED,
        )
    except BaseException:
        _discard_task(cancel_task)
        await _release_acquire_task(cm, enter_task)
        raise
    if cancel_event.is_set() and cancel_task in done:
        _discard_task(cancel_task)
        await _release_acquire_task(cm, enter_task)
        raise _UserCancelled()
    _discard_task(cancel_task)
    lease = enter_task.result()
    stack.push_async_exit(lambda *exc: cm.__aexit__(*exc))
    return lease


class ConversationRunner:
    """对话轮次编排器：池租约 + 会话恢复 + 上下文交接 + 技能 + 事件 + checkpoint。"""

    def __init__(
        self,
        pool: RuntimePool,
        *,
        handoff_chars: int = 4000,
        keep_system_skills: bool = False,
        acquire_timeout: float | None = None,
        sweep_idle: bool = True,
        journal: TurnJournal | None = None,
        terminal_drain_grace: float | None = None,
    ) -> None:
        self._pool = pool
        self.handoff_chars = int(handoff_chars or 0)
        self.keep_system_skills = bool(keep_system_skills)
        self.acquire_timeout = acquire_timeout
        self.sweep_idle = bool(sweep_idle)
        self.metrics = ConversationMetrics()
        self.journal = journal if journal is not None else TurnJournal()
        # 终态事件交付后等待上游抛出原始异常的最长宽限（秒）；超时按已交付的
        # 终态事件兜底构造，避免行为异常的 SDK 在终态后阻塞把本轮挂死。
        self.terminal_drain_grace = (
            float(terminal_drain_grace)
            if terminal_drain_grace is not None else TERMINAL_DRAIN_GRACE
        )
        # 活跃轮次：turn_id -> {"owner","key","event","loop","created_at"}
        self._active: dict[str, dict[str, Any]] = {}

    # ---- 对外 API ------------------------------------------------------

    async def stream(
        self,
        *,
        owner: str,
        key: str,
        backend: str,
        config: dict[str, Any] | None,
        cwd: str,
        model: str = "",
        sandbox: str = "",
        request: TurnRequest,
        config_fp: str = "",
    ) -> AsyncIterator[AgentEvent]:
        """执行一轮对话，产出统一 ``AgentEvent`` 流。

        事件顺序：``turn.started`` → ``text.delta`` / ``tool.*`` / ``usage.updated``
        → ``session.checkpointed``（会话状态已落盘）→ ``turn.completed``（最终成功）。
        失败 / 取消时先产出对应终态事件，再抛 ``HarnessError`` 子类（失败终态抛
        ``HarnessTurnFailedError`` / ``HarnessCancelledError``），不会产生
        ``session.checkpointed`` / ``turn.completed``。

        0.8.0：轮次事件同步写入 ``self.journal``（供回放）；``cancel(turn_id)``
        可主动中止正在执行的轮次（产出 ``turn.cancelled`` 后抛取消异常）。
        """
        started = time.monotonic()
        chat: Any = None
        owner_s = str(owner)
        key_s = str(key)
        requested_tid = str(getattr(request, "turn_id", "") or "").strip()
        if requested_tid and (
            requested_tid in self._active or self.journal.has(requested_tid)
        ):
            raise DuplicateTurnError(
                f"轮次 ID 已存在，拒绝重复执行: {requested_tid}"
            )
        turn_id = requested_tid or uuid.uuid4().hex
        if not requested_tid:
            while turn_id in self._active or self.journal.has(turn_id):
                turn_id = uuid.uuid4().hex
        self.metrics.turns_started += 1
        # 本轮的终态是否已经“承诺”（已写指标并写入 Journal）：一旦承诺，
        # 后续消费方关闭/异常不得再改写终态，也不允许再被 cancel 命中。
        terminal_recorded = False
        seq_counter = 0
        # 当前执行阶段（0.8.4）：写进补发的终态事件 data["phase"]，让消费方能
        # 区分「模型执行失败」与「模型已生成完但状态保存失败」。
        phase = ExecutionPhase.STARTUP
        cancel_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._active[turn_id] = {
            "owner": owner_s,
            "key": key_s,
            "event": cancel_event,
            "loop": loop,
            "created_at": time.time(),
        }
        self.journal.start(turn_id, owner_s, key_s)

        def detach_active() -> None:
            active = self._active.get(turn_id)
            if active is not None and active.get("event") is cancel_event:
                self._active.pop(turn_id, None)

        def next_seq() -> int:
            nonlocal seq_counter
            seq_counter += 1
            return seq_counter

        def record(ev: AgentEvent) -> AgentEvent:
            self.journal.append(turn_id, owner_s, key_s, ev)
            return ev

        def account_cancelled(error_text: str) -> None:
            nonlocal terminal_recorded
            if terminal_recorded:
                return
            terminal_recorded = True
            self.metrics.turns_cancelled += 1
            self.journal.finish(turn_id, "cancelled", error=error_text)
            detach_active()

        def account_failed(error_text: str) -> None:
            nonlocal terminal_recorded
            if terminal_recorded:
                return
            terminal_recorded = True
            self.metrics.turns_failed += 1
            self.journal.finish(turn_id, "failed", error=error_text)
            detach_active()

        def account_interrupted(error_text: str) -> None:
            nonlocal terminal_recorded
            if terminal_recorded:
                return
            terminal_recorded = True
            self.metrics.turns_interrupted += 1
            self.journal.finish(turn_id, "interrupted", error=error_text)
            detach_active()

        def terminal_event_for(exc: BaseException) -> AgentEvent:
            """按异常构造补发的终态事件（流外阶段失败 / 取消用）。

            事件层统一：模型执行失败、底层缺失终态、checkpoint 写入失败都产出
            终态事件，``data["phase"]`` 标明失败发生在哪个阶段；原始异常随后
            原样抛出，不在这里被改写成别的类型。
            """
            if isinstance(exc, HarnessCancelledError):
                return AgentEvent(
                    type=EventType.TURN_CANCELLED,
                    session_id="",
                    turn_id=turn_id,
                    sequence=next_seq(),
                    timestamp=time.time(),
                    backend=backend,
                    data={
                        "reason": str(exc) or "cancelled",
                        "turn_id": turn_id,
                        "phase": phase.value,
                    },
                )
            return AgentEvent(
                type=EventType.TURN_FAILED,
                turn_id=turn_id,
                sequence=next_seq(),
                timestamp=time.time(),
                backend=backend,
                data={
                    "error": str(exc) or type(exc).__name__,
                    "error_type": type(exc).__name__,
                    "turn_id": turn_id,
                    "phase": phase.value,
                },
            )

        try:
            fp = config_fp or config_fingerprint(config or {})
            if self.sweep_idle:
                try:
                    await self._pool.release_idle()
                except Exception:  # noqa: BLE001 - 回收失败不影响本轮
                    logger.warning("空闲会话回收失败", exc_info=True)
            Path(cwd).mkdir(parents=True, exist_ok=True)

            async with AsyncExitStack() as stack:
                phase = ExecutionPhase.ACQUIRE
                lease = await _acquire_session(
                    stack, self._pool, owner=owner_s, key=key_s,
                    config_fp=fp, timeout=self.acquire_timeout,
                    cancel_event=cancel_event,
                )
                manager = lease.manager
                roots = tuple(str(s) for s in (request.skills or ()) if str(s).strip())
                phase = ExecutionPhase.RESUME
                result = await manager.resume_detailed(
                    key,
                    backend=backend,
                    config=config,
                    cwd=cwd,
                    model=model,
                    sandbox=sandbox,
                    skills=roots,
                )
                chat = result.chat
                stream_iter: Any = None
                stream_session_id = str(
                    getattr(chat, "thread_id", "") or ""
                )
                try:
                    if cancel_event.is_set():
                        raise _UserCancelled()
                    resumed = bool(getattr(result, "resumed", False))
                    reason = str(getattr(result, "reason", "") or "")
                    self._record_resume(resumed, reason)

                    phase = ExecutionPhase.SKILLS
                    skills_report = await self._apply_skills(chat, roots)

                    merged_task = TaskContext.coerce(getattr(result, "task_context", None))
                    if request.task_context is not None:
                        merged_task = merged_task.merge(request.task_context)

                    history = str(request.history or "").strip()
                    effective_prompt, prompt_meta = self._compose_prompt(
                        request, result, merged_task, history,
                    )
                    if prompt_meta["history_injected"]:
                        self.metrics.history_injected += 1
                    if prompt_meta["summary_injected"]:
                        self.metrics.handoff_injected += 1
                    if prompt_meta["task_injected"]:
                        self.metrics.task_context_injected += 1

                    terminal_event: AgentEvent | None = None
                    underlying_terminal: AgentEvent | None = None
                    delta_chars = 0
                    delta_parts: list[str] = []
                    first_token_ms: float | None = None
                    stream_kwargs: dict[str, Any] = {}
                    if request.timeout is not None:
                        stream_kwargs["timeout"] = request.timeout

                    phase = ExecutionPhase.STREAMING
                    stream_iter = iter_session_events(
                        chat, effective_prompt, backend=backend, **stream_kwargs,
                    )
                    while True:
                        try:
                            raw_ev = await _next_cancellable(stream_iter, cancel_event)
                        except StopAsyncIteration:
                            break
                        if raw_ev.session_id:
                            stream_session_id = str(raw_ev.session_id)
                        if raw_ev.type is EventType.TURN_COMPLETED:
                            # 收到成功终态：扣住（checkpoint 成功后才作为最终成功
                            # 事件交出），并且**从此不再接受任何后续事件**——行为
                            # 异常的 SDK 在 done 之后补发的 delta / 工具 / 重复终态
                            # 一律丢弃，避免污染最终正文与 Journal。此处不分配序号，
                            # checkpointed 要先占下一个连续序号。
                            terminal_event = replace(raw_ev, turn_id=turn_id)
                            break
                        if raw_ev.type is EventType.TEXT_DELTA:
                            text = str(raw_ev.data.get("text") or "")
                            delta_chars += len(text)
                            if text:
                                delta_parts.append(text)
                            if first_token_ms is None:
                                first_token_ms = (time.monotonic() - started) * 1000.0
                        # 对外事件统一使用请求 turn_id 与连续序号（忽略底层 SDK
                        # 自带的 turn_id / 不连续 sequence，保证 Journal 可回放）。
                        ev = replace(
                            raw_ev,
                            turn_id=turn_id,
                            sequence=next_seq(),
                        )
                        record(ev)
                        if ev.type is EventType.TURN_FAILED:
                            err = str(
                                ev.data.get("error")
                                or ev.data.get("error_type")
                                or "turn failed"
                            )
                            account_failed(err)
                            underlying_terminal = ev
                        elif ev.type is EventType.TURN_CANCELLED:
                            account_cancelled(
                                str(ev.data.get("reason") or "cancelled")
                            )
                            underlying_terminal = ev
                        yield ev
                        if underlying_terminal is not None:
                            # 底层已给出失败/取消终态：本轮到此为止，不再消费后续
                            # 事件，也绝不允许再进成功路径——否则一轮会被计两次
                            # （failed + completed），Journal 终态被静默改写成
                            # completed，失败轮次的上下文还会照常 checkpoint 落盘。
                            break

                    if underlying_terminal is not None:
                        # 终态事件已记录并交付：不再接受任何后续事件，只把上游流
                        # 走完以取回它自己的终态异常——保留原始类型与异常链，
                        # 避免调用方 except TimeoutError / HarnessIncompleteTurnError
                        # 时拿到一个被统一重构成 HarnessTurnFailedError 的壳。
                        upstream_exc = await _drain_stream(
                            stream_iter, grace=self.terminal_drain_grace,
                        )
                        if upstream_exc is not None:
                            raise upstream_exc
                        # 上游没有抛（行为异常的 SDK）：按已交付的终态事件兜底构造。
                        if underlying_terminal.type is EventType.TURN_CANCELLED:
                            reason = str(
                                underlying_terminal.data.get("reason") or "cancelled"
                            )
                            raise HarnessCancelledError(f"turn cancelled: {reason}")
                        err = str(
                            underlying_terminal.data.get("error")
                            or underlying_terminal.data.get("error_type")
                            or "turn failed"
                        )
                        raise HarnessTurnFailedError(
                            err,
                            error=err,
                            error_type=str(
                                underlying_terminal.data.get("error_type") or ""
                            ),
                        )

                    if terminal_event is None:
                        # strict=True 下不应到达；保守兜底避免把半截执行当成功
                        raise HarnessIncompleteTurnError(
                            "事件流结束但未收到 turn.completed"
                        )

                    # 已收到成功终态：后续只做落盘，期间不再接受取消
                    detach_active()
                    reply_text = str(terminal_event.data.get("text") or "")
                    if not reply_text and delta_parts:
                        # 部分基座 done 不带正文：用已收到的增量兜底，避免
                        # checkpoint / 上下文摘要 / Journal 写入空回复。
                        reply_text = "".join(delta_parts)
                    if reply_text and reply_text != str(
                        terminal_event.data.get("text") or ""
                    ):
                        terminal_event = replace(
                            terminal_event,
                            data={**terminal_event.data, "text": reply_text},
                        )
                    usage = terminal_event.data.get("usage")
                    usage_dict = dict(usage) if isinstance(usage, dict) else {}

                    # 滚动上下文摘要：只记本轮用户原文（prompt 与 history 已分离）
                    if self.handoff_chars > 0:
                        digest_base = str(getattr(result, "context", "") or "")
                        if not resumed and history:
                            # 本轮带了完整历史回放：摘要从本轮重新起算，不把回放再抄一遍
                            digest_base = ""
                        new_context = append_turn(
                            digest_base, request.prompt, reply_text,
                            max_chars=self.handoff_chars,
                        )
                    else:
                        new_context = ""

                    task_for_state: dict[str, Any] | None = None
                    if request.task_context is not None or not merged_task.is_empty():
                        task_for_state = (
                            {} if merged_task.is_empty() else merged_task.to_dict()
                        )

                    phase = ExecutionPhase.CHECKPOINT
                    try:
                        state = await manager.checkpoint(
                            key, chat, context=new_context,
                            task_context=task_for_state,
                        )
                    except Exception:
                        self.metrics.checkpoint_failures += 1
                        raise

                    session_id = str(
                        getattr(state, "session_id", "") or terminal_event.session_id or ""
                    )
                    elapsed_ms = (time.monotonic() - started) * 1000.0
                    checkpointed = AgentEvent(
                        type=EventType.SESSION_CHECKPOINTED,
                        session_id=session_id,
                        turn_id=turn_id,
                        sequence=next_seq(),
                        timestamp=time.time(),
                        backend=backend or terminal_event.backend,
                        data={
                            "turn_id": turn_id,
                            "session_id": session_id,
                            "resumed": resumed,
                            "resume_reason": reason,
                            "previous_backend": str(
                                getattr(result, "previous_backend", "") or ""
                            ),
                            "history_applied": bool(history),
                            "history_injected": bool(prompt_meta["history_injected"]),
                            "summary_injected": bool(prompt_meta["summary_injected"]),
                            "task_context_injected": bool(prompt_meta["task_injected"]),
                            "usage": usage_dict,
                            "chars": delta_chars,
                            "reply": reply_text,
                            "skills": skills_report,
                            "duration_ms": round(elapsed_ms, 2),
                            "first_token_ms": (
                                round(first_token_ms, 2)
                                if first_token_ms is not None else None
                            ),
                        },
                    )
                    terminal_event = replace(
                        terminal_event,
                        turn_id=turn_id,
                        sequence=next_seq(),
                    )
                    # 到此本轮执行与落盘都已完成：先记成功指标与终态（不可取消），
                    # 再交出事件。消费方可能在收到 session.checkpointed /
                    # turn.completed 后立即停止迭代，不能漏记或改写终态。
                    terminal_recorded = True
                    self.metrics.turns_completed += 1
                    self.metrics.turn_ms_total += elapsed_ms
                    if elapsed_ms > self.metrics.turn_ms_max:
                        self.metrics.turn_ms_max = elapsed_ms
                    if first_token_ms is not None:
                        self.metrics.first_token_samples += 1
                        self.metrics.first_token_ms_total += first_token_ms
                        if first_token_ms > self.metrics.first_token_ms_max:
                            self.metrics.first_token_ms_max = first_token_ms

                    record(checkpointed)
                    record(terminal_event)
                    self.journal.finish(
                        turn_id, "completed",
                        result={
                            "reply": reply_text,
                            "usage": usage_dict,
                            "chars": delta_chars,
                            "session_id": session_id,
                        },
                    )
                    yield checkpointed
                    yield terminal_event
                except _UserCancelled:
                    cancelled = AgentEvent(
                        type=EventType.TURN_CANCELLED,
                        session_id=stream_session_id,
                        turn_id=turn_id,
                        sequence=next_seq(),
                        timestamp=time.time(),
                        backend=backend,
                        data={
                            "reason": "user", "turn_id": turn_id,
                            "phase": phase.value,
                        },
                    )
                    record(cancelled)
                    account_cancelled("用户主动取消")
                    yield cancelled
                    raise HarnessCancelledError("轮次已被用户取消") from None
                finally:
                    # 先关事件流（让基座流/后台轮次走 finally 取消），再关会话。
                    # 注意：这里**不能**改写 phase —— 否则 checkpoint 阶段抛出的
                    # 异常会被误标成 cleanup。清理自身的异常只记日志、不外抛。
                    try:
                        if stream_iter is not None:
                            close = getattr(stream_iter, "aclose", None)
                            if callable(close):
                                try:
                                    await close()
                                except Exception:  # noqa: BLE001
                                    logger.warning("关闭事件流失败", exc_info=True)
                    finally:
                        try:
                            await chat.__aexit__(None, None, None)
                        except Exception:  # noqa: BLE001 - 关闭会话失败不覆盖主异常
                            logger.warning("关闭会话失败", exc_info=True)
        except BaseException as exc:
            if isinstance(exc, _UserCancelled):
                # 排队 / 获取租约阶段被用户取消：补发取消终态事件再抛取消异常
                cancelled = AgentEvent(
                    type=EventType.TURN_CANCELLED,
                    turn_id=turn_id,
                    sequence=next_seq(),
                    timestamp=time.time(),
                    backend=backend,
                    data={
                        "reason": "user", "turn_id": turn_id,
                        "phase": phase.value,
                    },
                )
                record(cancelled)
                account_cancelled("用户主动取消")
                yield cancelled
                raise HarnessCancelledError("轮次已被用户取消") from None
            if not terminal_recorded:
                if isinstance(exc, GeneratorExit):
                    # 消费方提前关闭：只记 Journal 与指标，不向已关闭的消费方发事件
                    account_interrupted("消费方提前关闭")
                elif isinstance(exc, asyncio.CancelledError):
                    # 外部任务取消：此时再 yield 有风险，只记账
                    account_cancelled(str(exc) or "cancelled")
                else:
                    # 流外阶段失败（acquire / resume / skills / checkpoint …）或
                    # 流内未产出终态的异常：统一补发终态事件，让「不同阶段的失败」
                    # 在事件层表现一致；data["phase"] 标明阶段；原始异常随后原样抛出。
                    ev = terminal_event_for(exc)
                    record(ev)
                    if ev.type is EventType.TURN_CANCELLED:
                        account_cancelled(str(exc) or "cancelled")
                    else:
                        account_failed(f"{type(exc).__name__}: {exc}")
                    yield ev
            raise
        finally:
            detach_active()

    # ---- 取消 / 事件回放 ----------------------------------------------

    def cancel(self, turn_id: str, *, owner: str = "", key: str = "") -> bool:
        """请求取消正在执行的轮次（线程安全）；返回到达活跃轮次返回 True。"""
        active = self._active.get(str(turn_id or "").strip())
        if active is None:
            return False
        if owner and active.get("owner") != str(owner):
            return False
        if key and active.get("key") != str(key):
            return False
        event: asyncio.Event = active["event"]
        loop = active.get("loop")
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            event.set()
            return True
        if loop is None or loop.is_closed():
            return False
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            return False
        return True

    def active_turns(self) -> list[dict[str, Any]]:
        """当前活跃轮次摘要（不含事件正文）。"""
        now = time.time()
        return [
            {
                "turn_id": turn_id,
                "owner": info.get("owner", ""),
                "key": info.get("key", ""),
                "created_at": info.get("created_at", 0.0),
                "age_ms": round((now - float(info.get("created_at") or now)) * 1000.0, 2),
            }
            for turn_id, info in list(self._active.items())
        ]

    def turn_events(
        self,
        turn_id: str,
        *,
        after_seq: int = 0,
        owner: str = "",
        key: str = "",
    ) -> dict[str, Any] | None:
        """按 turn_id 取轮次状态与回放事件（``after_seq`` 之后）。"""
        return self.journal.get(
            turn_id, owner=owner, key=key, after_seq=after_seq,
        )

    def stats(self) -> dict[str, Any]:
        """汇总池、对话与轮次日志指标（快照；不含 owner 明细）。

        轮次计数守恒（0.8.4）：
        ``turns_started == turns_completed + turns_failed + turns_cancelled
        + turns_interrupted + turns_running``。
        """
        return {
            "metrics": self.metrics.snapshot(),
            "pool": self._pool.stats(include_owners=False),
            "journal": self.journal.stats(),
            "turns_running": len(self._active),
            "active_turns": [
                {"turn_id": item["turn_id"], "age_ms": item["age_ms"]}
                for item in self.active_turns()
            ],
        }

    # ---- 内部 ----------------------------------------------------------

    def _record_resume(self, resumed: bool, reason: str) -> None:
        if resumed:
            self.metrics.resumed += 1
        else:
            self.metrics.fresh += 1
            label = reason.split(":", 1)[0].strip() or "unknown"
            self.metrics.resume_reasons[label] = (
                self.metrics.resume_reasons.get(label, 0) + 1
            )

    async def _apply_skills(
        self, chat: Any, roots: tuple[str, ...],
    ) -> dict[str, Any]:
        """注入技能根并逐轮收敛开关；返回与旧 status.skills 同口径的报告。"""
        applied: dict[str, Any] = {}
        applier = getattr(chat, "apply_skills", None)
        if applier is not None:
            try:
                applied = await applier(list(roots)) or {}
            except Exception as exc:  # noqa: BLE001 - 技能失败不能拖垮整轮
                self.metrics.skill_apply_failures += 1
                logger.warning(
                    "对话技能注入异常（继续执行）: %s: %s", type(exc).__name__, exc
                )
                applied = {"supported": False, "reason": str(exc)}
            if not isinstance(applied, dict):
                applied = {"supported": False, "reason": "invalid apply_skills result"}

        enforced: dict[str, Any] = {"supported": False, "reason": "not implemented"}
        enforcer = getattr(chat, "enforce_skill_selection", None)
        if enforcer is not None:
            try:
                enforced = await enforcer(
                    roots, keep_system_skills=self.keep_system_skills,
                ) or {"supported": False}
            except Exception as exc:  # noqa: BLE001
                self.metrics.skill_apply_failures += 1
                logger.warning(
                    "技能开关收敛异常（继续执行）: %s: %s", type(exc).__name__, exc
                )
                enforced = {"supported": False, "reason": str(exc)}
            if not isinstance(enforced, dict):
                enforced = {"supported": False, "reason": "invalid enforce result"}

        # SDK 会把「注入根目录名」也算进 missing：它按 `<root>/<技能>/SKILL.md`
        # 归名，根本身归不出技能名（会得到 `.skills`）。这是口径噪音，剔掉再上报。
        root_names = {Path(r).name for r in roots}
        missing = [
            str(m) for m in (applied.get("missing") or [])
            if str(m) not in root_names
        ]
        visible = (
            enforced.get("enabled") if enforced.get("supported")
            else (applied.get("visible") or [])
        )
        return {
            "supported": applied.get("supported"),
            "requested": len(roots),
            "visible": len(visible or []),
            "suspended": int(enforced.get("changed") or 0),
            "missing": missing,
            "reason": applied.get("reason") or enforced.get("reason") or "",
        }

    def _compose_prompt(
        self,
        request: TurnRequest,
        result: Any,
        task_ctx: TaskContext,
        history: str,
    ) -> tuple[str, dict[str, bool]]:
        """按恢复判定拼本轮提示词（结构化拼装，无字符串标记解析）。

        - 续接成功（resumed=True）：直接用 prompt，原生上下文已含历史；
          但传了 history 仍确认已处理（``history_applied`` 由调用方清除快照）。
        - 新建会话：按「任务上下文 → 历史回放（优先）/ 滚动摘要」顺序前置。
        """
        prompt = str(request.prompt or "")
        meta = {"history_injected": False, "summary_injected": False, "task_injected": False}
        if bool(getattr(result, "resumed", False)):
            return prompt, meta

        parts: list[str] = []
        if task_ctx and not task_ctx.is_empty():
            rendered = task_ctx.render()
            if rendered:
                parts.append(rendered)
                meta["task_injected"] = True
        if history:
            parts.append(history)
            meta["history_injected"] = True
        else:
            context = str(getattr(result, "context", "") or "").strip()
            if context and self.handoff_chars > 0:
                parts.append(f"{SUMMARY_PREFIX}{context}{SUMMARY_SUFFIX}")
                meta["summary_injected"] = True
        parts.append(prompt)
        return "\n\n".join(parts), meta
