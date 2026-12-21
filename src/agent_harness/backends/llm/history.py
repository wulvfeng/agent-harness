"""LLM 会话历史管理（1.7 拆分）：基础历史 + 成功轮次 + 上下文预算。

规则：
- 基础历史（宿主传入的 history 回放）**每轮都带**（HTTP 直连无服务端会话状态）；
- 只有成功完成的轮次写入历史；失败/取消/断流不污染历史；
- 可配置预算（max_turns / max_chars），从最旧轮次开始裁剪，防止长期运行无限增长。
"""

from __future__ import annotations

from typing import Any


class ConversationHistory:
    def __init__(
        self,
        base_history: str = "",
        *,
        max_turns: int = 50,
        max_chars: int = 200_000,
    ) -> None:
        self.base_history = str(base_history or "")
        self.max_turns = max(1, int(max_turns))
        self.max_chars = max(1, int(max_chars))
        self._turns: list[dict[str, str]] = []

    def _trimmed_turns(self) -> list[dict[str, str]]:
        # 按轮次裁剪（每轮 2 条消息）
        turns = self._turns[-(self.max_turns * 2):]
        total = sum(len(m.get("content") or "") for m in turns)
        while turns and total > self.max_chars:
            removed = turns.pop(0)
            total -= len(removed.get("content") or "")
        return turns

    def messages(self, prompt: str) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        if self.base_history:
            out.append({"role": "user", "content": self.base_history})
        out.extend(self._trimmed_turns())
        out.append({"role": "user", "content": str(prompt or "")})
        return out

    def record(self, prompt: str, text: str) -> None:
        """只把成功完成的轮次写入历史。"""
        self._turns.append({"role": "user", "content": str(prompt or "")})
        self._turns.append({"role": "assistant", "content": str(text or "")})
        # 存储侧也做上限保护，避免长期运行内存增长
        keep = self.max_turns * 2
        if len(self._turns) > keep:
            self._turns = self._turns[-keep:]

    @property
    def turns(self) -> list[dict[str, str]]:
        return list(self._turns)

    def __len__(self) -> int:
        return len(self._turns) // 2

    def snapshot(self) -> dict[str, Any]:
        return {
            "base_history": self.base_history,
            "turns": len(self),
            "max_turns": self.max_turns,
            "max_chars": self.max_chars,
        }
