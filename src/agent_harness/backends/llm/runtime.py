"""LlmRuntime（阶段 D + 1.7 P1-1/2/3 修复）—— 通用 LLM 直连运行时。

默认用 httpx.AsyncClient 做非阻塞流式 / 非流式（llm extra 可选依赖）；
保留可注入 transport 便于测试（显式签名探测，只传其接受的参数，绝不在调用
抛 TypeError 后重试 —— 避免重复 HTTP 请求）。基础包零强制依赖。

首版不执行 Shell / 文件写入 / MCP / Skills / 工具请求。
"""

from __future__ import annotations

import asyncio
import collections
import inspect
import logging
import threading
import time
from contextlib import suppress
from typing import Any, AsyncIterator, Callable

from .config import (
    max_sessions,
    normalize_protocol,
    request_timeout,
    session_idle_seconds,
)
from .session import (
    LlmSession, _SyncIterToAsync, _SyncResourceState,
    _close_iterable_resources, _close_sync_bounded,
)
from .transport import LlmCancelled, _race, httpx_transport
from ...errors import HarnessUnsupportedCapabilityError

logger = logging.getLogger(__name__)

# 注入式 transport：async (req, *, cancel_event=None, timeout=None) -> AsyncIterator[str]
# 兼容旧签名 (req) -> Iterator[str] / async 变体。
Transport = Callable[..., Any]


def _aiter_from_sync(iterable: Any) -> _SyncIterToAsync:
    """把同步迭代器/可迭代对象包成异步迭代器（next 在线程执行，退出时清理资源）。"""
    return _SyncIterToAsync(iterable)


async def _consume_async(agen: Any, cancel_event: asyncio.Event | None) -> str:
    """消费异步可迭代对象（可取消），返回拼接文本；退出时有界关闭全部资源。"""
    iterable = agen
    it: Any = None
    parts: list[str] = []
    try:
        it = iterable.__aiter__()
        while True:
            try:
                item = await _race(it.__anext__(), cancel_event)
            except StopAsyncIteration:
                break
            parts.append(str(item))
    finally:
        await _close_iterable_resources(iterable, it)
    return "".join(parts)


class LlmRuntime:
    """LLM 直连运行时（满足 AgentRuntime 协议）。"""

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        logger_: Any = None,
        *,
        transport: Transport | None = None,
    ) -> None:
        self.config = config or {}
        self._log = logger_ or logger
        from ...model_source import ModelSource, model_source_from_config
        self._model_source = model_source_from_config(self.config)
        if self._model_source is ModelSource.NATIVE:
            # 纯 LLM 直连没有独立 Agent 登录环境：只支持 custom，native fail-closed。
            raise HarnessUnsupportedCapabilityError(
                "model_source",
                "llm 后端是纯模型 API 直连，没有官方 Agent 登录/配置环境，"
                "不支持 model_source='native'；请使用默认 custom 并提供连接配置。",
                backend="llm",
            )
        self.protocol = normalize_protocol(self.config)
        self._injected_transport = transport is not None
        self._transport = transport
        self._transport_info = self._inspect_transport(transport) if transport else None
        self._http_client: Any = None
        # P2-1：有界 LRU 会话缓存（OrderedDict 头部最旧；执行中的会话不淘汰）
        self._sessions: collections.OrderedDict[str, LlmSession] = collections.OrderedDict()
        self._max_sessions = max_sessions(self.config)
        self._idle_seconds = session_idle_seconds(self.config)
        self._started = False
        self._closing = False
        #: 生命周期代际：close 时递增；旧 Session 绑定创建时代际，关闭/重启后失效
        self._epoch = 0
        #: 串行化 start/close，避免关闭后早先的启动任务又把 Runtime 复活
        self._lifecycle_lock = asyncio.Lock()
        #: 活跃 ask/stream/等锁任务（关闭时有界等待其清理完成，P1-2）
        self._active_tasks: set[asyncio.Task[Any]] = set()

    def _track_task(self, task: asyncio.Task[Any]) -> None:
        self._active_tasks.add(task)

    def _untrack_task(self, task: asyncio.Task[Any]) -> None:
        self._active_tasks.discard(task)

    @staticmethod
    def _inspect_transport(fn: Any) -> dict[str, bool]:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return {"kwargs": True, "cancel": True, "timeout": True}
        params = sig.parameters
        return {
            "kwargs": any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ),
            "cancel": "cancel_event" in params,
            "timeout": "timeout" in params,
        }

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._started and not self._closing:
                return
            self._closing = False
            client: Any = None
            # 未注入 transport 时预创建共享 AsyncClient：httpx 在 Windows 上构造
            # 会探测系统代理（同步阻塞），放线程里避免阻塞事件循环与超时计时。
            if self._transport is None and self._http_client is None:
                try:
                    import httpx
                except ImportError:
                    httpx = None  # 基础包零依赖：真正发请求时再报清晰安装提示
                if httpx is not None:
                    from urllib.parse import urlparse

                    host = (urlparse(str(self.config.get("base_url") or "")).hostname or "").lower()
                    # 本机地址不走环境代理（也避免 Windows 代理探测开销）
                    trust_env = host not in ("127.0.0.1", "localhost", "::1")
                    loop = asyncio.get_running_loop()
                    construction = asyncio.ensure_future(asyncio.to_thread(
                        httpx.AsyncClient,
                        timeout=httpx.Timeout(request_timeout(self.config)),
                        follow_redirects=False,
                        trust_env=trust_env,
                    ))
                    try:
                        client = await asyncio.shield(construction)
                    except asyncio.CancelledError:
                        # 启动被取消：构造线程可能稍后产出 client，必须关闭防泄漏
                        def _close_orphan(task: asyncio.Future[Any], loop: Any = loop) -> None:
                            if task.cancelled():
                                return
                            try:
                                exc = task.exception()
                            except Exception:  # noqa: BLE001
                                return
                            if exc is not None:
                                return
                            orphan = task.result()
                            async def _aclose() -> None:
                                with suppress(Exception):
                                    await orphan.aclose()
                            with suppress(Exception):
                                loop.create_task(_aclose())
                        construction.add_done_callback(_close_orphan)
                        raise
                    except BaseException:
                        if not construction.done():
                            construction.cancel()
                        raise
            self._http_client = client if client is not None else self._http_client
            self._started = True

    async def close(self) -> None:
        async with self._lifecycle_lock:
            # 关闭开始即阻止新请求：先递增代际并使所有会话句柄永久失效（P1-2）
            self._closing = True
            self._epoch += 1
            try:
                sessions = list(self._sessions.values())
                self._sessions.clear()
                for sess in sessions:
                    with suppress(Exception):
                        sess._invalidate("runtime_closed")
                self._started = False
                client, self._http_client = self._http_client, None
                if client is not None:
                    with suppress(Exception):
                        await client.aclose()
                # 有界等待活跃 ask/stream/等锁任务完成收尾（不等待调用 close 的当前任务）
                current = asyncio.current_task()
                pending = [
                    task for task in list(self._active_tasks)
                    if task is not current and not task.done()
                ]
                if pending:
                    await asyncio.wait(pending, timeout=1.0)
                # 给被唤醒的等待任务一次调度机会完成收尾
                await asyncio.sleep(0)
            finally:
                self._closing = False

    def _session_is_busy(self, sess: LlmSession) -> bool:
        lock = getattr(sess, "_turn_lock", None)
        if lock is not None and getattr(lock, "locked", lambda: False)():
            return True
        return int(getattr(sess, "_enter_count", 0) or 0) > 0

    def _session_in_use(self, sess: LlmSession) -> bool:
        return self._session_is_busy(sess) or bool(
            getattr(sess, "_entered", False)
        )

    def _evict_one(self, session_id: str, reason: str = "evicted") -> LlmSession | None:
        sess = self._sessions.pop(session_id, None)
        if sess is not None:
            with suppress(Exception):
                sess._invalidate(reason)
        return sess

    def _touch_session(self, session_id: str) -> None:
        sid = str(session_id or "")
        sess = self._sessions.get(sid)
        if sess is not None and not getattr(sess, "_invalidated", False):
            sess._last_active = time.monotonic()
            self._sessions.move_to_end(sid)

    def _evict_idle(self, now: float | None = None) -> None:
        if self._idle_seconds <= 0:
            return
        current = time.monotonic() if now is None else now
        for sid in list(self._sessions):
            sess = self._sessions.get(sid)
            if sess is None:
                continue
            if self._session_in_use(sess):
                continue
            if current - float(getattr(sess, "_last_active", current)) >= self._idle_seconds:
                self._evict_one(sid, "idle_expired")

    def _evict_sessions(self, *, protect: str = "") -> None:
        now = time.monotonic()
        # 1) 空闲超时回收（跳过正在执行 / 仍在上下文内的会话与本次刚创建的会话）
        if self._idle_seconds > 0:
            for sid in list(self._sessions):
                if sid == protect:
                    continue
                sess = self._sessions.get(sid)
                if sess is None:
                    continue
                if self._session_in_use(sess):
                    continue
                if now - float(getattr(sess, "_last_active", now)) >= self._idle_seconds:
                    self._evict_one(sid, "idle_expired")
        # 2) 容量上限：淘汰最旧且未在使用/未持锁的会话；全部在用允许暂时
        #    超限，待上下文退出后由 _on_session_exit 及时回收（P2-7）
        while len(self._sessions) > self._max_sessions:
            evicted = False
            for sid in list(self._sessions):
                if sid == protect:
                    continue
                sess = self._sessions.get(sid)
                if sess is None:
                    self._sessions.pop(sid, None)
                    evicted = True
                    break
                if self._session_in_use(sess):
                    continue
                self._evict_one(sid, "evicted")
                evicted = True
                break
            if not evicted:
                break

    def _on_session_exit(self, sess: LlmSession) -> None:
        """会话退出上下文后回收空闲/超限缓存（P2-7）。"""
        if not self._started or self._closing:
            return
        if getattr(sess, "_enter_count", 0) <= 0:
            self._evict_sessions()

    def release_session(self, session_id: str) -> bool:
        """显式释放一个缓存会话（P2-1/P1-2）：句柄永久失效且中止在途请求。"""
        sid = str(session_id or "")
        if sid not in self._sessions:
            return False
        self._evict_one(sid, "released")
        return True

    async def close_session(self, session_id: str) -> None:
        """显式关闭一个会话（中止在途请求并释放缓存，P2-1）。"""
        self.release_session(session_id)
        await asyncio.sleep(0)

    def session(
        self,
        *,
        thread_id: str | None = None,
        cwd: str | None = None,
        skills: Any = None,
        sandbox: Any = None,
        model: str | None = None,
        history: str = "",
        **kwargs: Any,
    ) -> LlmSession:
        if not self._started or self._closing:
            raise RuntimeError("LlmRuntime 未启动或已关闭，请先 await start()")
        # P2-5：上层正常默认参数 allow_user_input 放行；显式不支持能力拒绝
        for key, value in kwargs.items():
            if key == "allow_user_input":
                continue
            if value is None:
                continue
            cap = {
                "mcp_servers": "mcp", "mcpServers": "mcp",
                "tools": "tools", "effort": "effort",
                "reasoning_effort": "effort",
            }.get(key)
            if cap:
                raise HarnessUnsupportedCapabilityError(
                    cap,
                    f"LLM 后端不支持显式 {key} 参数（fail-fast）",
                    backend="llm",
                )
            raise TypeError(f"session() got unexpected keyword argument {key!r}")
        # P1-6：显式能力需求校验（LLM 首版纯文本：不支持沙盒限制 / Skills）
        if sandbox is not None and str(sandbox).strip() != "":
            raise HarnessUnsupportedCapabilityError(
                "sandbox",
                f"LLM 后端不支持显式沙盒限制 {sandbox!r}（直连模型无本地执行沙盒）",
                backend="llm",
            )
        if skills:
            req = tuple(str(s) for s in (skills or ()))
            if req:
                raise HarnessUnsupportedCapabilityError(
                    "skills",
                    f"LLM 后端不支持 Skills 注入（显式请求 {len(req)} 个）",
                    backend="llm",
                )
        tid = str(thread_id or "")
        now = time.monotonic()
        # 先判断空闲过期，再刷新访问时间（P2-6）
        self._evict_idle(now)
        if tid:
            sess = self._sessions.get(tid)
            if sess is not None:
                if not sess._is_usable():
                    self._evict_one(tid, "invalidated")
                else:
                    explicit_model = str(model).strip() if model is not None else ""
                    if explicit_model:
                        # 显式模型优先：在缓存命中时同步更新，不能静默发给旧模型
                        sess._model = explicit_model
                    sess._last_active = now
                    self._sessions.move_to_end(tid)
                    return sess
        session = LlmSession(
            runtime=self, thread_id=tid, cwd=cwd, model=model, history=history,
        )
        self._sessions[session.thread_id] = session
        # 新会话也在公共维护逻辑中受容量限制保护（不淘汰在用会话）
        self._evict_sessions(protect=session.thread_id)
        return session

    def session_home_exists(self, session_id: str) -> bool:
        """内存会话是否仍存活且未过期（与实际可恢复状态一致，P2-6）。

        Runtime 关闭/未启动/缓存过期/失效时返回 False → SessionManager 走新建；
        不把本地逻辑 ID 当作模型服务端原生线程 ID。
        """
        if not self._started or self._closing:
            return False
        sid = str(session_id or "")
        sess = self._sessions.get(sid)
        if sess is None:
            return False
        if not sess._is_usable():
            self._evict_one(sid, "invalidated")
            return False
        if self._idle_seconds > 0 and not self._session_in_use(sess):
            if time.monotonic() - float(getattr(sess, "_last_active", 0.0)) >= self._idle_seconds:
                self._evict_one(sid, "idle_expired")
                return False
        return True

    async def check_auth(self, *, timeout: float | None = None) -> Any:
        """纯 LLM 直连没有官方 Agent 登录态 → 明确 unsupported。"""
        from ...auth import AuthCheckResult, AuthStatus

        return AuthCheckResult(
            backend="llm",
            model_source=self._model_source.value,
            status=AuthStatus.UNSUPPORTED,
            message="llm 直连由调用方管理 API Key；没有官方 Agent 认证状态可查询",
        )

    def _transport_kwargs(
        self, cancel_event: asyncio.Event | None, timeout: float | None,
    ) -> dict[str, Any]:
        info = self._transport_info or {}
        kwargs: dict[str, Any] = {}
        if info.get("kwargs"):
            kwargs["cancel_event"] = cancel_event
            kwargs["timeout"] = timeout
        else:
            if info.get("cancel"):
                kwargs["cancel_event"] = cancel_event
            if info.get("timeout"):
                kwargs["timeout"] = timeout
        return kwargs

    def _ensure_open(self) -> None:
        if not self._started or self._closing:
            raise RuntimeError("LlmRuntime 未启动或已关闭")

    async def _call_transport(
        self,
        req: dict[str, Any],
        *,
        cancel_event: asyncio.Event | None = None,
        timeout: float | None = None,
    ) -> Any:
        """按单次 timeout（优先）/ 配置默认调用 transport（只传其接受参数）。"""
        self._ensure_open()
        limit = timeout if timeout is not None else request_timeout(self.config)
        if self._transport is None:
            return httpx_transport(
                req, cancel_event=cancel_event, timeout=limit,
                client=self._http_client,
            )
        kwargs = self._transport_kwargs(cancel_event, limit)
        fn = self._transport
        if inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn):
            result = fn(req, **kwargs)
        else:
            # 自定义同步 transport 放线程执行，避免阻塞事件循环
            # Transfer ownership under a lock: cancellation can race both the
            # worker returning and delivery of its result to the event loop.
            lock = threading.Lock()
            abandoned = False
            returned: list[Any] = []

            def invoke() -> None:
                body = fn(req, **kwargs)
                with lock:
                    if not abandoned:
                        returned.append(body)
                        return
                _SyncResourceState.close_sync(body)

            try:
                await asyncio.to_thread(invoke)
            except asyncio.CancelledError:
                with lock:
                    abandoned = True
                    orphan = returned.pop() if returned else None
                if orphan is not None:
                    await _close_sync_bounded(orphan)
                raise
            result = returned.pop()
        if inspect.isawaitable(result) and not hasattr(result, "__aiter__"):
            result = await result
        return result

    async def send_stream(
        self,
        req: dict[str, Any],
        *,
        cancel_event: asyncio.Event | None = None,
        timeout: float | None = None,
    ) -> AsyncIterator[str]:
        """发起流式请求，返回异步行迭代器（可取消）。"""
        result = await self._call_transport(
            req, cancel_event=cancel_event, timeout=timeout,
        )
        if hasattr(result, "__aiter__"):
            return result
        if isinstance(result, str):
            async def _single() -> AsyncIterator[str]:
                yield result
            return _single()
        return _aiter_from_sync(result)

    async def send_nonstream(
        self,
        req: dict[str, Any],
        *,
        timeout: float | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> str:
        """非流式请求（默认 httpx，异步；可取消；注入同步 transport 在线程跑）。"""
        result = await self._call_transport(
            req, cancel_event=cancel_event, timeout=timeout,
        )
        if hasattr(result, "__aiter__"):
            return await _consume_async(result, cancel_event)
        if isinstance(result, str):
            return result
        if isinstance(result, (bytes, bytearray)):
            return bytes(result).decode("utf-8", "replace")
        # 同步 iterable/iterator：包装成带资源清理的异步迭代器后消费，
        # 使取消/超时/解析失败都能按有界策略关闭（含外层可迭代对象）。
        return await _consume_async(_SyncIterToAsync(result), cancel_event)


__all__ = ["LlmRuntime", "LlmCancelled"]
