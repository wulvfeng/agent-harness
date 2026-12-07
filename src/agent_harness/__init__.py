"""agent-harness —— 可插拔 harness 能力抽象层。

对外统一接口，底层 SDK（codex / dsh / 第三方）可替换。
本包零 Django 依赖、零 SDK 强制依赖（SDK 在构造对应基座时惰性 import）。

兼容说明
-------------------------------------------------------------------
API 与平台现有 `core.agent` 逐字一致：
    AgentBackend / AgentRuntime / AgentSession
    build_agent / resolve_backend / TaskAgentScope
因此平台把 `core/agent` 切成 re-export 即可，业务代码零改动。

默认值逐字保留（最大兼容）：
    - codex: Sandbox.full_access + sandbox_mode=danger-full-access
    - dsh:   permission_mode=danger-full-access
    - effort 默认 low；CLOSE_TIMEOUT=30.0
"""

from __future__ import annotations

from .capabilities import (
    ExecutionReport,
    HarnessCapabilities,
    SandboxLevel,
    SandboxScope,
    SkillReport,
    StreamChunkSpec,
    UsageRecord,
    UserInputAnswer,
    UserInputRequest,
)
from .contracts import (
    AgentBackend,
    AgentRuntime,
    AgentSession,
    HarnessRuntime,
    HarnessSession,
)
from .registry import HarnessRegistry, HarnessSpec, create_default_registry
from .scope import CLOSE_TIMEOUT, TaskAgentScope, build_agent, resolve_backend
# 会话状态抽象（P0，2026-12-07）：零 SDK / 零 Django 依赖
from .session import SessionManager
from .session_state import EMPTY_STATE, SessionEvent, SessionState
from .session_store import (
    DEFAULT_SESSIONS_ROOT,
    FileSystemSessionStore,
    InMemorySessionStore,
    NullSessionStore,
    SessionStore,
    create_default_session_store,
)

__all__ = [
    "AgentBackend",
    "AgentRuntime",
    "AgentSession",
    "HarnessRuntime",
    "HarnessSession",
    "HarnessCapabilities",
    "SandboxLevel",
    "SandboxScope",
    # 流式块契约用 StreamChunkSpec 这个名字；不要与 codex.service.StreamChunk
    # （运行时块，多 result/status/usage 字段）混用。
    "StreamChunkSpec",
    "UsageRecord",
    "SkillReport",
    "UserInputRequest",
    "UserInputAnswer",
    "ExecutionReport",
    "HarnessRegistry",
    "HarnessSpec",
    "create_default_registry",
    "TaskAgentScope",
    "build_agent",
    "resolve_backend",
    "CLOSE_TIMEOUT",
    # 会话状态抽象
    "SessionState",
    "SessionEvent",
    "EMPTY_STATE",
    "SessionStore",
    "InMemorySessionStore",
    "FileSystemSessionStore",
    "NullSessionStore",
    "DEFAULT_SESSIONS_ROOT",
    "create_default_session_store",
    "SessionManager",
]
