"""TurnJournal（0.8.0）—— 对话轮次的事件日志，供断线重连 / 事后排查。

为什么需要它
-------------------------------------------------------------------
统一事件协议已经给每条事件带上 ``turn_id`` 与 ``sequence``，但此前没有
**执行侧**的留存：网页断流 / 刷新后，只能看到宿主已落的半截回复，既不知道
这轮是否还在跑，也拿不回缺失的增量。本模块在 ``ConversationRunner`` 旁
保存最近若干轮的事件（有界内存，不落盘），配合平台接口提供：

    GET /v1/chat/turns/{turn_id}/events?afterSeq=4

返回 ``{turn_id, status, events, last_sequence, truncated, reset_required, ...}``。
状态区分 ``running / completed / failed / cancelled / interrupted``。

快照隔离 / 序号连续性（0.8.3）
-------------------------------------------------------------------
- 写入与读取均做深拷贝：调用方修改自己拿到的事件/结果，不会污染 Journal
  内部保存的数据。字段不可 ``deepcopy`` 时退化为浅拷贝——旁路日志永不打断
  主流程，也不让回放接口 500。
- ``sequence`` 由协议约定每轮从 1 连续递增（``ConversationRunner`` 在写入
  前统一重排）。``get(after_seq>0)`` 会同时识别三类不连续并置
  ``reset_required=True``：①容量截断导致游标之前的记录已被淘汰；
  ②返回的事件序号没有从 ``after_seq+1`` 开始连续递增（如 1,2,4 缺 3）；
  ③游标超出日志已知最大序号（客户端比日志更超前，续传无法校验）。
  客户端应重新拉 ``after_seq=0`` 的完整快照。
"""

from __future__ import annotations

import threading
import time
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from .events import AgentEvent

__all__ = ["TurnJournal", "DEFAULT_MAX_TURNS", "DEFAULT_MAX_EVENTS_PER_TURN"]

DEFAULT_MAX_TURNS = 200
DEFAULT_MAX_EVENTS_PER_TURN = 2000


def _safe_copy(value: Any) -> Any:
    """深拷贝快照；遇到不可拷贝对象时退化为浅拷贝。

    日志只是旁路：写入或回放都不该因为某个字段不可 ``deepcopy`` 而打断主流程
    或让回放接口 500。退化时仍复制顶层容器，常见的「调用方改自己那份」仍被隔离。
    """
    try:
        return deepcopy(value)
    except Exception:  # noqa: BLE001 - 退化为浅拷贝，保证可用
        if isinstance(value, dict):
            return dict(value)
        if isinstance(value, (list, tuple)):
            return list(value)
        return value


@dataclass
class TurnRecord:
    turn_id: str
    owner: str
    key: str
    status: str = "running"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    events: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    result: dict[str, Any] = field(default_factory=dict)
    truncated: bool = False

    def summary(self, *, include_events: bool = True) -> dict[str, Any]:
        first_seq = 0
        last_seq = 0
        for item in self.events:
            try:
                seq = int(item.get("sequence") or 0)
            except (TypeError, ValueError):
                continue
            if seq <= 0:
                continue
            if first_seq == 0 or seq < first_seq:
                first_seq = seq
            if seq > last_seq:
                last_seq = seq
        payload: dict[str, Any] = {
            "turn_id": self.turn_id,
            "owner": self.owner,
            "key": self.key,
            "status": self.status,
            "active": self.status == "running",
            "error": self.error,
            "truncated": self.truncated,
            "event_count": len(self.events),
            "first_sequence": first_seq,
            "last_sequence": last_seq,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "result": _safe_copy(self.result),
        }
        if include_events:
            payload["events"] = [_safe_copy(item) for item in self.events]
        return payload


class TurnJournal:
    """有界的内存轮次日志（线程安全；供事件回放与监控）。"""

    def __init__(
        self,
        *,
        max_turns: int = DEFAULT_MAX_TURNS,
        max_events_per_turn: int = DEFAULT_MAX_EVENTS_PER_TURN,
    ) -> None:
        self._max_turns = max(1, int(max_turns or DEFAULT_MAX_TURNS))
        self._max_events = max(10, int(max_events_per_turn or DEFAULT_MAX_EVENTS_PER_TURN))
        self._lock = threading.Lock()
        self._records: dict[str, TurnRecord] = {}

    # ---- 写入 ----------------------------------------------------------

    def has(self, turn_id: str) -> bool:
        """该轮次 ID 是否仍留存于 Journal（活跃或已结束，尚未被淘汰）。"""
        key = str(turn_id or "").strip()
        if not key:
            return False
        with self._lock:
            return key in self._records

    def start(self, turn_id: str, owner: str = "", key: str = "") -> None:
        turn_id = str(turn_id or "").strip()
        if not turn_id:
            return
        with self._lock:
            # 重复 turn_id 不覆盖已有记录（活跃或已结束）：Runner 注册阶段会用
            # DuplicateTurnError 拒绝重复执行，这里守住 Journal 内部一致性。
            if self._records.get(turn_id) is not None:
                return
            self._records[turn_id] = TurnRecord(
                turn_id=turn_id, owner=str(owner or ""), key=str(key or ""),
            )
            self._prune_locked()

    def append(
        self,
        turn_id: str,
        owner: str,
        key: str,
        event: AgentEvent | dict[str, Any],
    ) -> None:
        turn_id = str(turn_id or "").strip()
        if not turn_id:
            return
        if isinstance(event, AgentEvent):
            wire = _safe_copy(event.to_wire())
        elif isinstance(event, dict):
            wire = _safe_copy(event)
        else:
            return
        with self._lock:
            record = self._records.get(turn_id)
            if record is None:
                record = TurnRecord(
                    turn_id=turn_id, owner=str(owner or ""), key=str(key or ""),
                )
                self._records[turn_id] = record
                self._prune_locked()
            record.events.append(wire)
            if len(record.events) > self._max_events:
                # 超限丢最旧事件（保留尾部最新上下文）；标记 truncated 供消费方决策
                overflow = len(record.events) - self._max_events
                del record.events[:overflow]
                record.truncated = True
            record.updated_at = time.time()

    def finish(
        self,
        turn_id: str,
        status: str,
        *,
        error: str = "",
        result: dict[str, Any] | None = None,
    ) -> None:
        turn_id = str(turn_id or "").strip()
        if not turn_id:
            return
        with self._lock:
            record = self._records.get(turn_id)
            if record is None:
                # 记录可能已被淘汰（或从未 start）：补一条空归属记录，保证
                # finish() 永不因缺参数抛错（旁路日志不能打断主流程）。
                record = TurnRecord(turn_id=turn_id, owner="", key="")
                self._records[turn_id] = record
            record.status = str(status or "")
            record.error = str(error or "")
            if isinstance(result, dict):
                record.result = _safe_copy(result)
            record.updated_at = time.time()
            self._prune_locked()

    # ---- 读取 ----------------------------------------------------------

    def get(
        self,
        turn_id: str,
        *,
        owner: str = "",
        key: str = "",
        after_seq: int = 0,
        include_events: bool = True,
    ) -> dict[str, Any] | None:
        turn_id = str(turn_id or "").strip()
        if not turn_id:
            return None
        with self._lock:
            record = self._records.get(turn_id)
            if record is None:
                return None
            if owner and record.owner != str(owner):
                return None
            if key and record.key != str(key):
                return None
            summary = record.summary(include_events=False)
            summary["reset_required"] = False
            if include_events:
                try:
                    threshold = int(after_seq or 0)
                except (TypeError, ValueError):
                    threshold = 0
                threshold = max(0, threshold)
                events: list[dict[str, Any]] = []
                gap = False
                expected = threshold + 1
                for item in record.events:
                    try:
                        seq = int(item.get("sequence") or 0)
                    except (TypeError, ValueError):
                        seq = 0
                    if seq <= threshold:
                        continue
                    if threshold > 0 and seq != expected:
                        gap = True
                    expected = seq + 1
                    events.append(_safe_copy(item))
                summary["events"] = events
                # 增量续传要求事件序号连续：①容量截断把游标之前的记录淘汰；
                # ②返回的事件序号没有从 after_seq+1 开始连续递增（数据缺口）；
                # ③游标超出日志已知最大序号（客户端比日志更超前，续传无法校验）。
                first_available = int(summary.get("first_sequence") or 0)
                last_available = int(summary.get("last_sequence") or 0)
                if threshold > 0:
                    if first_available and first_available > threshold + 1:
                        summary["reset_required"] = True
                    elif gap:
                        summary["reset_required"] = True
                    elif threshold > last_available:
                        summary["reset_required"] = True
            return summary

    def active_turns(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                rec.summary(include_events=False)
                for rec in self._records.values()
                if rec.status == "running"
            ]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            counts: dict[str, int] = {}
            for record in self._records.values():
                counts[record.status] = counts.get(record.status, 0) + 1
            return {
                "turns": len(self._records),
                "active": counts.get("running", 0),
                "by_status": counts,
                "max_turns": self._max_turns,
                "max_events_per_turn": self._max_events,
            }

    def clear(self) -> None:
        with self._lock:
            self._records.clear()

    # ---- 内部 ----------------------------------------------------------

    def _prune_locked(self) -> None:
        if len(self._records) <= self._max_turns:
            return
        # 只淘汰已结束的最旧记录，不淘汰正在跑的
        for turn_id in list(self._records.keys()):
            if len(self._records) <= self._max_turns:
                break
            record = self._records[turn_id]
            if record.status == "running":
                continue
            self._records.pop(turn_id, None)
