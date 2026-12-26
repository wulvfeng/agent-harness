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

#: 包版本（与 pyproject.toml / CHANGELOG.md 保持一致；1.8.0 为未发布工作版本）
__version__ = "1.8.0"

from .capabilities import (
    ExecutionReport,
    HarnessCapabilities,
    effective_capabilities,
    SandboxLevel,
    SandboxScope,
    SkillReport,
    StreamChunkSpec,
    UsageRecord,
    UserInputAnswer,
    UserInputRequest,
)
from .config import FINGERPRINT_FIELDS, config_fingerprint, runtime_fingerprint
from .model_source import ModelSource
from .auth import AuthCheckResult, AuthStatus, check_auth
from .identity import (
    effective_runtime_identity,
    resolve_pool_fingerprint,
    resolve_runtime_identity,
)
from .contracts import (
    AgentBackend,
    AgentRuntime,
    AgentSession,
    HarnessRuntime,
    HarnessSession,
)
from .errors import (
    DuplicateTurnError,
    HarnessCancelledError,
    HarnessConfigError,
    HarnessError,
    HarnessIncompleteTurnError,
    HarnessNotStartedError,
    HarnessTimeoutError,
    HarnessTurnFailedError,
    HarnessUnsupportedCapabilityError,
    classify_error,
)
from .events import (
    EVENT_PROTOCOL_VERSION,
    TURN_SUCCESS_STATUSES,
    AgentEvent,
    EventType,
    iter_agent_events,
    iter_session_events,
    item_to_dict,
    normalize_usage,
)
from .conversation import (
    ConversationMetrics,
    ConversationRunner,
    ExecutionPhase,
    TurnRequest,
    orphan_pump_stats,
)
from .journal import TurnJournal
from .terminal import (
    DEFAULT_DRAIN_TIMEOUT,
    TERMINAL_EVENT_TYPES,
    TerminalPolicy,
    TerminalStream,
)
from .steps import StepOutcome, StepRequest, StepRunner
from .text_accumulator import TextAccumulator
from .handoff import (
    CONTEXT_DEFAULT_MAX_CHARS,
    TASK_CONTEXT_VERSION,
    TaskContext,
    append_turn,
)
from .pool import RuntimePool, SessionLease
from .registry import (
    HarnessRegistry,
    HarnessSpec,
    create_default_registry,
    create_extended_registry,
)
from .scope import (
    CLOSE_TIMEOUT,
    TaskAgentScope,
    build_agent,
    resolve_backend,
    resolve_target,
)
# 会话状态抽象（P0，2026-12-07）：零 SDK / 零 Django 依赖
from .session import ResumeResult, SessionManager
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
    "__version__",
    "ModelSource",
    "AuthStatus",
    "AuthCheckResult",
    "check_auth",
    "AgentBackend",
    "AgentRuntime",
    "AgentSession",
    "HarnessRuntime",
    "HarnessSession",
    "HarnessCapabilities",
    "effective_capabilities",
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
    "create_extended_registry",
    "TaskAgentScope",
    "build_agent",
    "resolve_backend",
    "resolve_target",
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
    "ResumeResult",
    # 统一事件协议（v1）—— 流式执行过程归一化
    "EVENT_PROTOCOL_VERSION",
    "EventType",
    "AgentEvent",
    "iter_agent_events",
    "iter_session_events",
    "item_to_dict",
    "normalize_usage",
    # 统一错误基类 / 分类 / 配置指纹
    "HarnessError",
    "HarnessConfigError",
    "HarnessNotStartedError",
    "HarnessTimeoutError",
    "HarnessCancelledError",
    "HarnessTurnFailedError",
    "HarnessIncompleteTurnError",
    "HarnessUnsupportedCapabilityError",
    "DuplicateTurnError",
    "ExecutionPhase",
    "TerminalPolicy",
    "TerminalStream",
    "TERMINAL_EVENT_TYPES",
    "DEFAULT_DRAIN_TIMEOUT",
    "classify_error",
    "FINGERPRINT_FIELDS",
    "config_fingerprint",
    "runtime_fingerprint",
    "resolve_runtime_identity",
    "effective_runtime_identity",
    "resolve_pool_fingerprint",
    # 多会话并发池（0.5.0）
    "RuntimePool",
    "SessionLease",
    # 上下文交接（0.6.0 / 0.7.0）
    "append_turn",
    "CONTEXT_DEFAULT_MAX_CHARS",
    "TaskContext",
    "TASK_CONTEXT_VERSION",
    # 对话轮次编排（0.7.0）
    "ConversationRunner",
    "ConversationMetrics",
    "TurnRequest",
    "orphan_pump_stats",
    # 执行可靠性（0.8.0）：轮次日志 / 单步执行内核 / 终态状态集合
    "TurnJournal",
    "StepRunner",
    "StepRequest",
    "StepOutcome",
    "TextAccumulator",
    "TURN_SUCCESS_STATUSES",
]
