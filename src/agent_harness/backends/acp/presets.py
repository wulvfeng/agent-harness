"""ACP 启动预设（阶段 C）—— command/args/env 由可信宿主配置。

安全纪律（plan C）：
- 命令来自预设常量 / 宿主显式配置，**禁止从模型回复或非可信会话消息构造**；
- 自定义 acp 预设默认关闭（需 config['acp']['command'] 显式给出）；
- 环境继承最小化：只透传白名单环境变量 + 显式注入的凭据环境变量名。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Mapping

#: 默认允许继承到 ACP 子进程的环境变量（最小化，避免把宿主全量 env 传给 agent）
_DEFAULT_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH", "SystemRoot", "TEMP", "TMP", "HOME", "USERPROFILE",
    "CODEX_HOME", "DSH_HOME", "LANG", "LC_ALL", "PYTHONIOENCODING",
)
#: native 模式额外继承的官方配置/登录目录变量（不是 API Key，不会扩大凭据暴露面）。
_NATIVE_ENV_ALLOWLIST_EXTRA: tuple[str, ...] = (
    "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "XDG_STATE_HOME", "XDG_CACHE_HOME", "GEMINI_CLI_HOME",
)


@dataclass(frozen=True)
class AcpPreset:
    """一个 ACP 启动预设。"""

    name: str
    command: str
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    # 该预设是否由宿主显式启用（custom 需显式 command）
    requires_explicit: bool = False


def _dsh_preset(
    dsh_home: str = "",
    command: str = "dsh",
    args: tuple[str, ...] = ("--profile", "acp"),
) -> AcpPreset:
    """DSH 的 ACP profile：dsh --profile acp（版本由运行时二进制自带）。

    实测（2026-12-21）：dsh 的 Python runtime 要求显式 ``DSH_HOME``，不会用
    ``~/.dsh``；未设置会以 exit 2 拒绝启动。故 dsh-acp 预设要求调用方在
    config['acp']['dsh_home'] 显式提供 home 目录，由 runtime 注入子进程环境。
    ``config['acp']['dsh_command']`` 可显式指定 dsh 可执行文件路径（例如
    Windows 下 Scripts 目录不在 PATH 时）；``dsh_acp_args`` 可覆盖默认参数
    （测试/特殊启动方式用）。
    """
    env = {"DSH_HOME": dsh_home} if dsh_home else {}
    return AcpPreset(
        name="dsh-acp", command=command, args=tuple(args), env=env,
    )


def _codex_preset(command: str = "codex-acp", args: tuple[str, ...] = ()) -> AcpPreset:
    """Codex 的 ACP 适配器（@agentclientprotocol/codex-acp，非原生）。

    缺失时由调用方提示安装；``codex_acp_args`` 可指定适配器参数（例如
    Windows 下用 ``node <dist/index.js>`` 方式启动时显式传 args）。
    """
    return AcpPreset(name="codex-acp", command=command, args=args)


def custom_preset(config: Mapping[str, Any] | None) -> AcpPreset:
    """自定义 acp：命令必须来自可信宿主配置，缺省拒绝（默认关闭）。"""
    cfg = dict(config or {})
    raw = cfg.get("acp") if isinstance(cfg.get("acp"), dict) else cfg
    command = str(raw.get("command") or "").strip()
    if not command:
        raise ValueError(
            "自定义 ACP 预设未配置 command：请由可信宿主显式提供 "
            "config['acp']['command']，禁止从模型回复构造命令"
        )
    args = tuple(str(a) for a in (raw.get("args") or ()))
    env = {str(k): str(v) for k, v in (raw.get("env") or {}).items()}
    return AcpPreset(
        name="acp", command=command, args=args, env=env, requires_explicit=True,
    )


def resolve_preset(backend: str, config: Mapping[str, Any] | None = None) -> AcpPreset:
    """按规范注册名解析启动预设。"""
    key = (backend or "").strip().lower()
    if key == "dsh-acp":
        cfg = dict(config or {})
        raw = cfg.get("acp") if isinstance(cfg.get("acp"), dict) else cfg
        raw_args = raw.get("dsh_acp_args")
        args = (
            tuple(str(a) for a in raw_args)
            if isinstance(raw_args, (list, tuple)) and raw_args
            else ("--profile", "acp")
        )
        return _dsh_preset(
            str(raw.get("dsh_home") or ""),
            str(raw.get("dsh_command") or "dsh").strip() or "dsh",
            args,
        )
    if key == "codex-acp":
        cfg = dict(config or {})
        raw = cfg.get("acp") if isinstance(cfg.get("acp"), dict) else cfg
        cmd = str(raw.get("codex_acp_command") or "codex-acp").strip() or "codex-acp"
        args = tuple(str(a) for a in (raw.get("codex_acp_args") or ()))
        return _codex_preset(cmd, args)
    if key == "acp":
        return custom_preset(config)
    raise ValueError(f"未知的 ACP 预设 backend={backend!r}")


def child_env(
    extra: Mapping[str, str] | None = None,
    *,
    allowlist: tuple[str, ...] | None = None,
) -> dict[str, str]:
    """构造最小子进程环境：白名单继承 + 显式注入。

    ``allowlist=None`` = 用默认白名单；传空元组 = 只保留显式注入项（最严）。
    """
    names = _DEFAULT_ENV_ALLOWLIST if allowlist is None else allowlist
    env = {k: os.environ[k] for k in names if k in os.environ}
    for k, v in (extra or {}).items():
        env[str(k)] = str(v)
    return env


def resolve_launch_env(
    backend: str,
    config: Mapping[str, Any] | None = None,
    preset: AcpPreset | None = None,
) -> dict[str, str]:
    """解析 ACP 子进程**最终有效环境**（启动与身份计算共用同一份口径，P2-3）。

    - 白名单继承宿主环境（``acp.env_allowlist`` 可收紧/覆盖）；
    - 显式注入 ``acp.env``（凭据等）；
    - 预设注入（如 dsh-acp 的 ``DSH_HOME``）优先于 ``acp.env``。
    """
    from .config import acp_section, env_overrides
    from ...model_source import (
        ModelSource,
        effective_native_codex_home,
        effective_native_dsh_home,
        model_source_from_config,
    )

    active = preset or resolve_preset(backend, config)
    section = acp_section(config)
    raw_allow = section.get("env_allowlist")
    native = model_source_from_config(config) is ModelSource.NATIVE
    if raw_allow is not None:
        allowlist: tuple[str, ...] | None = tuple(str(x) for x in raw_allow)
    elif native:
        # custom 的默认白名单逐字不变；native 额外继承官方 Agent 常用的配置/
        # 登录目录变量（GitHub CLI / Gemini CLI 等），仍不继承 API Key。
        allowlist = _DEFAULT_ENV_ALLOWLIST + _NATIVE_ENV_ALLOWLIST_EXTRA
    else:
        allowlist = None
    injected = {**env_overrides(config), **dict(active.env)}
    env = child_env(injected, allowlist=allowlist)
    if native:
        key = str(backend or "").strip().lower()
        if key == "dsh-acp":
            # dsh --profile acp 必须显式 DSH_HOME；用统一解析结果（冲突会报错），
            # 未配置时默认官方 ~/.dsh。实际启动 env 与身份计算同一口径。
            env["DSH_HOME"] = effective_native_dsh_home(config)
        elif key == "codex-acp":
            # codex-acp 原生 Home 支持 config.codex_home / acp.codex_home /
            # 环境 CODEX_HOME；统一解析后注入子进程，保证身份与启动一致。
            env["CODEX_HOME"] = effective_native_codex_home(config)
    return env
