"""Harness 能力契约 —— 对外稳定接口，底层 SDK 可替换。

本模块零 Django 依赖、零 SDK 依赖，只依赖 stdlib。
所有数据类用 frozen dataclass，避免调用方误改。

兼容说明（2026-12-01）
-------------------------------------------------------------------
`AgentRuntime` / `AgentSession` / `AgentBackend` 是平台现有契约的名字，
本包**原样保留**这三个名字与语义，确保 `core/agent` 切到本包时零改动。
`HarnessRuntime` / `HarnessSession` 是它们的新别名，供新代码使用。
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Protocol, runtime_checkable


class AgentBackend(str, Enum):
    """支持的基座标识（值即 settings.GEN_AGENT_BACKEND 的取值）。"""

    CODEX = "codex"
    DSH = "dsh"

    @classmethod
    def parse(cls, raw: str | None) -> "AgentBackend":
        """解析配置字符串；空值回落默认 codex（老部署 .env 无此变量）。"""
        text = (raw or "").strip().lower()
        if not text:
            return cls.CODEX
        try:
            return cls(text)
        except ValueError as exc:
            supported = ", ".join(m.value for m in cls)
            raise ValueError(
                f"未知的基座 backend={raw!r}；可选：{supported}"
            ) from exc


# SandboxLevel 统一定义在 capabilities.py，避免两份枚举导致 is 比较失败。
# 这里不重复定义；需要时从 .capabilities 导入。


@runtime_checkable
class AgentSession(Protocol):
    """一次生成任务的工作会话（可多轮追问、可按 thread_id 续接）。

    与平台现有契约逐字一致：鸭子类型取值，缺失指标返回 None。
    """

    thread_id: str
    last_record: Any

    async def __aenter__(self) -> "AgentSession": ...
    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...

    async def ask(
        self,
        prompt: str,
        *,
        timeout: float | None = None,
        skills: Any = None,
    ) -> Any: ...

    async def stream(
        self,
        prompt: str,
        *,
        timeout: float | None = None,
        skills: Any = None,
        yield_items: bool = False,
    ) -> Any: ...

    async def cancel(self, reason: str = "user") -> None:
        """中断当前会话正在跑的一轮（best-effort，可选实现）。

        语义由适配层消化，调用方无需分支：
            codex → 优雅中断当前 turn（turn_interrupt）
            dsh   → wire 无 cancel，降级为关闭运行时并标记会话需重建
        未实现该方法的基座不满足本契约（业务层可用 hasattr 兜底）。
        """
        ...


@runtime_checkable
class AgentRuntime(Protocol):
    """一个可切换的基座运行时（任务级生命周期，由 TaskAgentScope 持有）。"""

    async def start(self) -> None: ...
    async def close(self) -> None: ...

    def session(
        self,
        *,
        thread_id: str | None = None,
        cwd: str | None = None,
        skills: Any = None,
        sandbox: Any = None,
        **kwargs: Any,
    ) -> AgentSession: ...


# 新别名：语义与旧名完全相同，供新代码使用
HarnessRuntime = AgentRuntime
HarnessSession = AgentSession
