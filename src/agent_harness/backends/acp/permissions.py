"""ACP 权限审批适配（1.7 拆分 + P1/P2 修复）。

- 权限审批与普通问答分离：这里只处理 ``session/request_permission``；
- 默认拒绝（未配置回调 / 回调异常 / 超时 / 返回未知 optionId）→ 一律 Denied；
- 回调在独立线程执行并带超时，避免同步/慢回调阻塞事件循环；
- 返回官方 SDK 的 ``RequestPermissionResponse(outcome=...)`` 包装，而不是裸
  ``AllowedOutcome`` —— 后者缺少 ``outcome`` 外层，真实双向请求会校验失败。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

PermissionHandler = Callable[[str, Any, list[Any]], Any]

DEFAULT_PERMISSION_TIMEOUT = 30.0


def _option_id(option: Any) -> str:
    if isinstance(option, dict):
        return str(option.get("option_id") or option.get("optionId") or "")
    return str(
        getattr(option, "option_id", None)
        or getattr(option, "optionId", None)
        or ""
    )


async def _call_with_timeout(handler: Callable[..., Any], args: tuple[Any, ...], timeout: float) -> Any:
    """在独立线程里执行回调（同步/异步均支持）并施加超时。"""
    if inspect.iscoroutinefunction(handler):
        return await asyncio.wait_for(handler(*args), timeout=timeout)

    def _invoke() -> Any:
        return handler(*args)

    raw = await asyncio.wait_for(asyncio.to_thread(_invoke), timeout=timeout)
    if inspect.isawaitable(raw):
        return await asyncio.wait_for(raw, timeout=timeout)
    return raw


def build_client_handler(
    router: Any,
    permission_handler: PermissionHandler | None,
    *,
    permission_timeout: float = DEFAULT_PERMISSION_TIMEOUT,
):
    """构造 ``acp.Client`` 子类实例（SDK 延迟导入）。"""
    from acp import Client as AcpClient
    from acp.schema import (
        AllowedOutcome,
        DeniedOutcome,
        RequestPermissionResponse,
    )

    def _deny() -> Any:
        return RequestPermissionResponse(outcome=DeniedOutcome())

    class _Handler(AcpClient):  # type: ignore[misc,valid-type]
        async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
            await router.push(session_id, update)

        async def request_permission(
            self, session_id: str, tool_call: Any, options: list[Any], **kwargs: Any
        ) -> Any:
            if permission_handler is None:
                return _deny()
            try:
                result = await _call_with_timeout(
                    permission_handler,
                    (session_id, tool_call, options),
                    float(permission_timeout),
                )
                option_id = str(result) if result is not None else ""
            except asyncio.TimeoutError:
                logger.warning(
                    "ACP 权限回调超时（%ss），按拒绝处理: session=%s",
                    permission_timeout, session_id,
                )
                return _deny()
            except Exception as exc:  # noqa: BLE001 - 审批失败一律拒绝，不扩大权限
                # P2-6：不记录异常消息/堆栈（可能含凭据），只记类型
                logger.warning(
                    "ACP 权限回调失败，按拒绝处理: session=%s error=%s",
                    session_id, type(exc).__name__,
                )
                return _deny()
            if not option_id:
                return _deny()
            ids = {_option_id(o) for o in (options or [])}
            if option_id not in ids:
                logger.warning(
                    "ACP 权限回调返回未知 optionId=%r，按拒绝处理", option_id
                )
                return _deny()
            return RequestPermissionResponse(
                outcome=AllowedOutcome(option_id=option_id)
            )

    return _Handler()
