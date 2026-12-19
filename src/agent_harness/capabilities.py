"""统一能力模型 —— 对外稳定接口，底层差异在适配层消化。

设计原则（2026-12-01）
-------------------------------------------------------------------
1. 只新增数据结构与可选方法，**不改现有默认行为**：
   - codex 仍默认 Sandbox.full_access
   - dsh 仍默认 permission_mode=danger-full-access
2. 能力差异通过「声明 + 执行报告」可见，不给调用方增加分支负担。
3. 布尔能力保守默认 False，适配器主动声明 True。
4. 零 Django 依赖、零 SDK 依赖。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal


class SandboxLevel(str, Enum):
    """统一沙盒档位 —— 不带厂商前缀。"""

    READ_ONLY = "read-only"
    WORKSPACE_WRITE = "workspace-write"
    FULL_ACCESS = "full-access"


SandboxScope = Literal["per_turn", "per_session"]


@dataclass(frozen=True)
class HarnessCapabilities:
    """基座能力声明。

    sandbox_scope 说明差异（不是缺失）：
        codex = per_turn（sandbox 可挂单次 turn）
        dsh   = per_session（沙盒是 session 状态，经 /permission 切换）

    interrupt: codex=True；dsh 的 wire 未暴露 cancel（内核有 agent.cancel），
    故暂 False —— 这是 wire 缺口，不是架构永久缺陷。
    """

    sandbox_levels: tuple[SandboxLevel, ...] = ()
    sandbox_scope: SandboxScope = "per_session"
    interrupt: bool = False
    steer: bool = False
    user_input: bool = False
    apply_skills: bool = False
    stream_items: bool = False
    structured_output: bool = False
    # ---- 0.4.0：事件通道与技能生效方式（能力协商，而非按厂商 if）----
    # event_stream: 是否原生支持统一事件协议 stream_events()。False 的第三方
    #   适配器仍可经 iter_session_events() 从旧 stream() 归一化，不会不可用。
    event_stream: bool = False
    # skills_at_session_start: 技能根是否必须在创建/恢复会话时就确定
    #   （dsh=True：进程级启动参数；codex=False：会话内逐轮 apply_skills）。
    skills_at_session_start: bool = False
    # ---- 会话恢复能力（P0，2026-12-07）----
    # 默认全 False：第三方未声明 = 不支持恢复，SessionManager 走新会话路径。
    resume: bool = False
    resume_scope: Literal["thread", "session", "none"] = "none"
    # 恢复时必须一致的指纹字段（名字对应 SessionState 字段名）。
    resume_requires: tuple[str, ...] = ()
    # 是否支持把 home 打包进 payload（跨机迁移）；False = 只支持就地引用。
    portable_export: bool = False

    def supports(self, level: SandboxLevel) -> bool:
        return level in self.sandbox_levels


@dataclass(frozen=True)
class StreamChunkSpec:
    """跨基座的**流式块最小契约**：四种 type delta / tool / item / done。

    与 `codex.service.StreamChunk` 的关系（别混淆）：
        - 本类是**契约**，只保证 type/text/item 三个字段 —— 第三方适配器
          按这个实现即可被平台消费（平台用 getattr/dict 双分支只读这三个）。
        - `codex.service.StreamChunk` 是 **codex 运行时实际类型**，在最小契约
          之外多了 result / status / duration_ms / usage（codex 独有增强）。
        - 二者同名不同物；平台流式消费请以 `core.codex.StreamChunk` 为准。

    ⚠️ 基座不产出 status —— 那是编排层消息，由平台发布。
    """

    type: Literal["delta", "tool", "item", "done", "text_replace"]
    text: str = ""
    item: Any = None


# 兼容别名：旧引用 `StreamChunk` 不断（但新代码请用 StreamChunkSpec 以消歧）
StreamChunk = StreamChunkSpec


@dataclass(frozen=True)
class UsageRecord:
    """调用指标最小字段集：缺失即 None（鸭子类型兼容现有 last_record）。"""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None

    @classmethod
    def from_record(cls, record: Any) -> "UsageRecord":
        if record is None:
            return cls()
        def g(*names: str) -> int | None:
            for n in names:
                v = getattr(record, n, None)
                if v is not None:
                    try:
                        return int(v)
                    except (TypeError, ValueError):
                        return None
            return None
        return cls(
            input_tokens=g("input_tokens", "inputTokens", "prompt_tokens"),
            output_tokens=g("output_tokens", "outputTokens", "completion_tokens"),
            total_tokens=g("total_tokens", "totalTokens"),
        )


@dataclass(frozen=True)
class SkillReport:
    """技能注入结果（两边统一结构）。"""

    supported: bool
    requested: tuple[str, ...] = ()
    visible: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    duplicates: tuple[str, ...] = ()
    visible_scope: Literal["all", "injected"] = "all"
    reason: str = ""


@dataclass(frozen=True)
class UserInputRequest:
    """统一用户提问（问答/审批统一入口）。"""

    id: str
    question: str
    options: tuple[str, ...] = ()
    kind: Literal["approval", "question"] = "question"
    raw: Any = None


@dataclass(frozen=True)
class UserInputAnswer:
    """统一回答。"""

    id: str
    answer: str
    approved: bool | None = None


@dataclass(frozen=True)
class ExecutionReport:
    """一轮执行的可观测报告：能力降级在这里可见，不给调用方分支。"""

    usage: UsageRecord = field(default_factory=UsageRecord)
    sandbox_level: SandboxLevel | None = None
    sandbox_enforced: Literal["hard", "soft", "none"] = "none"
    interrupt_mode: Literal["graceful", "process_kill", "none"] = "none"
    finish_reason: str = ""

    @classmethod
    def from_record(cls, record: Any, **kwargs: Any) -> "ExecutionReport":
        base = cls(usage=UsageRecord.from_record(record))
        if not kwargs:
            return base
        from dataclasses import replace
        return replace(base, **kwargs)
