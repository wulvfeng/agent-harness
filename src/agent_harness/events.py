"""统一事件协议（v1）—— 流式执行过程的跨基座标准事件。

设计要点
-------------------------------------------------------------------
- 纯 stdlib、零 SDK / 零 Django 依赖（随 ``import agent_harness`` 不拉入任何重依赖）。
- **新增不改旧**：既有 ``stream()``（delta / tool / item / done 块）保持逐字不变；
  ``stream_events()`` 是并行的新通道，由 :func:`iter_agent_events` 做归一化。
  业务迁移可以按消费者逐个切换、双轨运行。
- 事件可 JSON 序列化：``to_wire()`` → dict → 可直接推 SSE / 落库回放；
  ``from_wire()`` 反向还原。版本号随每条事件下发，协议升级时消费方可分支。
- ``raw`` 是逃生口：保留归一化前的原始块（仅进程内用；``to_wire()`` 默认不带）。
  业务层**不得依赖**它 —— 迁移完成后应整体删除对 raw 的读取。

事件口径（v1）
-------------------------------------------------------------------
    turn.started      每轮流开始（先于任何块发出；data 恒为空 dict）
    text.delta        文本增量            data={"text": str, "turn": int?, "step": int?}
    text.replace      替换某 step 正文    data={"text": str, "reason": str, "turn": int?, "step": int?}
                      （重试清空 / 与完整消息对账修正；text 可为空串）
    reasoning.delta   思考增量（预留）    data={"text": str}
    tool.started      工具开始（预留）    —— legacy 流只在完成时给块，归一化层
                      不伪造 started；未来由基座源头直接发
    tool.completed    工具完成            data={"kind","name","summary","detail","ok", ...}
    tool.failed       工具失败            data 同 tool.completed，ok=False
    usage.updated     用量快照            data={"usage": {input/output/total/cached..., >0}}
    user.input.request   需要用户回复 / 申请权限  data={"request_id","kind","question",
                                              "options", "detail", ...}
    user.input.resolved  用户已回复 / 已决  data={"request_id","approved","answer","answers"}
    turn.completed    本轮成功收尾        data={"text","status","duration_ms","usage"}
    turn.failed       本轮异常            data={"error","error_type"}（随后仍向上抛原异常）
    turn.cancelled    本轮被取消          data={"reason"}（随后仍抛 CancelledError）
    session.checkpointed  会话状态已落盘   data={"session_id","resumed","resume_reason",
                                              "usage","chars","skills","history_applied",...}
                      （0.7.0 ConversationRunner 在 checkpoint 成功后发出，先于最终
                       turn.completed —— 消费方据此区分「模型生成完」与「会话可归档」）

⚠️ ``usage.updated`` 只是信息流，**不能作为计费 / 扣点依据** —— 权威用量取
``turn.completed.data["usage"]``，且仅在成功落库之后扣点（避免按事件流重复扣）。
⚠️ ``sequence`` 每轮从 1 递增，供 SSE 断线重连按序号续传 / 历史回放。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, AsyncIterator, Callable

from .errors import (
    HarnessCancelledError,
    HarnessError,
    HarnessIncompleteTurnError,
    HarnessTurnFailedError,
)
from .text import short_path as _short_path
from .text import shorten_paths as _shorten_paths
from .text import truncate_line as _truncate_line

EVENT_PROTOCOL_VERSION = 1

#: 合法的「成功」终态状态（小写比较）。空 / 缺省状态按 ``completed`` 处理
#: （DSH 的 done 块不带 status）；其余未知值一律按失败保底，避免新 SDK 的
#: ``incomplete/aborted/expired`` 等状态被静默当成成功。
TURN_SUCCESS_STATUSES = frozenset({"completed", "success", "succeeded"})

#: 工具输出落到事件 ``detail`` 时的裁剪上限（与平台对话执行记录同口径）
EVENT_DETAIL_MAX_CHARS = 4000


class EventType(str, Enum):
    """统一事件类型（字符串值即 wire 上的 ``type``）。"""

    TURN_STARTED = "turn.started"
    TEXT_DELTA = "text.delta"
    TEXT_REPLACE = "text.replace"
    REASONING_DELTA = "reasoning.delta"
    TOOL_STARTED = "tool.started"
    TOOL_COMPLETED = "tool.completed"
    TOOL_FAILED = "tool.failed"
    USAGE_UPDATED = "usage.updated"
    TURN_COMPLETED = "turn.completed"
    TURN_FAILED = "turn.failed"
    TURN_CANCELLED = "turn.cancelled"
    USER_INPUT_REQUEST = "user.input.request"
    USER_INPUT_RESOLVED = "user.input.resolved"
    SESSION_CHECKPOINTED = "session.checkpointed"


@dataclass(frozen=True)
class AgentEvent:
    """一条统一执行事件；字段全部可 JSON 序列化（``raw`` 除外，默认不上 wire）。"""

    type: EventType
    session_id: str = ""
    turn_id: str = ""
    sequence: int = 0
    timestamp: float = 0.0
    backend: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    raw: Any = None
    protocol_version: int = EVENT_PROTOCOL_VERSION

    def to_wire(self, *, include_raw: bool = False) -> dict[str, Any]:
        """转成可直接 ``json.dumps`` / 推 SSE 的 dict。"""
        etype = self.type.value if isinstance(self.type, EventType) else str(self.type)
        payload: dict[str, Any] = {
            "v": int(self.protocol_version),
            "type": etype,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "sequence": int(self.sequence),
            "timestamp": float(self.timestamp),
            "backend": self.backend,
            "data": _jsonable(self.data) if self.data else {},
        }
        if include_raw and self.raw is not None:
            payload["raw"] = _jsonable(self.raw)
        return payload

    @classmethod
    def from_wire(cls, payload: Any) -> "AgentEvent":
        """从 wire dict 还原；未知事件类型 / 非 dict 直接抛 ``ValueError``。"""
        if not isinstance(payload, dict):
            raise ValueError(f"事件必须是 dict，收到 {type(payload).__name__}")
        raw_type = payload.get("type")
        try:
            etype = EventType(raw_type)
        except ValueError as exc:
            raise ValueError(f"未知事件类型: {raw_type!r}") from exc
        data = payload.get("data")
        return cls(
            type=etype,
            session_id=str(payload.get("session_id") or ""),
            turn_id=str(payload.get("turn_id") or ""),
            sequence=_to_int(payload.get("sequence"), 0),
            timestamp=_to_float(payload.get("timestamp"), 0.0),
            backend=str(payload.get("backend") or ""),
            data=dict(data) if isinstance(data, dict) else {},
            raw=payload.get("raw"),
            protocol_version=_to_int(payload.get("v"), EVENT_PROTOCOL_VERSION),
        )


# ---------------------------------------------------------------------------
# 值归一化工具（供归一化层与测试用）
# ---------------------------------------------------------------------------
def _get(obj: Any, key: str, default: Any = None) -> Any:
    """从 dict / 对象统一取字段（两套基座的形状差异一处兜住）。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _to_int(value: Any, default: int) -> int:
    if _is_int(value):
        return int(value)
    try:
        if isinstance(value, str) and value.strip():
            return int(value)
    except (TypeError, ValueError):
        pass
    return default


def _to_float(value: Any, default: float) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    try:
        if isinstance(value, str) and value.strip():
            return float(value)
    except (TypeError, ValueError):
        pass
    return default


def _jsonable(value: Any) -> Any:
    """尽力转成 JSON 原生结构，保证 ``json.dumps`` 不失败。

    - Pydantic 对象走 ``model_dump(mode="json")``（RootModel 联合类型也变扁平 dict）
    - Enum 取 ``.value``；bytes 按 UTF-8 解码（失败用替换符）
    - 实在认不出的对象退化为 ``str(value)`` —— 宁可丢结构，不可让推流炸掉
    """
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, Enum):
        return _jsonable(value.value)
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        data = _safe_model_dump(dump)
        if data is not None:
            return _jsonable(data)
    return str(value)


def _safe_model_dump(dump: Callable[..., Any]) -> Any:
    """调用 ``model_dump``：兼容 ``warnings=False`` 与老版 pydantic。

    ⚠️ ``warnings=False``：RootModel 联合类型序列化时会对其它成员刷一串
    PydanticSerializationUnexpectedValue 警告，每条命令都刷会把日志淹掉。
    """
    try:
        return dump(mode="json", warnings=False)
    except TypeError:
        try:
            return dump(mode="json")
        except Exception:  # noqa: BLE001 - 序列化失败按「拿不到」处理
            return None
    except Exception:  # noqa: BLE001
        return None


def item_to_dict(item: Any) -> dict[str, Any]:
    """把 Codex 的 ThreadItem 转成扁平 dict。

    ⚠️ ``ThreadItem`` 是 RootModel 联合类型，真正字段挂在 ``.root`` 上；
    ``model_dump(mode="json")`` 出来是**扁平**的（command / exit_code / type…），
    不是 ``{"root": {...}}``。兼容：dict、``{"root": {...}}`` 包装、Pydantic 对象。
    拿不到就返回 ``{}``。
    """
    if item is None:
        return {}
    if isinstance(item, dict):
        root = item.get("root")
        if isinstance(root, dict) and len(item) == 1:
            return _jsonable(root)
        return _jsonable(item)
    dump = getattr(item, "model_dump", None)
    if callable(dump):
        data = _safe_model_dump(dump)
        if isinstance(data, dict):
            return _jsonable(data)
    root = getattr(item, "root", None)
    if root is not None and root is not item:
        return item_to_dict(root)
    return {}


def normalize_usage(raw: Any) -> dict[str, int]:
    """把两套基座的用量结构压成统一的扁平 dict（只保留 > 0 的整数字段）。

    兼容形状：
        codex ``ThreadTokenUsage(last=TokenUsage(...), total=TokenUsage(...),
              model_context_window=...)`` 或已压平的 dict；
        dsh   done 事件里的 ``usage`` 子对象 / 平铺事件 / ``DshCallRecord``。

    ⚠️ 必须先在**原始对象**上取 ``last`` / ``total`` 再往子字段里取（先把对象
    压成扁平 dict 会丢掉子对象 → ``total_tokens`` 永远取不到）。
    ⚠️ 不填 0：0 会被误读成「真的用了 0 token」；取不到字段直接省略。
    """
    if raw is None or (isinstance(raw, (int, float)) and not isinstance(raw, bool)):
        return {}
    out: dict[str, int] = {}

    last = _get(raw, "last")
    total = _get(raw, "total")
    if last is not None and not isinstance(last, (int, float)):
        for key in ("input_tokens", "output_tokens", "cached_input_tokens"):
            value = _get(last, key)
            if _is_int(value):
                out[key] = int(value)
    if total is not None:
        if isinstance(total, (int, float)) and not isinstance(total, bool):
            out["total_tokens"] = int(total)
        else:
            value = _get(total, "total_tokens")
            if _is_int(value):
                out["total_tokens"] = int(value)

    for key in (
        "input_tokens", "output_tokens", "total_tokens",
        "cached_input_tokens", "model_context_window",
    ):
        value = _get(raw, key)
        if _is_int(value):
            out[key] = int(value)
    return {k: v for k, v in out.items() if v > 0}


def _clip(value: Any, limit: int = EVENT_DETAIL_MAX_CHARS) -> str:
    """把任意输出压成可展示文本：去尾部空白、超长截断并注明总长度。"""
    text = str(value or "").rstrip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n…（已截断，共 {len(text)} 字符）"


# Codex ThreadItem 类型 → 归一化种类（type 字段是 camelCase；类名兜底）
_ITEM_KIND_ALIASES: dict[str, str] = {
    "commandExecution": "command",
    "CommandExecutionThreadItem": "command",
    "fileChange": "file",
    "FileChangeThreadItem": "file",
    "mcpToolCall": "mcp",
    "McpToolCallThreadItem": "mcp",
    "webSearch": "web",
    "WebSearchThreadItem": "web",
    "dynamicToolCall": "generic",
    "DynamicToolCallThreadItem": "generic",
    "collabAgentToolCall": "generic",
    "CollabAgentToolCallThreadItem": "generic",
}


def _codex_item_event(item: Any) -> tuple[EventType, dict[str, Any]] | None:
    """Codex ThreadItem → (事件类型, data)；不展示的条目返回 None。

    ``summary`` 是短素材（命令原文 / "修改 N 个文件" / 工具名）；
    ``title`` 是展示用一行（与平台 ``summarize_thread_item`` 同风格：
    ``运行命令 · …`` / ``修改文件 · …`` / ``调用工具 · …``），业务层直接展示它。
    """
    data = item_to_dict(item)
    if not data:
        return None
    raw_kind = str(data.get("type") or "")
    kind = _ITEM_KIND_ALIASES.get(raw_kind)
    if kind == "command":
        command = str(data.get("command") or "").strip()
        if not command:
            return None
        exit_code = data.get("exit_code")
        exit_code = int(exit_code) if _is_int(exit_code) else None
        duration = data.get("duration_ms")
        duration = int(duration) if _is_int(duration) else None
        ok = exit_code in (0, None)
        shown = _truncate_line(_shorten_paths(command), 200)
        suffix = f"（退出码 {exit_code}）" if exit_code not in (None, 0) else ""
        payload = {
            "kind": "command",
            "name": "command",
            "summary": command,
            "title": f"运行命令 · {shown}{suffix}" if shown else "运行命令",
            "detail": _clip(data.get("aggregated_output")),
            "command": command,
            "exit_code": exit_code,
            "duration_ms": duration,
            "ok": ok,
        }
        return (EventType.TOOL_COMPLETED if ok else EventType.TOOL_FAILED, payload)

    if kind == "file":
        paths: list[str] = []
        changes = data.get("changes")
        if isinstance(changes, list):
            for change in changes:
                path = str(_get(change, "path") or "").strip()
                if path:
                    paths.append(path)
        if not paths:
            return None
        status = data.get("status")
        status_text = str(getattr(status, "value", status) or "")
        ok = status_text not in ("failed", "error", "rejected", "declined")
        shown = "、".join(_short_path(p) for p in paths[:5])
        if len(paths) > 5:
            shown = f"{shown} 等 {len(paths)} 个文件" if shown else f"{len(paths)} 个文件"
        payload = {
            "kind": "file",
            "name": "file_change",
            "summary": f"修改 {len(paths)} 个文件",
            "title": f"修改文件 · {shown}" if shown else "修改文件",
            "detail": _clip("\n".join(paths)),
            "paths": paths,
            "ok": ok,
        }
        return (EventType.TOOL_COMPLETED if ok else EventType.TOOL_FAILED, payload)

    if kind == "mcp":
        tool = str(data.get("tool") or "工具")
        server = data.get("server")
        title = f"调用工具 · {server}/{tool}" if server else f"调用工具 · {tool}"
        payload = {
            "kind": "tool",
            "name": tool,
            "summary": tool,
            "title": title,
            "detail": "",
            "ok": True,
        }
        return (EventType.TOOL_COMPLETED, payload)

    if kind == "web":
        query = str(data.get("query") or "")
        shown = _truncate_line(query, 120)
        payload = {
            "kind": "tool",
            "name": "web_search",
            "summary": query,
            "title": f"联网搜索 · {shown}" if shown else "联网搜索",
            "detail": "",
            "ok": True,
        }
        return (EventType.TOOL_COMPLETED, payload)

    if kind == "generic":
        tool = str(data.get("tool") or data.get("name") or "工具")
        summary = str(data.get("query") or data.get("command") or tool)
        payload = {
            "kind": "tool",
            "name": tool,
            "summary": _clip(summary, 500),
            "title": f"调用工具 · {tool}",
            "detail": "",
            "ok": True,
        }
        return (EventType.TOOL_COMPLETED, payload)

    # agentMessage / reasoning / plan / …不展示，保持界面克制
    return None


def _dsh_tool_event(text: str) -> tuple[EventType, dict[str, Any]]:
    """dsh 的 tool 块（``工具名 · 要点``）→ tool.completed。"""
    name = text.split(" · ", 1)[0].strip() or "tool"
    payload = {
        "kind": "tool",
        "name": name,
        "summary": text,
        "title": text,
        "detail": "",
        "ok": True,
    }
    return EventType.TOOL_COMPLETED, payload


def _events_for_chunk(
    chunk: Any,
    usage_provider: Callable[[], Any] | None,
) -> list[tuple[EventType, dict[str, Any], Any]]:
    """把一个 legacy 块（codex StreamChunk 对象 / dsh dict）转成 0..N 个事件。"""
    ctype = str(_get(chunk, "type") or "")

    if ctype == "delta":
        text = str(_get(chunk, "text") or "")
        if not text:
            return []
        data: dict[str, Any] = {"text": text}
        for key in ("turn", "step"):
            value = _get(chunk, key)
            if isinstance(value, int) and not isinstance(value, bool):
                data[key] = value
        return [(EventType.TEXT_DELTA, data, None)]

    if ctype == "text_replace":
        # 替换某 step 的正文（重试清空 / 与完整消息对账修正）；text 可为空串
        data = {"text": str(_get(chunk, "text") or "")}
        for key in ("turn", "step"):
            value = _get(chunk, key)
            if isinstance(value, int) and not isinstance(value, bool):
                data[key] = value
        reason = _get(chunk, "reason")
        if reason:
            data["reason"] = str(reason)
        return [(EventType.TEXT_REPLACE, data, None)]

    if ctype == "item":
        item = _get(chunk, "item")
        mapped = _codex_item_event(item)
        if mapped is None:
            return []
        etype, data = mapped
        return [(etype, data, item_to_dict(item))]

    if ctype == "tool":
        text = str(_get(chunk, "text") or "")
        if not text:
            return []
        etype, data = _dsh_tool_event(text)
        return [(etype, data, {"text": text})]

    if ctype == "done":
        text = str(_get(chunk, "text") or "")
        raw_status = _get(chunk, "status")
        status = str(raw_status if raw_status not in (None, "") else "completed").strip()
        duration = _get(chunk, "duration_ms")
        duration = int(duration) if _is_int(duration) else None
        usage = normalize_usage(_get(chunk, "usage"))
        if not usage and usage_provider is not None:
            try:
                usage = normalize_usage(usage_provider())
            except Exception:  # noqa: BLE001 - 指标是增强项，失败不拖垮收尾
                usage = {}

        events: list[tuple[EventType, dict[str, Any], Any]] = []
        if usage:
            events.append((EventType.USAGE_UPDATED, {"usage": dict(usage)}, None))

        completed_data: dict[str, Any] = {
            "text": text,
            "status": status,
            "duration_ms": duration,
            "usage": dict(usage),
        }
        result = _get(chunk, "result")
        if result is not None:
            completed_data["result"] = result

        lowered = status.lower()
        if lowered in ("cancelled", "canceled", "interrupted"):
            events.append((EventType.TURN_CANCELLED, {"reason": status}, None))
        elif lowered in ("failed", "error", "timeout", "parse_failed"):
            events.append((
                EventType.TURN_FAILED,
                {"error": str(_get(chunk, "error") or status), "error_type": status},
                None,
            ))
        elif lowered in TURN_SUCCESS_STATUSES:
            events.append((EventType.TURN_COMPLETED, completed_data, None))
        else:
            # 未知状态保持失败闭包：严格模式下会抛 HarnessTurnFailedError，
            # 非严格模式也能看到 turn.failed 事件，而不是静默成功。
            events.append((
                EventType.TURN_FAILED,
                {
                    "error": f"未知执行终态状态: {status}",
                    "error_type": f"unknown_status:{status}",
                    "status": status,
                },
                None,
            ))
        return events

    return []


_TERMINAL_EVENTS = (
    EventType.TURN_COMPLETED,
    EventType.TURN_FAILED,
    EventType.TURN_CANCELLED,
)


def _terminal_exception(
    terminal: EventType | None,
    data: dict[str, Any],
) -> HarnessError | None:
    """根据终态事件给出应抛的异常；成功终态/非严格模式返回 None。"""
    if terminal is EventType.TURN_FAILED:
        error = str(data.get("error") or data.get("error_type") or "turn failed")
        return HarnessTurnFailedError(
            error,
            error=error,
            error_type=str(data.get("error_type") or ""),
        )
    if terminal is EventType.TURN_CANCELLED:
        reason = str(data.get("reason") or "cancelled")
        return HarnessCancelledError(f"turn cancelled: {reason}")
    return None


async def iter_agent_events(
    chunks: AsyncIterator[Any],
    *,
    backend: str,
    session_id: str = "",
    turn_id: str = "",
    usage_provider: Callable[[], Any] | None = None,
    start_sequence: int = 0,
    emit_turn_started: bool = True,
    strict: bool = True,
) -> AsyncIterator[AgentEvent]:
    """把 legacy 块流归一成 :class:`AgentEvent` 流（统一事件协议 v1）。

    Args:
        chunks: codex / dsh 的 ``stream()`` 返回的异步迭代器。
        backend: 基座标识（``"codex"`` / ``"dsh"`` / 第三方注册名）。
        session_id / turn_id: 会话与轮次标识（写入每条事件）。
        usage_provider: 可选；done 块自身不带 usage 时（dsh）从这里取
            ``last_record`` 之类的记录对象。
        start_sequence: 续传起点（默认 0 → 首条事件 sequence=1）。
        emit_turn_started: 首条是否补 ``turn.started``（默认 True）。

    ``strict=True``（默认）时的终态契约（消费方只需 try/except）：
    - 收到 ``turn.failed`` → 事件先下发，迭代结束后抛 ``HarnessTurnFailedError``；
    - 收到 ``turn.cancelled`` → 先下发事件，结束后抛 ``HarnessCancelledError``；
    - 流结束却**没有任何终态事件** → 补发一条 ``turn.failed``（error_type=
      ``HarnessIncompleteTurnError``）并抛 ``HarnessIncompleteTurnError``。
      只有 ``turn.completed`` 才算成功，避免半截执行被当成成功落库。
    ``strict=False`` 仅用于观测/兼容旧行为，业务链路不应使用。
    ``strict=True`` 时不改写原异常：输入流自身抛错仍原样上抛（先补发
    ``turn.failed`` / ``turn.cancelled``）。
    """
    seq = start_sequence
    terminal: EventType | None = None
    terminal_data: dict[str, Any] = {}

    def _make(etype: EventType, data: dict[str, Any], raw: Any = None) -> AgentEvent:
        nonlocal seq
        seq += 1
        return AgentEvent(
            type=etype,
            session_id=session_id,
            turn_id=turn_id,
            sequence=seq,
            timestamp=time.time(),
            backend=backend,
            data=data,
            raw=raw,
            protocol_version=EVENT_PROTOCOL_VERSION,
        )

    if emit_turn_started:
        yield _make(EventType.TURN_STARTED, {})

    iterator = chunks.__aiter__()
    try:
        while True:
            try:
                chunk = await iterator.__anext__()
            except StopAsyncIteration:
                break
            except asyncio.CancelledError:
                yield _make(EventType.TURN_CANCELLED, {"reason": "cancelled"})
                raise
            except Exception as exc:  # noqa: BLE001 - 先发失败事件，再原样抛出
                yield _make(
                    EventType.TURN_FAILED,
                    {"error": str(exc), "error_type": type(exc).__name__},
                )
                raise

            try:
                events = _events_for_chunk(chunk, usage_provider)
            except Exception:  # noqa: BLE001 - 单个畸形块不该打断整轮
                events = []
            for etype, data, raw in events:
                if etype in _TERMINAL_EVENTS:
                    terminal = etype
                    terminal_data = data
                yield _make(etype, data, raw)
    finally:
        # 消费方提前 break / aclose：把上游流一起关掉（codex 的 GeneratorExit
        # 分支靠这个触发中断后台 turn，避免继续消耗配额）。
        aclose = getattr(iterator, "aclose", None)
        if callable(aclose):
            try:
                await aclose()
            except BaseException:  # noqa: BLE001 - 收尾路径不覆盖原异常
                pass

    if not strict:
        return
    if terminal is None:
        msg = (
            "事件流结束但未收到终态事件（turn.completed / turn.failed / "
            "turn.cancelled），按执行中断处理"
        )
        yield _make(
            EventType.TURN_FAILED,
            {"error": msg, "error_type": "HarnessIncompleteTurnError"},
        )
        raise HarnessIncompleteTurnError(msg)
    exc = _terminal_exception(terminal, terminal_data)
    if exc is not None:
        raise exc


async def iter_session_events(
    chat: Any,
    prompt: str,
    *,
    backend: str = "",
    strict: bool = True,
    **stream_kwargs: Any,
) -> AsyncIterator[AgentEvent]:
    """会话级事件入口（业务层唯一需要调用的流式接口）。

    - 内置 codex / dsh：直接走 ``chat.stream_events()``；
    - 第三方适配器只实现了旧 ``stream()``（``StreamChunkSpec`` 口径）也能用：
      自动用 :func:`iter_agent_events` 归一化，业务代码零改动。

    ``strict=True``（默认）对**所有**基座统一终态契约：只有 ``turn.completed``
    算成功；``turn.failed`` / ``turn.cancelled`` / 缺失终态都会抛
    :class:`HarnessError` 子类（详见 :func:`iter_agent_events`）。

    ``stream_kwargs`` 透传给会话（``timeout`` / ``skills`` / ``effort``），
    与旧 ``chat.stream(...)`` 的同名关键字一致。
    """
    method = getattr(chat, "stream_events", None)
    if callable(method):
        terminal: EventType | None = None
        terminal_data: dict[str, Any] = {}
        last_seq = 0
        last_session_id = str(getattr(chat, "thread_id", "") or "")
        stream = method(prompt, **stream_kwargs)
        try:
            try:
                async for event in stream:
                    etype = getattr(event, "type", None)
                    try:
                        last_seq = max(last_seq, int(getattr(event, "sequence", 0) or 0))
                    except (TypeError, ValueError):
                        pass
                    if getattr(event, "session_id", ""):
                        last_session_id = str(getattr(event, "session_id", ""))
                    if etype in _TERMINAL_EVENTS:
                        terminal = etype
                        data = getattr(event, "data", None)
                        terminal_data = data if isinstance(data, dict) else {}
                    yield event
            except Exception as exc:
                # 原生 stream_events 自身抛错且未先产出终态（内置基座经
                # iter_agent_events 已产出 turn.failed，不会走到这里）：
                # 补发一条失败终态，保证严格契约与事件回放一致。
                if terminal is None:
                    terminal = EventType.TURN_FAILED
                    terminal_data = {
                        "error": str(exc), "error_type": type(exc).__name__,
                    }
                    yield AgentEvent(
                        type=EventType.TURN_FAILED,
                        session_id=last_session_id,
                        sequence=last_seq + 1,
                        timestamp=time.time(),
                        backend=backend or type(chat).__name__.lower(),
                        data=dict(terminal_data),
                    )
                raise
        finally:
            await _close_stream(stream)
        if not strict:
            return
        if terminal is None:
            msg = (
                "事件流结束但未收到终态事件（turn.completed / turn.failed / "
                "turn.cancelled），按执行中断处理"
            )
            yield AgentEvent(
                type=EventType.TURN_FAILED,
                session_id=last_session_id,
                sequence=last_seq + 1,
                timestamp=time.time(),
                backend=backend or type(chat).__name__.lower(),
                data={"error": msg, "error_type": "HarnessIncompleteTurnError"},
            )
            raise HarnessIncompleteTurnError(msg)
        exc = _terminal_exception(terminal, terminal_data)
        if exc is not None:
            raise exc
        return

    kwargs = {k: v for k, v in stream_kwargs.items() if k != "yield_items"}
    kwargs["yield_items"] = True
    session_id = str(getattr(chat, "thread_id", "") or "")
    stream = iter_agent_events(
        chat.stream(prompt, **kwargs),
        backend=backend or type(chat).__name__.lower(),
        session_id=session_id,
        strict=strict,
    )
    try:
        async for event in stream:
            yield event
    finally:
        await _close_stream(stream)


async def _close_stream(stream: Any) -> None:
    """显式关闭上游异步迭代器（消费方提前退出时触发其 finally 收尾）。

    只吞 ``Exception``：取消类 ``BaseException`` 仍应向上传播，避免掩盖取消。
    """
    aclose = getattr(stream, "aclose", None)
    if not callable(aclose):
        return
    try:
        await aclose()
    except Exception:  # noqa: BLE001 - 收尾失败不覆盖主异常
        pass
