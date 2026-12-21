"""LLM 异步 HTTP transport（P1-1/P1-2/P1-3 修复）—— 非阻塞 + 可取消 + 可超时。

默认用 httpx.AsyncClient（llm extra 的可选依赖）：
- 请求发送与响应读取都以 ``asyncio.wait`` 同时等「实际 I/O」和「cancel_event」，
  取消/超时能立即中断阻塞中的网络等待，并关闭 response / client；
- 单次 timeout 覆盖配置默认值，同时由 Session 层做整体 deadline；
- HTTP 状态码 / 连接 / 超时异常映射为包内异常（不暴露响应体，防敏感信息泄漏）；
- ``stream`` 判定用请求元数据 ``req["stream"]``，不靠字符串搜索 body。

Transport 协议（供测试注入）：
    async def transport(req, *, cancel_event=None, timeout=None) -> AsyncIterator[str]
兼容旧签名 (req) -> Iterator[str] / (req, *, timeout=None) -> str 等。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from contextlib import suppress
from typing import Any, AsyncIterator

from ...errors import HarnessTimeoutError, HarnessTurnFailedError

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 120.0


class LlmTransportError(HarnessTurnFailedError):
    """HTTP / 连接层失败（error_type=http_auth / http_permission / ...）。"""


class LlmCancelled(Exception):
    """transport 内部取消信号（Session 层据此映射为 HarnessCancelledError）。"""


def _require_httpx() -> Any:
    try:
        import httpx
    except ImportError as exc:  # pragma: no cover
        raise ImportError(
            "LLM 直连需要 httpx：pip install 'agent-harness[llm]'"
        ) from exc
    return httpx


def classify_status_code(status: int) -> str:
    """HTTP 状态码 → 稳定分类（与 classify_http_error 同一口径）。"""
    code = int(status or 0)
    if code == 401:
        return "auth"
    if code == 403:
        return "permission"
    if code == 429:
        return "rate_limit"
    if 500 <= code < 600:
        return "server"
    if 400 <= code < 500:
        return "config"
    if 300 <= code < 400:
        return "redirect"
    return "fatal"


def classify_http_error(exc: BaseException) -> str:
    """HTTP 异常分类（401/403/429/5xx/timeout/connect）。"""
    httpx = _require_httpx()
    if isinstance(exc, httpx.HTTPStatusError):
        return classify_status_code(exc.response.status_code)
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connection"
    if isinstance(exc, httpx.HTTPError):
        return "connection"
    return "fatal"


def resolve_timeout(timeout: float | None, default: float = DEFAULT_TIMEOUT) -> float:
    """单次调用超时优先于默认超时；非法值回落默认。"""
    raw = timeout if timeout is not None else default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return float(default)
    return val if val > 0 else float(default)


async def _race(awaitable: Any, cancel_event: asyncio.Event | None) -> Any:
    """同时等待 awaitable 与 cancel_event，任一先完成即返回/中断。"""
    if cancel_event is None:
        return await awaitable
    if cancel_event.is_set():
        if inspect.iscoroutine(awaitable):
            awaitable.close()
        raise LlmCancelled()

    work = asyncio.ensure_future(awaitable)
    cancel_wait = asyncio.ensure_future(cancel_event.wait())
    try:
        done, _ = await asyncio.wait(
            {work, cancel_wait}, return_when=asyncio.FIRST_COMPLETED,
        )
        if work in done:
            return work.result()
        work.cancel()
        with suppress(BaseException):
            await work
        raise LlmCancelled()
    except asyncio.CancelledError:
        work.cancel()
        with suppress(BaseException):
            await work
        raise
    finally:
        if not cancel_wait.done():
            cancel_wait.cancel()
            with suppress(BaseException):
                await cancel_wait
        if not work.done():
            work.cancel()
            with suppress(BaseException):
                await work


def httpx_transport(
    req: dict[str, Any],
    *,
    cancel_event: asyncio.Event | None = None,
    timeout: float | None = None,
    client: Any = None,
) -> AsyncIterator[str]:
    """默认异步 transport：返回 async 迭代器，逐行 yield 响应文本。

    ``client``：可选复用调用方持有的 AsyncClient（Runtime 在 start 时于线程
    中预创建，避免 Windows 代理探测阻塞事件循环）；未传则自建并负责关闭。
    """
    httpx = _require_httpx()
    limit = resolve_timeout(timeout)
    method = str(req.get("method") or "POST")
    url = str(req.get("url") or "")
    body = req.get("body") or ""
    headers = {str(k): str(v) for k, v in (req.get("headers") or {}).items() if v}
    # 显式请求元数据：不接受「body 字符串搜索」判定是否流式
    is_stream = bool(req.get("stream"))

    async def _gen() -> AsyncIterator[str]:
        owns_client = client is None
        if owns_client:
            # 构造放到线程里，避免平台代理探测阻塞事件循环
            active_client = await asyncio.to_thread(
                httpx.AsyncClient,
                timeout=httpx.Timeout(limit),
                follow_redirects=False,
            )
        else:
            active_client = client
        resp: Any = None
        try:
            request = active_client.build_request(
                method, url, content=body, headers=headers,
                timeout=httpx.Timeout(limit),
            )
            try:
                resp = await _race(active_client.send(request, stream=True), cancel_event)
            except LlmCancelled:
                raise
            except httpx.TimeoutException as exc:
                raise HarnessTimeoutError(f"LLM 请求超时（{limit}s）") from exc
            except httpx.ConnectError as exc:
                raise LlmTransportError(
                    f"LLM 连接失败: {type(exc).__name__}",
                    error="http_connection", error_type="http_connection",
                ) from exc
            except httpx.HTTPError as exc:
                raise LlmTransportError(
                    f"LLM 请求失败: {type(exc).__name__}",
                    error="http_connection", error_type="http_connection",
                ) from exc

            if not (200 <= resp.status_code < 300):
                kind = classify_status_code(resp.status_code)
                raise LlmTransportError(
                    f"LLM 请求失败（HTTP {resp.status_code}: {kind}）",
                    error=f"http_{kind}", error_type=f"http_{kind}",
                )

            if is_stream:
                it = resp.aiter_lines().__aiter__()
                while True:
                    try:
                        line = await _race(it.__anext__(), cancel_event)
                    except StopAsyncIteration:
                        break
                    except LlmCancelled:
                        raise
                    except httpx.TimeoutException as exc:
                        raise HarnessTimeoutError(
                            f"LLM 读取超时（{limit}s）"
                        ) from exc
                    except httpx.HTTPError as exc:
                        raise LlmTransportError(
                            f"LLM 读取失败: {type(exc).__name__}",
                            error="http_read", error_type="http_read",
                        ) from exc
                    yield line
            else:
                try:
                    await _race(resp.aread(), cancel_event)
                except LlmCancelled:
                    raise
                except httpx.TimeoutException as exc:
                    raise HarnessTimeoutError(f"LLM 读取超时（{limit}s）") from exc
                except httpx.HTTPError as exc:
                    raise LlmTransportError(
                        f"LLM 读取失败: {type(exc).__name__}",
                        error="http_read", error_type="http_read",
                    ) from exc
                yield resp.text
        finally:
            if resp is not None:
                with suppress(Exception):
                    await resp.aclose()
            if owns_client:
                with suppress(Exception):
                    await active_client.aclose()

    return _gen()
