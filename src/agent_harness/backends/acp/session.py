"""AcpSession（阶段 C，1.7 取消/超时/并发/恢复修复 + 第三轮 P1/P2 修复）。

一轮 prompt 的事件流：
1. 同一原生 sessionId 用互斥锁串行（跨包装对象共享），不同会话并行；
2. 拿到锁后**重新检查**会话安全状态（修复 P1-5 的锁前检查竞态）；
3. 发 prompt（异步 task），同时等「prompt 完成」「收到 update」「本轮取消」
   三者之一——任一先到即唤醒，避免 prompt 已完成却空等整个 timeout；
4. 整体 deadline 控制本轮总时长（心跳/零碎事件不能无限延长）；
5. 每轮独立取消状态（cancel_event）：用户 cancel() 被接受后该轮**绝不**再进入
   正常成功终态（即使远端忽略取消并返回 end_turn）；已提交的成功终态不被迟到
   取消覆盖；
6. 异常路径统一清理：超时 / 用户取消 / 调用方提前 aclose / 外部任务取消 /
   断流都会发送 session/cancel（有界等待远端确认）；无法确认远端停止则
   按原生 session ID 标记不可安全复用，禁止续用旧会话；
7. 清理过程不覆盖原始异常；每轮最多发送一次取消；迟到事件在下一轮开始前
   清空，且不可复用会话直接拒绝新任务；
8. 队列溢出（无法保真合并）由 UpdateRouter 标记，本轮在收尾前判定为不完整
   失败，绝不允许残缺正文以成功终态结束；
9. 会话退出策略（P2-4）：支持原生恢复的 Agent 退出上下文时保留远端原生会话
   （只释放本地包装/队列），不支持恢复或已不可复用时才关闭原生会话。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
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
from ...terminal import TerminalPolicy
from ...text_accumulator import TextAccumulator
from .config import prompt_timeout, session_close_policy, stop_grace
from .events import map_session_update, map_stop_reason, stop_reason_of
from .transport import text_block

logger = logging.getLogger(__name__)

_CANCEL_TIMEOUT = 2.0


class AcpSessionConflictError(RuntimeError, ValueError):
    """ACP 会话冲突（重复进入 / cwd 不一致 / 原生 sessionId 冲突）。"""


class AcpSession:
    """ACP 会话（满足 AgentSession 协议）。"""

    def __init__(
        self,
        runtime: Any,
        thread_id: str = "",
        cwd: str | None = None,
        skills: Any = None,
        sandbox: Any = None,
        model: str | None = None,
    ) -> None:
        self.runtime = runtime
        self.thread_id = str(thread_id or "")
        self._requested_thread_id = self.thread_id
        self._is_temporary = not bool(thread_id)
        # P1-1：绑定创建时的 Runtime 代际；close/restart 后旧句柄永久失效
        gen = getattr(runtime, "_generation", None)
        self._runtime_generation = gen if isinstance(gen, int) else 0
        self._cwd = cwd or ""
        self._skills = tuple(str(s) for s in (skills or ())) if skills else ()
        self._sandbox = sandbox
        self._model = model or ""
        self._last_record: Any = None
        self._native_id: str = ""
        self._temporary_key: str = ""
        self.cancelled = False
        self._unsafe_local = False
        self._native_closed = False
        #: 显式 close_native 后对象永久退役：任何重入在发出 RPC 前拒绝
        self._permanently_closed = False
        self._entered = False
        #: 上下文进入令牌（第六轮 P1-3）：最外层进入/退出使旧等待请求失效
        self._context_token = 0
        self._entry_abort = asyncio.Event()
        #: 是否命中原生恢复（False = 新建会话，含恢复不支持/会话不存在）
        self.resumed = False
        self.resume_reason = ""
        #: 恢复成功不代表历史已重放（ACP load/resume 语义）
        self.history_replayed = False
        #: 当前是否有进行中的轮次 / 本轮是否已发送取消
        self._turn_active = False
        self._turn_cancel_sent = False
        self._turn_cancel_ok = False
        self._turn_cancel_task: asyncio.Task | None = None
        #: 本轮独立取消事件（cancel() 置位；_prompt_stream 同时等待它）
        self._turn_cancel_event: asyncio.Event | None = None
        #: 轮次状态机：idle | running | cancelling | completed | failed
        self._turn_state = "idle"
        #: 最近一次中止的观测结果（是否已发取消通知 / 远端是否确认停止）
        self.last_abort_notified = False
        self.last_abort_confirmed = False

    # ---- 安全状态（按真实原生 session ID 管理）--------------------------

    @property
    def _unsafe_to_reuse(self) -> bool:
        return self._unsafe_for(self._native_id)

    def _unsafe_for(self, session_id: str) -> bool:
        """按指定原生 ID 判断是否不可安全复用（本对象状态只适用于其当前 ID）。"""
        sid = str(session_id or "")
        if sid and self._native_id == sid and (
            self._unsafe_local or self._native_closed
        ):
            return True
        check = getattr(self.runtime, "is_unsafe", None)
        if callable(check) and sid:
            try:
                return bool(check(sid))
            except Exception:  # noqa: BLE001
                return False
        return False

    @_unsafe_to_reuse.setter
    def _unsafe_to_reuse(self, value: bool) -> None:
        self._unsafe_local = bool(value)
        if value and self._native_id and not self._is_stale():
            mark = getattr(self.runtime, "mark_unsafe", None)
            if callable(mark):
                mark(self._native_id)

    @property
    def resume_invalidated(self) -> bool:
        """会话是否已不可安全复用（用于 SessionState 持久化）。"""
        return bool(self._unsafe_to_reuse or self._native_closed)

    def _can_resume(self) -> bool:
        """该 Agent 是否声明支持原生会话恢复（load / resume）。"""
        caps = getattr(self.runtime, "negotiated_capabilities", None)
        if caps is not None:
            return bool(
                getattr(caps, "load_session", False)
                or getattr(caps, "resume_session", False)
            )
        eff = getattr(self.runtime, "effective_capabilities", None)
        if eff is not None:
            return bool(getattr(eff, "resume", False))
        return False

    # ---- 上下文管理 ---------------------------------------------------

    def _is_stale(self) -> bool:
        """Runtime 是否已关闭/重启（旧本地句柄必须永久失效，P1-1）。"""
        gen = getattr(self.runtime, "_generation", None)
        return isinstance(gen, int) and gen != self._runtime_generation

    def _check_handle(self) -> None:
        if self._is_stale():
            raise RuntimeError(
                "ACP 会话句柄已失效（Runtime 已关闭或重启），请新建会话"
            )
        if getattr(self.runtime, "_closing", False):
            raise RuntimeError("AcpRuntime 正在关闭，禁止操作会话")
        if getattr(self.runtime, "_started", True) is False:
            raise RuntimeError("AcpRuntime 未启动，请先 await start()")

    def _bind(self, old_key: str, new_id: str) -> None:
        bind = getattr(self.runtime, "bind_session", None)
        if callable(bind):
            bind(old_key, new_id, self)

    def _entry_snapshot(self) -> tuple[int, asyncio.Event]:
        return (self._context_token, self._entry_abort)

    def _entry_valid(self, snapshot: tuple[int, asyncio.Event]) -> bool:
        token, event = snapshot
        return bool(
            self._entered
            and token == self._context_token
            and event is self._entry_abort
            and not event.is_set()
        )

    def _register_context(self, sid: str) -> None:
        fn = getattr(self.runtime, "register_session_context", None)
        if callable(fn) and sid:
            fn(sid, self)

    def _unregister_context(self, sid: str) -> None:
        fn = getattr(self.runtime, "unregister_session_context", None)
        if callable(fn) and sid:
            fn(sid, self)

    def _register_turn(self, sid: str) -> None:
        fn = getattr(self.runtime, "register_session_turn", None)
        if callable(fn) and sid:
            fn(sid, self)

    def _unregister_turn(self, sid: str) -> None:
        fn = getattr(self.runtime, "unregister_session_turn", None)
        if callable(fn) and sid:
            fn(sid, self)

    def _runtime_is_idle(self, sid: str) -> bool:
        fn = getattr(self.runtime, "session_is_idle", None)
        if callable(fn):
            return bool(fn(sid))
        return True

    def _runtime_has_other_active(self, sid: str) -> bool:
        fn = getattr(self.runtime, "session_has_other_active", None)
        if callable(fn):
            return bool(fn(sid, self))
        return False

    def _runtime_is_active_context(self, sid: str) -> bool:
        fn = getattr(self.runtime, "session_is_active_context", None)
        if callable(fn):
            return bool(fn(sid, self))
        return bool(self._entered)

    def _runtime_cache_owned_by_other(self, sid: str) -> bool:
        fn = getattr(self.runtime, "session_cache_owned_by_other", None)
        if callable(fn):
            return bool(fn(sid, self))
        return False

    async def _drop_router(self, sid: str) -> None:
        if self._is_stale() or not sid:
            return
        runtime = self.runtime
        token = None
        token_fn = getattr(runtime, "connection_token", None)
        if callable(token_fn):
            try:
                token = token_fn()
            except Exception:  # noqa: BLE001
                token = None
        drop_token = getattr(runtime, "_drop_session_queue_token", None)
        if token is not None and callable(drop_token):
            with suppress(Exception):
                await drop_token(sid, token)
            return
        router = getattr(runtime, "router", None)
        drop = getattr(router, "drop", None)
        if callable(drop):
            with suppress(Exception):
                await drop(sid)

    async def __aenter__(self) -> "AcpSession":
        self._check_handle()
        if self._permanently_closed:
            raise RuntimeError("ACP 会话已永久关闭，请新建会话")
        if self._entered:
            raise AcpSessionConflictError(
                "ACP 会话已在上下文中，不能重复进入"
            )
        self._entered = True
        self._context_token += 1
        self._entry_abort = asyncio.Event()
        entry_abort = self._entry_abort
        registered_key = ""
        if self.thread_id:
            registered_key = self.thread_id
            self._register_context(registered_key)
        try:
            result = await self._enter()
        except BaseException:
            self._entered = False
            entry_abort.set()
            if registered_key:
                self._unregister_context(registered_key)
            if not self._is_stale():
                if registered_key:
                    await self._cleanup_failed_enter(registered_key)
                elif self._temporary_key:
                    release = getattr(self.runtime, "release_session", None)
                    if callable(release):
                        with suppress(Exception):
                            release(self._temporary_key, self)
            raise
        final_sid = self._native_id or self.thread_id
        if final_sid and registered_key != final_sid:
            if registered_key:
                self._unregister_context(registered_key)
            self._register_context(final_sid)
        return result

    async def _cleanup_failed_enter(self, sid: str) -> None:
        if not sid or self._runtime_has_other_active(sid):
            return
        if not self._runtime_is_idle(sid) or self._runtime_cache_owned_by_other(sid):
            return
        # 同 ID 正在关闭/共享关闭任务仍 inflight：失败进入不得清理其队列/归属
        is_closing = getattr(self.runtime, "is_session_closing", None)
        if callable(is_closing):
            try:
                if is_closing(sid):
                    return
            except Exception:  # noqa: BLE001
                pass
        release = getattr(self.runtime, "release_session", None)
        if callable(release):
            with suppress(Exception):
                release(sid, self)
        await self._drop_router(sid)

    def _adopt_native_id(
        self, native_id: str, *, resumed: bool, reason: str = "",
    ) -> None:
        """采用新原生 ID 时重置该对象上仅属于旧 ID 的本地状态。"""
        self._native_id = native_id
        self.thread_id = native_id
        self._native_closed = False
        self._unsafe_local = False
        self.resumed = resumed
        self.resume_reason = reason

    def _guard_native_switch(self, old_tid: str) -> None:
        """真实原生 ID 即将切换为新 ID 前：旧轮次/旧锁仍活动则拒绝。"""
        runtime = self.runtime
        if not self._native_id or old_tid != self._native_id:
            return
        has_work = getattr(runtime, "session_has_active_work", None)
        if callable(has_work):
            try:
                busy = bool(has_work(old_tid))
            except Exception:  # noqa: BLE001
                busy = False
            if busy:
                raise AcpSessionConflictError(
                    "旧原生会话仍有在途轮次或持有的锁，禁止切换 sessionId"
                )

    async def _check_new_session(self, sid: str) -> None:
        if self._permanently_closed:
            # A close before new_session returned could not yet address this ID.
            if self._runtime_is_idle(sid) and not self._runtime_cache_owned_by_other(sid):
                await self.runtime.close_session(sid)
            raise RuntimeError("ACP session closed during creation")

    async def _enter(self) -> "AcpSession":
        runtime = self.runtime
        if not self.thread_id:
            # 无原生 thread_id → 新建 ACP session（对应「新会话」）
            new_id = await runtime.new_session(self._cwd)
            if self._is_stale() or getattr(runtime, "_closing", False):
                raise RuntimeError(
                    "ACP 会话句柄已失效（Runtime 已关闭或重启），请新建会话"
                )
            await self._check_new_session(new_id)
            old = self._temporary_key
            # 先校验/绑定冲突（冲突时抛出且不覆盖缓存、不修改本对象）
            self._bind(old, new_id)
            self._adopt_native_id(new_id, resumed=False, reason="")
            self.history_replayed = False
            return self

        old_tid = self.thread_id
        is_closing = getattr(runtime, "is_session_closing", None)
        if callable(is_closing) and is_closing(old_tid):
            raise AcpSessionConflictError("ACP 会话正在关闭，暂不可恢复")
        is_unsafe = getattr(runtime, "is_unsafe", None)
        if callable(is_unsafe) and is_unsafe(old_tid):
            reason = "unsafe_session"
        else:
            # 认证 / 权限 / 连接 / 协议错误由 load_session 抛错，不静默新建
            result = await runtime.load_session(self._cwd, old_tid)
            if self._is_stale() or getattr(runtime, "_closing", False):
                raise RuntimeError(
                    "ACP 会话句柄已失效（Runtime 已关闭或重启），请新建会话"
                )
            if self._permanently_closed:
                raise RuntimeError("ACP session closed during recovery")
            if result == "ok":
                self._native_id = old_tid
                self._native_closed = False
                self.resumed = True
                self.resume_reason = ""
                self.history_replayed = False
                return self
            reason = (
                "unsafe_session" if result == "unsafe" else f"resume_{result}"
            )

        # 明确不支持恢复 / 会话不存在 / 旧会话不可复用 → 新建并重绑缓存键。
        # 旧真实原生 ID 仍被在途轮次/锁持有时必须在发出新建 RPC 前拒绝。
        self._guard_native_switch(old_tid)
        new_id = await runtime.new_session(self._cwd)
        if self._is_stale() or getattr(runtime, "_closing", False):
            raise RuntimeError(
                "ACP 会话句柄已失效（Runtime 已关闭或重启），请新建会话"
            )
        await self._check_new_session(new_id)
        self._bind(old_tid, new_id)
        self._adopt_native_id(new_id, resumed=False, reason=reason)
        self.history_replayed = False
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self._entered = False
        self._entry_abort.set()
        sid = self._native_id
        if not sid:
            return
        if self._is_stale():
            # 旧代句柄延迟退出：只做本地失效，绝不触碰新连接的队列/锁/缓存
            self._native_closed = True
            return
        self._unregister_context(sid)
        # 第六轮：仍有其他活动包装对象或在途轮次时推迟清理；
        # 最后一个释放者退出/收尾时才执行远端/本地清理。
        if not self._runtime_is_idle(sid):
            return
        await self._finish_exit(sid)

    async def _finish_exit(self, sid: str) -> None:
        """最后一个持有者/轮次的最终清理（按原生 ID，与缓存归属无关）。"""
        if not sid or self._is_stale():
            return
        runtime = self.runtime
        if not self._runtime_is_idle(sid):
            return
        begin = getattr(runtime, "begin_session_close", None)
        token = None
        if callable(begin):
            try:
                token = begin(sid)
            except TypeError:
                begin(sid)
        try:
            if not self._runtime_is_idle(sid):
                return
            # 先同步释放旧缓存/空闲锁（可清理指向其他已退出包装的残留缓存）
            release = getattr(runtime, "release_session", None)
            if callable(release):
                try:
                    release(sid, self, final=True)
                except TypeError:
                    release(sid, self)
            policy = str(getattr(runtime, "session_close_policy", "") or "")
            if not policy:
                policy = session_close_policy(getattr(runtime, "config", None))
            safe = not self._unsafe_for(sid)
            need_close = (
                (not safe) or policy == "close" or not self._can_resume()
            )
            if need_close:
                if not self._native_closed and self._native_id == sid:
                    self._native_closed = True
                    await runtime.close_session(sid)
                else:
                    await self._drop_router(sid)
            else:
                # 可恢复且安全：保留远端原生会话，只释放本地包装/队列/锁
                await self._drop_router(sid)
        except Exception as exc:  # noqa: BLE001 - 收尾不抛
            logger.warning(
                "ACP 会话退出清理失败: session=%s error=%s",
                sid, type(exc).__name__,
            )
        finally:
            end = getattr(runtime, "end_session_close", None)
            if callable(end):
                try:
                    end(sid, token)
                except TypeError:
                    end(sid)

    async def _maybe_finish_deferred_exit(self, sid: str) -> None:
        if not sid:
            return
        if self._entered and self._native_id == sid:
            return
        if self._is_stale():
            return
        if not self._runtime_is_idle(sid):
            return
        await self._finish_exit(sid)

    async def _release_wrapper(self, sid: str) -> None:
        if not sid or self._is_stale():
            return
        if not self._runtime_is_idle(sid):
            return
        release = getattr(self.runtime, "release_session", None)
        if callable(release):
            try:
                release(sid, self, final=True)
            except TypeError:
                release(sid, self)
        await self._drop_router(sid)

    async def _detach(self, sid: str | None = None) -> None:
        target = sid or self._native_id
        if not target or self._is_stale():
            return
        runtime = self.runtime
        begin = getattr(runtime, "begin_session_close", None)
        token = None
        if callable(begin):
            try:
                token = begin(target)
            except TypeError:
                begin(target)
        try:
            if not self._native_closed and self._native_id == target:
                self._native_closed = True
                await runtime.close_session(target)
            if self._runtime_is_idle(target):
                await self._release_wrapper(target)
        finally:
            end = getattr(runtime, "end_session_close", None)
            if callable(end):
                try:
                    end(target, token)
                except TypeError:
                    end(target)

    async def close_native(self) -> None:
        """显式关闭远端原生会话；其他活动持有者存在时拒绝以免伤害它们。"""
        self._check_handle()
        if self._permanently_closed:
            return
        sid = self._native_id
        if sid and self._runtime_has_other_active(sid):
            raise RuntimeError(
                "ACP 会话仍被其他活动对象持有，禁止关闭共享会话"
            )
        self._permanently_closed = True
        if not sid:
            return
        runtime = self.runtime
        begin = getattr(runtime, "begin_session_close", None)
        token = None
        if callable(begin):
            try:
                token = begin(sid)
            except TypeError:
                begin(sid)
        try:
            if not self._native_closed:
                self._native_closed = True
                await runtime.close_session(sid)
            self._unsafe_local = True
            if self._runtime_is_idle(sid):
                await self._release_wrapper(sid)
        finally:
            end = getattr(runtime, "end_session_close", None)
            if callable(end):
                try:
                    end(sid, token)
                except TypeError:
                    end(sid)

    # ---- AgentSession 契约 -------------------------------------------

    def ask(self, prompt: str, *, timeout: float | None = None, skills: Any = None):
        """发起一轮非流式请求（返回协程）；调用时绑定当前上下文令牌。"""
        entry = self._entry_snapshot()
        return self._ask_impl(prompt, timeout=timeout, skills=skills, entry=entry)

    async def _ask_impl(
        self,
        prompt: str,
        *,
        timeout: float | None,
        skills: Any,
        entry: tuple[int, asyncio.Event],
    ) -> str:
        acc = TextAccumulator()
        async for ev in self._stream_impl(
            prompt, timeout=timeout, skills=skills, entry=entry,
        ):
            acc.apply(ev)
        return acc.text()

    def stream_events(
        self,
        prompt: str,
        *,
        timeout: float | None = None,
        skills: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[AgentEvent]:
        """原生统一事件通道（iter_session_events 据此走原生路径，不二次归一化）。

        P2-5：显式不支持的能力参数在提交前 fail-closed 拒绝，不静默吞掉；
        上层正常默认参数（yield_items / drain_timeout 等）放行。
        """
        self._validate_turn_skills(skills)
        self._validate_event_kwargs(kwargs)
        extra = {
            k: v for k, v in kwargs.items() if k in self._ALLOWED_EVENT_KWARGS
        }
        return self.stream(
            prompt, timeout=timeout, skills=skills, **extra,
        )

    def _safe_exc(self, exc: BaseException) -> str:
        redact = getattr(self.runtime, "_redact_text", None)
        if callable(redact):
            try:
                return str(redact(exc))
            except Exception:  # noqa: BLE001
                pass
        return type(exc).__name__

    def _validate_turn_skills(self, skills: Any) -> None:
        if skills:
            req = tuple(str(s) for s in (skills or ()))
            if req:
                backend = getattr(self.runtime, "backend", "acp")
                raise HarnessUnsupportedCapabilityError(
                    "skills",
                    f"ACP 后端 {backend!r} 不支持逐轮 Skills 注入"
                    f"（显式请求 {len(req)} 个）",
                    backend=str(backend),
                )

    _ALLOWED_EVENT_KWARGS = frozenset({"yield_items", "drain_timeout"})
    _UNSUPPORTED_EVENT_KWARGS = {
        "model": "model",
        "sandbox": "sandbox",
        "mcp_servers": "mcp",
        "mcpServers": "mcp",
        "effort": "effort",
        "reasoning_effort": "effort",
        "approval_mode": "approval_mode",
        "approval_policy": "approval_mode",
        "permission_mode": "permission_mode",
        "permission_handler": "permission_handler",
        "skills": "skills",
        "tools": "tools",
    }

    def _validate_event_kwargs(self, kwargs: dict[str, Any]) -> None:
        for key, value in kwargs.items():
            if key in self._ALLOWED_EVENT_KWARGS:
                continue
            if value is None:
                continue
            cap = self._UNSUPPORTED_EVENT_KWARGS.get(key)
            if cap:
                backend = getattr(self.runtime, "backend", "acp")
                raise HarnessUnsupportedCapabilityError(
                    cap,
                    f"ACP 后端 {backend!r} 不支持逐轮 {key} 参数（fail-closed）",
                    backend=str(backend),
                )
            raise TypeError(f"stream_events() got unexpected keyword argument {key!r}")

    def _map_prompt_error(self, exc: BaseException) -> HarnessError:
        """把 prompt / 连接异常映射成包内异常；连接类故障标记会话不可复用。"""
        from .transport import AcpResumeError

        if isinstance(exc, HarnessError) and not isinstance(exc, AcpResumeError):
            return exc
        safe = self._safe_exc(exc)
        if isinstance(exc, AcpResumeError):
            reason = exc.reason
            mark = getattr(self.runtime, "mark_unsafe", None)
            if (
                reason in ("connection", "unknown", "auth")
                and callable(mark) and self._native_id and not self._is_stale()
            ):
                mark(self._native_id)
            if reason == "auth":
                return HarnessTurnFailedError(
                    f"ACP 需要认证或认证失败: {safe}",
                    error="acp_auth_required", error_type="acp_auth_required",
                )
            if reason == "permission":
                return HarnessTurnFailedError(
                    f"ACP 权限被拒绝: {safe}",
                    error="acp_permission", error_type="acp_permission",
                )
            if reason == "connection":
                return HarnessTurnFailedError(
                    f"ACP 连接中断: {safe}",
                    error="acp_connection", error_type="acp_connection",
                )
            return HarnessTurnFailedError(
                f"ACP 会话错误（{reason}）: {safe}",
                error=safe, error_type=f"acp_{reason}",
            )
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return HarnessTimeoutError("ACP prompt 超时")
        reason = ""
        classify = None
        try:
            from .transport import classify_resume_error

            classify = classify_resume_error
        except Exception:  # noqa: BLE001
            classify = None
        if classify is not None:
            reason = classify(exc)
        mark = getattr(self.runtime, "mark_unsafe", None)
        if (
            reason in ("connection", "unknown")
            and callable(mark) and self._native_id and not self._is_stale()
        ):
            mark(self._native_id)
        if reason == "auth":
            return HarnessTurnFailedError(
                f"ACP 需要认证或认证失败: {safe}",
                error="acp_auth_required",
                error_type="acp_auth_required",
            )
        if reason == "permission":
            return HarnessTurnFailedError(
                f"ACP 权限被拒绝: {safe}",
                error="acp_permission", error_type="acp_permission",
            )
        if reason == "connection":
            return HarnessTurnFailedError(
                f"ACP 连接中断: {safe}",
                error="acp_connection", error_type="acp_connection",
            )
        return HarnessTurnFailedError(
            f"ACP prompt 失败: {type(exc).__name__}: {safe}",
            error=safe or type(exc).__name__,
            error_type=type(exc).__name__,
        )

    async def _send_cancel_once(self, session_id: str) -> bool:
        """发送远端 session/cancel（每轮最多一次）；返回通知是否成功送达。

        并发调用（cancel() 与 _abort_turn() 同时触发）共享同一个发送任务，
        后者等待其完成后再读取结果，避免「已开始发送但尚未确认」被误判为失败。
        跨 await / 延迟执行的 cancel 在取连接前后与返回后都复查 Runtime 代际，
        旧代操作绝不触碰新连接、也不写回旧任务状态。
        """
        if self._is_stale():
            return False
        if self._turn_cancel_sent:
            task = self._turn_cancel_task
            if task is not None and not task.done():
                with suppress(BaseException):
                    await asyncio.shield(task)
            if self._is_stale():
                return False
            return self._turn_cancel_ok
        self._turn_cancel_sent = True

        async def _do() -> bool:
            if self._is_stale():
                return False
            try:
                # 先复查代际再取连接，避免延迟任务拿到重启后的新连接
                conn = self.runtime.conn
                await asyncio.wait_for(
                    conn.cancel(session_id=session_id),
                    timeout=_CANCEL_TIMEOUT,
                )
            except Exception as exc:  # noqa: BLE001
                if self._is_stale():
                    return False
                redact = getattr(self.runtime, "_redact_text", None)
                if callable(redact):
                    try:
                        detail = str(redact(exc))
                    except Exception:  # noqa: BLE001
                        detail = type(exc).__name__
                else:
                    detail = type(exc).__name__
                logger.warning("ACP cancel 通知失败: session=%s %s", session_id, detail)
                self._turn_cancel_ok = False
                return False
            # 迟到响应：cancel 返回时若已切换连接代际，不把它算作当前连接成功
            if self._is_stale():
                return False
            self._turn_cancel_ok = True
            return True

        task = asyncio.ensure_future(_do())
        self._turn_cancel_task = task
        result = await asyncio.shield(task)
        if self._is_stale():
            return False
        return bool(result)

    async def _abort_turn(self, session_id: str, prompt_task: asyncio.Task | None) -> None:
        """统一中止：通知远端 + 有界等待确认 + 清理任务/队列 + 失败则标记不可复用。

        每次 await 之后重新确认 Runtime 代际与连接归属；跨重启的迟到清理
        不得修改新连接的隔离标记或队列。
        """
        runtime = self.runtime
        # prompt 已完成（成功/失败）时远端不再运行，无需再发 cancel；
        # 若本轮已由 cancel() 发过则复用其结果；旧代句柄绝不向新连接发 cancel。
        if prompt_task is not None and prompt_task.done():
            sent = self._turn_cancel_ok if self._turn_cancel_sent else False
        elif self._is_stale():
            sent = False
        else:
            sent = await self._send_cancel_once(session_id)
        if self._is_stale():
            sent = False
        stopped = False
        if prompt_task is not None:
            if prompt_task.done():
                if not prompt_task.cancelled():
                    try:
                        resp = prompt_task.result()
                    except Exception:  # noqa: BLE001
                        resp = None
                    stopped = stop_reason_of(resp) == "cancelled"
            else:
                try:
                    resp = await asyncio.wait_for(
                        asyncio.shield(prompt_task),
                        timeout=stop_grace(getattr(runtime, "config", None)),
                    )
                    stopped = stop_reason_of(resp) == "cancelled"
                except asyncio.TimeoutError:
                    stopped = False
                except asyncio.CancelledError:
                    stopped = False
                except Exception:  # noqa: BLE001
                    stopped = False
        if self._is_stale():
            sent = False
        # 记录远端是否确认停止（可观测）；任何非正常中止都保守标记不可复用，
        # 防止迟到事件污染下一轮 / 包装对象绕过锁继续使用旧会话。
        self.last_abort_confirmed = bool(sent and stopped)
        self.last_abort_notified = bool(sent)
        # 本地也保守标记（即使 runtime 未实现 mark_unsafe 的纯模拟/第三方）
        self._unsafe_local = True
        mark = getattr(runtime, "mark_unsafe", None)
        if callable(mark) and not self._is_stale():
            mark(session_id)
        if prompt_task is not None and not prompt_task.done():
            prompt_task.cancel()
            with suppress(BaseException):
                await prompt_task
        # 清理迟到事件，避免污染下一轮（若可复用）；旧代句柄不得清空新连接队列
        if not self._is_stale():
            try:
                await runtime.router.drain(session_id)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _check_overflow(q: Any, base: int) -> None:
        count = int(getattr(q, "overflow_count", 0) or 0)
        if count > base:
            raise HarnessIncompleteTurnError(
                f"ACP 事件队列溢出，无法保证输出完整（丢失关键事件 {count - base} 次）"
            )

    async def _prompt_stream(
        self,
        prompt: str,
        *,
        timeout: float | None,
    ) -> AsyncIterator[AgentEvent]:
        """实际的一轮流（调用方需持有 session_lock）。"""
        self._check_handle()
        if not self._native_id:
            raise RuntimeError("ACP sessionId 不可用")
        session_id = self._native_id
        runtime = self.runtime
        if self._native_closed:
            raise RuntimeError("ACP 原生会话已关闭，请新建会话")
        if self._unsafe_to_reuse:
            raise RuntimeError("ACP 会话取消后不可安全复用，请新建会话")
        backend = getattr(runtime, "backend", "acp")
        ensure_alive = getattr(runtime, "_ensure_alive", None)
        if callable(ensure_alive):
            try:
                ensure_alive()
            except Exception as exc:  # noqa: BLE001
                mark = getattr(runtime, "mark_unsafe", None)
                if callable(mark) and not self._is_stale():
                    mark(session_id)
                raise self._map_prompt_error(exc) from None

        q = await runtime.router.ensure(session_id)
        if self._is_stale():
            raise RuntimeError(
                "ACP 会话句柄已失效（Runtime 已关闭或重启），请新建会话"
            )
        # 清空上一轮残留 update，避免迟到事件污染本轮
        await runtime.router.drain(session_id)
        if self._is_stale():
            raise RuntimeError(
                "ACP 会话句柄已失效（Runtime 已关闭或重启），请新建会话"
            )
        overflow_base = int(getattr(q, "overflow_count", 0) or 0)

        limit = float(timeout) if timeout is not None else prompt_timeout(
            getattr(runtime, "config", None)
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit
        self._turn_active = True
        self._turn_cancel_sent = False
        self._turn_cancel_ok = False
        self._turn_cancel_task = None
        self.cancelled = False
        cancel_event = asyncio.Event()
        self._turn_cancel_event = cancel_event
        self._turn_state = "running"
        prompt_task: asyncio.Task | None = asyncio.ensure_future(
            runtime.conn.prompt(
                session_id=session_id,
                prompt=[text_block(str(prompt or ""))],
            )
        )
        policy = TerminalPolicy(drain_timeout=1.0)
        terminal_emitted = False
        acc = TextAccumulator()
        update_task: asyncio.Task | None = None
        cancel_task: asyncio.Task | None = None

        async def _cancel_pending() -> None:
            nonlocal update_task, cancel_task
            for task in (update_task, cancel_task):
                if task is not None and not task.done():
                    task.cancel()
                    with suppress(BaseException):
                        await task
            update_task = None
            cancel_task = None

        try:
            while not policy.settled:
                if cancel_event.is_set() or self.cancelled:
                    raise HarnessCancelledError("ACP 请求已取消")
                self._check_overflow(q, overflow_base)
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise HarnessIncompleteTurnError(f"ACP prompt 超时（{limit}s）")

                if prompt_task.done():
                    try:
                        update = q.get_nowait()
                    except asyncio.QueueEmpty:
                        update = None
                    if update is None:
                        break
                else:
                    update_task = asyncio.ensure_future(q.get())
                    cancel_task = asyncio.ensure_future(cancel_event.wait())
                    done, _pending = await asyncio.wait(
                        {prompt_task, update_task, cancel_task},
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        await _cancel_pending()
                        raise HarnessIncompleteTurnError(f"ACP prompt 超时（{limit}s）")
                    if cancel_task in done or cancel_event.is_set():
                        await _cancel_pending()
                        raise HarnessCancelledError("ACP 请求已取消")
                    if update_task in done and not update_task.cancelled():
                        try:
                            update = update_task.result()
                        except Exception:  # noqa: BLE001
                            update = None
                    else:
                        update = None
                        # prompt 已完成：drain 队列里剩余的 update
                        try:
                            update = q.get_nowait()
                        except asyncio.QueueEmpty:
                            update = None
                    await _cancel_pending()
                    if update is None:
                        # 回到循环顶部检查取消 / 溢出 / prompt 结果
                        continue

                if cancel_event.is_set() or self.cancelled:
                    raise HarnessCancelledError("ACP 请求已取消")
                for ev in map_session_update(update, session_id=session_id, backend=backend):
                    if policy.accept(ev):
                        acc.apply(ev)
                        yield ev

            if cancel_event.is_set() or self.cancelled:
                raise HarnessCancelledError("ACP 请求已取消")
            self._check_overflow(q, overflow_base)

            # prompt 完成 → 取权威 stop_reason 生成终态
            if prompt_task.done():
                response = prompt_task.result()
            else:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise HarnessIncompleteTurnError(f"ACP prompt 超时（{limit}s）")
                cancel_task = asyncio.ensure_future(cancel_event.wait())
                done: set[asyncio.Task] = set()
                try:
                    done, _pending = await asyncio.wait(
                        {prompt_task, cancel_task},
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    if not cancel_task.done():
                        cancel_task.cancel()
                        with suppress(BaseException):
                            await cancel_task
                    cancel_task = None
                if cancel_event.is_set():
                    raise HarnessCancelledError("ACP 请求已取消")
                if prompt_task not in done:
                    raise HarnessIncompleteTurnError(f"ACP prompt 超时（{limit}s）")
                response = prompt_task.result()
            if cancel_event.is_set() or self.cancelled:
                raise HarnessCancelledError("ACP 请求已取消")
            self._last_record = response

            terminal = map_stop_reason(response, session_id=session_id, backend=backend)
            if terminal.type is EventType.TURN_COMPLETED:
                terminal.data["text"] = acc.text()
            if policy.accept(terminal):
                terminal_emitted = True
                if terminal.type is EventType.TURN_COMPLETED:
                    self._turn_state = "completed"
                elif terminal.type is EventType.TURN_CANCELLED:
                    self._turn_state = "cancelling"
                else:
                    self._turn_state = "failed"
                yield terminal

            err = policy.expected_exception()
            if err is not None:
                raise err
        except BaseException as exc:
            cancelled = isinstance(exc, HarnessCancelledError) or cancel_event.is_set()
            if cancelled:
                self._turn_state = "cancelling"
            # 统一清理：非正常完成 / 终端已发但 prompt 仍跑 → 中止远端
            if not (terminal_emitted and prompt_task is not None and prompt_task.done()):
                try:
                    await self._abort_turn(session_id, prompt_task)
                except BaseException as cleanup_exc:  # noqa: BLE001 - 清理不得覆盖原始异常
                    logger.warning(
                        "ACP 中止清理失败: session=%s error=%s",
                        session_id, type(cleanup_exc).__name__,
                    )
                    mark = getattr(runtime, "mark_unsafe", None)
                    if callable(mark) and not self._is_stale():
                        mark(session_id)
            if isinstance(exc, (GeneratorExit, asyncio.CancelledError)):
                if isinstance(exc, asyncio.CancelledError) and not terminal_emitted:
                    # 外部任务取消：尽量补一条取消终态（GeneratorExit 不能 yield）
                    self._turn_state = "cancelling"
                    terminal_emitted = True
                    yield AgentEvent(
                        type=EventType.TURN_CANCELLED,
                        session_id=session_id,
                        backend=backend,
                        data={"reason": "cancelled", "stop_reason": "cancelled"},
                    )
                raise
            if cancelled:
                # 用户取消优先：即使远端随后返回 end_turn / 进程退出 / 断流，
                # 也绝不产出成功终态（唯一终态 = turn.cancelled）。
                self._turn_state = "cancelling"
                if isinstance(exc, HarnessCancelledError):
                    if not terminal_emitted:
                        terminal_emitted = True
                        yield AgentEvent(
                            type=EventType.TURN_CANCELLED,
                            session_id=session_id,
                            backend=backend,
                            data={"reason": "cancelled", "stop_reason": "cancelled"},
                        )
                    raise
                if not terminal_emitted:
                    terminal_emitted = True
                    yield AgentEvent(
                        type=EventType.TURN_CANCELLED,
                        session_id=session_id,
                        backend=backend,
                        data={"reason": "cancelled", "stop_reason": "cancelled"},
                    )
                raise HarnessCancelledError("ACP 请求已取消") from None
            if isinstance(exc, HarnessCancelledError):
                self._turn_state = "cancelling"
                if not terminal_emitted:
                    terminal_emitted = True
                    yield AgentEvent(
                        type=EventType.TURN_CANCELLED,
                        session_id=session_id,
                        backend=backend,
                        data={"reason": "cancelled", "stop_reason": "cancelled"},
                    )
                raise
            if isinstance(exc, HarnessError):
                if not terminal_emitted:
                    terminal_emitted = True
                    self._turn_state = "failed"
                    yield AgentEvent(
                        type=EventType.TURN_FAILED,
                        session_id=session_id,
                        backend=backend,
                        data={
                            "error": str(exc) or type(exc).__name__,
                            "error_type": type(exc).__name__,
                        },
                    )
                raise
            mapped = self._map_prompt_error(exc)
            if not terminal_emitted:
                terminal_emitted = True
                self._turn_state = "failed"
                yield AgentEvent(
                    type=EventType.TURN_FAILED,
                    session_id=session_id,
                    backend=backend,
                    data={
                        "error": str(mapped),
                        "error_type": getattr(mapped, "error_type", "") or type(mapped).__name__,
                    },
                )
            raise mapped from None
        finally:
            self._turn_active = False
            self._turn_cancel_event = None
            self._turn_state = "idle" if self._turn_state not in ("completed", "failed", "cancelling") else self._turn_state
            await _cancel_pending()
            if prompt_task is not None:
                if not prompt_task.done():
                    prompt_task.cancel()
                    with suppress(BaseException):
                        await prompt_task
                else:
                    with suppress(BaseException):
                        prompt_task.exception()

    def stream(
        self,
        prompt: str,
        *,
        timeout: float | None = None,
        skills: Any = None,
        yield_items: bool = False,
        drain_timeout: float = 2.0,
    ) -> AsyncIterator[AgentEvent]:
        """发起流式轮次（返回异步生成器）；调用时绑定当前上下文令牌。"""
        entry = self._entry_snapshot()
        return self._stream_impl(
            prompt, timeout=timeout, skills=skills, entry=entry,
        )

    @staticmethod
    def _release_if_acquired(acquire_task: asyncio.Task, lock: asyncio.Lock) -> None:
        if acquire_task.done() and not acquire_task.cancelled():
            try:
                acquired = bool(acquire_task.result())
            except Exception:  # noqa: BLE001
                acquired = False
            if acquired and lock.locked():
                lock.release()

    async def _acquire_session_lock(
        self, lock: asyncio.Lock, entry: tuple[int, asyncio.Event],
    ) -> None:
        """获取共享会话锁；最外层上下文退出时立即撤销仍在等待的请求。"""
        if not self._entry_valid(entry):
            raise HarnessCancelledError("ACP 会话上下文已退出，等待请求已取消")
        if not lock.locked():
            await lock.acquire()
            if not self._entry_valid(entry):
                lock.release()
                raise HarnessCancelledError("ACP 会话上下文已退出，等待请求已取消")
            return
        abort_event = entry[1]
        acquire_task = asyncio.ensure_future(lock.acquire())
        abort_task = asyncio.ensure_future(abort_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {acquire_task, abort_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            acquire_task.cancel()
            abort_task.cancel()
            await asyncio.gather(acquire_task, abort_task, return_exceptions=True)
            self._release_if_acquired(acquire_task, lock)
            raise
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
            if acquired:
                if not self._entry_valid(entry):
                    lock.release()
                    raise HarnessCancelledError(
                        "ACP 会话上下文已退出，等待请求已取消"
                    )
                return
        else:
            if not abort_task.done():
                abort_task.cancel()
                with suppress(BaseException):
                    await abort_task
        acquire_task.cancel()
        with suppress(BaseException):
            await acquire_task
        self._release_if_acquired(acquire_task, lock)
        raise HarnessCancelledError("ACP 会话上下文已退出，等待请求已取消")

    async def _stream_impl(
        self,
        prompt: str,
        *,
        timeout: float | None,
        skills: Any,
        entry: tuple[int, asyncio.Event],
    ) -> AsyncIterator[AgentEvent]:
        if not self._entered:
            raise RuntimeError("AcpSession 未进入上下文，请先 async with")
        if not self._entry_valid(entry):
            raise HarnessCancelledError("ACP 会话上下文已退出，等待请求已取消")
        self._check_handle()
        if not self._native_id:
            raise RuntimeError("ACP sessionId 不可用")
        if self._native_closed:
            raise RuntimeError("ACP 原生会话已关闭，请新建会话")
        self._validate_turn_skills(skills)
        runtime = self.runtime
        if self._unsafe_to_reuse:
            raise RuntimeError("ACP 会话取消后不可安全复用，请新建会话")
        sid = self._native_id
        lock_fn = getattr(runtime, "session_lock", None)
        lock = lock_fn(sid) if callable(lock_fn) else None
        acquired = False
        turn_registered = False
        try:
            if lock is not None:
                await self._acquire_session_lock(lock, entry)
                acquired = True
            elif not self._entry_valid(entry):
                raise HarnessCancelledError("ACP 会话上下文已退出，等待请求已取消")
            # 拿到锁后复查句柄、上下文令牌与安全状态
            self._check_handle()
            if not self._entry_valid(entry):
                raise HarnessCancelledError("ACP 会话上下文已退出，等待请求已取消")
            if self._unsafe_to_reuse:
                raise RuntimeError("ACP 会话取消后不可安全复用，请新建会话")
            self._register_turn(sid)
            turn_registered = True
            inner = self._prompt_stream(prompt, timeout=timeout)
            try:
                async for ev in inner:
                    yield ev
            finally:
                with suppress(BaseException):
                    await inner.aclose()
        finally:
            if turn_registered:
                self._unregister_turn(sid)
            if acquired and lock is not None:
                lock.release()
            if turn_registered and not self._entered:
                await self._maybe_finish_deferred_exit(sid)

    async def cancel(self, reason: str = "user") -> None:
        """通知远端取消；当前轮次被取消后绝不再进入正常成功终态。

        - 置位本轮独立取消事件，_prompt_stream 同时等待它（不依赖远端配合）；
        - 发送 session/cancel（每轮最多一次）；
        - 主动取消后保守标记不可安全复用（避免迟到事件污染下一轮）。
        已退出或已转交他人持有的旧对象不得影响当前持有者。
        """
        self._check_handle()
        sid = self._native_id
        if not self._entered or (
            sid and not self._runtime_is_active_context(sid)
        ):
            raise RuntimeError("ACP 会话未处于活动上下文或已转交，不能取消")
        self.cancelled = True
        ev = self._turn_cancel_event
        if ev is not None:
            ev.set()
        if not sid:
            return
        sent = await self._send_cancel_once(sid)
        self.last_abort_notified = bool(sent)
        self._unsafe_to_reuse = True
