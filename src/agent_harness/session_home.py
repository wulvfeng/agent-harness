"""基座 home 的打包/检测工具（P0）—— 适配器专用，stdlib only。

为什么适配器层做而不是通用层
-------------------------------------------------------------------
codex 的 thread 归档是 ``CODEX_HOME/sessions/**/*.jsonl`` + ``archived_sessions/``，
dsh 的会话状态在 ``DSH_HOME`` 下（session 元数据 + profiles/patches）。
这些布局是各家 SDK 私有细节，**只有适配器该知道**；本模块把它们收敛成
三个函数，业务/系统侧永远看不到路径与文件格式。

安全：import 解包时校验 zip member（拒绝绝对路径 / ``..`` / 盘符），与
executor_server 的 ``_safe_member`` 同款防线，防 zip slip。
"""

from __future__ import annotations

import io
import logging
import os
import zipfile
from pathlib import Path
from typing import Iterable

logger = logging.getLogger(__name__)


def home_has_session(home: Path | str, session_id: str, subdirs: Iterable[str]) -> bool:
    """判断 home 下是否存在该 session_id 的持久化记录。

    按文件名包含 session_id 匹配（codex 的 jsonl 文件名含 thread id、
    dsh 的 session 文件名含 session id）；找不到文件时回落「内容首行命中」
    的轻量扫描，避免 SDK 改名后误判丢失。
    """
    if not session_id:
        return False
    root = Path(home)
    if not root.is_dir():
        return False
    for sub in subdirs:
        base = root / sub
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            if session_id in path.name:
                return True
        # 文件名没命中时，扫文件内容（只读首 64KB，避免大 jsonl 拖慢）
        for path in base.rglob("*.jsonl"):
            try:
                with path.open("rb") as fh:
                    head = fh.read(65536)
            except OSError:
                continue
            if session_id.encode("utf-8") in head:
                return True
    return False


def pack_home(home: Path | str, subdirs: Iterable[str]) -> bytes:
    """把 home 下指定子目录打包成 zip bytes（portable payload）。

    只打会话相关子目录，不打 config.toml / installation_id / skills（这些
    在新环境会重建或由配置下发），避免把凭据/机器绑定信息跨机搬运。
    """
    root = Path(home)
    buf = io.BytesIO()
    count = 0
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for sub in subdirs:
            base = root / sub
            if not base.is_dir():
                continue
            for path in base.rglob("*"):
                if not path.is_file():
                    continue
                try:
                    arcname = path.relative_to(root).as_posix()
                except ValueError:
                    continue
                zf.write(path, arcname)
                count += 1
    logger.debug("会话 home 打包: subdirs=%s files=%d", list(subdirs), count)
    return buf.getvalue()


def unpack_home(payload: bytes, home: Path | str) -> int:
    """把 zip payload 解包到 home（返回解包文件数）。zip slip 防线见模块头。"""
    if not payload:
        return 0
    root = Path(home)
    root.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(io.BytesIO(payload), "r") as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or os.path.isabs(name):
                raise ValueError(f"非法 zip 路径（绝对路径）: {name!r}")
            parts = [p for p in name.split("/") if p not in ("", ".")]
            if not parts or any(p == ".." for p in parts):
                raise ValueError(f"非法 zip 路径（.. 分量）: {name!r}")
            target = root.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    dst.write(chunk)
            count += 1
    return count
