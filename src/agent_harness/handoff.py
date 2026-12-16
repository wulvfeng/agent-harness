"""上下文交接（0.6.0 / 0.7.0）—— 跨基座、跨模型与上下文丢失后的恢复工具。

职责边界
-------------------------------------------------------------------
- 原生会话续接：同基座命中 home → SessionManager 快/慢路径；
- **跨基座 / 新会话可带上下文**：本模块提供
  - 纯函数 ``append_turn()``：把每轮对话滚动成一段有上限的摘要文本；
  - 结构化 :class:`TaskContext`：目标 / 阶段 / 产物 / 约束 / 已完成 / 下一步，
    适合「切换模型后继续改论文第四章」这类产物驱动任务（比纯文本聊天摘要更有用）。
  两者都存进 ``SessionState``（``context`` / ``task_context``）；换基座 / 换模型 /
  home 丢失导致新建会话时，``resume_detailed()`` 原样带回，由
  :class:`agent_harness.conversation.ConversationRunner` 拼进首轮提示词。
  包不解释业务内容、存储层只持久化与搬运。

``append_turn()`` 的口径：
- 每轮渲染为 ``用户：…`` + ``助手：…``，保留最近轮次（超限从**头部**截断）；
- 单条消息过长先裁中间（保留开头与结尾），避免一条超长回复把历史全挤掉；
- 空白折叠成单空格（换行等不占摘要额度）；
- 纯函数、零依赖。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "CONTEXT_DEFAULT_MAX_CHARS",
    "TASK_CONTEXT_VERSION",
    "TaskContext",
    "append_turn",
]

CONTEXT_DEFAULT_MAX_CHARS = 4000
TASK_CONTEXT_VERSION = 1


def _coerce_version(value: Any) -> int:
    """容错版本号：非数字 / 非正数回落到当前版本（``from_dict`` 永不抛）。"""
    if isinstance(value, bool):
        return TASK_CONTEXT_VERSION
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return TASK_CONTEXT_VERSION
    return parsed if parsed > 0 else TASK_CONTEXT_VERSION


# 单条消息在摘要里的最大长度（超过则开头 + 结尾保留）
_PER_MESSAGE_MAX_CHARS = 800


def _clean(value: object) -> str:
    return " ".join(str(value or "").split())


def _clip(text: str, limit: int = _PER_MESSAGE_MAX_CHARS) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head - 1
    return f"{text[:head]}…{text[-tail:] if tail > 0 else ''}"


def append_turn(
    previous: str,
    user_text: object,
    assistant_text: object,
    *,
    max_chars: int = CONTEXT_DEFAULT_MAX_CHARS,
) -> str:
    """把一轮对话追加进上下文摘要，返回新的摘要文本。

    Args:
        previous: 之前的摘要（可为空串）。
        user_text: 本轮用户消息（过长自动裁剪）。
        assistant_text: 本轮助手最终回复（过长自动裁剪）。
        max_chars: 摘要总长度上限（<=0 表示不限）。

    Returns:
        str: 新摘要；本轮两段都为空时原样返回 ``previous``。
    """
    parts: list[str] = []
    user = _clip(_clean(user_text))
    assistant = _clip(_clean(assistant_text))
    if user:
        parts.append(f"用户：{user}")
    if assistant:
        parts.append(f"助手：{assistant}")
    piece = "\n".join(parts)
    if not piece:
        return previous or ""
    base = (previous or "").rstrip()
    text = f"{base}\n{piece}" if base else piece
    if max_chars > 0 and len(text) > max_chars:
        # 保留最近的内容（尾部最重要）；头部加省略号说明还有更早历史
        if max_chars == 1:
            return "…"
        keep = max(1, max_chars - 1)
        text = "…" + text[-keep:]
    return text


def _clean_list(items: Any, *, limit: int = 200) -> list[str]:
    """把任意输入归一成去空、去重、限量、逐项裁剪的字符串列表（保留原顺序）。"""
    if not isinstance(items, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = _clean(item)
        if not text or text in seen:
            continue
        if len(text) > limit:
            text = _clip(text, limit)
        seen.add(text)
        out.append(text)
    return out


@dataclass
class TaskContext:
    """结构化任务上下文（0.7.0）—— 产物驱动任务的「交接清单」。

    与 ``append_turn()`` 的纯聊天摘要互补：长任务跨模型 / 跨基座继续时，
    目标、阶段、已有产物、已确认决定、约束与下一步比最近几轮闲聊更有用
    （例如「继续修改论文第四章」需要知道论文产物路径、章节约束与进度）。

    字段全部可 JSON 序列化；``render()`` 产出可直接前置到提示词的文本块。
    """

    objective: str = ""
    stage: str = ""
    notes: str = ""
    completed: list[str] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    next_action: str = ""
    version: int = TASK_CONTEXT_VERSION

    def __post_init__(self) -> None:
        self.objective = _clean(self.objective)
        self.stage = _clean(self.stage)
        self.notes = _clean(self.notes)
        self.next_action = _clean(self.next_action)
        self.version = _coerce_version(self.version)
        self.completed = _clean_list(self.completed)
        self.artifacts = _clean_list(self.artifacts)
        self.decisions = _clean_list(self.decisions)
        self.constraints = _clean_list(self.constraints)

    # ---- 序列化 -------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": int(self.version or TASK_CONTEXT_VERSION),
            "objective": self.objective,
            "stage": self.stage,
            "notes": self.notes,
            "completed": list(self.completed),
            "artifacts": list(self.artifacts),
            "decisions": list(self.decisions),
            "constraints": list(self.constraints),
            "next_action": self.next_action,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "TaskContext":
        """从 dict 还原；非 dict / 空值返回空 TaskContext（永不抛）。"""
        if isinstance(data, TaskContext):
            return data
        if not isinstance(data, dict):
            return cls()
        return cls(
            objective=str(data.get("objective") or ""),
            stage=str(data.get("stage") or ""),
            notes=str(data.get("notes") or ""),
            completed=data.get("completed") or (),
            artifacts=data.get("artifacts") or (),
            decisions=data.get("decisions") or (),
            constraints=data.get("constraints") or (),
            next_action=str(data.get("next_action") or ""),
            version=data.get("version") or TASK_CONTEXT_VERSION,
        )

    @classmethod
    def coerce(cls, value: Any) -> "TaskContext":
        """把 ``None`` / dict / TaskContext 统一成 TaskContext。"""
        if isinstance(value, cls):
            return value
        if value is None:
            return cls()
        return cls.from_dict(value)

    # ---- 语义 ---------------------------------------------------------

    def is_empty(self) -> bool:
        return not any((
            self.objective, self.stage, self.notes, self.completed,
            self.artifacts, self.decisions, self.constraints, self.next_action,
        ))

    def merge(self, other: Any) -> "TaskContext":
        """用 ``other`` 的非空字段覆盖自己，返回新对象（不修改原对象）。

        标量：``other`` 非空才覆盖；列表：``other`` 非空才整体替换
        （调用方通常传入完整的任务上下文快照，替换语义最可预测）。
        """
        rhs = self.coerce(other)
        return TaskContext(
            objective=rhs.objective or self.objective,
            stage=rhs.stage or self.stage,
            notes=rhs.notes or self.notes,
            completed=list(rhs.completed) if rhs.completed else list(self.completed),
            artifacts=list(rhs.artifacts) if rhs.artifacts else list(self.artifacts),
            decisions=list(rhs.decisions) if rhs.decisions else list(self.decisions),
            constraints=list(rhs.constraints) if rhs.constraints else list(self.constraints),
            next_action=rhs.next_action or self.next_action,
            version=rhs.version or self.version,
        )

    # ---- 渲染 ---------------------------------------------------------

    def render(self, *, title: str = "任务上下文") -> str:
        """渲染成提示词块；空上下文返回空串（不塞空壳）。"""
        if self.is_empty():
            return ""
        lines: list[str] = [f"【{title}】"]
        if self.objective:
            lines.append(f"目标：{self.objective}")
        if self.stage:
            lines.append(f"当前阶段：{self.stage}")
        if self.notes:
            lines.append(f"补充摘要：{self.notes}")
        if self.completed:
            lines.append("已完成：")
            lines.extend(f"- {item}" for item in self.completed)
        if self.artifacts:
            lines.append("已有产物：")
            lines.extend(f"- {item}" for item in self.artifacts)
        if self.decisions:
            lines.append("已确认决定 / 关键要点：")
            lines.extend(f"- {item}" for item in self.decisions)
        if self.constraints:
            lines.append("约束条件：")
            lines.extend(f"- {item}" for item in self.constraints)
        if self.next_action:
            lines.append(f"下一步：{self.next_action}")
        return "\n".join(lines)
