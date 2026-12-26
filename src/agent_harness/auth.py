"""认证状态检测（1.8.0）—— 可选、统一、非侵入式。

设计约束
-------------------------------------------------------------------
- 不把 check_auth 加进 AgentRuntime Protocol：第三方适配器不实现仍可正常使用，
  顶层 :func:`check_auth` 对未实现的运行时返回 status="unsupported"。
- 内置运行时是否支持由 ``HarnessCapabilities.auth_status_check`` 声明；调用方
  可以先查能力，不需要靠捕获运行时异常猜测。
- 只使用官方状态查询（目前仅 Codex 的 ``AsyncCodex.account()``），不发起真实
  模型请求、不触发浏览器登录、不自动登录/退出/修改凭据。
- 无法确认时返回 unknown；不返回邮箱、Token、Cookie 或完整凭据文件内容。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import Enum
from typing import Any

__all__ = [
    "AuthCheckResult",
    "AuthStatus",
    "check_auth",
]


class AuthStatus(str, Enum):
    """认证状态：只表达可确认的事实，不猜测。"""

    AUTHENTICATED = "authenticated"
    UNAUTHENTICATED = "unauthenticated"
    UNKNOWN = "unknown"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class AuthCheckResult:
    """一次认证状态检测的结果（可 JSON 序列化；不含任何凭据 / 邮箱）。"""

    backend: str = ""
    model_source: str = "custom"
    status: AuthStatus = AuthStatus.UNKNOWN
    auth_method: str | None = None
    message: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, AuthStatus):
            object.__setattr__(self, "status", AuthStatus(str(self.status)))
        source = self.model_source
        if isinstance(source, Enum):
            source = source.value
        object.__setattr__(self, "model_source", str(source or "custom"))

    def to_dict(self) -> dict[str, Any]:
        """返回文档示例形态的 dict；auth_method / message 缺失为 None。"""
        status = self.status.value if isinstance(self.status, Enum) else str(self.status)
        return {
            "backend": self.backend,
            "model_source": self.model_source,
            "status": status,
            "auth_method": self.auth_method,
            "message": self.message,
        }

    def __getitem__(self, key: str) -> Any:
        """兼容把结果当 dict 读取（result["status"]）；不提供可变语义。"""
        return self.to_dict()[key]


def _attr_source(runtime: Any) -> str:
    raw = getattr(runtime, "_model_source", "custom")
    return str(getattr(raw, "value", raw) or "custom")


def _unsupported(runtime: Any, message: str) -> AuthCheckResult:
    backend = str(getattr(runtime, "backend", "") or type(runtime).__name__)
    return AuthCheckResult(
        backend=backend,
        model_source=_attr_source(runtime),
        status=AuthStatus.UNSUPPORTED,
        message=message,
    )


def _coerce(runtime: Any, value: Any) -> AuthCheckResult:
    if isinstance(value, AuthCheckResult):
        return value
    if isinstance(value, dict):
        return AuthCheckResult(
            backend=str(value.get("backend") or getattr(runtime, "backend", "") or type(runtime).__name__),
            model_source=str(value.get("model_source") or _attr_source(runtime)),
            status=value.get("status", AuthStatus.UNKNOWN),
            auth_method=value.get("auth_method"),
            message=value.get("message"),
        )
    return AuthCheckResult(
        backend=str(getattr(runtime, "backend", "") or type(runtime).__name__),
        model_source=_attr_source(runtime),
        status=AuthStatus.UNKNOWN,
        message=f"check_auth 返回了未知类型：{type(value).__name__}",
    )


async def check_auth(runtime: Any, *, timeout: float | None = None) -> AuthCheckResult:
    """调用运行时的可选 ``check_auth()``；未实现 → unsupported，失败 → unknown。

    不会要求所有正常调用先做认证检测。超时 / 异常不向上抛（返回 unknown，消息
    只含异常类型名，避免 SDK 错误文本夹带凭据）。调用方取消（CancelledError）
    仍按 asyncio 语义向上传播。
    """
    fn = getattr(runtime, "check_auth", None)
    if not callable(fn):
        return _unsupported(runtime, "该运行时未实现可选的 check_auth()；请先查询能力声明")
    try:
        if timeout is None:
            result = await fn()
        else:
            result = await asyncio.wait_for(fn(), timeout=float(timeout))
        return _coerce(runtime, result)
    except asyncio.TimeoutError:
        return AuthCheckResult(
            backend=str(getattr(runtime, "backend", "") or type(runtime).__name__),
            model_source=_attr_source(runtime),
            status=AuthStatus.UNKNOWN,
            message=f"认证状态检测超时（{timeout}s）",
        )
    except Exception as exc:  # noqa: BLE001 - 认证检测失败不得伪造成功，也不泄露文本
        return AuthCheckResult(
            backend=str(getattr(runtime, "backend", "") or type(runtime).__name__),
            model_source=_attr_source(runtime),
            status=AuthStatus.UNKNOWN,
            message=f"认证状态检测失败：{type(exc).__name__}",
        )
