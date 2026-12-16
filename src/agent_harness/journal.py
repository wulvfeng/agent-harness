"""TurnJournal（0.8.0）—— 对话轮次的事件日志，供断线重连 / 事后排查。

为什么需要它
-------------------------------------------------------------------
统一事件协议已经给每条事件带上 ``turn_id`` 与 ``sequence``，但此前没有
**执行侧**的留存：网页断流 / 刷新后，只能看到宿主已落的半截回复，既不知道
这轮是否还在跑，也拿不回缺失的增量。本模块在 ``ConversationRunner`` 旁
保存最近若干轮的事件（有界内存，不落盘），配合平台接口提供：

    GET /v1/chat/turns/{turn_id}/events?afterSeq=4

返回 ``{turn_id, status, events, last_sequence, truncated, ...}``。状态区分
``running / completed / failed / cancelled / interrupted``。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .events import AgentEvent

__all__ = ["TurnJournal", "DEFAULT_MAX_TURNS", "DEFAULT_MAX_EVENTS_PER_TURN"]

DEFAULT_MAX_TURNS = 200
DEFAULT_MAX_EVENTS_PER_TURN = 2000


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
            "result": dict(self.result),
        }
        if include_events:
            payload["events"] = [dict(item) for item in self.events]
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

    def start(self, turn_id: str, owner: str = "", key: str = "") -> None:
        turn_id = str(turn_id or "").strip()
        if not turn_id:
            return
        with self._lock:
            existing = self._records.get(turn_id)
            if existing is not None and existing.status == "running":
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
            wire = event.to_wire()
        elif isinstance(event, dict):
            wire = dict(event)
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
                record = TurnRecord(turn_id=turn_id)
                self._records[turn_id] = record
            record.status = str(status or "")
            record.error = str(error or "")
            if isinstance(result, dict):
                record.result = dict(result)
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
                events = []
                for item in record.events:
                    try:
                        seq = int(item.get("sequence") or 0)
                    except (TypeError, ValueError):
                        seq = 0
                    if seq > threshold:
                        events.append(dict(item))
                summary["events"] = events
                # 增量续传要求事件序号连续：如果客户端携带的 after_seq 之前
                # 的记录已被截断淘汰（首条可用事件序号 > after_seq + 1），
                # 消费方必须重新拉取完整快照，不能把残缺尾部当成全部。
                first_available = int(summary.get("first_sequence") or 0)
                if threshold > 0 and first_available > threshold + 1:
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
