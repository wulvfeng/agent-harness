"""LlmSession（阶段 D + 1.7 P1-1/2/3/7 修复）—— 通用 LLM 直连会话。

关键语义：
- 历史：基础历史每轮都带 + 仅成功轮次入历史 + 可配置预算裁剪（history.py）；
- 完成：必须收到有效完成信号（finish_reason / response.completed /
  message_stop / [DONE]）；工具请求 / 长度限制 / 内容过滤 / 拒绝 → 明确失败；
- 超时：单次 timeout 优先于配置默认，覆盖整个 turn 的 deadline（心跳/零碎
  事件不能延长）；超时关闭实际 HTTP 请求、不写历史、不遗留后台任务；
- 取消：cancel() 置位本轮 cancel_event，transport 立即中断阻塞中的网络读取
  （含非流式 ask）；取消不生成 TURN_COMPLETED、不写历史、不污染下一轮；
- 并发：同一会话串行（asyncio.Lock），不同会话并行；每轮独立 cancel_event，
  不覆盖其他运行中请求的取消对象。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
import uuid
from contextlib import asynccontextmanager, suppress
from typing import Any, AsyncIterator

from ...errors import (
    HarnessCancelledError,
    HarnessError,
    HarnessIncompleteTurnError,
    HarnessTimeoutError,
    HarnessTurnFailedError,
    HarnessUnsupportedCapabilityError,
)
from ...events import AgentEvent, EventType
from ...text_accumulator import TextAccumulator
from . import providers
from .config import max_history_chars, max_history_turns, request_timeout
from .history import ConversationHistory
from .sse import SseDecoder
from .transport import LlmCancelled, _race

logger = logging.getLogger(__name__)

_UNSET = object()
#: 提前关闭/取消/异常时关闭内部流的等待边界（防止恶意阻塞清理卡住会话锁）
_STREAM_CLEANUP_TIMEOUT = 1.0


def _consume_task_exception(task: asyncio.Task) -> None:
    if task.done() and not task.cancelled():
        with suppress(BaseException):
            task.exception()


async def _close_asyncgen_bounded(obj: Any, timeout: float = _STREAM_CLEANUP_TIMEOUT) -> None:
    """有界关闭异步生成器/迭代器；清理失败不覆盖调用方原始错误。"""
    if obj is None:
        return
    aclose = getattr(obj, "aclose", None)
    if not callable(aclose):
        return
    try:
        close_awaitable = aclose()
    except Exception:  # noqa: BLE001
        logger.debug("LLM 流清理调用失败（忽略）")
        return
    if not inspect.isawaitable(close_awaitable):
        return
    task = asyncio.ensure_future(close_awaitable)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        if not task.done():
            task.cancel()
            task.add_done_callback(_consume_task_exception)
        raise
    if task in done:
        with suppress(BaseException):
            task.result()
        return
    # 超时：取消清理任务但不无限等待（恶意清理可能吞取消/阻塞）
    task.cancel()
    task.add_done_callback(_consume_task_exception)
    with suppress(BaseException):
        done2, _ = await asyncio.wait({task}, timeout=0.05)
        if task in done2:
            with suppress(BaseException):
                task.result()
    logger.warning("LLM 流清理超时（%.1fs），已停止等待", timeout)


async def _close_iterable_resources(
    iterable: Any, iterator: Any = None,
    timeout: float = _STREAM_CLEANUP_TIMEOUT,
) -> None:
    """区分 iterable 与 iterator：不同时两者各自有界清理，同一对象仅关闭一次。

    清理顺序与流式路径一致：先关闭迭代器，再关闭外层可迭代对象。清理异常
    被有界辅助吞掉不覆盖调用方原始错误；仅当清理期间调用方被取消时，在完成
    其余资源尝试后重新抛出取消，避免留下半清理状态。
    """
    targets: list[Any] = []
    seen: set[int] = set()
    for obj in (iterator, iterable):
        if obj is None:
            continue
        oid = id(obj)
        if oid in seen:
            continue
        seen.add(oid)
        targets.append(obj)
    pending: BaseException | None = None
    for obj in targets:
        try:
            await _close_asyncgen_bounded(obj, timeout)
        except BaseException as exc:  # noqa: BLE001 - 保留取消并继续清理其余
            if pending is None:
                pending = exc
    if pending is not None:
        raise pending


async def _close_sync_bounded(obj: Any, timeout: float = _STREAM_CLEANUP_TIMEOUT) -> None:
    """有界调用同步对象的 close()（放到线程，避免阻塞事件循环）。"""
    close = getattr(obj, "close", None)
    if not callable(close):
        return
    try:
        coro = asyncio.to_thread(close)
    except Exception:  # noqa: BLE001
        logger.debug("LLM 同步资源清理调度失败（忽略）")
        return
    task = asyncio.ensure_future(coro)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        if not task.done():
            task.add_done_callback(_consume_task_exception)
        raise
    if task in done:
        with suppress(BaseException):
            task.result()
        return
    task.add_done_callback(_consume_task_exception)
    logger.warning("LLM 同步资源清理超时（%.1fs），已停止等待", timeout)


class _SyncResourceState:
    """同步 iterable/iterator 清理协调：单次关闭，避免与线程中 next 并发。

    - 若线程中仍有 next 在执行，close 不会并发调用，而是登记待关闭，由
      next 返回的同一线程在退出时执行（不阻塞事件循环且不竞态）。
    - 每个对象按身份最多关闭一次；iterable 与 iterator 相同时只关一次。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_next = 0
        self._closed: set[int] = set()
        self._pending: list[Any] = []

    def enter_next(self) -> None:
        with self._lock:
            self._in_next += 1

    def leave_next(self) -> list[Any]:
        pending: list[Any] = []
        with self._lock:
            self._in_next -= 1
            if self._in_next == 0 and self._pending:
                pending = self._pending
                self._pending = []
        return pending

    @staticmethod
    def close_sync(obj: Any) -> None:
        close = getattr(obj, "close", None)
        if not callable(close):
            return
        try:
            result = close()
            # 同步 close 理论上返回 None；若误返回协程则关闭避免未等待告警
            if inspect.iscoroutine(result):
                result.close()
            elif inspect.isawaitable(result):
                close_awaitable = getattr(result, "close", None)
                if callable(close_awaitable):
                    close_awaitable()
        except Exception:  # noqa: BLE001
            logger.debug("LLM 同步资源清理失败（忽略）")

    def claim(self, obj: Any) -> str:
        """登记关闭；返回 'async' / 'deferred' / 'seen'。"""
        close = getattr(obj, "close", None)
        if not callable(close):
            return "seen"
        oid = id(obj)
        with self._lock:
            if oid in self._closed:
                return "seen"
            self._closed.add(oid)
            if self._in_next > 0:
                self._pending.append(obj)
                return "deferred"
            return "async"


async def _close_sync_resources(
    state: _SyncResourceState,
    iterable: Any,
    iterator: Any = None,
    timeout: float = _STREAM_CLEANUP_TIMEOUT,
) -> None:
    """清理同步 iterable 与 iterator：身份相同只关一次，独立资源分别收尾。"""
    for obj in (iterator, iterable):
        if obj is None:
            continue
        if state.claim(obj) == "async":
            await _close_sync_bounded(obj, timeout)


class _SyncIterToAsync:
    """把同步 iterable/iterator 包装为异步迭代器，并在结束时清理资源。

    next/iter 在线程池执行；超时或取消时若线程中的 next 尚未返回，close 会被
    延后到该 next 返回后在同一线程执行（无法强制中断阻塞的同步调用）。
    """

    def __init__(self, iterable: Any) -> None:
        self._iterable = iterable
        self._iterator: Any = None
        self._sentinel = object()
        self._state = _SyncResourceState()
        self._stopped = threading.Event()

    def __aiter__(self) -> "_SyncIterToAsync":
        return self

    async def __anext__(self) -> Any:
        state = self._state

        def _step() -> Any:
            state.enter_next()
            try:
                if self._stopped.is_set():
                    return self._sentinel
                if self._iterator is None:
                    self._iterator = iter(self._iterable)
                if self._stopped.is_set():
                    # iter() may have returned a new resource after aclose took its snapshot.
                    state.claim(self._iterator)
                    return self._sentinel
                return next(self._iterator, self._sentinel)
            finally:
                pending = state.leave_next()
                for obj in sorted(pending, key=lambda item: item is not self._iterator):
                    state.close_sync(obj)

        try:
            item = await asyncio.to_thread(_step)
        except BaseException:
            # 原异常（含超时取消/__iter__ 抛错/next 抛错）优先；清理异常不覆盖
            await self.aclose()
            raise
        if item is self._sentinel:
            await self.aclose()
            raise StopAsyncIteration
        return item

    async def aclose(self) -> None:
        self._stopped.set()
        await _close_sync_resources(
            self._state, self._iterable, self._iterator,
        )


def _wrap_sync_iterable(iterable: Any) -> _SyncIterToAsync:
    return _SyncIterToAsync(iterable)


def _accepted_kwargs(fn: Any, wanted: tuple[str, ...]) -> set[str]:
    """返回 fn 实际接受的关键字参数子集（兼容旧签名假 runtime / transport）。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return set(wanted)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return set(wanted)
    return {name for name in wanted if name in params}


def _aiter_sync(iterator: Any) -> _SyncIterToAsync:
    """兼容旧内部名称：返回带资源清理的同步→异步迭代器包装。"""
    return _SyncIterToAsync(iterator)


class LlmSession:
    """LLM 直连会话（满足 AgentSession 协议）。"""

    def __init__(
        self,
        runtime: Any,
        thread_id: str = "",
        cwd: str | None = None,
        model: str | None = None,
        history: str = "",
    ) -> None:
        self.runtime = runtime
        # 无外部 thread_id 时生成稳定逻辑会话 ID（不是服务端原生 ID）
        self.thread_id = str(thread_id or f"llm_{uuid.uuid4().hex}")
        self._is_logical_id = not bool(thread_id)
        self._cwd = cwd or ""
        self._model = model or ""
        cfg = getattr(runtime, "config", {}) or {}
        self._history = ConversationHistory(
            str(history or ""),
            max_turns=max_history_turns(cfg),
            max_chars=max_history_chars(cfg),
        )
        self._last_record: Any = None
        self._entered = False
        self._enter_count = 0
        self._turn_lock = asyncio.Lock()
        self._active_cancel: asyncio.Event | None = None
        self._last_active = time.monotonic()
        self.cancelled = False
        # P1-2：生命周期失效标记与唤醒事件（释放/淘汰/关闭后旧句柄永久失效）
        self._invalidated = False
        self._invalid_reason = ""
        self._life_abort = asyncio.Event()
        #: 第六轮 P1-3：上下文进入令牌（嵌套内层退出不改变；最外层退出撤销旧等待者）
        self._context_token = 0
        self._context_abort = asyncio.Event()
        rt_epoch = getattr(runtime, "_epoch", None)
        self._runtime_epoch = rt_epoch if isinstance(rt_epoch, int) else None

    def _touch(self) -> None:
        self._last_active = time.monotonic()
        touch = getattr(self.runtime, "_touch_session", None)
        if callable(touch):
            try:
                touch(self.thread_id)
            except Exception:  # noqa: BLE001
                pass

    def _is_usable(self) -> bool:
        if self._invalidated or self._life_abort.is_set():
            return False
        runtime = self.runtime
        if getattr(runtime, "_closing", False):
            return False
        if not getattr(runtime, "_started", True):
            return False
        rt_epoch = getattr(runtime, "_epoch", None)
        if (
            self._runtime_epoch is not None
            and isinstance(rt_epoch, int)
            and self._runtime_epoch != rt_epoch
        ):
            return False
        return True

    def _invalidation_error(self) -> RuntimeError:
        reason = self._invalid_reason
        if not reason:
            if getattr(self.runtime, "_closing", False):
                reason = "runtime_closing"
            elif not getattr(self.runtime, "_started", True):
                reason = "runtime_closed"
            else:
                reason = "invalidated"
        return RuntimeError(f"LLM 会话不可用（{reason}）")

    def _check_usable(self) -> None:
        if not self._is_usable():
            raise self._invalidation_error()

    def _invalidate(self, reason: str = "closed") -> None:
        self._invalidated = True
        if not self._invalid_reason:
            self._invalid_reason = str(reason or "closed")
        self._life_abort.set()
        self._abort_active()

    async def _acquire_turn(self, context: tuple[int, asyncio.Event] | None = None) -> None:
        """获取同会话锁：关闭/释放/失效/上下文退出可立即唤醒并清理等锁任务。

        拿到锁后再校验一次生命周期与上下文令牌，防止失效会话或已退出上下文
        的旧等待请求在锁释放后继续发请求。
        """
        self._check_usable()
        if context is not None and not self._context_valid(context):
            raise HarnessCancelledError("LLM 会话上下文已退出，等待请求已取消")
        lock = self._turn_lock
        if not lock.locked():
            await lock.acquire()
            if not self._is_usable():
                lock.release()
                raise self._invalidation_error()
            if context is not None and not self._context_valid(context):
                lock.release()
                raise HarnessCancelledError("LLM 会话上下文已退出，等待请求已取消")
            return
        acquire_task = asyncio.ensure_future(lock.acquire())
        abort_task = asyncio.ensure_future(self._life_abort.wait())
        ctx_abort_task: asyncio.Task | None = None
        wait_tasks: set[asyncio.Task] = {acquire_task, abort_task}
        if context is not None:
            ctx_abort_task = asyncio.ensure_future(context[1].wait())
            wait_tasks.add(ctx_abort_task)
        try:
            done, _pending = await asyncio.wait(
                wait_tasks, return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            acquire_task.cancel()
            abort_task.cancel()
            if ctx_abort_task is not None:
                ctx_abort_task.cancel()
            await asyncio.gather(
                *([acquire_task, abort_task] + ([ctx_abort_task] if ctx_abort_task else [])),
                return_exceptions=True,
            )
            self._release_if_acquired(acquire_task)
            raise
        ctx_aborted = ctx_abort_task is not None and ctx_abort_task in done
        if acquire_task in done and not acquire_task.cancelled():
            acquired = False
            try:
                acquired = bool(acquire_task.result())
            except Exception:  # noqa: BLE001
                acquired = False
            if not abort_task.done():
                abort_task.cancel()
                with suppress(BaseException):
                    await abort_task
            if ctx_abort_task is not None and not ctx_abort_task.done():
                ctx_abort_task.cancel()
                with suppress(BaseException):
                    await ctx_abort_task
            if acquired:
                if not self._is_usable():
                    lock.release()
                    raise self._invalidation_error()
                if context is not None and (
                    ctx_aborted or not self._context_valid(context)
                ):
                    lock.release()
                    raise HarnessCancelledError(
                        "LLM 会话上下文已退出，等待请求已取消"
                    )
                return
        else:
            if not abort_task.done():
                abort_task.cancel()
                with suppress(BaseException):
                    await abort_task
            if ctx_abort_task is not None and not ctx_abort_task.done():
                ctx_abort_task.cancel()
                with suppress(BaseException):
                    await ctx_abort_task
        acquire_task.cancel()
        with suppress(BaseException):
            await acquire_task
        self._release_if_acquired(acquire_task)
        if self._life_abort.is_set():
            raise HarnessCancelledError("LLM 会话已关闭/失效，等待请求已取消")
        if ctx_aborted or (
            context is not None and not self._context_valid(context)
        ):
            raise HarnessCancelledError("LLM 会话上下文已退出，等待请求已取消")
        raise HarnessCancelledError("LLM 会话已关闭/失效，等待请求已取消")

    def _context_snapshot(self) -> tuple[int, asyncio.Event]:
        return (self._context_token, self._context_abort)

    def _context_valid(self, context: tuple[int, asyncio.Event]) -> bool:
        token, event = context
        return bool(
            self._entered
            and token == self._context_token
            and event is self._context_abort
            and not event.is_set()
        )

    def _release_if_acquired(self, acquire_task: asyncio.Task) -> None:
        if acquire_task.done() and not acquire_task.cancelled():
            try:
                acquired = bool(acquire_task.result())
            except Exception:  # noqa: BLE001
                acquired = False
            if acquired and self._turn_lock.locked():
                self._turn_lock.release()

    @asynccontextmanager
    async def _turn(self, context: tuple[int, asyncio.Event] | None = None):
        current = asyncio.current_task()
        track = getattr(self.runtime, "_track_task", None)
        untrack = getattr(self.runtime, "_untrack_task", None)
        if callable(track) and current is not None:
            track(current)
        acquired = False
        try:
            await self._acquire_turn(context)
            acquired = True
            yield
        finally:
            if acquired:
                self._turn_lock.release()
            if callable(untrack) and current is not None:
                untrack(current)

    def _validate_explicit(self, skills: Any) -> None:
        if skills:
            req = tuple(str(s) for s in (skills or ()))
            if req:
                raise HarnessUnsupportedCapabilityError(
                    "skills",
                    f"LLM 后端不支持 Skills 注入（显式请求 {len(req)} 个）",
                    backend="llm",
                )

    def _abort_active(self) -> None:
        """Runtime 关闭时中止在途请求（置位本轮取消事件）。"""
        self.cancelled = True
        ev = self._active_cancel
        if ev is not None:
            ev.set()

    async def __aenter__(self) -> "LlmSession":
        self._check_usable()
        if self._enter_count == 0:
            self._context_token += 1
            self._context_abort = asyncio.Event()
        self._enter_count += 1
        self._entered = True
        return self

    async def __aexit__(self, *exc: Any) -> None:
        # 引用计数：嵌套上下文的内层退出不得取消外层仍在进行的调用（P2-7）
        if self._enter_count > 0:
            self._enter_count -= 1
        self._entered = self._enter_count > 0
        if self._enter_count == 0:
            # 最外层退出：撤销仍未发出的旧等待请求（令牌/事件失效）
            self._context_abort.set()
            # 退出最外层时通知在途请求取消（防止遗留后台连接）
            ev = self._active_cancel
            if ev is not None:
                ev.set()
            reclaim = getattr(self.runtime, "_on_session_exit", None)
            if callable(reclaim):
                with suppress(Exception):
                    reclaim(self)

    def _messages(self, prompt: str) -> list[dict[str, str]]:
        return self._history.messages(prompt)

    def _config_with_model(self, model: Any = _UNSET) -> dict[str, Any]:
        cfg = dict(self.runtime.config or {})
        chosen = self._model if model is _UNSET else model
        if chosen:
            cfg["model"] = chosen
        return cfg

    def _record_success(self, prompt: str, text: str) -> None:
        self._history.record(prompt, text)

    # ---- runtime 调用（兼容不同签名） ---------------------------------

    async def _open_stream(
        self,
        req: dict[str, Any],
        cancel_event: asyncio.Event,
        limit: float,
        deadline: float | None = None,
    ) -> Any:
        fn = self.runtime.send_stream
        accepted = _accepted_kwargs(fn, ("cancel_event", "timeout"))
        kwargs: dict[str, Any] = {}
        if "cancel_event" in accepted:
            kwargs["cancel_event"] = cancel_event
        if "timeout" in accepted:
            kwargs["timeout"] = limit

        async def _invoke() -> Any:
            result = fn(req, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            return result

        loop = asyncio.get_running_loop()
        if deadline is None:
            remaining = limit
        else:
            remaining = deadline - loop.time()
        if remaining <= 0:
            raise HarnessTimeoutError(f"LLM 请求超时（{limit}s）")
        try:
            async with asyncio.timeout(remaining):
                result = await _race(_invoke(), cancel_event)
        except TimeoutError as exc:
            raise HarnessTimeoutError(f"LLM 响应超时（{limit}s）") from exc
        except LlmCancelled as exc:
            raise HarnessCancelledError("LLM 请求已取消") from exc
        if hasattr(result, "__aiter__"):
            return result
        if isinstance(result, str):
            async def _one() -> AsyncIterator[str]:
                yield result
            return _one()
        return _aiter_sync(result)

    async def _call_nonstream(
        self, req: dict[str, Any], cancel_event: asyncio.Event, limit: float,
    ) -> str:
        fn = self.runtime.send_nonstream
        accepted = _accepted_kwargs(fn, ("timeout", "cancel_event"))
        kwargs: dict[str, Any] = {}
        if "timeout" in accepted:
            kwargs["timeout"] = limit
        if "cancel_event" in accepted:
            kwargs["cancel_event"] = cancel_event

        async def _invoke() -> Any:
            res = fn(req, **kwargs)
            if inspect.isawaitable(res):
                res = await res
            return res

        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit
        try:
            async with asyncio.timeout(limit):
                result = await _race(_invoke(), cancel_event)
        except TimeoutError as exc:
            raise HarnessTimeoutError(f"LLM 请求超时（{limit}s）") from exc
        except LlmCancelled as exc:
            raise HarnessCancelledError("LLM 请求已取消") from exc

        if isinstance(result, str):
            return result
        if isinstance(result, (bytes, bytearray)):
            return bytes(result).decode("utf-8", "replace")
        if not hasattr(result, "__aiter__"):
            # 自定义同步 transport 返回同步 iterable/iterator：包装后统一走
            # 有界资源清理（iterable 与 iterator 分别关闭，身份相同仅一次）
            result = _SyncIterToAsync(result)
        iterable = result
        it: Any = None
        parts: list[str] = []
        try:
            it = iterable.__aiter__()
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise HarnessTimeoutError(f"LLM 请求超时（{limit}s）")
                try:
                    async with asyncio.timeout(remaining):
                        item = await _race(it.__anext__(), cancel_event)
                except StopAsyncIteration:
                    break
                except TimeoutError as exc:
                    raise HarnessTimeoutError(f"LLM 请求超时（{limit}s）") from exc
                parts.append(str(item))
        except LlmCancelled as exc:
            raise HarnessCancelledError("LLM 请求已取消") from exc
        finally:
            await _close_iterable_resources(iterable, it)
        return "".join(parts)

    # ---- ask / stream -------------------------------------------------

    def ask(self, prompt: str, *, timeout: float | None = None, skills: Any = None):
        """发起非流式轮次（返回协程）。

        P1-4：在调用时就固定本轮模型，之后即使同 ID 别名在等待锁期间
        通过 ``runtime.session(model=...)`` 切换模型，已发起的轮次也按
        发起时模型执行；后续新请求才使用新模型。
        P1-3（第六轮）：同时固定当前上下文进入令牌；最外层上下文退出后
        旧等待请求被撤销，不能借重进的新上下文发请求。
        """
        model_snapshot = self._model
        context = self._context_snapshot()
        return self._ask_impl(prompt, timeout, skills, model_snapshot, context)

    async def _ask_impl(
        self,
        prompt: str,
        timeout: float | None,
        skills: Any,
        model_snapshot: str,
        context: tuple[int, asyncio.Event],
    ) -> str:
        if not self._entered:
            raise RuntimeError("LlmSession 未进入上下文，请先 async with")
        self._validate_explicit(skills)
        async with self._turn(context):
            self._touch()
            self.cancelled = False
            cancel_event = asyncio.Event()
            self._active_cancel = cancel_event
            try:
                cfg = self._config_with_model(model_snapshot)
                req = providers.build_request(
                    self.runtime.protocol, cfg, self._messages(prompt), stream=False,
                )
                limit = (
                    float(timeout) if timeout is not None
                    else request_timeout(cfg)
                )
                try:
                    body = await self._call_nonstream(req, cancel_event, limit)
                except HarnessError:
                    raise
                if cancel_event.is_set():
                    raise HarnessCancelledError("LLM 请求已取消")
                text, usage = providers.parse_nonstream(self.runtime.protocol, body)
                self._record_success(prompt, text)
                self._last_record = {"usage": usage}
                return text
            finally:
                self._active_cancel = None

    def stream_events(
        self,
        prompt: str,
        *,
        timeout: float | None = None,
        skills: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[AgentEvent]:
        self._validate_explicit(skills)
        allowed = {"yield_items", "drain_timeout"}
        for key, value in kwargs.items():
            if key in allowed or value is None:
                continue
            cap = {
                "model": "model", "sandbox": "sandbox",
                "mcp_servers": "mcp", "mcpServers": "mcp",
                "tools": "tools", "effort": "effort",
                "reasoning_effort": "effort",
                "approval_mode": "approval_mode",
                "approval_policy": "approval_mode",
            }.get(key)
            if cap:
                raise HarnessUnsupportedCapabilityError(
                    cap,
                    f"LLM 后端不支持逐轮 {key} 参数（fail-fast）",
                    backend="llm",
                )
            raise TypeError(f"stream_events() got unexpected keyword argument {key!r}")
        return self.stream(
            prompt, timeout=timeout, skills=skills,
            yield_items=bool(kwargs.get("yield_items", False)),
        )

    async def _stream_impl(
        self,
        prompt: str,
        timeout: float | None,
        skills: Any,
        yield_items: bool,
        model_snapshot: str,
        context: tuple[int, asyncio.Event],
    ) -> AsyncIterator[AgentEvent]:
        if not self._entered:
            raise RuntimeError("LlmSession 未进入上下文，请先 async with")
        self._validate_explicit(skills)
        async with self._turn(context):
            self._touch()
            self.cancelled = False
            cancel_event = asyncio.Event()
            self._active_cancel = cancel_event
            inner: Any = None
            try:
                inner = self._turn_stream(
                    prompt, timeout, cancel_event, model_snapshot,
                )
                async for ev in inner:
                    yield ev
            finally:
                # 第六轮 P2-5：释放会话锁前显式完成内部流清理（有界、幂等、
                # 不覆盖原始错误），不能依赖异步生成器延迟终结/垃圾回收。
                try:
                    if inner is not None:
                        await _close_asyncgen_bounded(inner)
                finally:
                    self._active_cancel = None

    def stream(
        self,
        prompt: str,
        *,
        timeout: float | None = None,
        skills: Any = None,
        yield_items: bool = False,
    ) -> AsyncIterator[AgentEvent]:
        """发起流式轮次（返回异步生成器）；在调用时固定模型与上下文令牌。"""
        model_snapshot = self._model
        context = self._context_snapshot()
        return self._stream_impl(
            prompt, timeout, skills, yield_items, model_snapshot, context,
        )

    async def _turn_stream(
        self,
        prompt: str,
        timeout: float | None,
        cancel_event: asyncio.Event,
        model_snapshot: str,
    ) -> AsyncIterator[AgentEvent]:
        protocol = self.runtime.protocol
        session_id = self.thread_id
        backend = "llm"
        cfg = self._config_with_model(model_snapshot)
        req = providers.build_request(
            protocol, cfg, self._messages(prompt), stream=True,
        )
        limit = float(timeout) if timeout is not None else request_timeout(cfg)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit

        acc = TextAccumulator()
        parser = providers.create_stream_parser(protocol)
        decoder = SseDecoder()
        usage: dict[str, Any] | None = None
        completion_seen = False
        done_kind = ""
        terminal_emitted = False
        lines: Any = None
        it: Any = None

        def handle(res: providers.ChunkResult) -> list[AgentEvent]:
            nonlocal usage, completion_seen, done_kind
            out: list[AgentEvent] = []
            if res.usage:
                usage = res.usage
                out.append(AgentEvent(
                    type=EventType.USAGE_UPDATED, session_id=session_id,
                    backend=backend, data={"usage": res.usage},
                ))
            if res.delta:
                ev = AgentEvent(
                    type=EventType.TEXT_DELTA, session_id=session_id,
                    backend=backend, data={"text": res.delta},
                )
                acc.apply(ev)
                out.append(ev)
            if res.status == "error":
                raise HarnessTurnFailedError(
                    res.error or "LLM 流返回错误",
                    error=res.error or "llm_stream_error",
                    error_type=res.error_type or "llm_stream_error",
                )
            if res.status == "done":
                completion_seen = True
                done_kind = res.done_kind
            return out

        try:
            lines = await self._open_stream(req, cancel_event, limit, deadline)
            it = lines.__aiter__()
            while not decoder.done:
                if cancel_event.is_set():
                    raise HarnessCancelledError("LLM 请求已取消")
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise HarnessTimeoutError(f"LLM 响应超时（{limit}s）")
                try:
                    async with asyncio.timeout(remaining):
                        raw = await _race(it.__anext__(), cancel_event)
                except StopAsyncIteration:
                    break
                except TimeoutError as exc:
                    raise HarnessTimeoutError(
                        f"LLM 响应超时（{limit}s）"
                    ) from exc
                except LlmCancelled as exc:
                    raise HarnessCancelledError("LLM 请求已取消") from exc
                frame = decoder.feed(str(raw))
                if frame is None:
                    continue
                for ev in handle(parser.feed(frame.event, frame.data)):
                    yield ev
            tail = decoder.finish()
            if tail is not None:
                for ev in handle(parser.feed(tail.event, tail.data)):
                    yield ev

            if cancel_event.is_set():
                raise HarnessCancelledError("LLM 请求已取消")
            if decoder.done and not completion_seen:
                for ev in handle(parser.on_stream_marker()):
                    yield ev

            if not completion_seen:
                raise HarnessIncompleteTurnError(
                    "LLM 流结束但无有效完成信号（finish_reason / completed / message_stop）"
                )
            if done_kind != providers.DONE_NORMAL:
                raise HarnessTurnFailedError(
                    f"LLM 未完成（{done_kind}）：首版不支持工具/长度限制/内容过滤",
                    error=done_kind, error_type="LlmUnsupportedCompletion",
                )

            text = acc.text()
            # P1-4：纯文本 LLM 没有有效正文（空 / 纯空白）不得伪造成功
            if not providers.has_meaningful_text(text):
                raise HarnessIncompleteTurnError(
                    f"LLM 返回空响应或缺少正文（{protocol}）"
                )
            self._record_success(prompt, text)
            data: dict[str, Any] = {"status": "completed", "text": text}
            if usage:
                data["usage"] = usage
            terminal_emitted = True
            yield AgentEvent(
                type=EventType.TURN_COMPLETED, session_id=session_id,
                backend=backend, data=data,
            )
        except (GeneratorExit, asyncio.CancelledError):
            cancel_event.set()
            raise
        except HarnessCancelledError:
            if not terminal_emitted:
                yield AgentEvent(
                    type=EventType.TURN_CANCELLED, session_id=session_id,
                    backend=backend, data={"reason": "cancelled"},
                )
            raise
        except HarnessTurnFailedError as exc:
            if not terminal_emitted:
                yield AgentEvent(
                    type=EventType.TURN_FAILED, session_id=session_id,
                    backend=backend, data={
                        "error": str(exc) or "LLM 流失败",
                        "error_type": getattr(exc, "error_type", "") or type(exc).__name__,
                    },
                )
            raise
        except HarnessTimeoutError as exc:
            if not terminal_emitted:
                yield AgentEvent(
                    type=EventType.TURN_FAILED, session_id=session_id,
                    backend=backend, data={
                        "error": str(exc), "error_type": "HarnessTimeoutError",
                    },
                )
            raise
        except HarnessIncompleteTurnError as exc:
            if not terminal_emitted:
                yield AgentEvent(
                    type=EventType.TURN_FAILED, session_id=session_id,
                    backend=backend, data={
                        "error": str(exc),
                        "error_type": "HarnessIncompleteTurnError",
                    },
                )
            raise
        except Exception as exc:  # noqa: BLE001 - 未分类异常统一归类，不伪装成功
            if cancel_event.is_set():
                if not terminal_emitted:
                    yield AgentEvent(
                        type=EventType.TURN_CANCELLED, session_id=session_id,
                        backend=backend, data={"reason": "cancelled"},
                    )
                raise HarnessCancelledError("LLM 请求已取消") from exc
            if not terminal_emitted:
                yield AgentEvent(
                    type=EventType.TURN_FAILED, session_id=session_id,
                    backend=backend, data={
                        "error": f"{type(exc).__name__}: {exc}",
                        "error_type": type(exc).__name__,
                    },
                )
            raise
        finally:
            self._last_record = {"usage": usage}
            if lines is not None or it is not None:
                await _close_iterable_resources(lines, it)

    async def cancel(self, reason: str = "user") -> None:
        """取消当前进行中的轮次（中断阻塞中的 HTTP 请求）；不影响下一轮。"""
        self.cancelled = True
        ev = self._active_cancel
        if ev is not None:
            ev.set()
