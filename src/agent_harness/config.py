"""接入点配置指纹 —— 统一「配置变了要重建基座」的判定口径。

此前平台两处各写一份（``django-master/apps/biz/chat/service.py`` 的
``_config_fingerprint`` 与 ``executor_server/chat_service.py`` 的 ``_config_fp``），
字段、顺序、算法完全一样，属于会漂移的重复实现 —— 0.4.0 收进包内单一事实源。

参与指纹的字段（只取影响 SDK 连接 / 构建期参数的键）：
    provider_id / protocol / base_url / api_key / model /
    model_context_window / model_max_output_tokens / extra.reasoning_effort

⚠️ ``reasoning_effort`` 是基座**构建期**参数，必须进指纹 —— 否则会话换思考档位
不会重建基座、改了也不生效。api_key 只进哈希原文，不落日志 / 指纹本身不含明文。
"""

from __future__ import annotations

import hashlib
from typing import Any

__all__ = ["FINGERPRINT_FIELDS", "config_fingerprint"]

FINGERPRINT_FIELDS: tuple[str, ...] = (
    "provider_id",
    "protocol",
    "base_url",
    "api_key",
    "model",
    "model_context_window",
    "model_max_output_tokens",
)


def config_fingerprint(config: Any) -> str:
    """返回 16 位十六进制指纹；非 dict / None 返回空串（= 不参与判定）。"""
    if not isinstance(config, dict):
        return ""
    raw = "|".join(str(config.get(k) or "") for k in FINGERPRINT_FIELDS)
    extra = config.get("extra") or {}
    effort = (extra.get("reasoning_effort") or "") if isinstance(extra, dict) else ""
    raw += f"|effort:{effort}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
