"""基于 CodexAgent 的高性能异步对话会话中心（消费者模型）。

设计目标：
    动态批量     submit() 开启一个会话，任务数量随需增减（一个到任意多个）
    多轮续接     每个 task_id 是一个持久会话；send(task_id, 新内容) 复用上一次
                 对话线程继续追问——「传入上次的 session，直接发本地内容」
    高并发       会话之间相互独立，用信号量控制并发上限，天然并行
    流式/非流式  会话可声明流式（实时 delta）或非流式（取完整结果）
    状态查询     按 task_id 查会话状态 / 查对话内容 / 订阅流

核心模型：一个 task_id = 一个对话会话（非流式会话内部持有持久 codex 线程，
流式会话为单轮 ephemeral 线程，详见下方边界说明）。

    conv_id = await hub.submit("第一问")        # 开启会话并发第一轮
    await hub.send(conv_id, "追问一下")          # 复用上次会话线程，追加一轮
    await hub.send(conv_id, "再补充")            # 继续追问
    print(await hub.status(conv_id))             # idle / running / closed
    result = await hub.result(conv_id)           # 整个对话的问答历史

流式会话（单轮流式，实时推送）：

    conv_id = await hub.submit("列举三个设计模式", stream=True)
    async for chunk in hub.stream(conv_id):
        if chunk.type == "delta":
            await sse_send(chunk.text)

边界说明：
    - 非流式会话内部持有一个**持久线程**（同一会话的多轮保留上下文）；
      流式会话走 agent.stream()，是 **ephemeral 线程 + 单轮一次性**
      （跑完即关闭，不可 send 追加）。多轮流式需要 CodexSession 支持流式
      （当前 session 仅非流式），后续可扩展。
    - 会话级参数（model / effort / sandbox / approval_mode / cwd /
      developer_instructions）在 submit() 时定，两条路径都会透传；
      **默认沙箱是 read_only**，需要落盘务必显式传 sandbox。
    - 流式块缓存在会话内、订阅者各自维护游标：跑完之后再订阅也能拿全量块，
      多个订阅者也能各自拿到完整序列。
    - 非流式会话的 token 用量暂不精确统计（ask 不返回 usage + records
      全局共享）；流式会话可从 done 块拿到准确 usage。
    - _convs 有 max_conversations 上限（默认 500），超出时回收最旧的
      已结束/空闲会话，避免长驻进程内存持续增长。被回收的 conv_id 再
      调用 send()/result() 会报「未知会话」，需要长记忆请调大该上限。

用法（FastAPI / Django 均适用）：

    agent = CodexAgent(default_sandbox=Sandbox.read_only)
    hub = CodexConversationHub(agent, max_concurrent=5)

    @asynccontextmanager
    async def lifespan(app):
        async with agent:
            await hub.start()
            yield
            await hub.close_all()

    # 动态批量开启 N 个会话（可多可少）
    ids = await asyncio.gather(*(hub.submit(p) for p in prompts))

直接运行（冒烟测试，会消耗配额）：

    python -m core.codex.consumer
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, AsyncIterator

from .service import (
    CodexAgent,
    CodexServiceError,
    StreamChunk,
)


# ---------------------------------------------------------------------------
# 状态与结果
# ---------------------------------------------------------------------------
class ConversationStatus(str, Enum):
    IDLE = "idle"          # 空闲：没有轮次在跑，可 send 追加
    RUNNING = "running"    # 忙碌：正在执行某一轮
    CLOSED = "closed"      # 已结束：会话被关闭（或流式单轮已完成）


@dataclass
class TurnResult:
    """会话中的单轮问答结果。"""

    prompt: str
    ok: bool = False
    text: str | None = None            # 本轮回复文本（结构化轮次为 None）
    structured: Any = None             # 结构化结果（response_model / output_schema 均落这里）
    error: str | None = None
    finished_at: float = 0.0


@dataclass
class ConversationResult:
    """会话的查询结果（含历史所有轮次）。"""

    conv_id: str
    status: ConversationStatus
    task_type: str = "default"
    turns: list[TurnResult] = field(default_factory=list)
    created_at: float = 0.0
    # 会话级（非单轮）失败原因：例如执行器建立 session/线程就失败，此时队列里的轮次
    # 一轮都没跑、history 为空，光看 turns 完全看不出为什么失败。
    session_error: str | None = None

    @property
    def text(self) -> str | None:
        """最后一轮回复文本（没有轮次或最后一轮是结构化则为 None）。"""
        return self.turns[-1].text if self.turns else None

    @property
    def structured(self) -> Any:
        """最后一轮的结构化结果（若有）。"""
        return self.turns[-1].structured if self.turns else None

    @property
    def error(self) -> str | None:
        """最近一次失败原因。

        优先返回**会话级**错误：`_session_loop` 里的失败只写进 `conv.error`，
        不会进 history（那一轮根本没跑）—— 不在这里回传的话，调用方拿到的是
        `turns=[] / error=None`，把"会话建立失败"误读成"正常但没输出"。
        """
        if self.session_error:
            return self.session_error
        for turn in reversed(self.turns):
            if turn.error:
                return turn.error
        return None


# 队列结束哨兵
_CLOSE = object()


@dataclass
class _TurnRequest:
    """投递到会话轮次队列的一条消息。"""

    prompt: str
    response_model: type | None = None
    output_schema: dict | None = None
    timeout: float | None = None


def _is_structured(req: _TurnRequest) -> bool:
    """本轮是否要求结构化输出（Pydantic 模型或原生 JSON Schema）。

    两者都算「结构化轮次」，结果统一进 TurnResult.structured；
    否则原生 output_schema 返回的 dict 会被塞进声明为 str | None 的
    text 字段，调用方按 text 取值会拿到意料之外的类型。
    """
    return req.response_model is not None or req.output_schema is not None


@dataclass
class _Conversation:
    """内部会话记录。"""

    conv_id: str
    task_type: str
    stream: bool
    created_at: float
    status: ConversationStatus = ConversationStatus.IDLE
    # 非流式会话：轮次队列 + 会话执行器
    turn_queue: asyncio.Queue | None = None
    loop_task: asyncio.Task | None = None
    # 流式会话：已产出的全部块 + 变更通知。订阅者在自己的游标上推进，
    # 因此多个订阅者都能拿到完整序列（用单个队列会被抢消费）
    chunks: list[Any] = field(default_factory=list)
    stream_cond: asyncio.Condition = field(default_factory=asyncio.Condition)
    stream_done: bool = False
    # 会话级参数（submit 时定，send 不改变）
    model: Any | None = None
    effort: Any | None = None
    sandbox: Any | None = None
    approval_mode: Any | None = None
    cwd: str | None = None                  # 会话工作目录（None = 客户端级）
    developer_instructions: str | None = None   # 会话级常驻约束
    # 历史轮次 + 未完成轮次计数与完成通知
    history: list[TurnResult] = field(default_factory=list)
    pending: int = 0                    # 未完成轮次数（队列中 + 执行中）
    all_done: asyncio.Event = field(default_factory=asyncio.Event)
    error: str | None = None


# ---------------------------------------------------------------------------
# 会话中心
# ---------------------------------------------------------------------------
class CodexConversationHub:
    """并发的对话会话管理器（消费者模型变体）。

    每个 submit() 开启一个独立会话，返回 conv_id（即 task_id）。非流式会话
    内部持有一个持久 codex 线程（可多轮续接），流式会话为单轮 ephemeral
    线程。会话之间相互独立，用信号量控制并发上限（最多 max_concurrent
    个轮次同时执行）。

    生命周期（与 agent 配套）：
        async with agent:
            hub = CodexConversationHub(agent, max_concurrent=5)
            await hub.start()
            ...  # submit / send / status / result / stream
            await hub.close_all()
    """

    def __init__(
        self,
        agent: CodexAgent,
        *,
        max_concurrent: int = 5,           # 同时执行的轮次上限（并发会话数）
        max_conversations: int = 500,      # 保留的会话数上限（超出回收最旧的空闲会话）
        logger: logging.Logger | None = None,
    ) -> None:
        if not isinstance(agent, CodexAgent):
            raise TypeError("agent 必须是 CodexAgent 实例")
        self._agent = agent
        self._max_concurrent = max(1, max_concurrent)
        self._max_conversations = max(1, max_conversations)
        self.log = logger or logging.getLogger("codex_conv")
        self._sem: asyncio.Semaphore | None = None   # start() 时创建
        self._convs: dict[str, _Conversation] = {}
        self._started = False

    # ---------------- 生命周期 ----------------
    async def start(self) -> None:
        """初始化信号量（幂等）。"""
        if self._started:
            return
        self._sem = asyncio.Semaphore(self._max_concurrent)
        self._started = True
        self.log.info("conversation hub started: max_concurrent=%d",
                      self._max_concurrent)

    async def close_all(self, *, timeout: float | None = 30.0) -> None:
        """关闭所有会话并收尾（幂等）。

        先投递退出哨兵（哨兵排在已排队轮次之后，正常情况会跑完再退）；
        超过 timeout 仍未退出的执行器会被强制取消——否则一个没设 timeout
        且卡住的轮次会让整个应用关闭永久挂住。timeout=None 表示一直等。
        """
        if not self._started:
            return
        # 通知所有会话执行器退出
        for conv in self._convs.values():
            if conv.turn_queue is not None:
                await conv.turn_queue.put(_CLOSE)
        # 等待执行器结束（带兜底超时）
        loops = [c.loop_task for c in self._convs.values() if c.loop_task]
        if loops:
            _, pending = await asyncio.wait(loops, timeout=timeout)
            if pending:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                self.log.warning(
                    "强制取消 %d 个未在 %s 秒内退出的会话执行器",
                    len(pending), timeout,
                )
        self._convs.clear()      # 释放会话及其 history / 流式块，避免泄漏
        self._sem = None
        self._started = False
        self.log.info("conversation hub closed")

    async def __aenter__(self) -> "CodexConversationHub":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close_all()

    # ---------------- 开启会话 ----------------
    async def submit(
        self,
        prompt: str,
        *,
        task_type: str = "default",              # 会话类型标签（用于区分/埋点）
        stream: bool = False,                    # 是否流式（流式为单轮一次性）
        response_model: type | None = None,      # 结构化输出（Pydantic 模型）
        output_schema: dict | None = None,       # 结构化输出（原生 JSON Schema）
        timeout: float | None = None,            # 每轮超时秒数（覆盖建轮+执行）
        model: str | None = None,                # 覆盖 agent 默认模型
        effort: Any | None = None,               # 覆盖 agent 默认思考程度
        sandbox: Any | None = None,              # 覆盖 agent 默认沙箱
        approval_mode: Any | None = None,        # 覆盖 agent 默认审批模式
        cwd: str | None = None,                  # 会话工作目录（None = 客户端级）
        developer_instructions: str | None = None,   # 会话级常驻约束
    ) -> str:
        """开启一个新对话会话并发第一轮，立即返回 conv_id（即 task_id）。

        之后可用 send(conv_id, ...) 复用该会话线程追加追问。
        stream=True 时是单轮流式会话：跑完即关闭，不可 send。

        会话级参数（model / effort / sandbox / approval_mode / cwd /
        developer_instructions）在这里定下，流式与非流式两条路径都会透传：
        流式会话尤其要注意 sandbox，默认 read_only 会让落盘任务必然失败。
        """
        self._ensure_started()
        if not prompt or not prompt.strip():
            raise CodexServiceError("prompt 不能为空")

        # 先回收最旧的空闲会话，并为本条新会话预留一个槽位，
        # 避免 _convs 无限增长（reserve 不加会让稳态停在上限 + 1）
        self._reap_oldest(reserve=1)
        conv_id = uuid.uuid4().hex[:12]
        conv = _Conversation(
            conv_id=conv_id,
            task_type=task_type,
            stream=stream,
            created_at=time.time(),
            model=model,
            effort=effort,
            sandbox=sandbox,
            approval_mode=approval_mode,
            cwd=cwd,
            developer_instructions=developer_instructions,
        )
        self._convs[conv_id] = conv

        first = _TurnRequest(
            prompt=prompt,
            response_model=response_model,
            output_schema=output_schema,
            timeout=timeout,
        )
        conv.pending = 1                 # 第一轮计入未完成
        if stream:
            conv.loop_task = asyncio.create_task(
                self._stream_loop(conv, first), name=f"conv-stream-{conv_id}"
            )
        else:
            conv.turn_queue = asyncio.Queue()
            conv.loop_task = asyncio.create_task(
                self._session_loop(conv), name=f"conv-{conv_id}"
            )
            await conv.turn_queue.put(first)
        self.log.info("conversation started: id=%s type=%s stream=%s",
                      conv_id, task_type, stream)
        return conv_id

    # ---------------- 追加追问 ----------------
    async def send(
        self,
        conv_id: str,
        prompt: str,
        *,
        response_model: type | None = None,
        output_schema: dict | None = None,
        timeout: float | None = None,
    ) -> None:
        """在已有会话上追加一轮追问（复用上一次对话的线程，保留上下文）。

        会话正在忙碌时，本轮会排队，等上一轮跑完自动接续。
        流式会话（单轮一次性）不能 send。
        """
        self._ensure_started()
        conv = self._get_conv(conv_id)
        if conv.stream:
            raise CodexServiceError(
                f"流式会话 {conv_id} 是单轮一次性，不支持 send 追加"
            )
        if conv.status == ConversationStatus.CLOSED:
            raise CodexServiceError(f"会话 {conv_id} 已关闭，无法追加")
        if not prompt or not prompt.strip():
            raise CodexServiceError("prompt 不能为空")
        conv.pending += 1
        conv.all_done.clear()
        await conv.turn_queue.put(
            _TurnRequest(
                prompt=prompt,
                response_model=response_model,
                output_schema=output_schema,
                timeout=timeout,
            )
        )

    # ---------------- 查询 ----------------
    def _get_conv(self, conv_id: str) -> _Conversation:
        conv = self._convs.get(conv_id)
        if conv is None:
            raise CodexServiceError(f"未知会话: {conv_id}")
        return conv

    async def status(self, conv_id: str) -> ConversationStatus:
        """查询会话状态：idle（可追加）/ running（执行中）/ closed（已结束）。"""
        return self._get_conv(conv_id).status

    async def is_closed(self, conv_id: str) -> bool:
        """会话是否已结束（closed）。"""
        return self._get_conv(conv_id).status == ConversationStatus.CLOSED

    async def history(self, conv_id: str) -> list[TurnResult]:
        """立即返回已完成的历史轮次（不阻塞，不含正在执行的轮）。"""
        return list(self._get_conv(conv_id).history)

    async def result(
        self, conv_id: str, timeout: float | None = None
    ) -> ConversationResult:
        """等待当前轮执行完毕，返回整个会话的问答结果。

        若会话空闲/已关闭则立即返回；正在执行则阻塞到本轮完成。
        timeout 秒内未完成抛 asyncio.TimeoutError。
        """
        conv = self._get_conv(conv_id)
        if conv.pending > 0:
            await asyncio.wait_for(conv.all_done.wait(), timeout=timeout)
        return ConversationResult(
            conv_id=conv.conv_id,
            status=conv.status,
            task_type=conv.task_type,
            turns=list(conv.history),
            created_at=conv.created_at,
            # 会话级失败必须带出去（见 ConversationResult.error 的说明）
            session_error=conv.error,
        )

    async def all_status(self) -> dict[str, ConversationStatus]:
        """返回所有会话的状态快照 {conv_id: status}。"""
        return {cid: c.status for cid, c in self._convs.items()}

    def stream(self, conv_id: str) -> AsyncIterator[StreamChunk]:
        """订阅流式会话，逐块产出 StreamChunk（与 agent.stream 一致）。

        产出 delta 块直到 done 块。块缓存在会话里、订阅者各自维护游标，所以：
        - 会话跑完后才订阅，也能拿到全量块；
        - 多个订阅者同时订阅，每个人都能拿到完整序列，不会互相抢。

        注意这里是普通方法（立即校验并返回异步迭代器），而不是 async
        生成器——后者会把参数错误推迟到首次迭代才暴露。
        """
        self._ensure_started()
        conv = self._get_conv(conv_id)
        if not conv.stream:
            raise CodexServiceError(f"会话 {conv_id} 不是流式会话")
        return self._iter_stream(conv)

    async def _iter_stream(self, conv: _Conversation) -> AsyncIterator[StreamChunk]:
        """在会话的块列表上按游标推进（每个订阅者一份独立游标）。"""
        cursor = 0
        while True:
            async with conv.stream_cond:
                await conv.stream_cond.wait_for(
                    lambda: cursor < len(conv.chunks) or conv.stream_done
                )
                pending = conv.chunks[cursor:]
                cursor += len(pending)
                drained = conv.stream_done
            # 先出锁再 yield：避免把生产者挡在锁外
            for chunk in pending:
                yield chunk
                if chunk.type == "done":
                    return
            if drained:
                return

    async def close(self, conv_id: str) -> None:
        """结束单个会话。

        非流式：投递退出哨兵（排在已排队轮次之后，跑完即退出）。
        流式：单轮一次性，直接取消正在执行的流式任务。
        """
        self._ensure_started()
        conv = self._get_conv(conv_id)
        if conv.status == ConversationStatus.CLOSED:
            return
        if conv.stream:
            if conv.loop_task is not None and not conv.loop_task.done():
                conv.loop_task.cancel()
            return
        if conv.turn_queue is not None:
            await conv.turn_queue.put(_CLOSE)

    # ---------------- 内部 ----------------
    def _ensure_started(self) -> None:
        if not self._started or self._sem is None:
            raise CodexServiceError("会话中心未启动：请先 await hub.start()")

    def _reap_oldest(self, *, reserve: int = 0) -> None:
        """给 _convs 一个上限，超出时回收最旧的空闲会话。

        长驻进程（如 Django worker）不断 submit 会让 _convs、history、
        流式块列表无限累积——属于慢性内存泄漏，监控快照也会越来越慢。
        注意：只回收 CLOSED，或「空闲（IDLE）且待执行轮次为 0」的会话；
        正在执行（RUNNING）或有轮次排队的会话一律不碰。

        reserve 是给「即将插入的新会话」预留的槽位数。本方法在插入前调用，
        必须把预留算进去，否则稳态会停在上限 + 1。

        被回收的空闲会话会顺带取消其执行器，让底层持久线程释放；
        之后再用该 conv_id 调用 send()/result() 会得到「未知会话」。
        默认上限 500，需要更长的会话记忆请调大 max_conversations。
        """
        overflow = len(self._convs) + reserve - self._max_conversations
        if overflow <= 0:
            return

        def _evictable(c: _Conversation) -> bool:
            if c.status == ConversationStatus.CLOSED:
                return True
            return c.status == ConversationStatus.IDLE and c.pending == 0

        candidates = [c for c in self._convs.values() if _evictable(c)]
        # 已结束的优先回收，其次按创建时间从旧到新
        candidates.sort(
            key=lambda c: (
                0 if c.status == ConversationStatus.CLOSED else 1,
                c.created_at,
            )
        )
        for conv in candidates[:overflow]:
            self._convs.pop(conv.conv_id, None)
            task = conv.loop_task
            if task is not None and not task.done():
                task.cancel()
            self.log.info("conversation reaped: id=%s", conv.conv_id)

    async def _session_loop(self, conv: _Conversation) -> None:
        """非流式会话执行器：持有持久线程，串行消费轮次队列。

        同一会话的多轮问答在同一个 session（线程）上依次执行，天然保留
        上下文；不同会话各自独立并发。
        """
        try:
            async with self._agent.session(
                model=conv.model,
                effort=conv.effort,
                sandbox=conv.sandbox,
                approval_mode=conv.approval_mode,
                developer_instructions=conv.developer_instructions,
                cwd=conv.cwd,
            ) as chat:
                while True:
                    req = await conv.turn_queue.get()
                    if req is _CLOSE:
                        break
                    await self._run_turn(conv, chat, req)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # session 层面异常（线程创建失败等）
            conv.error = f"{type(exc).__name__}: {exc}"
            self.log.exception("session error: id=%s", conv.conv_id)
        finally:
            conv.status = ConversationStatus.CLOSED
            # 执行器若因异常提前退出，队列里可能还压着没跑的轮次：
            # 统一清零，保证 pending 与事实一致，不给监控留下
            # "永远有轮次在跑" 的假象
            conv.pending = 0
            conv.all_done.set()     # 唤醒所有 result() 等待者
            self.log.info("conversation closed: id=%s", conv.conv_id)

    async def _run_turn(self, conv: _Conversation, chat: Any, req: _TurnRequest) -> None:
        """执行一轮追问：占用信号量，调用 chat.ask，记录结果。"""
        conv.status = ConversationStatus.RUNNING
        turn = TurnResult(prompt=req.prompt)
        try:
            async with self._sem:            # 跨会话并发上限
                resp = await chat.ask(
                    req.prompt,
                    response_model=req.response_model,
                    output_schema=req.output_schema,
                    timeout=req.timeout,
                )
            turn.ok = True
            # response_model 与原生 output_schema 都算结构化轮次，
            # 结果统一进 structured，不再把 dict 塞进 str | None 的 text
            if _is_structured(req):
                turn.structured = resp
            else:
                turn.text = resp
        except Exception as exc:
            turn.ok = False
            turn.error = f"{type(exc).__name__}: {exc}"
            conv.error = turn.error
            self.log.error("turn failed: conv=%s: %s", conv.conv_id, exc)
        finally:
            turn.finished_at = time.time()
            conv.history.append(turn)
            conv.status = ConversationStatus.IDLE
            conv.pending -= 1
            if conv.pending == 0:
                conv.all_done.set()
            self.log.info(
                "turn done: conv=%s ok=%s", conv.conv_id, turn.ok
            )

    async def _stream_loop(self, conv: _Conversation, req: _TurnRequest) -> None:
        """流式会话执行器：单轮流式，边跑边把块广播给订阅者。"""
        conv.status = ConversationStatus.RUNNING
        turn = TurnResult(prompt=req.prompt)
        try:
            async with self._sem:
                # 会话级参数必须全量透传：漏掉 sandbox 会让 submit(
                # sandbox=workspace_write, stream=True) 静默退回 read_only，
                # 落盘任务就会变成"模型说写好了但文件不存在"
                async for chunk in self._agent.stream(
                    req.prompt,
                    response_model=req.response_model,
                    output_schema=req.output_schema,
                    model=conv.model,
                    effort=conv.effort,
                    sandbox=conv.sandbox,
                    approval_mode=conv.approval_mode,
                    cwd=conv.cwd,
                    developer_instructions=conv.developer_instructions,
                    timeout=req.timeout,
                ):
                    await self._publish(conv, chunk)
                    if chunk.type == "done":
                        # 用 done 块里的权威文本，而不是自己拼 delta：
                        # 没有 delta 的轮次（纯工具轮等）拼出来是空串
                        if _is_structured(req):
                            turn.structured = chunk.result
                        else:
                            turn.text = chunk.text
            turn.ok = True
            turn.finished_at = time.time()
            conv.history.append(turn)
        except asyncio.CancelledError:
            turn.ok = False
            turn.error = "cancelled"
            turn.finished_at = time.time()
            conv.history.append(turn)
            raise
        except Exception as exc:
            turn.ok = False
            turn.error = f"{type(exc).__name__}: {exc}"
            turn.finished_at = time.time()
            conv.error = turn.error
            conv.history.append(turn)
            self.log.error("stream failed: conv=%s: %s", conv.conv_id, exc)
        finally:
            conv.status = ConversationStatus.CLOSED
            conv.pending -= 1
            conv.all_done.set()
            await self._mark_stream_done(conv)
            self.log.info("stream conversation closed: id=%s", conv.conv_id)

    @staticmethod
    async def _publish(conv: _Conversation, chunk: StreamChunk) -> None:
        """把一个流式块追加到会话的块列表，并唤醒所有订阅者。"""
        async with conv.stream_cond:
            conv.chunks.append(chunk)
            conv.stream_cond.notify_all()

    @staticmethod
    async def _mark_stream_done(conv: _Conversation) -> None:
        """标记流式会话已结束：让还没读干净的订阅者能正常收尾退出。"""
        async with conv.stream_cond:
            conv.stream_done = True
            conv.stream_cond.notify_all()


# ---------------------------------------------------------------------------
# 冒烟测试：python -m core.codex.consumer（会真实请求模型并消耗配额）
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import sys

    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    from openai_codex.generated.v2_all import ReasoningEffort

    async def _demo() -> None:
        agent = CodexAgent(default_effort=ReasoningEffort.low)
        async with agent:
            hub = CodexConversationHub(agent, max_concurrent=3)
            await hub.start()
            try:
                # 1) 动态批量开启 N 个会话（这里演示 4 个，可多可少）
                c_explain = await hub.submit(
                    "用一句话解释 Python 的 GIL。", task_type="explain"
                )
                c_multi = await hub.submit(
                    "什么是 asyncio？", task_type="multi_turn"
                )
                c_stream = await hub.submit(
                    "列举三个设计模式并各用一句话说明。",
                    task_type="stream", stream=True,
                )
                c_qa = await hub.submit(
                    "Python 3.13 的 GIL 有变化吗？", task_type="qa"
                )

                # 2) 多轮续接：复用 c_multi 的会话线程追问两次
                await hub.send(c_multi, "那它和多线程的区别是什么？")
                await hub.send(c_multi, "用一句话总结。")

                # 3) 订阅流式会话
                async def watch() -> None:
                    async for chunk in hub.stream(c_stream):
                        if chunk.type == "delta":
                            print(chunk.text, end="", flush=True)
                        elif chunk.type == "done":
                            print("\n[流式会话结束]")

                watcher = asyncio.create_task(watch())

                # 4) 等其余会话结果
                others = await asyncio.gather(
                    hub.result(c_explain),
                    hub.result(c_multi),
                    hub.result(c_qa),
                )
                await watcher

                print("\n" + "=" * 60)
                for r in others:
                    print(f"[{r.conv_id}] {r.status} 轮次={len(r.turns)} "
                          f"{r.task_type}")
                    for i, t in enumerate(r.turns, 1):
                        print(f"    第{i}轮: {t.text[:50] if t.text else t.structured}")
                print("会话状态快照:", await hub.all_status())
            finally:
                await hub.close_all()

    raise SystemExit(asyncio.run(_demo()))
