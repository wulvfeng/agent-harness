"""上下文交接（0.6.0）—— 跨基座 / 原生上下文丢失后的「业务上下文摘要」工具。

职责边界
-------------------------------------------------------------------
- 原生会话续接：同基座命中 home → SessionManager 快/慢路径；
- **跨基座 / 新会话可带上下文**：本模块提供纯函数 ``append_turn()``，让业务方
  把每轮对话滚动成一段有上限的摘要文本，存进 ``SessionState.context``；
  换基座 / 换模型 / home 丢失导致新建会话时，``resume_detailed().context``
  把这段摘要带回来，业务方拼到首轮提示词前面即可继续。
  包不解释摘要内容、不自动拼提示词（拼法属于业务/编排层策略）。

``append_turn()`` 的口径：
- 每轮渲染为 ``用户：…`` + ``助手：…``，保留最近轮次（超限从**头部**截断）；
- 单条消息过长先裁中间（保留开头与结尾），避免一条超长回复把历史全挤掉；
- 空白折叠成单空格（换行等不占摘要额度）；
- 纯函数、零依赖。
"""

from __future__ import annotations

__all__ = ["CONTEXT_DEFAULT_MAX_CHARS", "append_turn"]

CONTEXT_DEFAULT_MAX_CHARS = 4000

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
