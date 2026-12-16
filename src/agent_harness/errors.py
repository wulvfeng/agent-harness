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
    "HarnessNotStartedError",
    "HarnessTimeoutError",
    "HarnessCancelledError",
    "classify_error",
]


class HarnessError(RuntimeError):
    """agent-harness 所有可预期错误的基类（继承 RuntimeError 兼容旧捕获）。"""

    kind: str = "harness"


class HarnessConfigError(HarnessError):
    """配置非法（接入点 / provider / 协议 / 缺参数）。"""

    kind = "config"


class HarnessNotStartedError(HarnessError):
    """运行时 / 会话未启动（或已关闭）。"""

    kind = "not_started"


class HarnessTimeoutError(HarnessError):
    """调用超时。"""

    kind = "timeout"


class HarnessCancelledError(HarnessError):
    """调用被取消。"""

    kind = "cancelled"


def classify_error(exc: BaseException) -> str:
    """把任意异常粗分为稳定类别，供重试 / 降级 / 告警分支使用。

    返回值：``cancelled`` / ``timeout`` / ``not_started`` / ``config`` /
    ``parse`` / ``harness`` / ``fatal``。
    取消类异常永远不要重试；``config`` / ``not_started`` 重试无意义。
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
