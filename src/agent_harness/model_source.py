"""模型来源（ModelSource）—— 模型连接配置与认证由谁提供（1.8.0）。

与 backend / transport / model 的区别
-------------------------------------------------------------------
- ``backend``：使用哪个 Agent 基座（codex / dsh / acp / llm / 第三方）；
- ``transport``：通过什么方式调用基座（sdk / acp）；
- ``model_source``：模型连接配置与认证由谁提供；
- ``model``：具体使用哪个模型。

``custom``（默认）完全继承 1.7.0 的行为：调用方配置 model / provider_id /
protocol / base_url / api_key 等，包内按原逻辑注入。
``native`` 是显式选择：官方 Agent 自己管理模型连接与认证，包内不注入 custom
连接配置，也不自动回退到 custom。

本模块只依赖 stdlib（errors 为同包纯 stdlib 模块），不导入任何 SDK。
"""

from __future__ import annotations

import os
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from .errors import HarnessConfigError, HarnessUnsupportedCapabilityError

__all__ = [
    "DEFAULT_MODEL_SOURCE",
    "ModelSource",
    "consume_framework_kwargs",
    "effective_native_codex_home",
    "effective_native_dsh_home",
    "model_source_from_config",
    "parse_model_source",
    "reserved_native_env_names",
    "resolve_factory_model_source",
    "validate_factory_overrides",
    "validate_model_source",
    "validate_native_conflicts",
]


class ModelSource(str, Enum):
    """模型连接配置与认证来源。默认 custom；native 必须由调用方显式选择。"""

    CUSTOM = "custom"
    NATIVE = "native"


DEFAULT_MODEL_SOURCE = ModelSource.CUSTOM


def parse_model_source(value: Any) -> ModelSource:
    """把枚举 / 字符串 / None 解析为 ModelSource；非法值明确报错。

    None / 空串按默认 custom 处理（等价于未指定）；大小写与首尾空白宽容，
    但只接受 custom / native 两个值，绝不静默降级。
    """
    if value is None:
        return DEFAULT_MODEL_SOURCE
    if isinstance(value, ModelSource):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if not text:
            return DEFAULT_MODEL_SOURCE
        try:
            return ModelSource(text)
        except ValueError:
            pass
    raise HarnessConfigError(
        f"未知的 model_source={value!r}；可选：custom / native（默认 custom）"
    )


_MISSING = object()


def _acp_section(config: Mapping[str, Any]) -> dict[str, Any] | None:
    raw = config.get("acp")
    return dict(raw) if isinstance(raw, dict) else None


def model_source_from_config(config: Any) -> ModelSource:
    """读取配置中的 model_source（顶层优先，兼容 acp.model_source）。

    顶层与 acp 段同时给出且值不同 → 明确报错，避免歧义。旧配置没有该字段时
    返回 custom，保持 1.7.0 的默认行为。
    """
    if not isinstance(config, dict):
        return DEFAULT_MODEL_SOURCE
    top = config.get("model_source", _MISSING)
    section = _acp_section(config)
    nested = section.get("model_source", _MISSING) if section is not None else _MISSING
    if top is _MISSING and nested is _MISSING:
        return DEFAULT_MODEL_SOURCE
    if top is _MISSING:
        return parse_model_source(nested)
    if nested is _MISSING:
        return parse_model_source(top)
    top_source = parse_model_source(top)
    nested_source = parse_model_source(nested)
    if top_source is not nested_source:
        raise HarnessConfigError(
            f"model_source 冲突：顶层={top_source.value!r} 与 acp.model_source="
            f"{nested_source.value!r} 不一致"
        )
    return top_source


#: 这些字段在 native 模式下会改变模型连接 / 认证来源，必须由官方 Agent 自己管理。
_MODEL_CONNECTION_FIELDS = (
    "api_key",
    "base_url",
    "provider_id",
    "provider",
    "model_provider",
    "protocol",
    "model_catalog",
    "model_context_window",
    "model_max_output_tokens",
)

#: native 模式必须由官方 Agent 自己管理的环境变量（按后端/预设区分）。
#: 只拦截这些「保留变量」，不按 KEY/TOKEN/SECRET 等字面粗暴匹配：
#: DOCS_TOKEN / GITHUB_PAT / DATABASE_PASSWORD / SEARCH_SERVICE_API_KEY 等
#: MCP 服务自己的凭据必须继续可用。名称按大写比较，兼容 Windows 大小写不敏感。
_CODEX_RESERVED_ENV = frozenset({
    # 官方 Home / 账号 / 模型路由（openai-codex 0.179.0 CLI 实际读取的变量）
    "CODEX_HOME", "CODEX_USER_API_KEY", "CODEX_API_KEY",
    "CODEX_ACCESS_TOKEN", "CODEX_AUTH", "CODEX_OSS_BASE_URL",
    "CODEX_APP_SERVER_CHATGPT_BASE_URL", "CODEX_REFRESH_TOKEN_URL_OVERRIDE",
    "CODEX_AUTH_API_BASE_URL", "CODEX_AUTHAPI_BASE_URL",
    "CODEX_AGENT_IDENTITY_JWKS_BASE_URL",
    "CODEX_APP_SERVER_LOGIN_CLIENT_ID", "CODEX_APP_SERVER_LOGIN_ISSUER",
    "CODEX_GUARDIAN_DECISIONS_API_KEY",
    "CODEX_URL", "CODEX_OSS_PORT",
    "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORGANIZATION",
    "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "OPENAI_IDENTITY_TOKEN_FILE",
    "OPENAI_IDENTITY_TOKEN_SOURCE", "OPENAI_FEDERATION_RULE_ID",
    "OPENAI_WORKLOAD_IDENTITY_CONTEXT",
    "OPENAI_SPIFFE_AUDIENCE", "OPENAI_SPIFFE_ID",
})
_DSH_RESERVED_ENV = frozenset({
    "DSH_HOME", "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL",
    "DEEPSEEK_SEARCH_BASE_URL", "DEEPSEEK_SEARCH_API_KEY",
    "GEN_ENDPOINT_API_KEY",
})
_RESERVED_ENV_BY_BACKEND: dict[str, frozenset[str]] = {
    "codex": _CODEX_RESERVED_ENV,
    "codex-acp": _CODEX_RESERVED_ENV,
    "dsh": _DSH_RESERVED_ENV,
    "dsh-acp": _DSH_RESERVED_ENV,
}


def reserved_native_env_names(backend: str) -> frozenset[str]:
    """返回该后端在 native 模式下由官方 Agent 管理的环境变量名集合。

    - codex / codex-acp：CODEX_HOME、OPENAI_API_KEY、OPENAI_BASE_URL、
      CODEX_API_KEY / CODEX_ACCESS_TOKEN 等官方 Home / 账号 / 模型路由变量；
    - dsh / dsh-acp：DSH_HOME、DEEPSEEK_API_KEY、DEEPSEEK_BASE_URL、
      DEEPSEEK_SEARCH_* 与包内 GEN_ENDPOINT_API_KEY；
    - 通用 acp：未知第三方 Agent 没有可枚举的保留集合，返回空集（其 acp.env
      属于官方启动配置，正常放行）；LLM 不支持 native。
    """
    return _RESERVED_ENV_BY_BACKEND.get(str(backend or "").strip().lower(), frozenset())


def _present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        return bool(value)
    return True


def _reserved_env_keys(env: Any, reserved: frozenset[str]) -> list[str]:
    if not isinstance(env, dict):
        return []
    if not reserved:
        return []
    found: list[str] = []
    for raw_key in env:
        key = str(raw_key)
        if key.upper() in reserved:
            found.append(key)
    return sorted(found)


def _native_conflict_fields(
    backend: str, config: Mapping[str, Any], *, allow_model: bool,
) -> list[str]:
    """返回 native 模式下显式给出的 custom 模型连接配置字段（不含值）。"""
    found: list[str] = []
    sections: list[tuple[str, Mapping[str, Any]]] = [("", config)]
    section = _acp_section(config)
    if section is not None:
        sections.append(("acp.", section))
    for prefix, section_map in sections:
        for field_name in _MODEL_CONNECTION_FIELDS:
            if _present(section_map.get(field_name)):
                found.append(prefix + field_name)
        if not allow_model and _present(section_map.get("model")):
            found.append(prefix + "model")
    key = str(backend or "").strip().lower()
    reserved = reserved_native_env_names(key)
    if reserved:
        env_maps: list[tuple[str, Any]] = []
        if key == "codex":
            env_maps.append(("mcp_env", config.get("mcp_env")))
        elif key == "dsh":
            env_maps.append(("mcp_env", config.get("mcp_env")))
            env_maps.append(("extra_env", config.get("extra_env")))
        else:  # codex-acp / dsh-acp：只检查 Agent 进程的 acp.env，不碰 MCP server env
            env_map = (
                section.get("env") if section is not None else config.get("env")
            )
            env_maps.append(("acp.env", env_map))
        for label, env in env_maps:
            for name in _reserved_env_keys(env, reserved):
                found.append(f"{label}.{name}")
    # 统一 Home 解析：多个显式来源指向不同目录时也在此（构建前）报错。
    if key in ("codex", "codex-acp"):
        effective_native_codex_home(config)
    elif key in ("dsh", "dsh-acp"):
        effective_native_dsh_home(config)
    # 去重并保持稳定顺序
    return list(dict.fromkeys(found))


def validate_native_conflicts(
    backend: str, config: Any, *, allow_model: bool,
) -> None:
    """native 模式下拒绝显式 custom 模型连接配置（配置校验阶段 fail-closed）。

    只报告字段名，不回显值（值可能含密钥）。
    """
    if not isinstance(config, dict):
        return
    found = _native_conflict_fields(backend, config, allow_model=allow_model)
    if not found:
        return
    raise HarnessConfigError(
        f"model_source=native 时不能显式提供 custom 模型连接配置：{", ".join(found)}。"
        " native 模式由官方 Agent 自己管理模型与认证；请移除这些字段，或显式改用 "
        "model_source=custom。"
    )


def validate_model_source(
    backend: str, config: Any, capabilities: Any = None,
) -> ModelSource:
    """解析并校验 model_source：非法值报错、不支持的后端 fail-closed、native 冲突报错。

    第三方适配器默认 capabilities.supported_model_sources=("custom",)，因此
    不修改代码仍保持 custom 兼容；只有显式声明 native 的后端才允许 native。
    """
    source = model_source_from_config(config)
    if source is not ModelSource.NATIVE:
        return source
    supported_raw = getattr(capabilities, "supported_model_sources", ("custom",))
    supported = tuple(str(getattr(x, "value", x)) for x in (supported_raw or ()))
    if "native" not in supported:
        raise HarnessUnsupportedCapabilityError(
            "model_source",
            f"后端 {backend!r} 不支持 model_source='native'"
            f"（已声明支持：{supported or ('custom',)}）；请改用 custom，或为该后端声明并实现 native。",
            backend=str(backend),
        )
    allow_model = bool(getattr(capabilities, "native_model_override", False))
    validate_native_conflicts(backend, config, allow_model=allow_model)
    return source


def _has_explicit_model_source(config: Any) -> bool:
    """配置中是否显式给出了 model_source（顶层或 acp 段）。"""
    if not isinstance(config, Mapping):
        return False
    if config.get("model_source", _MISSING) is not _MISSING:
        return True
    section = _acp_section(config)
    return section is not None and section.get("model_source", _MISSING) is not _MISSING


def resolve_factory_model_source(
    backend: str,
    config: Any,
    overrides: Any = None,
    capabilities: Any = None,
) -> ModelSource:
    """工厂构建阶段唯一的 model_source 解析口径。

    ``config`` 是 model_source 的正式入口；工厂 ``overrides`` 不得单方面决定或
    覆盖模型来源：

    - 只给出 config：完全等价于 :func:`validate_model_source`；
    - overrides 也给出且语义一致：允许（兼容重复下发）；
    - overrides 给出且与 config 冲突，或 config 未给而 overrides 单方面给出：
      抛 :class:`HarnessConfigError`（只报字段名，不回显值）。
    """
    source = model_source_from_config(config)
    if isinstance(overrides, Mapping) and overrides and _has_explicit_model_source(overrides):
        if not _has_explicit_model_source(config):
            raise HarnessConfigError(
                "model_source 冲突：必须通过 config 指定，不能仅通过工厂参数覆盖"
            )
        override_source = model_source_from_config(overrides)
        if override_source is not source:
            raise HarnessConfigError(
                "model_source 冲突：config 与工厂参数不一致；"
                "请只在一处指定，或保持语义一致"
            )
    if source is not ModelSource.NATIVE:
        return source
    # capabilities=None 表示工厂内部调用（能力已由 build_agent / SessionManager 校验）。
    if capabilities is not None:
        supported_raw = getattr(capabilities, "supported_model_sources", ("custom",))
        supported = tuple(str(getattr(x, "value", x)) for x in (supported_raw or ()))
        if "native" not in supported:
            raise HarnessUnsupportedCapabilityError(
                "model_source",
                f"后端 {backend!r} 不支持 model_source='native'"
                f"（已声明支持：{supported or ('custom',)}）；请改用 custom，或为该后端声明并实现 native。",
                backend=str(backend),
            )
        allow_model = bool(getattr(capabilities, "native_model_override", False))
    else:
        allow_model = True
    validate_native_conflicts(backend, config, allow_model=allow_model)
    return source


def _explicit_home_sources(
    config: Any, *, prefix: str = "", backend: str | None = None,
) -> list[tuple[str, str]]:
    """收集配置中显式给出的 Home 字段（规范化后，不含宿主环境变量）。

    ``backend`` 非空时只收集该后端相关的 Home 字段；None 收集全部显式来源，
    用于工厂 overrides 跨字段冲突检测。
    """
    if not isinstance(config, Mapping):
        return []
    want_codex = backend is None or backend in ("codex", "codex-acp")
    want_dsh = backend is None or backend in ("dsh", "dsh-acp")
    raw_sources: list[tuple[str, Any]] = []
    if want_codex:
        raw_sources.append(("codex_home", config.get("codex_home")))
    if want_dsh:
        raw_sources.append(("dsh_home", config.get("dsh_home")))
        extra = config.get("extra")
        if isinstance(extra, Mapping):
            raw_sources.append(("extra.dsh_home", extra.get("dsh_home")))
    acp = _acp_dict(config)
    if acp is not None:
        if want_codex:
            raw_sources.append(("acp.codex_home", acp.get("codex_home")))
        if want_dsh:
            raw_sources.append(("acp.dsh_home", acp.get("dsh_home")))
    out: list[tuple[str, str]] = []
    for label, raw in raw_sources:
        if _present(raw):
            path = _normalize_home(raw)
            if path:
                out.append((prefix + label, path))
    return out


def validate_factory_overrides(
    backend: str,
    config: Any,
    overrides: Any,
    *,
    allow_model: bool,
) -> None:
    """校验工厂 overrides 不得破坏已确定的 model_source / 认证 / Home。

    - model_source 冲突由 :func:`resolve_factory_model_source` 统一拒绝；
    - native 模式下，overrides 中的模型连接字段与保留环境变量按
      :func:`validate_native_conflicts` 拒绝；
    - config 与 overrides 的多个显式 Home 冲突时拒绝（只报字段名，不回显值）；
    - 同一字段在 config 与 overrides 中重复给出但值不同时拒绝，不再静默覆盖。
    """
    if not isinstance(overrides, Mapping) or not overrides:
        return
    ov = dict(overrides)
    source = model_source_from_config(config)
    if _has_explicit_model_source(ov):
        if model_source_from_config(ov) is not source:
            raise HarnessConfigError(
                "model_source 冲突：config 与工厂参数不一致；"
                "请只在一处指定，或保持语义一致"
            )
    if source is not ModelSource.NATIVE:
        return

    validate_native_conflicts(backend, ov, allow_model=allow_model)
    explicit_cfg = _explicit_home_sources(config)
    explicit_ov = _explicit_home_sources(ov, prefix="overrides.")
    homes = explicit_cfg + explicit_ov
    if homes:
        first_key = os.path.normcase(homes[0][1])
        if any(os.path.normcase(path) != first_key for _label, path in homes[1:]):
            labels = ", ".join(label for label, _path in homes)
            raise HarnessConfigError(
                f"native Home 冲突：{labels} 解析到不同目录；"
                "请只保留一个 Home 来源，或让多个显式来源指向同一路径"
            )
    cfg_map = config if isinstance(config, Mapping) else {}
    for field in ("mcp_env", "extra_env", "mcp_servers"):
        if field in cfg_map and field in ov and ov[field] != cfg_map[field]:
            raise HarnessConfigError(
                f"native 配置冲突：工厂参数 {field} 与 config 不一致；"
                "请只在一处指定，或保持语义一致"
            )


def _normalize_home(raw: Any) -> str:
    """统一 Home 值：str / Path / os.PathLike / 相对路径 / ~ 展开。

    返回绝对路径字符串（保留调用方大小写与分隔符风格）；空值返回空串。
    规范化只用于计算，不写回调用方 config。
    """
    if raw is None:
        return ""
    try:
        if isinstance(raw, os.PathLike):
            text = os.fsdecode(os.fspath(raw))
        else:
            text = str(raw)
    except (TypeError, ValueError):
        text = str(raw)
    text = text.strip()
    if not text:
        return ""
    return os.path.abspath(os.path.expanduser(text))


def _resolve_native_home(
    explicit_sources: list[tuple[str, Any]],
    env_value: Any,
    default: str,
) -> str:
    """按「显式配置 > 宿主官方环境变量 > 官方默认」解析有效 Home。

    - 多个显式来源指向不同目录 → HarnessConfigError（只列字段名，不回显值）；
    - 同一路径（Windows 下按 normcase 忽略大小写/分隔符差异）正常接受；
    - 宿主环境变量属于默认配置发现，不参与显式冲突判定，可被显式 Home 覆盖。
    """
    seen: list[tuple[str, str]] = []
    for label, raw in explicit_sources:
        if not _present(raw):
            continue
        path = _normalize_home(raw)
        if path:
            seen.append((label, path))
    if seen:
        first_key = os.path.normcase(seen[0][1])
        if any(os.path.normcase(path) != first_key for _label, path in seen[1:]):
            labels = ", ".join(label for label, _path in seen)
            raise HarnessConfigError(
                f"native Home 冲突：{labels} 解析到不同目录；请只保留一个 Home 来源，"
                "或让多个显式来源指向同一路径"
            )
        return seen[0][1]
    if _present(env_value):
        path = _normalize_home(env_value)
        if path:
            return path
    return _normalize_home(default)


def _acp_dict(config: Mapping[str, Any]) -> Mapping[str, Any] | None:
    raw = config.get("acp")
    return raw if isinstance(raw, Mapping) else None


def effective_native_codex_home(config: Any = None) -> str:
    """native codex 的有效 CODEX_HOME。

    优先级：config['codex_home'] / acp.codex_home（codex-acp） > 环境 CODEX_HOME
    > ~/.codex。多个显式来源指向不同目录 → HarnessConfigError；宿主环境变量
    属于官方配置发现，可被显式 Home 覆盖（不改 os.environ）。
    """
    explicit: list[tuple[str, Any]] = []
    if isinstance(config, Mapping):
        explicit.append(("codex_home", config.get("codex_home")))
        acp = _acp_dict(config)
        if acp is not None:
            explicit.append(("acp.codex_home", acp.get("codex_home")))
    return _resolve_native_home(
        explicit, os.environ.get("CODEX_HOME"), str(Path.home() / ".codex"),
    )


def effective_native_dsh_home(config: Any = None) -> str:
    """native DSH 的有效 DSH_HOME。

    优先级：config['dsh_home'] / extra.dsh_home / acp.dsh_home（dsh-acp）
    > 环境 DSH_HOME > ~/.dsh。多个显式来源指向不同目录 → HarnessConfigError；
    宿主环境变量可被显式 Home 覆盖。不看 custom 的 GEN_DSH_HOME / cwd/.dsh 默认值。
    """
    explicit: list[tuple[str, Any]] = []
    if isinstance(config, Mapping):
        explicit.append(("dsh_home", config.get("dsh_home")))
        extra = config.get("extra")
        if isinstance(extra, Mapping):
            explicit.append(("extra.dsh_home", extra.get("dsh_home")))
        acp = _acp_dict(config)
        if acp is not None:
            explicit.append(("acp.dsh_home", acp.get("dsh_home")))
    return _resolve_native_home(
        explicit, os.environ.get("DSH_HOME"), str(Path.home() / ".dsh"),
    )


#: 框架拥有的 Home 工厂参数：由公共入口消费并合入有效 config，不透传给 SDK 构造函数。
_FRAMEWORK_HOME_KWARGS = frozenset({"codex_home", "dsh_home"})
_HOME_AWARE_BACKENDS = frozenset({"codex", "dsh", "codex-acp", "dsh-acp", "acp"})


def consume_framework_kwargs(
    backend: str,
    config: Any,
    kwargs: Any = None,
    *,
    capabilities: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """统一消费框架拥有的 config/kwargs 参数，返回 (有效配置, 剩余 kwargs)。

    - ``model_source``：正式入口是 ``config``；校验重复/冲突/非法值后从 kwargs 消费，
      不再透传给不接受该参数的底层 SDK / Runtime 构造函数；
    - Home 工厂参数（``dsh_home`` / ``codex_home``）：合入有效 config，使身份计算、
      缓存复用、SDK 启动与 Session Home 使用同一份有效配置；native 下检测多来源冲突；
      DSH Custom 下非空工厂 ``dsh_home`` 保持 1.7.0 最高优先级（高于 ``extra.dsh_home``）；
    - ``llm`` 明确不支持 Home 参数；未知第三方适配器的 kwargs 原样透传；
    - 不修改调用方原始 config / kwargs 及其嵌套对象。
    """
    key = str(backend or "").strip().lower()
    # 保持 config=None 的原有语义（非 dict 不参与指纹比对），绝不无端变成空 dict。
    cfg = dict(config) if isinstance(config, dict) else config
    kw = dict(kwargs or {})
    source = resolve_factory_model_source(key, cfg, kw, capabilities)
    kw.pop("model_source", None)
    home_kw = {k: kw.pop(k) for k in _FRAMEWORK_HOME_KWARGS if k in kw}
    if home_kw:
        if key == "llm":
            raise HarnessConfigError("llm 后端不支持 Home 参数：dsh_home / codex_home")
        if key in _HOME_AWARE_BACKENDS:
            if source is ModelSource.NATIVE:
                explicit = _explicit_home_sources(cfg) + _explicit_home_sources(
                    home_kw, prefix="工厂参数.",
                )
                if explicit:
                    first_key = os.path.normcase(explicit[0][1])
                    if any(os.path.normcase(path) != first_key for _l, path in explicit[1:]):
                        labels = ", ".join(label for label, _path in explicit)
                        raise HarnessConfigError(
                            f"native Home 冲突：{labels} 解析到不同目录；"
                            "请只保留一个 Home 来源，或让多个显式来源指向同一路径"
                        )
            merged_cfg = dict(cfg) if isinstance(cfg, dict) else {}
            merged_cfg.update(home_kw)
            # 1.8.0 第六轮：恢复 DSH Custom 的 1.7.0 优先级——工厂 dsh_home 最高，
            # 其次 config.extra.dsh_home，再次 config.dsh_home。若只把工厂 Home 放进
            # 顶层 dsh_home，后续 _merge_endpoint_config 会被 extra.dsh_home 反压；
            # 这里从拷贝的 extra 中移除被覆盖项（不修改调用方嵌套 dict），使二次
            # 消费幂等且被覆盖的低优先级 Home 变化不进入最终有效配置。
            if key == "dsh" and source is not ModelSource.NATIVE and _present(home_kw.get("dsh_home")):
                raw_fh = home_kw["dsh_home"]
                merged_cfg["dsh_home"] = (
                    os.fsdecode(os.fspath(raw_fh)) if isinstance(raw_fh, os.PathLike) else raw_fh
                )
                extra_raw = merged_cfg.get("extra")
                if isinstance(extra_raw, dict) and "dsh_home" in extra_raw:
                    new_extra = dict(extra_raw)
                    new_extra.pop("dsh_home", None)
                    merged_cfg["extra"] = new_extra
            cfg = merged_cfg
        else:
            # 第三方适配器：框架不推断其 Home 语义，原样透传。
            kw.update(home_kw)
    return cfg, kw


def has_explicit_native_home(backend: str, config: Any = None) -> bool:
    """该后端是否存在显式 Home 配置（即会覆盖宿主官方环境变量）。"""
    key = (backend or "").strip().lower()
    return bool(_explicit_home_sources(config, prefix="", backend=key))
