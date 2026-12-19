"""StepRunner（0.8.0）—— 单轮（工作流步骤）执行的统一内核。

聊天已有 :class:`ConversationRunner` 负责多轮编排；工作流步骤仍分散在
Django 工作流、容器 Codex 执行器、容器 DSH 执行器三处各自消费事件。
本模块把「单轮执行」的公共部分收拢起来：

- 事件消费：统一走 :func:`iter_session_events`（strict 终态契约）；
- 结果归集：最终回复 / 文本字数 / 终态 status / usage / 工具事件 / thread_id；
- 可选注入 :class:`TaskContext` 与技能；
- 取消 / 超时沿用底层异常类型（``HarnessError`` 子类），不吞异常。

``StepRunner.run()`` 面向持有 ``TaskAgentScope`` 的调用方（Django 工作流）；
``StepRunner.run_chat()`` 面向已经建好会话的调用方（容器 Codex/DSH 执行器）。
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .events import AgentEvent, EventType, iter_session_events
from .handoff import TaskContext
from .terminal import DEFAULT_CLOSE_TIMEOUT, DEFAULT_DRAIN_TIMEOUT, TerminalStream

logger = logging.getLogger(__name__)

__all__ = ["StepRequest", "StepOutcome", "StepRunner"]

OnEvent = Callable[[AgentEvent], Any]


@dataclass
class StepRequest:
    """单步执行输入（工作流步骤 / 容器 job）。"""

    prompt: str
    backend: str = ""
    skills: tuple[str, ...] = ()
    timeout: float | None = None
    task_context: TaskContext | dict[str, Any] | None = None
    thread_id: str = ""
    cwd: str = ""
    model: str = ""
    sandbox: str = ""
    # 兼容旧调用：部分基座（codex）的 stream 支持逐轮传 skills 参数；
    # 需要透传时显式给出（默认 None = 不传）。
    stream_skills: Any = None


@dataclass
class StepOutcome:
    """单步执行结果（统一口径）。"""

    reply: str = ""
    status: str = ""
    text_chars: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    thread_id: str = ""
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    content: str = ""


class StepRunner:
    """单轮执行内核：可按 scope 建会话，或直接消费已打开的 chat。"""

    def __init__(self, scope: Any = None, *, keep_system_skills: bool = False) -> None:
        self.scope = scope
        self.keep_system_skills = bool(keep_system_skills)

    @staticmethod
    async def _emit(on_event: OnEvent | None, event: AgentEvent) -> None:
        if on_event is None:
            return
        try:
            result = on_event(event)
            if inspect.isawaitable(result):
                await result
        except Exception:  # noqa: BLE001 - 通知失败不能中断执行
            logger.warning("StepRunner 事件回调失败", exc_info=True)

    @classmethod
    async def run_chat(
        cls,
        chat: Any,
        request: StepRequest,
        *,
        on_event: OnEvent | None = None,
        apply_skills: bool = False,
        keep_system_skills: bool = False,
        drain_timeout: float = DEFAULT_DRAIN_TIMEOUT,
        close_timeout: float = DEFAULT_CLOSE_TIMEOUT,
    ) -> StepOutcome:
        """消费已打开 chat 的一轮事件，返回统一 StepOutcome。

        终态规则由 :class:`~agent_harness.terminal.TerminalPolicy` 统一保证
        （0.9.0）：首个终态生效，其后事件一律拒收；失败 / 取消终态一定抛异常
        而**不会**返回 outcome（修复「失败后补发 completed 被当成成功」）；
        返回前显式关闭上游流，不依赖 GC 时机。
        """
        roots = tuple(str(s) for s in (request.skills or ()) if str(s).strip())
        if apply_skills:
            applier = getattr(chat, "apply_skills", None)
            if applier is not None:
                try:
                    await applier(list(roots))
                except Exception:  # noqa: BLE001 - 技能失败不拖垮整步
                    logger.warning("步骤技能注入失败（继续执行）", exc_info=True)
            enforcer = getattr(chat, "enforce_skill_selection", None)
            if enforcer is not None:
                try:
                    await enforcer(
                        roots, keep_system_skills=keep_system_skills,
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("步骤技能收敛失败（继续执行）", exc_info=True)

        prompt = str(request.prompt or "")
        task = TaskContext.coerce(request.task_context)
        if task and not task.is_empty():
            rendered = task.render()
            if rendered:
                prompt = f"{rendered}\n\n{prompt}"

        kwargs: dict[str, Any] = {}
        if request.timeout is not None:
            kwargs["timeout"] = request.timeout
        if request.stream_skills is not None:
            kwargs["skills"] = request.stream_skills

        outcome = StepOutcome(
            thread_id=str(getattr(chat, "thread_id", "") or request.thread_id or ""),
        )
        # 按 (turn, step) 分段累计正文：text.delta 追加、text.replace 整段替换，
        # 保证重试/丢片/重复事件后 outcome.content 与模型最终文本一致。
        text_segments: dict[Any, str] = {}
        text_order: list[Any] = []

        def _text_key(data: dict[str, Any]) -> Any:
            turn, step = data.get("turn"), data.get("step")
            if (
                isinstance(turn, int) and not isinstance(turn, bool)
                and isinstance(step, int) and not isinstance(step, bool)
            ):
                return (turn, step)
            return None

        # 终态策略统一交给 TerminalStream：首个终态生效 + 一致异常 + 显式关闭。
        async with TerminalStream(
            iter_session_events(chat, prompt, backend=request.backend, **kwargs),
            drain_timeout=drain_timeout, close_timeout=close_timeout,
        ) as events:
            async for ev in events:
                await cls._emit(on_event, ev)
                if ev.type is EventType.TEXT_DELTA:
                    text = str(ev.data.get("text") or "")
                    if text:
                        key = _text_key(ev.data)
                        if key not in text_segments:
                            text_order.append(key)
                            text_segments[key] = ""
                        text_segments[key] += text
                        outcome.text_chars += len(text)
                elif ev.type is EventType.TEXT_REPLACE:
                    key = _text_key(ev.data)
                    if key not in text_segments:
                        text_order.append(key)
                    text_segments[key] = str(ev.data.get("text") or "")
                elif ev.type in (EventType.TOOL_COMPLETED, EventType.TOOL_FAILED):
                    item = {"type": ev.type.value}
                    item.update(dict(ev.data))
                    outcome.tool_events.append(item)
                elif ev.type is EventType.TURN_COMPLETED:
                    outcome.status = str(ev.data.get("status") or "")
                    usage = ev.data.get("usage")
                    outcome.usage = dict(usage) if isinstance(usage, dict) else {}
                    outcome.reply = str(ev.data.get("text") or "")

        outcome.content = "".join(text_segments[k] for k in text_order)
        outcome.text_chars = len(outcome.content)
        if not outcome.reply and outcome.content:
            outcome.reply = outcome.content
        outcome.thread_id = str(
            getattr(chat, "thread_id", "") or outcome.thread_id
        )
        return outcome

    async def run(
        self,
        request: StepRequest,
        *,
        config: dict[str, Any] | None = None,
        on_event: OnEvent | None = None,
    ) -> StepOutcome:
        """按 scope 取 agent、开一轮会话并消费事件（工作流入口用）。"""
        if self.scope is None:
            raise RuntimeError("StepRunner.run 需要 scope（TaskAgentScope）")
        getter = self.scope.get(request.backend, config=config)
        agent = await getter if inspect.isawaitable(getter) else getter
        session_kwargs: dict[str, Any] = {
            "thread_id": request.thread_id or None,
            "cwd": request.cwd or None,
            "model": request.model or None,
        }
        if request.skills:
            session_kwargs["skills"] = list(request.skills)
        if request.sandbox:
            session_kwargs["sandbox"] = request.sandbox
        async with agent.session(**session_kwargs) as chat:
            return await self.run_chat(
                chat, request, on_event=on_event, apply_skills=True,
                keep_system_skills=self.keep_system_skills,
            )
