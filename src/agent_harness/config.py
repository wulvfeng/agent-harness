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
import json
from typing import Any

__all__ = ["FINGERPRINT_FIELDS", "config_fingerprint", "runtime_fingerprint"]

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


def runtime_fingerprint(
    *,
    backend: str = "",
    program: str = "",
    args: Any = (),
    env: Any = None,
    permissions: Any = None,
    model: str = "",
    base_url: str = "",
    protocol: str = "",
    credential: str = "",
) -> str:
    """扩展后端的确定性运行时指纹（B2，1.4）—— 独立于 config_fingerprint。

    老后端（codex/dsh）继续用 :func:`config_fingerprint`，本函数只给 ACP/LLM
    等扩展后端使用，覆盖「换命令/换目标/换接入方式」这类 config 指纹看不见的
    变化。敏感值（api_key / token）只参与 SHA-256 哈希原文，**不进日志、事件或
    公开状态**，返回值本身是 16 位十六进制摘要。

    约定：
    - ``args`` 按给定顺序参与（列表/元组逐项 str，其它 str 化）；
    - ``env`` / ``permissions`` 只取**键**（影响运行时的变量名/权限名），不取值，
      避免把环境变量内容或密钥写进指纹；调用方若要区分取值变化，自行把受控
      摘要放进 ``credential``；
    - 所有字段缺省 = 空，确定性输出，跨平台稳定。
    """
    def _seq(value: Any) -> Any:
        if isinstance(value, (list, tuple)):
            return [str(v) for v in value]
        if isinstance(value, (set, frozenset)):
            return sorted(str(v) for v in value)
        if isinstance(value, dict):
            return sorted(str(k) for k in value)
        return "" if value is None else str(value)

    # P1-6：结构化 JSON 序列化，避免简单分隔符拼接导致不同配置撞车
    # （例如 args=["a|b"] 与 args=["a","b"]）。键排序保证确定性。
    payload = {
        "backend": str(backend),
        "program": str(program),
        "args": _seq(args),
        "env": _seq(env),
        "permissions": _seq(permissions),
        "model": str(model),
        "base_url": str(base_url),
        "protocol": str(protocol),
        "credential": str(credential),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
