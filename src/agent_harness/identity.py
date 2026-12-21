"""运行时身份自动解析（P1-2/P1-6，1.7）—— 包内统一计算，不依赖调用方手填。

问题背景：B 阶段新增的 runtime_fingerprint 是独立函数，但 Scope/Pool/
Conversation 仍用 config_fingerprint（不含 backend/transport/command），
导致同一 (owner,key) 下切换 ACP 程序/账号时可能误复用旧 runtime。

本模块提供 :func:`resolve_runtime_identity`，由包自动完成全配置规范化：

- codex/dsh：沿用 :func:`config_fingerprint`（旧行为逐字不变）；
- 扩展后端（acp/codex-acp/dsh-acp/llm）：对整个有效 config 做**结构化规范化**
  后取 SHA-256 摘要（16 位），覆盖 command / args / env 值 / DSH_HOME /
  env_allowlist / permissions（含字典值）/ 回调身份 / LLM 协议/模型/URL/
  api_key / extra_headers / anthropic_version 等所有影响运行时行为的字段。

安全：敏感键（api_key/token/secret/password/authorization/credential/headers/
env/permissions 等）的值只以受控摘要参与比较，不落日志、事件或存档明文；
返回值本身是 16 位十六进制摘要。回调（permission_handler 等）按其可调用身份
参与摘要——换审批回调会强制重建运行时，绝不沿用旧处理器。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .config import config_fingerprint, runtime_fingerprint

__all__ = [
    "effective_runtime_identity",
    "resolve_pool_fingerprint",
    "resolve_runtime_identity",
]

#: 原生 SDK 后端：沿用旧指纹
NATIVE_BACKENDS = frozenset({"codex", "dsh"})
_NATIVE_BACKENDS = NATIVE_BACKENDS

#: 敏感键名特征（小写子串匹配）
_SENSITIVE_KEY_PARTS = (
    "api_key", "apikey", "token", "secret", "password", "passwd",
    "authorization", "credential", "auth", "cookie", "private",
)

#: 容器键：其下所有值都按敏感处理（环境变量 / 请求头 / 权限表）
_SENSITIVE_CONTAINERS = frozenset({"env", "extra_headers", "headers", "permissions"})

_MAX_DEPTH = 12


def _digest_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _is_sensitive_key(name: str) -> bool:
    low = str(name or "").strip().lower()
    if not low:
        return False
    return any(part in low for part in _SENSITIVE_KEY_PARTS)


def _callable_tag(obj: Any) -> str:
    """可调用对象的稳定描述标签（含对象身份，换回调必然换标签）。"""
    code = getattr(obj, "__code__", None)
    parts = [
        str(getattr(obj, "__module__", "") or ""),
        str(getattr(obj, "__qualname__", "") or type(obj).__qualname__),
        str(id(obj)),
    ]
    if code is not None:
        try:
            parts.append(hashlib.sha256(code.co_code).hexdigest()[:16])
        except Exception:  # noqa: BLE001 - 极端情况下退回 id 即可
            pass
    return "callable:" + _digest_text("|".join(parts))


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:  # noqa: BLE001
        return repr(value)


def _normalize(value: Any, *, key: str = "", depth: int = 0) -> Any:
    """把任意配置递归规范化为可 JSON 序列化的结构；敏感值替换为摘要。"""
    if depth > _MAX_DEPTH:
        return "<max-depth>"
    if callable(value):
        return _callable_tag(value)
    if isinstance(value, dict):
        container_sensitive = str(key).strip().lower() in _SENSITIVE_CONTAINERS
        out: dict[str, Any] = {}
        for raw_k in sorted(value, key=lambda x: str(x)):
            ks = str(raw_k)
            v = value[raw_k]
            if callable(v):
                out[ks] = _callable_tag(v)
            elif container_sensitive or _is_sensitive_key(ks):
                # 整个值做受控摘要（保留结构差异，不落明文）
                out[ks] = "sha256:" + _digest_text(_stringify(v))
            else:
                out[ks] = _normalize(v, key=ks, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_normalize(v, key=key, depth=depth + 1) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(
            (_normalize(v, key=key, depth=depth + 1) for v in value),
            key=lambda x: _stringify(x),
        )
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return "bytes:" + _digest_text(bytes(value).hex())
    # 未知对象：类型 + 摘要，避免 str 带内存地址造成不稳定
    return f"{type(value).__module__}.{type(value).__qualname__}:" + _digest_text(
        _stringify(value)
    )


def canonical_config_digest(config: Any) -> str:
    """对有效 config 做结构化规范化摘要（16 位）；非 dict 返回空串。"""
    if not isinstance(config, dict):
        return ""
    normalized = _normalize(config)
    raw = json.dumps(
        normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str,
    )
    return _digest_text(raw)


def _acp_section(config: dict[str, Any]) -> dict[str, Any]:
    section = config.get("acp")
    return dict(section) if isinstance(section, dict) else dict(config)


def resolve_runtime_identity(backend: str, config: Any) -> str:
    """按 backend 自动计算运行时身份摘要（16 位十六进制）。

    - 原生 codex/dsh：config_fingerprint(config)，与旧版逐字一致；
    - 扩展后端：以「整份有效 config 的规范化摘要」作为 credential 参与
      runtime_fingerprint，覆盖程序/参数/环境值/DSH_HOME/权限/回调/模型/协议；
    - 非 dict config：返回空串（不参与判定）。
    """
    key = str(backend or "").strip().lower()
    if key in _NATIVE_BACKENDS:
        return config_fingerprint(config)
    if not isinstance(config, dict):
        return ""

    section = _acp_section(config)
    full_digest = canonical_config_digest(config)
    env_names = section.get("env") or {}
    env_keys = (
        tuple(sorted(str(k) for k in env_names)) if isinstance(env_names, dict) else ()
    )
    permissions = section.get("permissions")
    if isinstance(permissions, dict):
        # 权限字典的键参与（值差异已进 full_digest）
        perm_keys: Any = tuple(sorted(str(k) for k in permissions))
    elif isinstance(permissions, (list, tuple, set, frozenset)):
        perm_keys = tuple(sorted(str(p) for p in permissions))
    else:
        perm_keys = ()

    return runtime_fingerprint(
        backend=key,
        program=str(section.get("command") or section.get("codex_acp_command") or ""),
        args=tuple(str(a) for a in (section.get("args") or ())),
        env=env_keys,
        permissions=perm_keys,
        model=str(config.get("model") or section.get("model") or ""),
        base_url=str(config.get("base_url") or section.get("base_url") or ""),
        protocol=str(config.get("protocol") or section.get("protocol") or ""),
        # 整份配置摘要 + 实际启动时继承/注入的有效环境摘要（P2-3）：
        # dsh_home/env 值/env_allowlist/权限值/回调/extra_headers 等
        credential=_credential_digest(key, config, full_digest),
    )


#: 影响身份/账号/会话存储的环境变量名（继承自宿主时也必须纳入身份）
_IDENTITY_ENV_KEYS = frozenset({
    "CODEX_HOME", "DSH_HOME", "HOME", "USERPROFILE",
})
#: 认证类环境变量名特征（用户显式允许继承时纳入身份）
_AUTH_ENV_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "AUTH", "CREDENTIAL")
#: 与运行时行为无关、变化频繁的噪声环境变量（不参与身份，避免频繁重建）
_NOISE_ENV_KEYS = frozenset({
    "PATH", "SystemRoot", "TEMP", "TMP", "LANG", "LC_ALL", "PYTHONIOENCODING",
})
_PROXY_ENV_KEYS = frozenset({
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
})


def _effective_acp_env(backend: str, config: dict[str, Any]) -> dict[str, str]:
    """解析 ACP 实际启动子进程时会用到的有效环境（与 runtime.start 同一口径）。"""
    try:
        from .backends.acp.presets import resolve_launch_env

        return resolve_launch_env(backend, config)
    except Exception:  # noqa: BLE001 - 解析失败不影响主身份摘要
        return {}


def _identity_env_digest(backend: str, config: dict[str, Any]) -> str:
    """把影响身份的有效环境变量值做受控摘要（不落明文）。"""
    if backend in ("acp", "codex-acp", "dsh-acp"):
        env = _effective_acp_env(backend, config)
        if not env:
            return ""
        section = _acp_section(config)
        raw_allow = section.get("env_allowlist")
        explicit_allow = (
            {str(x) for x in raw_allow} if raw_allow is not None else set()
        )
        picked: dict[str, str] = {}
        for key, value in env.items():
            if key in _NOISE_ENV_KEYS:
                continue
            upper = key.upper()
            if (
                key in _IDENTITY_ENV_KEYS
                or upper in _IDENTITY_ENV_KEYS
                or any(hint in upper for hint in _AUTH_ENV_HINTS)
                or key in explicit_allow
            ):
                picked[key] = str(value)
        if not picked:
            return ""
        return _digest_text(json.dumps(picked, ensure_ascii=False, sort_keys=True))

    if backend == "llm":
        # 非本机地址时 httpx 会读取环境代理；代理变化会改变实际连接路径
        base_url = str(config.get("base_url") or "")
        try:
            from urllib.parse import urlparse

            host = (urlparse(base_url).hostname or "").lower()
        except Exception:  # noqa: BLE001
            host = ""
        if host in ("127.0.0.1", "localhost", "::1"):
            return ""
        picked = {k: str(v) for k, v in _os_environ().items() if k in _PROXY_ENV_KEYS}
        if not picked:
            return ""
        return _digest_text(json.dumps(picked, ensure_ascii=False, sort_keys=True))
    return ""


def _os_environ() -> dict[str, str]:
    import os

    return dict(os.environ)


def _credential_digest(backend: str, config: dict[str, Any], full_digest: str) -> str:
    env_digest = _identity_env_digest(backend, config)
    if env_digest:
        return f"{full_digest}|env:{env_digest}"
    return full_digest


def effective_runtime_identity(
    backend: str, config: Any, extra: str = "",
) -> str:
    """统一的有效运行时身份（自动身份 + 调用方附加身份，幂等合并）。

    - 原生 codex/dsh：沿用调用方传入的身份（旧行为逐字不变；空串 = 不参与比对）；
    - 扩展后端：包自动计算的安全身份**始终存在**，调用方附加身份（如旧
      runtime_identity）只能追加、不能覆盖；重复传入已合并的结果保持幂等，
      避免 ConversationRunner / Pool / SessionManager 多处拼接产生漂移。
    """
    key = str(backend or "").strip().lower()
    extra_s = str(extra or "")
    if key in NATIVE_BACKENDS:
        return extra_s
    auto = resolve_runtime_identity(key, config)
    if not auto:
        return extra_s
    if not extra_s or extra_s == auto or extra_s.endswith("|" + auto):
        return extra_s or auto
    return f"{extra_s}|{auto}"


def resolve_pool_fingerprint(
    backend: str, config: Any, config_fp: str = "",
) -> str:
    """RuntimePool 槽位的 config_fp 统一口径。

    - 原生 codex/dsh：外部 config_fp 优先，否则旧 config_fingerprint（逐字不变）；
    - 扩展后端：自动身份必须参与（外部旧 config_fp 不能覆盖它，只能追加）。
    """
    key = str(backend or "").strip().lower()
    external = str(config_fp or "")
    if key in NATIVE_BACKENDS:
        return external or config_fingerprint(config)
    return effective_runtime_identity(key, config, external)
