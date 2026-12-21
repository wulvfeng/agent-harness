"""ACP 客户端会话封装（阶段 C，1.7 整理 + P1-3/P2-2 队列与生命周期修复）。

把官方 agent-client-protocol SDK 的 Client 回调包成「按 session_id 路由的
update 队列 + 主动调用接口」。真正的权限审批适配在 ``permissions.py``；
本模块保留 ``build_client_handler`` 兼容入口。SDK 在函数内惰性导入，干净环境
import 本包不报错。

关键纪律：
- stdout 只走 ACP JSON-RPC 帧，诊断/日志走 stderr（由 SDK 子进程管理）；
- 按 session_id 路由 session_update（多会话隔离），同一会话串行 prompt；
- 取消走 conn.cancel(session_id)，不杀进程；
- 权限审批默认拒绝（见 permissions.py），绝不自动扩大权限或沙盒。

P1-3 队列溢出策略（不静默丢正文）：
- 正文增量 / 思考增量在队满时**保序合并**到队尾同类型块（保真、不丢字）；
- usage 快照（可覆盖状态）用最新值覆盖队尾同类快照；
- 其它关键事件（工具生命周期 / 权限 / 终态 / 未知）无法合并时：**标记该会话
  溢出**并计数，由 Session 在收尾前判定为不完整失败（HarnessIncompleteTurnError），
  绝不允许残缺正文以成功终态结束；
- 队列有界、不阻塞 JSON-RPC 读取循环；单个慢消费者不会拖垮其他会话。

P2-2 生命周期治理：
- ``ensure()`` 注册活动会话；``drop()`` 释放并记入有界「已关闭」集合，迟到事件
  不会重新创建常驻队列；
- 未知会话的预注册 update 进入有界临时缓存（按会话数/条数双重上限），
  对应会话 ``ensure()`` 时迁移；
- 溢出/丢弃计数按 Session 区分，供诊断。
"""

from __future__ import annotations

import asyncio
import collections
import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

# 权限回调签名：async (session_id, tool_call, options) -> optionId | None
# 返回 None / 未知 optionId → 拒绝；只接受宿主给出的 optionId。
PermissionHandler = Callable[[str, Any, list[Any]], Any]

#: 单会话 update 队列上限（P2：异常大量事件时的背压保护）
DEFAULT_QUEUE_MAXSIZE = 10000
#: 单会话文本/思考合并内容的字节预算（P2-8：防止仅按条数限制导致内存失控）
DEFAULT_QUEUE_MAX_BYTES = 1024 * 1024
#: 已关闭会话 ID 记忆上限（防止迟到事件重建常驻队列；有界防内存增长）
DEFAULT_CLOSED_MAXSIZE = 2048
#: 未知会话临时缓存上限（会话数 / 每会话条数）
DEFAULT_PENDING_SESSIONS = 64
#: 按会话诊断统计条目上限（有界，防止未知/淘汰会话无限累积）
DEFAULT_OVERFLOW_STATS_MAXSIZE = 256


def _is_text_chunk_kind(kind: str) -> bool:
    return kind in ("agent_message_chunk", "agent_thought_chunk")


def _content_bytes_of_update(update: Any) -> int:
    """估算文本/思考事件正文的 UTF-8 字节数（其它事件为 0）。"""
    try:
        if not _is_text_chunk_kind(_kind_of(update)):
            return 0
        return len(_content_text(update).encode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - 估算失败按 0，不阻断队列
        return 0


class UpdateQueue:
    """单会话有界 update 队列（兼容 asyncio.Queue 的 get/get_nowait/full）。"""

    def __init__(
        self,
        maxsize: int = DEFAULT_QUEUE_MAXSIZE,
        *,
        max_bytes: int = DEFAULT_QUEUE_MAX_BYTES,
    ) -> None:
        self._maxsize = max(1, int(maxsize))
        try:
            raw_bytes = int(max_bytes)
        except (TypeError, ValueError):
            raw_bytes = DEFAULT_QUEUE_MAX_BYTES
        self._max_bytes = raw_bytes if raw_bytes > 0 else 0
        self._items: collections.deque[Any] = collections.deque()
        self._event = asyncio.Event()
        #: 队列内文本/思考正文累计字节数（用于单会话内存预算）
        self._content_bytes = 0
        #: 因无法保真而溢出的次数（>0 表示该会话本轮可能丢失关键事件）
        self.overflow_count = 0
        self.last_overflow_kind = ""

    @property
    def maxsize(self) -> int:
        return self._maxsize

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def content_bytes(self) -> int:
        return self._content_bytes

    def full(self) -> bool:
        return len(self._items) >= self._maxsize

    def qsize(self) -> int:
        return len(self._items)

    def put_nowait(self, item: Any) -> None:
        if self.full():
            raise asyncio.QueueFull
        self._items.append(item)
        self._content_bytes += _content_bytes_of_update(item)
        self._event.set()

    def replace_last(self, item: Any) -> None:
        if not self._items:
            self.put_nowait(item)
            return
        old = self._items[-1]
        self._content_bytes = max(
            0,
            self._content_bytes
            - _content_bytes_of_update(old)
            + _content_bytes_of_update(item),
        )
        self._items[-1] = item
        self._event.set()

    def last(self) -> Any:
        return self._items[-1] if self._items else None

    def get_nowait(self) -> Any:
        if not self._items:
            raise asyncio.QueueEmpty
        item = self._items.popleft()
        self._content_bytes = max(
            0, self._content_bytes - _content_bytes_of_update(item),
        )
        if not self._items:
            self._event.clear()
        return item

    async def get(self) -> Any:
        while not self._items:
            self._event.clear()
            await self._event.wait()
        return self.get_nowait()

    def drain_nowait(self) -> list[Any]:
        out = list(self._items)
        self._items.clear()
        self._content_bytes = 0
        self._event.clear()
        return out

    def mark_overflow(self, kind: str = "") -> None:
        self.overflow_count += 1
        self.last_overflow_kind = kind


def _kind_of(update: Any) -> str:
    val = getattr(update, "sessionUpdate", None)
    if val is None and isinstance(update, dict):
        val = update.get("sessionUpdate") or update.get("session_update")
    return str(val or "")


def _content_text(update: Any) -> str:
    content = getattr(update, "content", None)
    if content is None and isinstance(update, dict):
        content = update.get("content")
    blocks = content if isinstance(content, (list, tuple)) else [content]
    parts: list[str] = []
    for block in blocks:
        if block is None:
            continue
        text = getattr(block, "text", None)
        if text is None and isinstance(block, dict):
            text = block.get("text")
        if text is not None:
            parts.append(str(text))
    return "".join(parts)


class UpdateRouter:
    """按 session_id 路由 ACP update：每个会话一个有界 UpdateQueue。"""

    def __init__(
        self,
        *,
        maxsize: int = DEFAULT_QUEUE_MAXSIZE,
        max_bytes: int = DEFAULT_QUEUE_MAX_BYTES,
        closed_maxsize: int = DEFAULT_CLOSED_MAXSIZE,
        pending_sessions: int = DEFAULT_PENDING_SESSIONS,
        stats_maxsize: int = DEFAULT_OVERFLOW_STATS_MAXSIZE,
    ) -> None:
        self._queues: dict[str, UpdateQueue] = {}
        self._pending: collections.OrderedDict[str, UpdateQueue] = collections.OrderedDict()
        self._closed: collections.OrderedDict[str, None] = collections.OrderedDict()
        self._lock = asyncio.Lock()
        self._maxsize = max(1, int(maxsize))
        try:
            raw_bytes = int(max_bytes)
        except (TypeError, ValueError):
            raw_bytes = DEFAULT_QUEUE_MAX_BYTES
        self._max_bytes = raw_bytes if raw_bytes > 0 else DEFAULT_QUEUE_MAX_BYTES
        self._closed_maxsize = max(1, int(closed_maxsize))
        self._pending_sessions = max(1, int(pending_sessions))
        self._stats_maxsize = max(1, int(stats_maxsize))
        #: 累计无法保真而丢失的事件数（含无法合并的溢出与未知/已关闭会话事件）
        self.dropped = 0
        #: 未知 / 已关闭会话的迟到事件计数（不创建常驻队列）
        self.orphaned = 0
        #: 按会话区分的溢出次数（有界 LRU 诊断表，淘汰/关闭时同步清理）
        self._overflow_by_session: collections.OrderedDict[str, int] = collections.OrderedDict()

    def _new_queue(self) -> UpdateQueue:
        return UpdateQueue(self._maxsize, max_bytes=self._max_bytes)

    def _record_overflow(self, sid: str, count: int = 1) -> None:
        if not sid:
            return
        self._overflow_by_session[sid] = (
            self._overflow_by_session.get(sid, 0) + max(0, int(count))
        )
        self._overflow_by_session.move_to_end(sid)
        while len(self._overflow_by_session) > self._stats_maxsize:
            self._overflow_by_session.popitem(last=False)

    # ---- 生命周期 -------------------------------------------------------

    async def ensure(self, session_id: str) -> UpdateQueue:
        sid = str(session_id or "")
        async with self._lock:
            q = self._queues.get(sid)
            if q is None:
                q = self._new_queue()
                pending = self._pending.pop(sid, None)
                if pending is not None:
                    for item in pending.drain_nowait():
                        if q.full():
                            q.mark_overflow(_kind_of(item))
                            self.dropped += 1
                        else:
                            q.put_nowait(item)
                    q.overflow_count += pending.overflow_count
                    if pending.overflow_count:
                        q.last_overflow_kind = pending.last_overflow_kind
                        self._record_overflow(sid, pending.overflow_count)
                self._queues[sid] = q
                self._closed.pop(sid, None)
            return q

    async def drop(
        self, session_id: str, *, guard: Callable[[], bool] | None = None,
    ) -> None:
        sid = str(session_id or "")
        async with self._lock:
            if guard is not None and not guard():
                return
            self._queues.pop(sid, None)
            self._pending.pop(sid, None)
            self._overflow_by_session.pop(sid, None)
            self._remember_closed(sid)

    def _remember_closed(self, sid: str) -> None:
        if not sid:
            return
        self._closed.pop(sid, None)
        self._closed[sid] = None
        while len(self._closed) > self._closed_maxsize:
            self._closed.popitem(last=False)

    async def clear(self) -> None:
        """清理全部会话队列/临时缓存/关闭集合（Runtime 关闭时调用）。"""
        async with self._lock:
            self._queues.clear()
            self._pending.clear()
            self._closed.clear()
            self._overflow_by_session.clear()

    def session_ids(self) -> list[str]:
        return list(self._queues)

    def active_sessions(self) -> set[str]:
        return set(self._queues)

    def overflow_stats(self) -> dict[str, int]:
        """按会话区分的溢出次数（只读有界诊断）。"""
        out = dict(self._overflow_by_session)
        for sid, q in self._queues.items():
            if q.overflow_count:
                out[sid] = max(out.get(sid, 0), q.overflow_count)
        if len(out) > self._stats_maxsize:
            # 极端情况下（大量活动会话同时溢出）仍保证返回有界诊断
            items = list(out.items())[-self._stats_maxsize:]
            out = dict(items)
        return out

    # ---- 入队（保真合并 / 溢出标记）-------------------------------------

    def _mark_overflow(self, sid: str, q: UpdateQueue, kind: str, reason: str = "") -> bool:
        q.mark_overflow(kind)
        self._record_overflow(sid)
        self.dropped += 1
        logger.warning(
            "ACP update 队列溢出（%s），本轮将按不完整失败: "
            "session=%s kind=%s maxsize=%s max_bytes=%s",
            reason or "无法保真合并", sid, kind or "<unknown>",
            self._maxsize, self._max_bytes,
        )
        return False

    def _apply_push(self, sid: str, q: UpdateQueue, update: Any) -> bool:
        kind = _kind_of(update)
        if _is_text_chunk_kind(kind) and q.max_bytes:
            incoming = _content_bytes_of_update(update)
            if q.content_bytes + incoming > q.max_bytes:
                return self._mark_overflow(sid, q, kind, "文本字节预算超限")
        if not q.full():
            q.put_nowait(update)
            return True

        last = q.last()
        last_kind = _kind_of(last)
        # 1) 正文 / 思考增量：与队尾同类型块保序合并（保真，不丢字）
        if _is_text_chunk_kind(kind) and last_kind == kind:
            merged = {
                "sessionUpdate": kind,
                "content": {"text": _content_text(last) + _content_text(update)},
            }
            # 合并后的字节数仍需受预算约束（防止多块累计绕过）
            if q.max_bytes and q.content_bytes - _content_bytes_of_update(last) + \
                    _content_bytes_of_update(merged) > q.max_bytes:
                return self._mark_overflow(sid, q, kind, "文本合并后字节超限")
            q.replace_last(merged)
            return True
        # 2) usage 快照：可覆盖状态，用最新值替换队尾同类快照
        if kind == "usage_update" and last_kind == "usage_update":
            q.replace_last(update)
            return True
        # 3) 无法保真：标记溢出，由 Session 判定为不完整失败（绝不静默丢）
        return self._mark_overflow(sid, q, kind)

    async def push(self, session_id: str, update: Any) -> None:
        sid = str(session_id or "")
        async with self._lock:
            q = self._queues.get(sid)
            if q is not None:
                self._apply_push(sid, q, update)
                return
            if sid in self._closed:
                # 已关闭会话的迟到事件：绝不重建常驻队列
                self.orphaned += 1
                return
            # 未知会话：进入有界临时缓存（支持回调先于 prompt 注册到达）
            pending = self._pending.get(sid)
            if pending is None:
                while len(self._pending) >= self._pending_sessions:
                    old_sid, old_q = self._pending.popitem(last=False)
                    lost = old_q.qsize()
                    self.orphaned += lost
                    self.dropped += lost
                    # 淘汰 pending 时同步清理关联诊断，避免无限增长
                    self._overflow_by_session.pop(old_sid, None)
                pending = self._new_queue()
                self._pending[sid] = pending
            self._apply_push(sid, pending, update)

    async def drain(self, session_id: str) -> list[Any]:
        sid = str(session_id or "")
        q = self._queues.get(sid)
        if q is None:
            pending = self._pending.get(sid)
            if pending is None:
                return []
            async with self._lock:
                self._pending.pop(sid, None)
            return pending.drain_nowait()
        return q.drain_nowait()


def build_client_handler(
    router: UpdateRouter,
    permission_handler: PermissionHandler | None,
    *,
    permission_timeout: float = 30.0,
):
    """构造 acp.Client 子类实例（惰性依赖 acp，实际实现在 permissions）。"""
    from .permissions import build_client_handler as _build

    return _build(
        router, permission_handler, permission_timeout=permission_timeout,
    )
