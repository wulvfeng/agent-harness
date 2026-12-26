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
import os
from dataclasses import dataclass
from typing import Any

from .config import config_fingerprint, runtime_fingerprint
from .model_source import (
    ModelSource,
    _normalize_home,
    effective_native_codex_home,
    effective_native_dsh_home,
    has_explicit_native_home,
    model_source_from_config,
)

__all__ = [
    "ResolvedIdentity",
    "compute_scope_identities",
    "effective_runtime_identity",
    "make_resolved_identity",
    "normalize_identity_config",
    "resolve_pool_fingerprint",
    "resolve_runtime_identity",
    "runtime_cache_identity",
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


def _native_env_digest(
    backend: str, config: dict[str, Any], *, ignored_env: frozenset[str] = frozenset(),
) -> str:
    """native 模式的有效认证相关环境摘要（只回摘要，不含明文）。

    - codex：CODEX_HOME、OPENAI_* / 含认证特征的环境变量；
    - dsh：DSH_HOME、DEEPSEEK_* 与含认证特征的环境变量；
    - ``ignored_env``：已被显式 Home 覆盖、不再生效的宿主环境变量（避免身份污染）。

    只读进程环境，不读取/散列 auth.json / .credentials.yaml 等凭据文件；
    同目录内切换账号无法自动检测（文档说明用 native_identity 或显式身份重建）。
    """
    import os

    env = dict(os.environ)
    picked: dict[str, str] = {}
    # 只纳入当前后端相关的官方 Home（避免 CODEX_HOME / DSH_HOME 互相污染身份）
    identity_keys = _IDENTITY_ENV_KEYS - (
        {"DSH_HOME"} if backend == "codex" else {"CODEX_HOME"}
    )
    if backend == "codex":
        for name, value in env.items():
            upper = name.upper()
            if upper in ignored_env:
                continue
            if (
                name in identity_keys
                or upper in identity_keys
                or upper.startswith("OPENAI_")
                or any(hint in upper for hint in _AUTH_ENV_HINTS)
            ):
                picked[name] = str(value)
    elif backend == "dsh":
        for name, value in env.items():
            upper = name.upper()
            if upper in ignored_env:
                continue
            if (
                name in identity_keys
                or upper in identity_keys
                or upper.startswith("DEEPSEEK_")
                or any(hint in upper for hint in _AUTH_ENV_HINTS)
            ):
                picked[name] = str(value)
    if not picked:
        return ""
    return _digest_text(json.dumps(picked, ensure_ascii=False, sort_keys=True))


def _normalize_native_home_config(config: dict[str, Any]) -> dict[str, Any]:
    """native 身份用：把已识别的 Home 字段规范成绝对路径字符串。

    只为让 str / Path / 相对路径 / 大小写分隔符等价写法得到同一身份；返回浅拷贝，
    不修改调用方 config。不递归改变其他业务字段。
    """
    out = dict(config)
    for key in ("codex_home", "dsh_home"):
        if key in out:
            normalized = _normalize_home(out.get(key))
            if normalized:
                out[key] = normalized
    extra = out.get("extra")
    if isinstance(extra, dict) and "dsh_home" in extra:
        new_extra = dict(extra)
        normalized = _normalize_home(new_extra.get("dsh_home"))
        if normalized:
            new_extra["dsh_home"] = normalized
        out["extra"] = new_extra
    acp = out.get("acp")
    if isinstance(acp, dict):
        new_acp = dict(acp)
        for key in ("codex_home", "dsh_home"):
            if key in new_acp:
                normalized = _normalize_home(new_acp.get(key))
                if normalized:
                    new_acp[key] = normalized
        out["acp"] = new_acp
    return out


def _native_runtime_identity(backend: str, config: dict[str, Any]) -> str:
    """native codex/dsh 的确定性身份（16 位摘要）。

    custom 的旧 config_fingerprint 输出逐字不变；native 走独立口径并包含：
    model_source、有效原生 home（显式配置 / 环境 / 官方默认）、显式模型、
    profile（dsh）、整份配置规范化摘要（敏感值仅哈希）与认证相关环境摘要。
    """
    home = (
        effective_native_codex_home(config)
        if backend == "codex" else effective_native_dsh_home(config)
    )
    # 显式 Home 覆盖宿主环境变量时，被覆盖的宿主 Home 不应参与身份计算：
    # 只有最终生效的官方认证环境变化才应触发重建。
    overridden_home_env = (
        frozenset({"CODEX_HOME" if backend == "codex" else "DSH_HOME"})
        if has_explicit_native_home(backend, config) else frozenset()
    )
    payload = {
        "backend": backend,
        "model_source": "native",
        "home": os.path.normcase(home),
        "model": str(config.get("model") or ""),
        "profile": str(config.get("profile") or "") if backend == "dsh" else "",
        "config": canonical_config_digest(
            _normalize_native_home_config(
                _canonical_model_source_fields(config, ModelSource.NATIVE)
            )
        ),
        "env": _native_env_digest(backend, config, ignored_env=overridden_home_env),
    }
    return _digest_text(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _acp_section(config: dict[str, Any]) -> dict[str, Any]:
    section = config.get("acp")
    return dict(section) if isinstance(section, dict) else dict(config)


def _canonical_model_source_fields(
    config: dict[str, Any], source: ModelSource,
) -> dict[str, Any]:
    """只规范化已知位置的 model_source（顶层 / acp.model_source），不动其他字段。

    - 只处理这两个已知位置，绝不递归删第三方业务字段；
    - custom 省略该键（与缺省一致）；native 统一收敛为顶层字符串 ``"native"``
      （消除枚举、首尾空白、顶层/嵌套位置差异）；
    - 返回新浅层结构，不修改调用方原始 dict。
    """
    out = dict(config)
    out.pop("model_source", None)
    section = out.get("acp")
    if isinstance(section, dict) and "model_source" in section:
        new_section = dict(section)
        new_section.pop("model_source", None)
        if new_section:
            out["acp"] = new_section
        else:
            out.pop("acp", None)
    if source is ModelSource.NATIVE:
        out["model_source"] = "native"
    return out


def _without_custom_model_source(config: dict[str, Any]) -> dict[str, Any]:
    """返回一份把「语义为默认 custom」的 model_source 去掉的浅拷贝。

    只识别顶层 model_source 与 acp.model_source 两个既有位置，绝不递归删除
    其他同名业务字段，也不修改调用方原始 dict。省略 model_source 与显式
    custom 在公共解析语义下等价，扩展后端的身份/池指纹必须一致。
    """
    return _canonical_model_source_fields(config, ModelSource.CUSTOM)


def _norm_identity_home(raw: Any) -> str:
    text = _normalize_home(raw)
    return os.path.normcase(text) if text else ""


def normalize_identity_config(config: Any) -> Any:
    """Scope 身份摘要专用规范化：等价 model_source 形式 + 已知 Home 路径形式归一。

    非 dict 原样返回（保留 ``config=None`` 与 ``config={}`` 的历史区分）；
    不修改调用方原始对象；不改变非 Home 业务字段。
    """
    if not isinstance(config, dict):
        return config
    source = model_source_from_config(config)
    out = _canonical_model_source_fields(config, source)
    extra = out.get("extra")
    new_extra = dict(extra) if isinstance(extra, dict) else None
    acp = out.get("acp")
    new_acp = dict(acp) if isinstance(acp, dict) else None

    dropped_extra = False
    for key in ("codex_home", "dsh_home"):
        has_top = key in out
        has_extra = key == "dsh_home" and new_extra is not None and key in new_extra
        has_acp = new_acp is not None and key in new_acp
        if not (has_top or has_extra or has_acp):
            continue
        present = [
            n for n in (
                _norm_identity_home(v)
                for v in (
                    [out[key]] if has_top else []
                ) + (
                    [new_extra[key]] if has_extra and new_extra is not None else []
                ) + (
                    [new_acp[key]] if has_acp and new_acp is not None else []
                )
            ) if n
        ]
        if source is ModelSource.NATIVE and present and len(set(present)) == 1:
            # native 多个显式来源一致（或仅一个显式来源）→ 收敛到顶层规范槽位。
            out[key] = present[0]
            if new_extra is not None and has_extra:
                new_extra.pop(key, None)
                dropped_extra = True
            if new_acp is not None and has_acp:
                new_acp.pop(key, None)
        else:
            # custom 或来源冲突：按各自槽位规范化值，绝不把不同目录合并成同一身份。
            for container in ("top", "extra", "acp"):
                m = out if container == "top" else (new_extra if container == "extra" else new_acp)
                if m is not None and key in m:
                    n = _norm_identity_home(m[key])
                    if n:
                        m[key] = n
                    else:
                        m.pop(key, None)

    if isinstance(extra, dict) and new_extra is not None:
        if new_extra:
            out["extra"] = new_extra
        elif dropped_extra:
            out.pop("extra", None)
    if isinstance(acp, dict) and new_acp is not None:
        if new_acp:
            out["acp"] = new_acp
        else:
            out.pop("acp", None)
    return out


def resolve_runtime_identity(backend: str, config: Any) -> str:
    """按 backend 自动计算运行时身份摘要（16 位十六进制）。

    - 原生 codex/dsh：config_fingerprint(config)，与旧版逐字一致；
    - 扩展后端：以「整份有效 config 的规范化摘要」作为 credential 参与
      runtime_fingerprint，覆盖程序/参数/环境值/DSH_HOME/权限/回调/模型/协议；
    - 非 dict config：返回空串（不参与判定）。
    """
    key = str(backend or "").strip().lower()
    if key in _NATIVE_BACKENDS:
        if model_source_from_config(config) is ModelSource.NATIVE:
            if isinstance(config, dict):
                return _native_runtime_identity(key, config)
            return ""
        return config_fingerprint(config)
    if not isinstance(config, dict):
        return ""

    # 语义等价的 model_source 表达（省略/custom 与 native 字符串/枚举/嵌套位置）
    # 得到同一身份；custom 分支输出与历史 _without_custom_model_source 逐字一致，
    # 不触碰 Home 等其他字段，保证 1.7.0 历史配置指纹不变。
    config = _canonical_model_source_fields(config, model_source_from_config(config))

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
#: 仅 native ACP 额外继承的官方配置/登录目录变量（纳入身份）。
_NATIVE_IDENTITY_ENV_KEYS = frozenset({
    "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "XDG_STATE_HOME", "XDG_CACHE_HOME", "GEMINI_CLI_HOME",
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
        native_extra = (
            _NATIVE_IDENTITY_ENV_KEYS
            if model_source_from_config(config) is ModelSource.NATIVE else frozenset()
        )
        for key, value in env.items():
            if key in _NOISE_ENV_KEYS:
                continue
            upper = key.upper()
            if (
                key in _IDENTITY_ENV_KEYS
                or upper in _IDENTITY_ENV_KEYS
                or any(hint in upper for hint in _AUTH_ENV_HINTS)
                or key in explicit_allow
                or key in native_extra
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


@dataclass(frozen=True)
class ResolvedIdentity:
    """已计算完成的内部运行时身份：各字段语义独立，不靠分隔符拆分去重。

    - ``auto``：包自动计算的有效配置身份；
    - ``config_fp``：调用方原始外部配置指纹；
    - ``runtime_identity``：调用方原始显式运行时身份。
    """

    backend: str
    auto: str
    runtime_identity: str = ""
    config_fp: str = ""
    model_source: str = "custom"

    def as_text(self) -> str:
        """与历史 SessionState / 公开字符串兼容的稳定文本表示。"""
        if self.model_source == "custom" and self.backend in NATIVE_BACKENDS:
            return self.runtime_identity
        if not self.auto:
            return self.runtime_identity
        if not self.runtime_identity or self.runtime_identity == self.auto:
            return self.auto
        return f"{self.runtime_identity}|{self.auto}"

    def pool_fingerprint(self) -> str:
        """RuntimePool 槽位指纹：custom codex/dsh 保留 1.7.0 口径。"""
        if self.model_source == "custom" and self.backend in NATIVE_BACKENDS:
            return self.config_fp or self.auto
        return _structured_pool_identity(
            self.backend, self.auto, self.config_fp, self.runtime_identity,
        )

    def cache_text(self) -> str:
        """TaskAgentScope 复用判断文本：custom codex/dsh 保留 1.7.0 口径。"""
        if self.model_source == "custom" and self.backend in NATIVE_BACKENDS:
            return self.auto
        return self.as_text()


def _structured_pool_identity(
    backend: str, auto: str, config_fp: str, runtime_identity: str,
) -> str:
    """结构化池身份：字段边界由 JSON 保证，敏感值只以安全摘要落出。"""
    payload = {
        "v": 2,
        "backend": backend,
        "automatic_identity": auto,
        "config_fp": config_fp,
        "runtime_identity": runtime_identity,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "pool2:" + _digest_text(raw)


def make_resolved_identity(
    backend: str,
    config: Any,
    *,
    runtime_identity: Any = "",
    config_fp: Any = "",
) -> ResolvedIdentity:
    """在调用链起点一次性计算结构化内部身份，后续各层直接复用不重新合并。"""
    key = str(backend or "").strip().lower()
    external = str(config_fp or "")
    explicit = str(runtime_identity or "")
    if isinstance(runtime_identity, ResolvedIdentity):
        external = external or runtime_identity.config_fp
        explicit = runtime_identity.runtime_identity
    return ResolvedIdentity(
        backend=key,
        auto=resolve_runtime_identity(key, config),
        runtime_identity=explicit,
        config_fp=external,
        model_source=model_source_from_config(config).value,
    )


def effective_runtime_identity(
    backend: str, config: Any, extra: Any = "",
) -> str:
    """统一的有效运行时身份（自动身份 + 调用方附加身份，幂等合并）。

    - 原生 codex/dsh custom：旧行为逐字不变（只认调用方显式身份）；
    - native 与扩展后端：自动身份必须参与，调用方身份只能追加不能覆盖；
    - 传入 :class:`ResolvedIdentity` 时直接采用已计算结果，不重复拼接。
    """
    key = str(backend or "").strip().lower()
    auto = ""
    if not (
        key in NATIVE_BACKENDS
        and model_source_from_config(config) is not ModelSource.NATIVE
    ):
        auto = resolve_runtime_identity(key, config)
    if isinstance(extra, ResolvedIdentity):
        if extra.backend == key and extra.auto == auto:
            return extra.as_text()
        extra_s = extra.runtime_identity
    else:
        extra_s = str(extra or "")
    if key in NATIVE_BACKENDS and model_source_from_config(config) is not ModelSource.NATIVE:
        return extra_s
    if not auto:
        return extra_s
    if not extra_s or extra_s == auto or extra_s.endswith("|" + auto):
        return extra_s or auto
    return f"{extra_s}|{auto}"


def runtime_cache_identity(
    backend: str, config: Any, extra: Any = "",
) -> str:
    """TaskAgentScope 复用判断使用的统一身份。

    - custom codex/dsh：沿用旧 config_fingerprint(config)，忽略调用方附加身份，
      保持 1.7.0 的 scope 缓存语义；
    - native codex/dsh 与扩展后端：自动身份 + 显式身份（幂等合并）。
    """
    key = str(backend or "").strip().lower()
    if (
        key in NATIVE_BACKENDS
        and model_source_from_config(config) is not ModelSource.NATIVE
    ):
        return config_fingerprint(config)
    if isinstance(extra, ResolvedIdentity):
        auto = resolve_runtime_identity(key, config)
        if extra.backend == key and extra.auto == auto:
            return extra.cache_text()
    return effective_runtime_identity(key, config, extra)


def resolve_pool_fingerprint(
    backend: str,
    config: Any,
    config_fp: str = "",
    runtime_identity: Any = "",
) -> str:
    """RuntimePool 槽位的 config_fp 统一口径。

    - custom codex/dsh：外部 config_fp 优先，否则旧 config_fingerprint（逐字不变）；
    - native 与扩展后端：结构化区分自动身份、外部 config_fp、显式 runtime_identity，
      不同字段取相同字符串也不会被误当作重复字段删除。
    """
    key = str(backend or "").strip().lower()
    if isinstance(runtime_identity, ResolvedIdentity):
        if runtime_identity.backend == key:
            external = str(config_fp or "") or runtime_identity.config_fp
            if external == runtime_identity.config_fp:
                return runtime_identity.pool_fingerprint()
        else:
            config_fp = config_fp or runtime_identity.config_fp
            runtime_identity = runtime_identity.runtime_identity
    external = str(config_fp or "")
    if key in NATIVE_BACKENDS:
        if model_source_from_config(config) is not ModelSource.NATIVE:
            return external or config_fingerprint(config)
    auto = resolve_runtime_identity(key, config)
    return _structured_pool_identity(
        key, auto, external, str(runtime_identity or ""),
    )


#: 参与 DSH 身份投影的最终 merged 静态运行时配置字段（与 DshRuntime 实际读取口径对齐）。
#: 刻意不含：
#: - user_input_handler：支持 set_user_input_handler 动态同步的运行期回调；
#: - provider_id / protocol / model_provider：merged.update(overrides) 在路由转换之后执行，
#:   残留 override 键不被 DshRuntime 读取（真实路由已由 provider / api 表达）；
#: - logger / callback / 临时上下文等任意 Python 对象：不按对象 id/repr 做凭据摘要。
_DSH_PROJECTION_KEYS = frozenset({
    "api", "api_key", "base_url", "provider", "provider_name", "model",
    "model_catalog", "model_context_window", "model_max_output_tokens",
    "dsh_home", "dsh_bin", "profile", "reasoning_effort", "max_tokens",
    "extra_env", "mcp_env", "mcp_servers", "permission_mode", "stream_mode",
    "stream_coalesce_ms", "turn_timeout", "initialize_timeout", "request_timeout",
    "shutdown_timeout", "max_runtimes", "spawn_close_wait", "agents_home", "patch_dir",
})

#: 工厂 kwargs 中属于动态运行期对象/日志器/回调的键，不参与非 DSH 后端的身份摘要。
_NON_IDENTITY_KWARGS = frozenset({
    "user_input_handler", "logger", "logger_", "callback", "on_event", "event_callback",
})

#: 内置六后端（第三方注册名的 kwargs 默认不参与身份，保持原透传兼容）。
_BUILTIN_KW_IDENTITY_BACKENDS = frozenset({
    "codex", "dsh", "codex-acp", "dsh-acp", "acp", "llm",
})


def _str_env_map(raw: Any) -> dict[str, str]:
    """按 _spawn_blocking 的 str->str 非空变量名过滤规则提取环境字典。"""
    if not isinstance(raw, dict):
        return {}
    return {
        k: v for k, v in raw.items()
        if isinstance(k, str) and k and isinstance(v, str)
    }


def _dsh_runtime_projection(merged: dict[str, Any], source: ModelSource) -> dict[str, Any]:
    """从 DSH 工厂最终 merged 配置提取影响子进程/模型连接/运行环境的身份投影。

    敏感值交由 canonical_config_digest 内部受控摘要，返回值本身只含配置结构与摘要。
    """
    proj: dict[str, Any] = {k: merged[k] for k in _DSH_PROJECTION_KEYS if k in merged}
    proj["model_source"] = source.value
    home = _normalize_home(merged.get("dsh_home"))
    proj["dsh_home"] = os.path.normcase(home) if home else ""
    bin_val = proj.get("dsh_bin")
    if isinstance(bin_val, os.PathLike):
        proj["dsh_bin"] = os.fspath(bin_val)
    # 与 DshRuntime 实际读取一致：model_catalog 非 list 视为空；mcp_servers 空值视为空清单。
    proj["model_catalog"] = (
        list(merged.get("model_catalog")) if isinstance(merged.get("model_catalog"), list) else []
    )
    srv = merged.get("mcp_servers")
    proj["mcp_servers"] = list(srv) if isinstance(srv, (list, tuple)) else []
    proj["extra_env"] = _str_env_map(merged.get("extra_env"))
    proj["mcp_env"] = _str_env_map(merged.get("mcp_env"))
    # 子进程继承宿主环境中的官方 DeepSeek 凭据/地址也会影响实际认证来源（只放摘要）。
    host_env = {
        k: os.environ[k] for k in ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL")
        if os.environ.get(k)
    }
    proj["host_auth_env"] = (
        _digest_text(json.dumps(host_env, sort_keys=True)) if host_env else ""
    )
    return proj


def compute_scope_identities(
    backend: str,
    effective_config: Any,
    rest_kwargs: Any = None,
    runtime_identity: Any = "",
    *,
    builtin_dsh: bool = False,
) -> tuple[str, str, str]:
    """统一计算 TaskAgentScope 的 ``(fp, init_cfg_digest, new_source)``。

    - ``fp``：已缓存实例复用判断（含历史 custom codex/dsh ``config=None`` 空指纹兼容规则）；
    - ``init_cfg_digest``：并发初始化冲突判断的完整配置保护摘要，已做语义等价规范化；
    - DSH 内置工厂：两者都基于 `_resolve_dsh_factory_config` 的真实合并结果投影，
      因此 config 与 overrides 最终有效值相同则身份相同，被覆盖的低优先级值不影响身份；
    - 其他内置后端：稳定非动态 kwargs 参与补充摘要（防止 kwargs 被缓存静默吞掉）；
      第三方后端 kwargs 默认原样透传且不纳入身份（扩展边界）。
    """
    target = str(backend or "").strip().lower()
    source = model_source_from_config(effective_config)
    new_source = source.value

    if target == "dsh" and builtin_dsh:
        from .backends.dsh import _resolve_dsh_factory_config

        kw = dict(rest_kwargs or {})
        settings_obj = kw.pop("settings_obj", None)
        ui_handler = kw.get("user_input_handler")
        factory_overrides = {
            k: v for k, v in kw.items()
            if k != "user_input_handler" and k not in ("logger", "logger_")
        }
        merged = _resolve_dsh_factory_config(
            config=effective_config,
            settings_obj=settings_obj,
            user_input_handler=ui_handler,
            overrides=factory_overrides,
        )
        proj = _dsh_runtime_projection(merged, source)
        has_kw_identity = bool(_DSH_PROJECTION_KEYS.intersection(kw)) or settings_obj is not None
        has_identity = isinstance(effective_config, dict) or has_kw_identity
        # cfg_digest（proj_digest）始终代表本请求解析出的最终有效投影摘要；fp 保留历史空串规则。
        proj_digest = canonical_config_digest(proj)
        if source is ModelSource.NATIVE:
            base_fp = scope_native_base_fp(
                target, effective_config, runtime_identity, builtin_dsh=True,
            )
            fp = _digest_text(f"{base_fp}|{proj_digest}") if (base_fp or proj_digest) else ""
        else:
            # custom codex/dsh 的 Scope 复用忽略 runtime_identity（与 1.7.0 一致）；
            # config=None 且无身份参数时 fp="" 保留“不传 config 不顶掉旧实例”的旧规则。
            fp = proj_digest if has_identity else ""
        return fp, proj_digest, new_source

    norm_cfg = normalize_identity_config(effective_config)
    fp_base = runtime_cache_identity(target, norm_cfg, runtime_identity)
    stable_kw: dict[str, Any] = {}
    if target in _BUILTIN_KW_IDENTITY_BACKENDS and isinstance(rest_kwargs, dict):
        stable_kw = {
            k: v for k, v in rest_kwargs.items()
            if k not in _NON_IDENTITY_KWARGS and not callable(v)
        }
    kw_digest = canonical_config_digest(stable_kw) if stable_kw else ""
    fp = _digest_text(f"{fp_base}|{kw_digest}") if kw_digest else fp_base
    cfg_digest = canonical_config_digest(norm_cfg) if isinstance(norm_cfg, dict) else ""
    if kw_digest:
        cfg_digest = _digest_text(f"{cfg_digest}|{kw_digest}")
    return fp, cfg_digest, new_source


def scope_native_base_fp(
    backend: str,
    effective_config: Any,
    runtime_identity: Any = "",
    *,
    builtin_dsh: bool = False,
) -> str:
    """内置 DSH native 的完整原生账号/配置身份维度（内部函数，复用结构化 runtime_cache_identity）。

    包含 native_identity、runtime_identity（含 ResolvedIdentity 结构化合并）、原生 Home、
    model/profile/config/env 摘要等既有维度；不使用字符串 split 合并，也不读取 OAuth 凭据文件。
    """
    target = str(backend or "").strip().lower()
    if target != "dsh" or not builtin_dsh:
        return ""
    return runtime_cache_identity(
        target, normalize_identity_config(effective_config), runtime_identity,
    )


def scope_request_reuses_cached(
    backend: str,
    fp: str,
    cfg_digest: str,
    old_fp: str,
    *,
    cached_effective_digest: str = "",
    new_source: str = "custom",
    cached_base_fp: str = "",
    new_base_fp: str = "",
    effective_config: Any = None,
    rest_kwargs: Any = None,
    runtime_identity: Any = "",
    builtin_dsh: bool = False,
) -> bool:
    """TaskAgentScope 缓存复用的方向性判断（内部函数）。

    - 内置 DSH Native：必须同时满足完整原生账号身份一致（new_base_fp == cached_base_fp）
      与实际有效运行配置一致（cfg_digest == cached_effective_digest），缺一重建（第八轮修复）；
    - 内置 DSH Custom：保留第七轮创建时配置快照机制与未指定配置兼容复用，不重读当前默认配置；
    - 其他后端：保留第六轮通用方向性规则。
    """
    target = str(backend or "").strip().lower()
    if target == "dsh" and builtin_dsh:
        if new_source == "native":
            base_ok = (
                bool(new_base_fp and cached_base_fp)
                and new_base_fp == cached_base_fp
            )
            if not base_ok:
                return False
            if cached_effective_digest and cfg_digest:
                return cfg_digest == cached_effective_digest
            return bool(fp and old_fp and fp == old_fp)
        if not fp:
            return True
        if cached_effective_digest and cfg_digest:
            return cfg_digest == cached_effective_digest
        if old_fp:
            return fp == old_fp
        return False

    if not fp:
        return True
    if old_fp:
        return fp == old_fp
    norm_cfg = normalize_identity_config(effective_config)
    if isinstance(norm_cfg, dict) and norm_cfg:
        return False
    if runtime_identity:
        return False
    if target in _BUILTIN_KW_IDENTITY_BACKENDS and isinstance(rest_kwargs, dict):
        stable_kw = {
            k: v for k, v in rest_kwargs.items()
            if k not in _NON_IDENTITY_KWARGS and not callable(v)
        }
        if stable_kw and canonical_config_digest(stable_kw):
            return False
    return True


def scope_instance_effective_digest(
    backend: str,
    instance: Any,
    fallback_digest: str,
    *,
    builtin_dsh: bool = False,
) -> str:
    """从实际启动成功实例的配置提取创建时有效摘要（内部函数，只返回哈希摘要串）。

    在实例构造与 start() 完成后调用，读取其真实持有配置而非重新解析默认配置，
    保证缓存摘要与运行时实际创建配置严格一致。只返回 16 位摘要，不存任何明文配置。
    """
    target = str(backend or "").strip().lower()
    if target == "dsh" and builtin_dsh:
        cfg = getattr(instance, "_config", None)
        if isinstance(cfg, dict):
            return canonical_config_digest(
                _dsh_runtime_projection(cfg, model_source_from_config(cfg))
            )
    return str(fallback_digest or "")
