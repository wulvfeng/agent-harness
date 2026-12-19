"""按 ``(turn, step)`` 分段累计正文的公共组件。

聊天（``ConversationRunner``）、单步工作流（``StepRunner``）、Django 聊天视图
三处此前各自复制了一遍「delta 追加、text_replace 整段替换」逻辑，口径容易漂移。
本模块提供唯一实现：

    acc = TextAccumulator()
    acc.apply(event)          # AgentEvent / wire dict / legacy chunk dict
    acc.text()                # 按分段顺序拼出的完整正文
    acc.segments()            # [{text, turn?, step?}]，可直接落库 / 回放

指标口径（P3 明确区分）
-------------------------------------------------------------------
- ``received_chars``：实际收到的 ``text.delta`` 字符数（含重试后被撤回的旧尝试）
- ``content_chars``：最终有效正文字符数（即 ``len(text())``）

零第三方依赖、零 Django 依赖。
"""

from __future__ import annotations

from typing import Any

__all__ = ["TextAccumulator", "text_key_of"]

SegmentKey = tuple[int, int] | None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def text_key_of(payload: Any) -> SegmentKey:
    """从事件 data/payload 取 ``(turn, step)``；缺失或类型不对返回 None。"""
    if not isinstance(payload, dict):
        return None
    turn, step = payload.get("turn"), payload.get("step")
    if _is_int(turn) and _is_int(step):
        return (turn, step)
    return None


class TextAccumulator:
    """分段累计正文：``text.delta`` 追加、``text.replace`` 整段替换。

    同一 key 的多次追加合并到同一分段；``text.replace`` 只覆盖对应分段，
    不影响其它 ``(turn, step)`` 已生成的有效正文。分段顺序按首次出现位置
    保留，最终正文 = 各分段按该顺序拼接。

    无标识事件（缺 ``turn/step``）全部落到同一个 ``None`` 分段（前端对应
    ``__plain__``）；需要多个独立分段的流必须携带 ``turn/step``，无标识旧流
    由上游 reconciler 负责把已认领的正文迁到带标识分段后再清空无标识段。
    """

    def __init__(self) -> None:
        self._segments: dict[SegmentKey, str] = {}
        self._order: list[SegmentKey] = []
        self._received_chars = 0

    # ---- 便捷访问 / 统计 -------------------------------------------------

    @property
    def received_chars(self) -> int:
        """实际接收的增量字符数（含被重试撤回的旧尝试）。"""
        return self._received_chars

    @property
    def content_chars(self) -> int:
        """最终有效正文字符数。"""
        return len(self.text())

    def __bool__(self) -> bool:
        return bool(self._order)

    def __len__(self) -> int:
        return len(self._order)

    # ---- 写入 ------------------------------------------------------------

    @staticmethod
    def key_of(payload: Any = None) -> SegmentKey:
        """兼容旧 ``_ChatTextSegments.key_of`` 静态方法口径。"""
        return text_key_of(payload)

    def append(self, text: str, payload: Any = None) -> None:
        """追加增量文本（空串忽略；不计入分段）。"""
        value = str(text or "")
        if not value:
            return
        self._received_chars += len(value)
        key = text_key_of(payload)
        if key not in self._segments:
            self._order.append(key)
            self._segments[key] = ""
        self._segments[key] += value

    def replace(self, text: str, payload: Any = None) -> None:
        """用完整文本替换对应分段（重试清空 / 最终对账修正）。

        ``text`` 为空表示重试清空：把该分段整体移除（不留空段在前），后续同 key
        的增量按新的时间顺序重新起段 —— 这样无标识分段被迁移清空后，新无标识
        内容会排在已迁出的 ``(turn, step)`` 分段之后，拼接顺序仍正确。
        """
        value = str(text or "")
        key = text_key_of(payload)
        if not value:
            if key in self._segments:
                self._segments.pop(key, None)
                try:
                    self._order.remove(key)
                except ValueError:
                    pass
            return
        if key not in self._segments:
            self._order.append(key)
        self._segments[key] = value

    def clear(self) -> None:
        self._segments.clear()
        self._order.clear()
        self._received_chars = 0

    def apply(self, event: Any) -> bool:
        """消费一条事件；识别为文本事件时写入并返回 True，否则 False。

        支持三种输入：
        - ``AgentEvent``（``.type`` 为 ``EventType`` / 字符串，``.data`` 为 dict）
        - 统一事件 wire dict：``{"type": "text.delta", "data": {...}}``
        - legacy 流式块：``{"type": "delta"|"text_replace", "text": ..., "turn": ...}``
        """
        if event is None:
            return False
        raw_type = getattr(event, "type", None)
        if raw_type is not None:
            kind = str(getattr(raw_type, "value", raw_type))
            data = getattr(event, "data", None)
            payload = data if isinstance(data, dict) else {}
        elif isinstance(event, dict):
            kind = str(event.get("type") or "")
            data = event.get("data")
            if isinstance(data, dict):
                payload = data
            else:
                payload = {
                    key: value for key, value in event.items() if key not in ("type", "data")
                }
        else:
            return False

        if kind in ("text.delta", "delta"):
            self.append(str(payload.get("text") or ""), payload)
            return True
        if kind in ("text.replace", "text_replace"):
            self.replace(str(payload.get("text") or ""), payload)
            return True
        return False

    # ---- 读取 ------------------------------------------------------------

    def text(self) -> str:
        return "".join(self._segments[key] for key in self._order)

    def segments(self) -> list[dict[str, Any]]:
        """分段快照：``[{"text": "...", "turn": 1, "step": 2}, ...]``。"""
        out: list[dict[str, Any]] = []
        for key in self._order:
            item: dict[str, Any] = {"text": self._segments[key]}
            if isinstance(key, tuple):
                item["turn"], item["step"] = key
            out.append(item)
        return out
