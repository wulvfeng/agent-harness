"""会话状态存储（P0）—— Protocol + 三档默认实现。

设计意图
-------------------------------------------------------------------
和 ``registry.create_default_registry`` 同款惯例：系统不实现也能跑。

- ``SessionStore``：只定义 save/load/delete 三个方法，包本身不关心存到哪。
- ``InMemorySessionStore``：进程内 dict，测试 / 离线 POC。
- ``FileSystemSessionStore``：json + 可选 payload.bin 落目录，**推荐默认**，
  零第三方依赖；原子写（临时文件 + os.replace）、per-key asyncio.Lock、
  key 做 opaque 化（hash），不带明文 key / 路径进文件名。
- ``NullSessionStore``：显式 no-op，一次性任务 / 老链路行为保持。

``create_default_session_store()`` 在 ``SessionManager(store=None)`` 时被调用，
根路径来自 ``AGENT_HARNESS_SESSIONS`` 环境变量，默认 ``~/.agent-harness/sessions``。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Protocol

from .session_state import SessionState

logger = logging.getLogger(__name__)

DEFAULT_SESSIONS_ROOT = Path(
    os.getenv("AGENT_HARNESS_SESSIONS") or str(Path.home() / ".agent-harness" / "sessions")
)


class SessionStore(Protocol):
    """会话状态存储接口（系统可实现自己的 MySQL / Redis / S3 版本）。"""

    async def load(self, key: str) -> SessionState | None: ...

    async def save(self, key: str, state: SessionState) -> None: ...

    async def delete(self, key: str) -> None: ...


class InMemorySessionStore:
    """进程内存储：测试与离线 POC 用，进程退出即丢。"""

    def __init__(self) -> None:
        self._data: dict[str, SessionState] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def load(self, key: str) -> SessionState | None:
        return self._data.get(key)

    async def save(self, key: str, state: SessionState) -> None:
        async with self._lock(key):
            self._data[key] = state

    async def delete(self, key: str) -> None:
        async with self._lock(key):
            self._data.pop(key, None)


class NullSessionStore:
    """显式禁用持久化：load 恒 None，save/delete no-op。

    用途：一次性任务、以及需要严格保持「不引入任何会话状态」的老链路。
    """

    async def load(self, key: str) -> SessionState | None:
        return None

    async def save(self, key: str, state: SessionState) -> None:
        return None

    async def delete(self, key: str) -> None:
        return None


def _safe_key(key: str) -> str:
    """把任意 key 压成定长 opaque 文件名（sha256 前 24 位）。

    为什么不用明文：key 可能是 ``user:xxx`` / 邮箱 / 路径，直接当文件名既泄
    漏标识又可能带路径穿越（``../``）。hash 后既 opaque 又安全；碰撞概率在
    24 hex（96 bit）下可忽略。
    """
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


class FileSystemSessionStore:
    """磁盘存储：``<root>/<hash>.json`` + 可选 ``<hash>.payload.bin``。"""

    def __init__(self, root: Path | str | None = None) -> None:
        self._root = Path(root) if root is not None else DEFAULT_SESSIONS_ROOT
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _state_path(self, key: str) -> Path:
        return self._root / f"{_safe_key(key)}.json"

    def _payload_path(self, key: str) -> Path:
        return self._root / f"{_safe_key(key)}.payload.bin"

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        """同目录临时文件 + os.replace：并发/崩溃下不会读到半截 json。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    async def load(self, key: str) -> SessionState | None:
        path = self._state_path(key)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("读会话状态失败: %s %s", path, exc)
            return None
        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as exc:
            logger.warning("会话状态 json 损坏: %s %s", path, exc)
            return None
        state = SessionState.from_dict(data)
        if state is None:
            return None
        # payload 单独存二进制：save 时特意从 json 摘掉了 payload_b64（省 1/3
        # 体积），所以这里**无条件**检查 payload.bin 是否存在并覆盖。不能用
        # `if state.payload` 判——那是 from_dict 从 b64 还原的值，本 store 恒空。
        payload_path = self._payload_path(key)
        if payload_path.is_file():
            try:
                payload = payload_path.read_bytes()
            except OSError as exc:
                logger.warning("读会话 payload 失败: %s %s", key, exc)
                return state
            from dataclasses import replace

            state = replace(state, payload=payload)
        return state

    async def save(self, key: str, state: SessionState) -> None:
        async with self._lock(key):
            payload = state.payload
            # json 里不写 payload_b64（本 store 用独立二进制文件，省 1/3 体积）
            data = state.to_dict()
            data.pop("payload_b64", None)
            self._atomic_write(
                self._state_path(key),
                json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8"),
            )
            if payload:
                self._atomic_write(self._payload_path(key), payload)
            else:
                # 状态从 portable 退回就地引用时，清掉旧 payload 防残留
                try:
                    self._payload_path(key).unlink()
                except FileNotFoundError:
                    pass

    async def delete(self, key: str) -> None:
        async with self._lock(key):
            for path in (self._state_path(key), self._payload_path(key)):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass


def create_default_session_store(root: Path | str | None = None) -> SessionStore:
    """系统未注入 store 时的默认：FileSystemSessionStore。"""
    return FileSystemSessionStore(root)
