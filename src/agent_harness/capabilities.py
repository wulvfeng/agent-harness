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
    # ---- B3（1.4）：MCP 凭据承载能力声明 ----
    # 该基座原生支持的凭据承载位置（header/query/env）。空 = 未声明 = 不支持
    # 任何承载（fail-closed）。老后端 codex/dsh 在创建默认注册表时显式声明，
    # 扩展后端按握手/实现声明；未知承载方式一律拒绝，绝不静默降级成无鉴权。
    mcp_carrier_locations: tuple[str, ...] = ()
    # 是否在会话握手后才确定实际能力（ACP 场景）。True = 注册时声明为保守默认，
    # 实例握手后能力以实例自身为准（不得回写污染全局 spec.capabilities）。
    capabilities_negotiated: bool = False
    # ---- P1-8（1.7）：握手协商出的认证需求（只读信息，不伪造支持）----
    # 空 = 未协商 / Agent 未声明认证方式；非空 = 该 Agent 声明的可用认证方法 id。
    auth_methods: tuple[str, ...] = ()
    # ---- 1.8.0：模型来源能力 ----
    # 该后端支持哪些 model_source。默认只有 custom：第三方适配器不改代码仍保持
    # 兼容（不会因为新增字段而被迫实现 native）。需要 native 的后端显式声明。
    supported_model_sources: tuple[str, ...] = ("custom",)
    # native 模式下是否允许调用方指定模型 id（只选择原生 Provider 支持的模型，
    # 不切换认证来源 / 不注入自定义 Provider）。ACP 等不能保证的后端保持 False。
    native_model_override: bool = False
    # 运行时是否实现可选的 check_auth()（认证状态检测）；默认 False。
    auth_status_check: bool = False

    def supports_mcp_carrier(self, location: str) -> bool:
        """该基座是否声明支持指定凭据承载位置（保守：未声明即不支持）。"""
        return str(location or "").strip().lower() in {
            str(x).strip().lower() for x in self.mcp_carrier_locations
        }

    def supports_model_source(self, source: Any) -> bool:
        """是否声明支持某个模型来源（接受 ModelSource / 字符串；非法值返回 False）。"""
        value = str(getattr(source, "value", source) or "").strip().lower()
        return value in {
            str(getattr(x, "value", x)).strip().lower()
            for x in (self.supported_model_sources or ())
        }

    def supports(self, level: SandboxLevel) -> bool:
        return level in self.sandbox_levels


def _cap_get(obj: Any, *names: str) -> Any:
    """从对象 / dict 取字段，兼容 snake_case 与 camelCase 两种别名。"""
    if obj is None:
        return None
    for name in names:
        if isinstance(obj, dict):
            if name in obj:
                return obj[name]
        else:
            val = getattr(obj, name, None)
            if val is not None:
                return val
    return None


def effective_capabilities(
    declared: HarnessCapabilities | None,
    negotiated: Any = None,
    *,
    allowed_mcp_carriers: tuple[str, ...] | None = None,
) -> HarnessCapabilities:
    """三层能力模型的「有效能力」计算（P2-1 / P1-8）。

    - 静态声明（declared）：后端理论支持什么；
    - 协商结果（negotiated）：当前 Agent 实际提供什么（ACP initialize 响应
      或 ``backends.acp.capabilities.AcpNegotiatedCapabilities``）；
    - 宿主允许（allowed_mcp_carriers）：安全策略允许的凭据承载位置。

    有效能力 = 静态 ∩ 协商 ∩ 宿主允许。保守原则：任一层未提供/未声明 →
    按不支持处理；但 negotiated=None（未握手）时保留静态声明，避免握手信息
    缺失导致全部能力被抹掉。协商只收窄协议明确声明的项：
    - ``loadSession`` / ``sessionCapabilities.resume`` → resume；
    - ``mcpCapabilities.http/sse/acp`` → MCP 承载位置；
    - ``authMethods`` → 只读认证方式列表（不伪造支持）。
    """
    from dataclasses import replace

    base = declared or HarnessCapabilities()
    eff_resume = base.resume
    auth_methods = tuple(base.auth_methods)
    negotiated_carriers: tuple[str, ...] | None = None

    if negotiated is not None:
        parsed_carriers = getattr(negotiated, "mcp_transports", None)
        if parsed_carriers is not None:
            # 已解析的结构化协商结果（AcpNegotiatedCapabilities）
            negotiated_carriers = tuple(str(x) for x in parsed_carriers)
            eff_resume = base.resume and (
                bool(getattr(negotiated, "load_session", False))
                or bool(getattr(negotiated, "resume_session", False))
            )
            auths = getattr(negotiated, "auth_methods", None)
            if auths is not None:
                auth_methods = tuple(str(x) for x in auths)
        else:
            agent_caps = _cap_get(negotiated, "agent_capabilities", "agentCapabilities")
            if agent_caps is not None:
                load = _cap_get(agent_caps, "load_session", "loadSession")
                session_caps = _cap_get(
                    agent_caps, "session_capabilities", "sessionCapabilities",
                )
                resume_method = _cap_get(session_caps, "resume")
                eff_resume = base.resume and (bool(load) or bool(resume_method))
                mcp_caps = _cap_get(agent_caps, "mcp_capabilities", "mcpCapabilities")
                if mcp_caps is not None:
                    carriers: list[str] = []
                    for name in ("http", "sse", "acp"):
                        if _cap_get(mcp_caps, name):
                            carriers.append(name)
                    negotiated_carriers = tuple(carriers)
            auths = _cap_get(negotiated, "auth_methods", "authMethods")
            if auths is not None:
                ids: list[str] = []
                for item in auths:
                    aid = _cap_get(item, "id", "method_id", "methodId")
                    if aid:
                        ids.append(str(aid))
                auth_methods = tuple(ids)

    # 有效 MCP 承载 = 静态 ∩ 协商 ∩ 宿主允许
    carriers_set = set(base.mcp_carrier_locations)
    if negotiated_carriers is not None:
        carriers_set &= set(negotiated_carriers)
    if allowed_mcp_carriers is not None:
        carriers_set &= set(allowed_mcp_carriers)

    return replace(
        base,
        mcp_carrier_locations=tuple(sorted(carriers_set)),
        resume=eff_resume,
        auth_methods=auth_methods,
    )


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
