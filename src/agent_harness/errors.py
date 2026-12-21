"""统一错误基类与粗粒度分类（异常 / 取消 / 超时语义）。

业务层只需要认 ``HarnessError`` 与 :func:`classify_error`：

    try:
        ...
    except HarnessError as exc:
        kind = classify_error(exc)   # cancelled / timeout / not_started / config / parse / fatal

既有异常名（``CodexServiceError`` / ``DshError`` 等）全部保留并继承本基类 ——
老代码 ``except CodexServiceError`` / ``except DshError`` 行为不变。
"""

from __future__ import annotations

import asyncio

__all__ = [
    "HarnessError",
    "HarnessConfigError",
    "HarnessUnsupportedCapabilityError",
    "HarnessNotStartedError",
    "HarnessTimeoutError",
    "HarnessCancelledError",
    "HarnessTurnFailedError",
    "HarnessIncompleteTurnError",
    "DuplicateTurnError",
    "classify_error",
]


class HarnessError(RuntimeError):
    """agent-harness 所有可预期错误的基类（继承 RuntimeError 兼容旧捕获）。"""

    kind: str = "harness"


class HarnessConfigError(HarnessError):
    """配置非法（接入点 / provider / 协议 / 缺参数）。"""

    kind = "config"


class HarnessUnsupportedCapabilityError(HarnessConfigError):
    """调用方显式要求了后端无法保证的能力（沙盒 / 模型 / Skills / MCP 等）。

    fail-closed：绝不静默忽略或扩大权限。``capability`` 标明被拒绝的能力名，
    ``backend`` 标明后端名，便于调用方区分「参数非法」与「该后端不支持」。
    """

    kind = "config"

    def __init__(
        self, capability: str, message: str = "", *, backend: str = "",
    ) -> None:
        self.capability = str(capability or "")
        self.backend = str(backend or "")
        super().__init__(
            message or (
                f"后端 {self.backend or '?'} 不支持显式能力要求: {self.capability}"
            )
        )


class HarnessNotStartedError(HarnessError):
    """运行时 / 会话未启动（或已关闭）。"""

    kind = "not_started"


class HarnessTimeoutError(HarnessError):
    """调用超时。"""

    kind = "timeout"


class HarnessCancelledError(HarnessError):
    """调用被取消。"""

    kind = "cancelled"


class HarnessTurnFailedError(HarnessError):
    """本轮以失败终态收尾（收到 ``turn.failed`` 后才抛出）。

    与"流中途异常"区分：底层正常结束了事件流，但终态是失败。``error`` /
    ``error_type`` 保留原事件里的错误信息，便于消费方落库与告警。
    """

    kind = "failed"

    def __init__(
        self, message: str = "", *, error: str = "", error_type: str = "",
    ) -> None:
        self.error = error or message
        self.error_type = error_type
        super().__init__(message or error or "turn failed")


class HarnessIncompleteTurnError(HarnessError):
    """事件流结束时没有收到任何终态事件（completed / failed / cancelled）。

    「没有终态」不等于成功：按中断处理，避免业务层把半截执行当成成功落库。
    """

    kind = "incomplete"


class DuplicateTurnError(HarnessError):
    """同一轮次 ID 已经存在（活跃中或已留存），拒绝重复执行。"""

    kind = "duplicate"


def classify_error(exc: BaseException) -> str:
    """把任意异常粗分为稳定类别，供重试 / 降级 / 告警分支使用。

    返回值（1.0 起纳入兼容性承诺）：

    - ``HarnessError`` 子类 → 各自的 ``kind``：
      ``config`` / ``not_started`` / ``timeout`` / ``cancelled`` /
      ``failed`` / ``incomplete`` / ``duplicate``，基类兜底 ``harness``；
    - ``asyncio.CancelledError`` → ``cancelled``；
    - 内置 ``TimeoutError`` → ``timeout``；
    - 其余按类名关键字归类（``cancelled`` / ``timeout`` / ``not_started`` /
      ``config`` / ``parse``），都不匹配则 ``fatal``。

    取消类异常永远不要重试；``config`` / ``not_started`` / ``duplicate``
    重试无意义。
    """
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, HarnessError):
        return str(getattr(exc, "kind", "harness") or "harness")
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "timeout"
    name = type(exc).__name__.lower()
    if "cancel" in name or "interrupt" in name:
        return "cancelled"
    if "timeout" in name or "timedout" in name:
        return "timeout"
    if "notstarted" in name or "not_started" in name:
        return "not_started"
    if "config" in name or "invalid" in name:
        return "config"
    if "structured" in name or "parse" in name:
        return "parse"
    return "fatal"
