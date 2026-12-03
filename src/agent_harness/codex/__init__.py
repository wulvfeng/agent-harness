"""Codex 执行引擎（公共基础设施层）。

本包是平台调用 openai-codex SDK 的唯一出口，供任意 App 复用：

    service.py    CodexAgent / CodexSession —— 单次调用与多轮会话的异步封装
    consumer.py   CodexConversationHub —— 并发对话会话中心（消费者模型）

分层约定：
    - 本包**零 Django 依赖、零业务耦合**，只依赖 stdlib + openai_codex（+ 可选 pydantic）
    - 依赖方向单向：apps.* → core.codex → openai_codex，本包永不反向 import apps
    - 因此这里只提供能力，不认识"订单""生成任务"等业务概念；
      业务语义（步骤、thread_id 落库、产物路径）由调用方 apps/biz/genprojects/services.py 承担

使用注意：
    - agent 为进程级单例，但**不要跨事件循环使用**（Django 的 async 视图跑 ASGI 循环、
      sync 视图跑 asgiref 循环，正是这种情况）。生成 pipeline 应放在独立 worker 进程的
      单一事件循环中执行，不要在 DRF 请求内直接 await。
    - 默认沙箱是 read_only，需要落盘时必须显式传 sandbox=Sandbox.workspace_write。
    - **多轮会话 / 返工续接**：`session()` 默认新建线程；传 `thread_id=...` 则恢复已有
      会话（内部自动处理归档态：先 thread_unarchive 再 thread_resume）。恢复模式下
      sandbox / cwd / model 等参数**不生效**，沿用原线程设置 —— 这是刻意设计，避免用
      本地默认值把原线程的 workspace_write 覆盖掉。
    - **技能（skills）**：`ask()` / `stream()` 支持 `skills=[SkillInput(name=..., path=...)]`，
      作为逐轮输入项传入（技能**根目录**，内含 SKILL.md）。构造 SkillInput 需 SDK，
      请在函数内惰性 import：`from openai_codex import SkillInput`。
      ⚠️ **但实测 SDK 自带的 codex 二进制不采纳它**（探针 `probe_skills.py` 三种形态均无效），
      技能真正生效靠的是 **cwd 向上查找 `.agents/skills`**。所以别把功能正确性建立在这个
      参数上：把任务的工作目录放在技能根之下才是正解（`apps` 侧有对应自检）。

冒烟测试（会真实请求模型并消耗配额，请从 django-master 目录执行）：

    python -m core.codex.service      # 单次调用 / 结构化输出 / 流式 / 多轮
    python -m core.codex.consumer     # 并发会话中心
"""

from .service import (
    CallRecord,
    CodexAgent,
    CodexCallError,
    CodexNotStartedError,
    CodexServiceError,
    CodexSession,
    CodexStructuredOutputError,
    StreamChunk,
)
from .consumer import (
    CodexConversationHub,
    ConversationResult,
    ConversationStatus,
    TurnResult,
)

__all__ = [
    # service
    "CodexAgent",
    "CodexSession",
    "CallRecord",
    "StreamChunk",
    "CodexServiceError",
    "CodexNotStartedError",
    "CodexCallError",
    "CodexStructuredOutputError",
    # consumer
    "CodexConversationHub",
    "ConversationStatus",
    "ConversationResult",
    "TurnResult",
]
