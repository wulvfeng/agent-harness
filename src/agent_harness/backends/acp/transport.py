"""ACP SDK 传输适配层（1.7 架构整理）—— 官方 SDK 只在本模块内部直接依赖。

职责：
- 惰性 import agent-client-protocol（未安装时给出清晰安装提示）；
- spawn 子进程 + initialize 握手（带超时）；
- 关闭连接并确保**进程树**退出（Windows 用 taskkill /T，POSIX 用进程组/terminate）；
- 构造协议内容块（无 SDK 环境下退化为轻量对象，保证纯模拟测试可运行）；
- 异常分类辅助（load_session 的 auth / permission / connection / protocol /
  unsupported / not_found）。

不在这里重写 JSON-RPC 协议栈：通信全部走官方 SDK。
"""

from __future__ import annotations

import asyncio
import collections
import logging
import os
import re
import signal
import subprocess
import sys
from contextlib import AsyncExitStack, suppress
from typing import Any, Callable

from ...errors import HarnessError

logger = logging.getLogger(__name__)

__all__ = [
    "AcpResumeError",
    "AcpSpawned",
    "classify_resume_error",
    "require_sdk",
    "text_block",
]


def require_sdk() -> Any:
    """惰性导入官方 acp SDK；未安装时给清晰错误。"""
    try:
        import acp
    except ImportError as exc:  # pragma: no cover
        raise ImportError(
            "ACP 后端需要 agent-client-protocol：pip install 'agent-harness[acp]'"
        ) from exc
    return acp


def text_block(text: str) -> Any:
    """构造 ACP 文本内容块。

    有官方 SDK 时返回 ``acp.schema.TextContentBlock``；无 SDK（纯模拟 runtime
    的单测环境）时返回带 ``text`` 属性的轻量对象，避免会话层强依赖 SDK。
    """
    try:
        from acp.schema import TextContentBlock

        return TextContentBlock(text=str(text or ""))
    except ImportError:  # pragma: no cover - 无 SDK 的模拟测试路径

        class _Text:
            def __init__(self, value: str) -> None:
                self.text = value
                self.type = "text"

        return _Text(str(text or ""))


class AcpResumeError(HarnessError):
    """ACP 会话恢复遇到不可静默降级的失败（认证/权限/连接/协议）。"""

    kind = "resume"

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or f"ACP 会话恢复失败（{reason}）")


def classify_resume_error(exc: BaseException) -> str:
    """把 load_session 异常分类。

    返回 ``unsupported`` / ``not_found`` 时可走「明确不支持 / 会话不存在 → 新建」；
    返回 ``auth`` / ``permission`` / ``connection`` / ``protocol`` / ``unknown``
    时调用方必须向上抛错，不得静默新建会话。
    """
    if isinstance(exc, (NotImplementedError, AttributeError)):
        return "unsupported"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "connection"
    if isinstance(exc, (ConnectionError, BrokenPipeError, EOFError, OSError)):
        return "connection"

    code = getattr(exc, "code", None)
    msg = f"{type(exc).__name__}: {exc}".lower()
    data = getattr(exc, "data", None)
    if isinstance(data, dict):
        msg += " " + str(data).lower()

    if code == -32601 or any(k in msg for k in (
        "method not found", "not supported", "unsupported", "not implemented",
        "unknown method",
    )):
        return "unsupported"
    if any(k in msg for k in (
        "session not found", "no such session", "unknown session",
        "session does not exist", "session_not_found", "does not exist",
        # 实测（2026-12-21，dsh 0.3.0rc2 session/resume 未知 id）：
        # "Invalid params: session is not resumable: <id>" —— 会话不可恢复
        # 等价于不存在，应走「新建并重绑」，不能当协议错误直接抛。
        "not resumable", "cannot be resumed", "can't be resumed",
    )):
        return "not_found"
    if any(k in msg for k in (
        "auth", "unauthorized", "unauthenticated", "login", "api key",
        "credential", "401", "token expired",
    )):
        return "auth"
    if any(k in msg for k in ("permission", "forbidden", "403", "access denied")):
        return "permission"
    if any(k in msg for k in (
        "connection", "closed", "eof", "broken pipe", "process exited",
        "transport", "disconnected", "reset",
    )):
        return "connection"
    if any(k in msg for k in (
        "json", "decode", "parse", "invalid params", "validation",
        "protocol", "unexpected",
    )):
        return "protocol"
    return "unknown"


_SECRET_KEY_PARTS = (
    "key", "token", "secret", "password", "passwd", "auth", "credential",
)
_SECRET_PATTERN = re.compile(r"(sk-[A-Za-z0-9_\-]{6,}|Bearer\s+[A-Za-z0-9._\-]{6,})")
_URL_USERINFO_PATTERN = re.compile(
    r"(?i)([a-z][a-z0-9+.\-]*://)[^/\s@?#]+@"
)
_URL_QUERY_PATTERN = re.compile(r"(?i)([?&][^=\s&#]+)=([^&#\s]*)")
_KV_SECRET_PATTERN = re.compile(
    r"(?i)\b(api[_-]?key|token|secret|password|passwd|authorization|credential)"
    r"(\s*[:=]\s*)([^\s,;&\"'}]+)"
)


def _secret_values(env: dict[str, str]) -> tuple[str, ...]:
    vals = []
    for k, v in (env or {}).items():
        if v and len(str(v)) >= 4 and any(p in str(k).lower() for p in _SECRET_KEY_PARTS):
            vals.append(str(v))
    return tuple(vals)


def _percent_case_variants(value: str) -> set[str]:
    """生成百分号编码大小写变体（编码器可能输出小写十六进制）。"""
    out = {value}
    low = re.sub(
        r"%[0-9A-Fa-f]{2}", lambda m: m.group(0).lower(), value,
    )
    up = re.sub(
        r"%[0-9A-Fa-f]{2}", lambda m: m.group(0).upper(), value,
    )
    out.add(low)
    out.add(up)
    return out


def _secret_variants(secrets: tuple[str, ...]) -> tuple[str, ...]:
    variants: set[str] = set()
    for secret in secrets:
        if not secret:
            continue
        text = str(secret)
        if len(text) < 2:
            continue
        variants.add(text)
        try:
            from urllib.parse import quote, quote_plus

            quoted = quote(text, safe="")
            variants.add(quoted)
            variants.add(quote_plus(text))
            variants.add(quote(quoted, safe=""))
            variants.update(_percent_case_variants(quoted))
            variants.update(_percent_case_variants(quote_plus(text)))
        except Exception:  # noqa: BLE001
            pass
        variants.update(_percent_case_variants(text))
    return tuple(sorted((v for v in variants if v), key=len, reverse=True))


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    out = str(text)
    for secret in _secret_variants(secrets):
        if secret and secret in out:
            out = out.replace(secret, "***")
    # 通用 URL/凭据掩码：即便凭据未预先收集，也不让查询参数/userinfo 明文输出
    out = _URL_USERINFO_PATTERN.sub(r"\1***@", out)
    out = _URL_QUERY_PATTERN.sub(r"\1=***", out)
    out = _KV_SECRET_PATTERN.sub(r"\1\2***", out)
    out = _SECRET_PATTERN.sub("***", out)
    return out


class AcpSpawned:
    """一次已启动的 ACP 子进程连接（持有 SDK 上下文与进程句柄）。"""

    def __init__(
        self, conn: Any, proc: Any, stack: AsyncExitStack,
        *, secrets: tuple[str, ...] = (),
    ) -> None:
        self.conn = conn
        self.proc = proc
        self.stack = stack
        self._closed = False
        self._secrets = secrets
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=50)
        self._stderr_task: asyncio.Task | None = None

    def start_stderr_pump(self) -> None:
        """后台读取 stderr（诊断用，有界缓冲 + 敏感值脱敏），避免管道写满阻塞子进程。"""
        stream = getattr(self.proc, "stderr", None)
        if stream is None:
            return
        self._stderr_task = asyncio.ensure_future(self._pump_stderr(stream))

    async def _pump_stderr(self, stream: Any) -> None:
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                text = _redact(line.decode("utf-8", "replace").rstrip(), self._secrets)[:500]
                if text:
                    self._stderr_tail.append(text)
                    logger.debug("ACP stderr: %s", text)
        except (asyncio.CancelledError, GeneratorExit):
            pass
        except Exception:  # noqa: BLE001 - 诊断读取失败不影响主流程
            pass

    def stderr_tail(self, limit: int = 5) -> tuple[str, ...]:
        return tuple(list(self._stderr_tail)[-limit:])

    async def close(self, *, timeout: float = 10.0) -> None:
        """关闭连接与子进程，并清理其后代（幂等）。"""
        if self._closed:
            return
        self._closed = True
        pid = getattr(self.proc, "pid", None)
        # 必须在父进程仍存活时清理进程树：Windows 上父进程退出后其子进程会被
        # 重新挂到其它父进程，taskkill /T 就找不到它们了（PID 复用风险）。
        if pid:
            if os.name == "nt":
                with suppress(Exception):
                    await _run_taskkill(pid, timeout)
            else:
                with suppress(Exception):
                    pgid = os.getpgid(pid)
                    if pgid != os.getpgrp():
                        os.killpg(pgid, signal.SIGKILL)
        try:
            with suppress(Exception):
                await asyncio.wait_for(self.stack.__aexit__(None, None, None), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("ACP 关闭上下文超时（%ss），强制结束进程树", timeout)
        await terminate_process_tree(self.proc)
        if self._stderr_task is not None and not self._stderr_task.done():
            self._stderr_task.cancel()
            with suppress(BaseException):
                await self._stderr_task


async def _run_taskkill(pid: int, timeout: float = 5.0) -> None:
    killer = await asyncio.create_subprocess_exec(
        "taskkill", "/F", "/T", "/PID", str(pid),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    with suppress(Exception):
        await asyncio.wait_for(killer.wait(), timeout=timeout)


async def terminate_process_tree(proc: Any, *, timeout: float = 5.0) -> None:
    """确保子进程及其后代退出（Windows 用 taskkill /T，POSIX 杀进程组）。"""
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    alive = True
    try:
        alive = proc.returncode is None
    except Exception:  # noqa: BLE001
        alive = pid is not None

    if alive and pid:
        if os.name == "nt":
            try:
                await _run_taskkill(pid, timeout)
            except Exception:  # noqa: BLE001 - taskkill 不可用时退回 kill
                logger.debug("taskkill 失败，退回 proc.kill: pid=%s", pid, exc_info=True)
        else:
            # 尝试杀进程组（SDK 子进程可能自建 session）；失败再 kill 主进程
            try:
                pgid = os.getpgid(pid)
                os.killpg(pgid, signal.SIGKILL)
            except Exception:  # noqa: BLE001
                pass
        with suppress(Exception):
            if proc.returncode is None:
                proc.kill()
    with suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=timeout)


async def spawn_agent(
    handler: Any,
    command: str,
    args: tuple[str, ...],
    env: dict[str, str],
    *,
    start_timeout: float = 30.0,
    secrets: tuple[str, ...] = (),
) -> AcpSpawned:
    """启动 ACP 子进程并完成 initialize 握手（带超时）。"""
    acp = require_sdk()
    if os.name == "nt" and ("/" in command or "\\" in command):
        # CreateProcess 对正斜杠路径兼容性不稳定，统一成原生分隔符
        command = os.path.normpath(command)
    combined_secrets = tuple(dict.fromkeys(
        tuple(_secret_values(env)) + tuple(secrets or ())
    ))
    stack = AsyncExitStack()
    try:
        await stack.__aenter__()
        cm = acp.spawn_agent_process(handler, command, *args, env=env)
        conn, proc = await stack.enter_async_context(cm)
    except BaseException as exc:
        with suppress(Exception):
            await stack.__aexit__(type(exc), exc, None)
        safe = _redact(f"{type(exc).__name__}: {exc}", combined_secrets)
        raise RuntimeError(
            f"ACP 子进程启动失败（command={command!r}）: {safe}"
        ) from None
    spawned = AcpSpawned(conn, proc, stack, secrets=combined_secrets)
    spawned.start_stderr_pump()
    return spawned


async def initialize_connection(
    conn: Any,
    *,
    timeout: float = 30.0,
) -> Any:
    """发送 initialize 握手（客户端能力全部保守关闭：不暴露 fs/terminal）。"""
    acp = require_sdk()
    from acp.schema import ClientCapabilities

    try:
        return await asyncio.wait_for(
            conn.initialize(
                protocol_version=acp.PROTOCOL_VERSION,
                client_capabilities=ClientCapabilities(),
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError as exc:
        raise TimeoutError(f"ACP initialize 握手超时（{timeout}s）") from exc
