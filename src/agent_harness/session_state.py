"""会话状态与事件（P0，2026-12-07）—— 跨基座可序列化的会话身份。

为什么需要这一层
-------------------------------------------------------------------
现状里「续接身份」散在三处：平台侧 ``_reusable_thread_id``（agent/model
比对）、容器 ``session.json``（threadId/threadAgent/threadModel）、以及各
SDK 自己 home 目录下的持久化文件。每接一个新系统都要重新理解一遍 codex
的归档语义与 dsh 的 ``session/resume`` 流程。

本模块把身份收成一个冻结数据类：业务/系统侧只看通用字段 + 一段 opaque
payload；各家 SDK 的文件布局差异由适配器（``export_session`` /
``import_session``）消化，系统永远不可见。

契约要点
-------------------------------------------------------------------
- ``payload`` 默认为空：状态「就地引用」各家的 home（快路径，零搬运）；
  只有显式 ``portable=True`` 才打包 home 进 payload（慢路径，跨机迁移）。
- ``session_id`` 归一：codex 的 thread_id、dsh 的 session_id 都放这里。
- 指纹字段（backend / model / cwd / skills / sandbox）是「能不能续接」的
  判据，语义与平台 ``services.py::_reusable_thread_id`` 一致，但下沉到包内。
- 零 SDK 依赖、零 Django 依赖，只依赖 stdlib。
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass(frozen=True)
class SessionState:
    """一份可序列化的会话状态（会话身份 + 恢复所需上下文）。"""

    version: int = 1
    backend: str = ""
    session_id: str = ""
    model: str = ""
    cwd: str = ""
    skills: tuple[str, ...] = ()
    sandbox: str = ""
    created_at: float = 0.0
    last_active_at: float = 0.0
    # 业务上下文摘要（0.6.0）：调用方在 checkpoint 时保存的「上次会话谈了什么 /
    # 产物与结论摘要」。原生上下文无法续接（换基座 / 换模型 / home 丢失）时，
    # 由 SessionManager.resume_detailed() 原样带回，调用方可把它注入首轮提示词，
    # 实现「跨基座 / 上下文丢失后继续」。包内只持久化与搬运，不解释内容。
    context: str = ""
    # 结构化任务上下文（0.7.0）：TaskContext.to_dict() 的形态（目标 / 阶段 /
    # 产物 / 决定 / 约束 / 下一步）。与 context 互补，空 dict = 未设置。
    task_context: dict[str, Any] = field(default_factory=dict)
    # ---- 扩展后端身份（B2，1.4）----
    # runtime_identity：规范注册名 + 可安全比较的目标身份摘要（由适配层经
    #   runtime_fingerprint 计算）。空串 = 1.3.0 旧存档 / 原生 SDK 后端，不参与
    #   比对，保持旧会话可回退。禁止写入密钥或完整环境变量（受控哈希）。
    runtime_identity: str = ""
    # provider：LLM 直连的 provider 标识（与 model 一起区分「换供应商/换模型」）。
    # 空串 = 非 LLM 后端或旧存档。
    provider: str = ""
    # resume_invalidated：该原生会话已被隔离/关闭，禁止自动 load/resume
    # （P1-1：悲观持久化，重启后也不重新信任旧 ID；默认 False 兼容旧存档）。
    resume_invalidated: bool = False
    # opaque：只有产出它的适配器认识；系统侧只搬运、不解析。
    # bytes 而非 str：各家 home 打包后是二进制（zip），base64 只在 json 落盘时做。
    payload: bytes = b""
    # ---- 1.8.0：模型来源 ----
    # "custom"（默认）/ "native"。1.7.0 及更早存档没有该字段 → 默认 custom，
    # 保持旧会话可读；native 存档与 custom 存档不能互相续接。
    model_source: str = "custom"

    # ---- 序列化（FileSystemSessionStore 用；也可供系统自建 store 复用） ----

    def to_dict(self) -> dict[str, Any]:
        """转成可 json 化的 dict。payload 用 base64（避免二进制落 json 失败）。"""
        return {
            "version": self.version,
            "backend": self.backend,
            "session_id": self.session_id,
            "model": self.model,
            "cwd": self.cwd,
            "skills": list(self.skills),
            "sandbox": self.sandbox,
            "created_at": self.created_at,
            "last_active_at": self.last_active_at,
            "context": self.context,
            "task_context": dict(self.task_context or {}),
            "runtime_identity": self.runtime_identity,
            "provider": self.provider,
            "resume_invalidated": bool(self.resume_invalidated),
            "payload_b64": base64.b64encode(self.payload).decode("ascii") if self.payload else "",
            "model_source": str(self.model_source or "custom"),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "SessionState | None":
        """从 dict 还原；data 为空返回 None。字段缺失一律回落默认值（向后兼容）。"""
        if not isinstance(data, dict) or not data:
            return None
        raw_payload = data.get("payload_b64") or ""
        try:
            payload = base64.b64decode(raw_payload) if raw_payload else b""
        except Exception:  # noqa: BLE001 - 坏 payload 不该让整个会话状态读不出来
            payload = b""
        raw_skills = data.get("skills") or ()
        skills = tuple(str(s) for s in raw_skills) if isinstance(raw_skills, (list, tuple)) else ()
        raw_task = data.get("task_context")
        return cls(
            version=int(data.get("version") or 1),
            backend=str(data.get("backend") or ""),
            session_id=str(data.get("session_id") or ""),
            model=str(data.get("model") or ""),
            cwd=str(data.get("cwd") or ""),
            skills=skills,
            sandbox=str(data.get("sandbox") or ""),
            created_at=float(data.get("created_at") or 0.0),
            last_active_at=float(data.get("last_active_at") or 0.0),
            context=str(data.get("context") or ""),
            task_context=dict(raw_task) if isinstance(raw_task, dict) else {},
            runtime_identity=str(data.get("runtime_identity") or ""),
            provider=str(data.get("provider") or ""),
            resume_invalidated=bool(data.get("resume_invalidated") or False),
            payload=payload,
            model_source=str(data.get("model_source") or "custom"),
        )


SessionEventKind = Literal["new", "resumed", "fallback", "state_missing", "created"]


@dataclass(frozen=True)
class SessionEvent:
    """会话恢复路径的可观测事件（不混进 StreamChunk 流式通道）。

    kind 语义：
        new            → 无状态 / 指纹不符 / home 丢失，开了新会话
        resumed        → 命中 home，原地恢复旧会话
        fallback       → 尝试恢复但失败，降级新会话（保留 reason）
        state_missing  → home 里找不到 session_id，且没有 portable payload
        created        → checkpoint 首次落盘
    """

    kind: SessionEventKind
    key: str
    reason: str = ""


# 给未来扩展用的空默认（frozen dataclass 的字段占位，避免第三方误改）。
EMPTY_STATE = SessionState()
