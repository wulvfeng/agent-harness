"""DSH 实时文本增量桥接插件的安装与降级管理（P3 从 ``dsh.py`` 拆分）。

背景
-------------------------------------------------------------------
dsh 运行时内部有瞬态帧 ``agent/assistant-stream``（``text-delta`` 等），但官方
Python SDK 的 ``sdk`` profile 只转发持久 ``session.event``，不转发该瞬态帧。
本模块通过 ``--patch`` 注入一个纯 JS 插件（``resources/dsh_stream_bridge.js``），
监听该事件并把 ``text-delta`` 帧包装成 ``session.event`` 形态的 JSON-RPC 通知写到
stdout；Python SDK 按普通通知收下后，由 :mod:`dsh_stream_state` 做对账。

并发安全（Windows 尤其重要）
-------------------------------------------------------------------
- **内容寻址不可变文件**：插件与 patch 文件名带内容哈希；内容一致永不重写，
  避免多进程争抢同一个目标文件。
- **进程内按 dsh_home 加锁**：同进程多线程并发初始化串行化。
- **写临时文件 + 原子替换（带重试）**：Windows 文件被杀软/索引器短暂占用时
  有限次重试；若目标在竞争中被别的线程/进程写好且内容一致，直接复用。

流式模式
-------------------------------------------------------------------
``stream_mode`` 取值：

    auto    优先原生（当前 dsh SDK 尚无原生增量通道），其次桥接插件，最后
            降级为按完整消息整段输出
    bridge  强制使用桥接插件（无原生通道时等价于 auto）
    off     禁用流式桥接，保持旧行为（step 结束整段输出）

写盘/加载失败时一律降级为非流式，不阻断对话。
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

STREAM_BRIDGE_PLUGIN_NAME = "codeforge-assistant-stream-bridge"
STREAM_BRIDGE_PLUGIN_PREFIX = "codeforge-stream-bridge"
STREAM_BRIDGE_PATCH_PREFIX = "stream-bridge"
STREAM_BRIDGE_EVENT_TYPE = "codeforge/assistant-chunk"

STREAM_MODES = ("auto", "bridge", "off")
DEFAULT_STREAM_MODE = "auto"
DEFAULT_STREAM_COALESCE_MS = 30

_WRITE_RETRIES = 6
_RETRY_DELAY_SECONDS = 0.02

_HOME_LOCKS: dict[str, threading.RLock] = {}
_HOME_LOCKS_GUARD = threading.Lock()


def normalize_stream_mode(raw: Any) -> str:
    """归一化流式模式；非法值回落 ``auto``。"""
    value = str(raw or "").strip().lower()
    return value if value in STREAM_MODES else DEFAULT_STREAM_MODE


def _home_lock(dsh_home: str) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(dsh_home or ".")))
    with _HOME_LOCKS_GUARD:
        lock = _HOME_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _HOME_LOCKS[key] = lock
        return lock


def render_stream_bridge_plugin() -> str:
    """读取打包的桥接插件 JS 源码（纯 ESM，无第三方依赖）。"""
    path = Path(__file__).with_name("resources") / "dsh_stream_bridge.js"
    return path.read_text("utf-8")


def render_stream_bridge_patch(plugin_filename: str) -> str:
    """渲染加载桥接插件的 ``--patch`` 覆盖文件（相对路径锚定到同目录插件）。"""
    return "\n".join([
        "# 由 agent-harness 自动生成，请勿手工编辑。",
        "# 作用：通过 --patch 插入流式文本增量桥接插件。",
        "- insert:",
        f"    - id: {STREAM_BRIDGE_PLUGIN_NAME}",
        f"      name: ./{plugin_filename}",
        "",
    ])


def _same_content(path: Path, text: str) -> bool:
    try:
        return path.exists() and path.read_text("utf-8") == text
    except (OSError, UnicodeError):
        return False


def _write_immutable(
    path: Path,
    text: str,
    *,
    log: logging.Logger,
    retries: int = _WRITE_RETRIES,
) -> bool:
    """写入内容寻址的不可变文件；并发/占用冲突时重试并复用相同内容。"""
    if _same_content(path, text):
        return True
    last_exc: BaseException | None = None
    for attempt in range(max(1, retries)):
        tmp = path.with_name(
            f"{path.name}.{os.getpid()}.{threading.get_ident()}.{os.urandom(4).hex()}.tmp"
        )
        try:
            tmp.write_text(text, "utf-8")
            os.replace(tmp, path)
            return True
        except OSError as exc:
            last_exc = exc
            # 竞争的另一方可能已经写好同一内容：直接复用
            if _same_content(path, text):
                return True
            if attempt + 1 < retries:
                time.sleep(_RETRY_DELAY_SECONDS * (attempt + 1))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
    log.error("写入 dsh 流式桥接文件失败（%s）：%s", path, last_exc)
    return False


def install_stream_bridge(
    dsh_home: str, *, log: logging.Logger, patch_dir: str | os.PathLike[str] | None = None,
) -> str | None:
    """安装（或复用）内容寻址的桥接插件与 patch，返回 patch 路径（失败返回 None）。"""
    home = str(dsh_home or "").strip()
    if not home:
        log.warning("dsh 流式桥接未安装：缺少 dsh_home，降级为按完整消息整段输出")
        return None
    plugin_text = render_stream_bridge_plugin()
    plugin_digest = hashlib.sha1(plugin_text.encode("utf-8")).hexdigest()[:12]
    plugin_name = f"{STREAM_BRIDGE_PLUGIN_PREFIX}-{plugin_digest}.mjs"
    patch_text = render_stream_bridge_patch(plugin_name)
    patch_digest = hashlib.sha1(patch_text.encode("utf-8")).hexdigest()[:12]
    patch_name = f"{STREAM_BRIDGE_PATCH_PREFIX}-{patch_digest}.yml"

    try:
        target = Path(patch_dir) if patch_dir is not None else Path(home) / "patches"
        target.mkdir(parents=True, exist_ok=True)
        plugin_path = target / plugin_name
        patch_path = target / patch_name
        with _home_lock(home):
            if not _write_immutable(plugin_path, plugin_text, log=log):
                return None
            if not _write_immutable(patch_path, patch_text, log=log):
                return None
        return str(patch_path)
    except OSError as exc:
        log.error("写入 dsh 流式桥接插件失败（%s/patches）：%s", home, exc)
        return None


__all__ = [
    "DEFAULT_STREAM_COALESCE_MS",
    "DEFAULT_STREAM_MODE",
    "STREAM_BRIDGE_EVENT_TYPE",
    "STREAM_BRIDGE_PATCH_PREFIX",
    "STREAM_BRIDGE_PLUGIN_NAME",
    "STREAM_BRIDGE_PLUGIN_PREFIX",
    "STREAM_MODES",
    "install_stream_bridge",
    "normalize_stream_mode",
    "render_stream_bridge_patch",
    "render_stream_bridge_plugin",
]
