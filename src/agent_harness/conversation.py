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
import threading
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
)
from .events import AgentEvent, EventType, iter_session_events
from .handoff import TaskContext, append_turn
from .journal import TurnJournal
from .pool import RuntimePool
from .terminal import DEFAULT_CLOSE_TIMEOUT, DEFAULT_DRAIN_TIMEOUT, TerminalPolicy
from .text_accumulator import TextAccumulator
from .user_input import (
    UserInputBridge,
    UserInputRouter,
)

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


# 关闭限时后仍未退出的泵任务（吞掉 CancelledError 的异常 SDK）。
# 保留引用直到结束，避免 "Task exception was never retrieved" 与提前回收。
_ORPHAN_PUMP_TASKS: set[asyncio.Task[Any]] = set()
# 孤儿任务可观测信息（1.1.4 / P2）：task -> 元信息 + 进程内累计计数。
# 只记录「关闭超时被放弃等待」的泵任务，用于定位异常 SDK 与长期不退出任务。
_ORPHAN_PUMP_META: dict[asyncio.Task[Any], dict[str, Any]] = {}
_ORPHAN_PUMP_STATS: dict[str, int] = {
    "total": 0,
    "recovered": 0,
    "timeouts": 0,
}
_ORPHAN_PUMP_LOCK = threading.Lock()


def _reap_task(task: asyncio.Task[Any]) -> None:
    """取走已结束任务的结果（吞掉异常/取消），避免未检索异常告警。"""
    try:
        task.result()
    except BaseException:  # noqa: BLE001 - 收尾路径一律吞掉
        pass


def _orphan_done(task: asyncio.Task[Any]) -> None:
    with _ORPHAN_PUMP_LOCK:
        was_orphan = task in _ORPHAN_PUMP_TASKS
        _ORPHAN_PUMP_TASKS.discard(task)
        meta = _ORPHAN_PUMP_META.pop(task, None)
        if was_orphan:
            _ORPHAN_PUMP_STATS["recovered"] += 1
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None and not isinstance(exc, StopAsyncIteration):
        logger.warning(
            "孤儿事件泵任务异常退出: %s: %s（task=%s backend=%s turn=%s）",
            type(exc).__name__, exc,
            (meta or {}).get("task", ""),
            (meta or {}).get("backend", ""),
            (meta or {}).get("turn_id", ""),
        )


def orphan_pump_stats() -> dict[str, Any]:
    """孤儿事件泵任务的可观测快照（1.1.4 / P2）。

    返回字段：
      - ``orphan_tasks_current``：当前仍未退出的孤儿任务数
      - ``orphan_tasks_total``：累计被放弃等待并登记为孤儿任务的数量
      - ``orphan_tasks_recovered``：其中已最终退出并回收的数量
      - ``pump_close_timeouts``：累计关闭超时次数
      - ``items``：当前孤儿任务明细（task 名 / backend / turn_id / 创建时间 /
        存活时长 / 超时原因）
    """
    now = time.time()
    with _ORPHAN_PUMP_LOCK:
        items = []
        for task, meta in list(_ORPHAN_PUMP_META.items()):
            created = float(meta.get("created_at") or now)
            items.append({
                "task": str(meta.get("task") or ""),
                "backend": str(meta.get("backend") or ""),
                "turn_id": str(meta.get("turn_id") or ""),
                "created_at": created,
                "age_ms": round((now - created) * 1000.0, 1),
                "reason": str(meta.get("reason") or ""),
                "alive": not task.done(),
            })
        return {
            "orphan_tasks_current": len(_ORPHAN_PUMP_TASKS),
            "orphan_tasks_total": _ORPHAN_PUMP_STATS["total"],
            "orphan_tasks_recovered": _ORPHAN_PUMP_STATS["recovered"],
            "pump_close_timeouts": _ORPHAN_PUMP_STATS["timeouts"],
            "items": items,
        }


class _TurnEventPump:
    """合并 SDK 原始事件流与用户输入队列（1.1.0，可取消）。

    ``next()`` 返回 ``("raw", AgentEvent)`` 或 ``("ui", {...})``；取消时抛
    ``_UserCancelled``（与 ``_next_cancellable`` 同语义）。

    关键点：**未完成的 ``__anext__`` 任务跨调用复用**。当 SDK 线程阻塞在
    用户输入 handler 上时，事件流不会产出新事件；此时等到了用户输入请求
    也绝不能取消那个 ``__anext__`` 任务（取消会关掉业务流）。等用户回答后
    事件流恢复，同一个任务继续产出剩余事件。
    """

    def __init__(
        self, stream_iter: Any, cancel_event: asyncio.Event,
        ui_bridge: UserInputBridge | None = None,
        *, close_timeout: float = DEFAULT_CLOSE_TIMEOUT,
        backend: str = "", turn_id: str = "",
    ) -> None:
        self._stream_iter = stream_iter
        self._cancel = cancel_event
        self._bridge = ui_bridge
        self._close_timeout = float(close_timeout)
        self._backend = str(backend or "")
        self._turn_id = str(turn_id or "")
        self._close_failed = False
        self._raw_task: asyncio.Task | None = None
        self._ui_task: asyncio.Task | None = None

    @property
    def close_failed(self) -> bool:
        """关闭阶段是否有任务超时未收尾（调用方据此废弃运行时）。"""
        return self._close_failed

    async def next(self) -> tuple[str, Any]:
        if self._raw_task is None:
            self._raw_task = asyncio.ensure_future(self._stream_iter.__anext__())
        if self._bridge is not None and self._ui_task is None:
            self._ui_task = asyncio.ensure_future(self._bridge.next_event())
        cancel_task = asyncio.ensure_future(self._cancel.wait())
        waits: set[Any] = {self._raw_task, cancel_task}
        if self._ui_task is not None:
            waits.add(self._ui_task)
        try:
            done, _pending = await asyncio.wait(
                waits, return_when=asyncio.FIRST_COMPLETED,
            )
        except BaseException:
            cancel_task.cancel()
            try:
                await cancel_task
            except BaseException:  # noqa: BLE001
                pass
            raise
        if self._cancel.is_set() and cancel_task in done:
            cancel_task.cancel()
            try:
                await cancel_task
            except BaseException:  # noqa: BLE001
                pass
            # ⚠️ 必须先中止用户输入桥，再等事件流任务退出（1.1.1 修复）：
            # SDK 线程可能正阻塞在审批 handler 上，事件流本身的收尾也可能
            # 要等该线程退出；若先 await aclose()，而 abort 又排在外层
            # finally 里，就会形成「pump 等流收尾 → 流等审批线程 → 审批线程
            # 等 abort → abort 等 pump 返回」的循环等待。
            if self._bridge is not None:
                self._bridge.abort()
            await self.aclose()
            raise _UserCancelled()
        cancel_task.cancel()
        try:
            await cancel_task
        except BaseException:  # noqa: BLE001
            pass
        if self._ui_task is not None and self._ui_task in done:
            task, self._ui_task = self._ui_task, None
            return ("ui", task.result())
        if self._raw_task in done:
            task, self._raw_task = self._raw_task, None
            return ("raw", task.result())
        # 理论上不可达（至少一个任务完成）：保守重等一次
        return await self.next()

    async def aclose(self) -> None:
        """取消未完成的任务（终态后 / 异常 / 取消时收尾；严格限时）。

        ⚠️ 不能用 ``asyncio.timeout(...)`` 包 ``await task``（1.1.2）：若 SDK
        任务持续吞掉 ``CancelledError``，``await task`` 永远不返回，timeout
        取消外层任务后仍会等被等待任务结束 → 超时形同虚设。这里改用
        ``asyncio.wait(timeout=...)``：只限制本调用方等待多久，超时后放弃
        等待、把任务登记为孤儿（保留引用 + done 回调收尾）并标记
        ``close_failed``，由调用方废弃对应运行时（池 invalidate），避免下一次
        会话复用可能已损坏的 SDK 状态。
        """
        for name in ("_raw_task", "_ui_task"):
            task = getattr(self, name)
            setattr(self, name, None)
            if task is None:
                continue
            if not task.done():
                task.cancel()
            if not task.done():
                _done, pending = await asyncio.wait(
                    {task}, timeout=self._close_timeout,
                )
            else:
                pending = set()
            if pending:
                self._close_failed = True
                meta = {
                    "task": name,
                    "backend": self._backend,
                    "turn_id": self._turn_id,
                    "created_at": time.time(),
                    "reason": f"close_timeout({self._close_timeout:.2f}s)",
                }
                with _ORPHAN_PUMP_LOCK:
                    _ORPHAN_PUMP_TASKS.add(task)
                    _ORPHAN_PUMP_META[task] = meta
                    _ORPHAN_PUMP_STATS["total"] += 1
                    _ORPHAN_PUMP_STATS["timeouts"] += 1
                task.add_done_callback(_orphan_done)
                logger.warning(
                    "关闭事件泵任务超时（%s，%.1fs）——放弃等待并废弃运行时"
                    "（backend=%s turn=%s）",
                    name, self._close_timeout, self._backend, self._turn_id,
                )
            else:
                _reap_task(task)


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
    # 允许向用户提问 / 申请权限（1.1.0，默认关闭）：
    #   True 时向基座注入 user_input_handler 桥，本轮可能在事件流中途产出
    #   user.input.request 事件并**阻塞等待**调用方通过 answer_user_input()
    #   提交回答（user.input.resolved）；无人值守任务必须保持 False，否则
    #   遇到提问会被无限期挂起直到取消。
    allow_user_input: bool = False
    # B2（1.4）：扩展后端的可比较目标身份摘要（runtime_fingerprint 生成）与
    # LLM provider。空串 = 原生 SDK 后端 / 老调用，不参与会话身份比对，零改动。
    runtime_identity: str = ""
    provider: str = ""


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
    model_source: str | None = None,
):
    """获取池租约，同时监听取消信号（排队等待阶段点停止也能立即退出）。"""
    cm = pool.session(
        owner=owner, key=key, config_fp=config_fp, timeout=timeout,
        model_source=model_source,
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
        close_timeout: float = DEFAULT_CLOSE_TIMEOUT,
    ) -> None:
        self.close_timeout = float(close_timeout)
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
            if terminal_drain_grace is not None else DEFAULT_DRAIN_TIMEOUT
        )
        # 活跃轮次：turn_id -> {"owner","key","event","loop","created_at"}
        self._active: dict[str, dict[str, Any]] = {}
        # 用户输入桥（1.1.0）：turn_id -> 本轮 UserInputBridge（回答提交用）。
        # 稳定的会话级 UserInputRouter 由 SessionManager 持有（1.1.2），生命周期
        # 与 RuntimePool 槽位一致 —— Runner 不再自己维护路由表。
        self._ui_by_turn: dict[str, UserInputBridge] = {}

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

        # 用户输入（1.1.0）：allow_user_input 时为本轮建桥。⚠️ 绑定会话级
        # 路由必须在**拿到会话独占租约之后**（1.1.1 修复）：同会话排队的下一轮
        # 若在排队阶段就 set_bridge，会把正在执行轮次的审批请求抢到自己身上
        # （A 等审批、B 等 A 释放租约 → 互相干等）。
        ui_router: UserInputRouter | None = None
        ui_bridge: UserInputBridge | None = None

        def release_ui() -> None:
            """中止并注销本轮输入桥（幂等；取消/结束/异常路径都调用）。"""
            nonlocal ui_bridge
            bridge = ui_bridge
            if bridge is None:
                return
            ui_bridge = None
            bridge.abort()          # 先唤醒可能阻塞在 handler 里的 SDK 线程
            if ui_router is not None:
                ui_router.clear_bridge(bridge)
            if self._ui_by_turn.get(turn_id) is bridge:
                self._ui_by_turn.pop(turn_id, None)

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
            # P1-1/P1-2：身份计算统一收敛到 identity 模块（幂等合并，避免
            # ConversationRunner / Pool / SessionManager 重复拼接产生漂移）；
            # 原生后端保持旧 config_fp 语义。
            from .identity import make_resolved_identity

            req_identity = str(getattr(request, "runtime_identity", "") or "")
            # 结构化内部身份：外部 config_fp、显式身份、自动身份字段各自独立，
            # 调用链各层直接复用已计算结果，不再拼接/拆分字符串。
            runtime_identity = make_resolved_identity(
                backend, config or {}, runtime_identity=req_identity, config_fp=config_fp,
            )
            fp = runtime_identity.pool_fingerprint()
            model_source = runtime_identity.model_source
            provider = str(getattr(request, "provider", "") or "")
            if not provider and backend == "llm":
                provider = str((config or {}).get("protocol") or "")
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
                    model_source=model_source,
                )
                manager = lease.manager
                # 拿到独占租约后才创建并绑定本轮输入桥（1.1.1）。
                # Router 归 SessionManager 所有（1.1.2）：同一运行时跨轮次复用
                # 同一个 Router（dsh 启动期绑定的 on_user_question / 审批泵持有
                # 其方法引用，换 Router 会让第二轮审批走旧对象而失效）；每轮只
                # 替换 Router 上的 Bridge；RuntimePool 淘汰会话管理器时一起释放。
                if request.allow_user_input:
                    ui_router = manager.user_input_router()
                    ui_bridge = UserInputBridge(loop, turn_id)
                    ui_router.set_bridge(ui_bridge)
                    self._ui_by_turn[turn_id] = ui_bridge
                roots = tuple(str(s) for s in (request.skills or ()) if str(s).strip())
                phase = ExecutionPhase.RESUME
                # 显式传 user_input_handler（1.1.2）：允许交互传 Router；
                # 不允许交互显式传 None —— 关闭同一运行时上可能残留的处理器
                # （交互模式开→关切换，DSH/Codex 都需要收到「关闭」信号）。
                resume_kwargs: dict[str, Any] = {
                    "user_input_handler": ui_router if request.allow_user_input else None,
                }
                result = await manager.resume_detailed(
                    key,
                    backend=backend,
                    config=config,
                    cwd=cwd,
                    model=model,
                    sandbox=sandbox,
                    skills=roots,
                    runtime_identity=runtime_identity,
                    provider=provider,
                    **resume_kwargs,
                )
                chat = result.chat
                policy = TerminalPolicy(
                    drain_timeout=self.terminal_drain_grace, close_timeout=self.close_timeout,
                )
                stream_iter: Any = None
                pump: _TurnEventPump | None = None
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
                    # 按 (turn, step) 分段记录正文：text.delta 追加、text.replace 替换；
                    # received_chars=实际收到的增量（含重试撤回），content_chars=最终有效正文
                    text_state = TextAccumulator()

                    first_token_ms: float | None = None
                    stream_kwargs: dict[str, Any] = {}
                    if request.timeout is not None:
                        stream_kwargs["timeout"] = request.timeout

                    phase = ExecutionPhase.STREAMING
                    # 终态规则统一交给 TerminalPolicy（0.9.0）：首个终态生效 +
                    # 事件过滤 + 一致异常 + 限时 drain + 显式关闭。取数走
                    # _TurnEventPump（1.1.0）：合并 SDK 事件流与用户输入队列，
                    # 支持在流中途「停下等用户回答 / 授权」。
                    stream_iter = iter_session_events(
                        chat, effective_prompt, backend=backend, **stream_kwargs,
                    )
                    pump = _TurnEventPump(
                        stream_iter, cancel_event, ui_bridge,
                        close_timeout=self.close_timeout,
                        backend=backend, turn_id=turn_id,
                    )
                    while not policy.settled:
                        try:
                            kind, item = await pump.next()
                        except StopAsyncIteration:
                            break
                        if kind == "ui":
                            op = str(item.get("op") or "")
                            payload = (
                                dict(item.get("data"))
                                if isinstance(item.get("data"), dict) else {}
                            )
                            if op == "request":
                                ui_type = EventType.USER_INPUT_REQUEST
                            elif op == "resolved":
                                ui_type = EventType.USER_INPUT_RESOLVED
                            else:
                                continue
                            ui_ev = AgentEvent(
                                type=ui_type,
                                session_id=stream_session_id,
                                turn_id=turn_id,
                                sequence=next_seq(),
                                timestamp=time.time(),
                                backend=backend,
                                data=payload,
                            )
                            record(ui_ev)
                            yield ui_ev
                            continue
                        raw_ev = item
                        if raw_ev.session_id:
                            stream_session_id = str(raw_ev.session_id)
                        if not policy.accept(raw_ev):
                            # 终态已定案：后续事件一律拒收（不再 record / yield）。
                            break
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
                            if text:
                                text_state.append(text, raw_ev.data)
                            if first_token_ms is None:
                                first_token_ms = (time.monotonic() - started) * 1000.0
                        elif raw_ev.type is EventType.TEXT_REPLACE:
                            text_state.replace(
                                str(raw_ev.data.get("text") or ""), raw_ev.data,
                            )
                        # 对外事件统一使用请求 turn_id 与连续序号（忽略底层 SDK
                        # 自带的 turn_id / 不连续 sequence，保证 Journal 可回放）。
                        ev = replace(
                            raw_ev,
                            turn_id=turn_id,
                            sequence=next_seq(),
                        )
                        record(ev)
                        if ev.type is EventType.TURN_FAILED:
                            account_failed(
                                str(
                                    ev.data.get("error")
                                    or ev.data.get("error_type")
                                    or "turn failed"
                                )
                            )
                        elif ev.type is EventType.TURN_CANCELLED:
                            account_cancelled(
                                str(ev.data.get("reason") or "cancelled")
                            )
                        yield ev

                    if policy.settled and not policy.succeeded:
                        # 失败 / 取消终态已记录并交付：不再接受任何后续事件，由
                        # 策略 drain 取回上游原始异常并保证「异常类型与已提交终态
                        # 一致」——冲突时抛与终态一致的异常并用异常链保留原始诊断，
                        # 避免调用方按异常类型判断结果时与 Journal / 指标矛盾。
                        err = await policy.resolve(stream_iter)
                        if err is not None:
                            raise err

                    if terminal_event is None:
                        # strict=True 下不应到达；保守兜底避免把半截执行当成功
                        raise HarnessIncompleteTurnError(
                            "事件流结束但未收到 turn.completed"
                        )

                    # 已收到成功终态：后续只做落盘，期间不再接受取消
                    detach_active()
                    reply_text = str(terminal_event.data.get("text") or "")
                    fallback_text = text_state.text()
                    received_chars = text_state.received_chars
                    if not reply_text and fallback_text:
                        # 部分基座 done 不带正文：用已收到的增量（含 text.replace
                        # 修正后的分段文本）兜底，避免写入空回复或重复内容。
                        reply_text = fallback_text
                    content_chars = len(reply_text)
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
                            "chars": received_chars,
                            "received_chars": received_chars,
                            "content_chars": content_chars,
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
                            # chars 保持旧口径（= 实际收到增量）；有效正文另给 content_chars
                            "chars": received_chars,
                            "received_chars": received_chars,
                            "content_chars": content_chars,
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
                    cleanup_ok = False
                    try:
                        try:
                            # 先中止用户输入桥：阻塞在 handler 里的 SDK 线程必须
                            # 被唤醒，否则关流 / 关会话可能被它卡住。
                            release_ui()
                            if pump is not None:
                                await pump.aclose()
                            if stream_iter is not None and not policy.close_failed:
                                await policy.close(stream_iter)
                        finally:
                            async with asyncio.timeout(self.close_timeout) as deadline:
                                await chat.__aexit__(None, None, None)
                        # 泵里有任务没能在限时内收尾（如吞取消的 SDK 任务）：
                        # 该运行时不再复用，交给池淘汰/关闭，避免下一次会话踩坏状态。
                        cleanup_ok = (
                            not deadline.expired()
                            and not policy.close_failed
                            and not (pump is not None and pump.close_failed)
                        )
                    except Exception:
                        logger.warning("关闭会话失败", exc_info=True)
                    finally:
                        if not cleanup_ok:
                            await self._pool.invalidate(owner_s, key_s)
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
            release_ui()
            detach_active()

    # ---- 用户输入（1.1.0）----------------------------------------------

    def answer_user_input(
        self,
        turn_id: str,
        request_id: str,
        *,
        approved: bool | None = None,
        answer: str = "",
        answers: list[dict[str, Any]] | None = None,
        owner: str = "",
        key: str = "",
    ) -> bool:
        """提交用户对提问 / 权限申请的回答（线程安全；HTTP 线程可调用）。

        Returns:
            bool: 找到并成功落答返回 True；轮次已结束 / 归属不符 / 请求不存在
            或已回答过返回 False。
        """
        tid = str(turn_id or "").strip()
        rid = str(request_id or "").strip()
        if not tid or not rid:
            return False
        active = self._active.get(tid)
        if active is None:
            return False
        if owner and active.get("owner") != str(owner):
            return False
        if key and active.get("key") != str(key):
            return False
        # 1.1.3：已请求取消的轮次不再接受任何审批/回答（即使取消尚未被事件
        # 循环处理完，迟到的回答也必须拒绝，避免「显示已取消但 SDK 收到允许」）。
        if active["event"].is_set():
            return False
        bridge = self._ui_by_turn.get(tid)
        if bridge is None or bridge.aborted:
            return False
        return bridge.answer(
            rid, approved=approved, answer=answer, answers=answers,
        )

    def has_pending_user_input(self, turn_id: str) -> bool:
        """该轮当前是否有等待回答的请求（未启用 / 已结束返回 False）。"""
        bridge = self._ui_by_turn.get(str(turn_id or "").strip())
        return bool(bridge is not None and bridge.has_pending())

    # ---- 取消 / 事件回放 ----------------------------------------------

    def cancel(self, turn_id: str, *, owner: str = "", key: str = "") -> bool:
        """请求取消正在执行的轮次（线程安全）；返回到达活跃轮次返回 True。"""
        tid = str(turn_id or "").strip()
        active = self._active.get(tid)
        if active is None:
            return False
        if owner and active.get("owner") != str(owner):
            return False
        if key and active.get("key") != str(key):
            return False
        # 1.1.3：接受取消时立即中止本轮输入桥（先于置取消事件）：取消返回后
        # 任何迟到回答都会被 answer_user_input / bridge.answer 拒绝，SDK 侧
        # 阻塞的审批线程也会立刻被唤醒并拿到「取消/拒绝」。
        bridge = self._ui_by_turn.get(tid)
        if bridge is not None:
            bridge.abort()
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
            "orphan_pump": orphan_pump_stats(),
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
