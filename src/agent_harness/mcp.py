"""内置 MCP 清单 → codex ``config_overrides`` 的纯翻译层。

零 Django 依赖：主机 ``codex_worker`` 与容器 ``executor_server`` 共用同一份实现，
避免两边键名漂移（容器镜像里的 ``/app/core`` 就是从本目录复制过去的）。

实测依据（2026-11-14，openai-codex 0.147 的 codex.exe + ``mcp get --json``）
--------------------------------------------------------------------------
- ``-c mcp_servers.<id>.command=echo`` / ``.args=["a b","中 文"]`` /
  ``.env_vars=["MCP_P_TOKEN"]`` → stdio transport，数组/中文/空格均正确解析；
- ``-c mcp_servers.<id>.url="https://..."`` → ``streamable_http`` transport；
  ``.bearer_token_env_var="MCP_H_TOKEN"`` 指向环境变量**名**（不写值）；
- ``-c mcp_servers.<id>.enabled=false`` → ``"enabled": false``；
- ⚠️ ``-c mcp_servers={}`` / ``-c mcp_servers.<id>={}`` **不能清空或覆盖**
  继承来的表（配置是 merge 语义，实测 ``mcp get`` 仍返回原配置）。
  因此「只让内置清单生效」只能逐个把宿主未登记的项 ``enabled=false``。

值用 ``json.dumps`` 生成 TOML 字面量：基本字符串 / 数组 / bool / int 的写法
TOML 与 JSON 一致（Windows 反斜杠路径会转义成 ``\\\\``，TOML 基本字符串合法）。

凭据边界
--------
``env_vars`` / ``bearer_token_env_var`` 都只接收环境变量**名**，真实值由
调用方在启动 agent 那一刻经 ``CodexConfig(env=...)`` 注入子进程（见
``codex_backend._env``），不落配置文件、不进 job 包、不进日志。
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

# config dict 里的三个约定键（调用方显式带上才启用 MCP 管控）。
# 不传 mcp_servers = 冒烟/系统默认链路，行为逐字不变（零回归）。
MCP_SERVERS_KEY = "mcp_servers"
MCP_DISABLE_INHERITED_KEY = "mcp_disable_inherited"
MCP_ENV_KEY = "mcp_env"

# ⚠️ 这是**注入层的安全兜底**，不是表单校验。内置 MCP 的标识格式由
# GenMcpServerFormSerializer.validate / 前端表单约束（小写开头、2~64 位）；
# 但宿主 config.toml 里继承来的 MCP 可能是单字符或含大写（例如 GitHub），
# 若在这里套用表单的严格正则，那些项会被漏掉、不会被 enabled=false 关掉
# —— 等于「只让内置生效」的隔离出现缺口。所以这里只要求点路径安全：
# ASCII 字母数字 - _，不含 "." / 空格 / 引号，长度 1~64。
_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


def toml_value(value: Any) -> str:
    """把 Python 值转成 codex ``-c key=value`` 能解析的 TOML 字面量。"""
    return json.dumps(value, ensure_ascii=False)


def valid_name(name: str) -> bool:
    return bool(_NAME_RE.fullmatch(name or ""))


def inherited_mcp_names() -> set[str]:
    """列出宿主 ``~/.codex/config.toml`` 里 ``[mcp_servers.*]`` 的标识。

    为什么需要：codex 会**隐式继承**宿主全局配置里的 MCP（本机实测有
    ``node_repl`` / ``cua_repl``，前者带浏览器控制能力）。只注入内置清单
    而不禁用它们，等于所有用户仍共用管理员本机的那组 MCP。

    读不到 / 解析失败一律返回空集合：容器镜像里本来就没有这份文件，
    全新部署也不该因为一个可选文件让任务失败。
    """
    home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    path = Path(home) / "config.toml"
    if not path.is_file():
        return set()
    try:
        import tomllib

        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except Exception:  # noqa: BLE001 - 配置损坏不应影响生成主链路
        logger.warning("读取宿主 codex 配置失败，跳过继承 MCP 枚举: %s", path)
        return set()
    table = data.get("mcp_servers") if isinstance(data, dict) else None
    if not isinstance(table, dict):
        return set()
    return {str(key) for key in table if valid_name(str(key))}


def _as_str_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if isinstance(item, (str, int, float))]


# ---- 凭据承载（2026-12-20，v1.3.0）----
# mcp_config 会把每个服务的凭据承载方式整理成可选 ``auth`` 字典：
#   {"location": "header"|"query"|"env",
#    "name": "Authorization" / "X-API-Key" / "access_token" / "ENV_VAR",
#    "prefix": "Bearer ",
#    "env_var": "MCP_USER_AUTH_<NAME>",   # 裸 token 环境变量名
#    "value_env": "DSH_MCP_AUTH_<NAME>"}  # 带前缀的完整值（header）/ token（query/env）
# 不传 auth 时保持旧行为（只认 env_ref → Authorization: Bearer），零回归。
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9-]{1,64}\Z")
_QUERY_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
_ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{1,63}\Z")


def placement_supported(
    backend: str, location: str, *, capabilities: Any = None,
) -> bool:
    """该基座是否支持指定的凭据承载位置。

    codex：header（原生 env_http_headers / bearer_token_env_var）与 stdio env；
           不支持 URL query。
    DSH：header / query / env 全支持。

    B3（1.4）：内置两家行为**逐字不变**。未知 / 扩展后端不再「非 codex 即放行
    query」，而是 fail-closed —— 只有显式传入 ``capabilities`` 且声明支持该
    location 才放行。``capabilities`` 可为 ``HarnessCapabilities`` 或任何带
    ``supports_mcp_carrier`` 方法的对象；不传 = 未知后端一律拒绝。
    """
    loc = str(location or "header").strip().lower()
    if loc not in ("header", "query", "env"):
        return False
    key = str(backend or "").strip().lower()
    if key == "codex":
        return loc in ("header", "env")
    if key == "dsh":
        return True
    # 扩展 / 未知后端：按显式能力声明，未声明即拒绝（fail-closed）。
    check = getattr(capabilities, "supports_mcp_carrier", None)
    if callable(check):
        return bool(check(loc))
    return False


def _normalize_auth(raw: Any) -> dict[str, str] | None:
    """校验并规范化可选的 auth 字典；非法/缺失返回 None。"""
    if not isinstance(raw, dict):
        return None
    location = str(raw.get("location") or "").strip().lower()
    if location not in ("header", "query", "env"):
        return None
    name = str(raw.get("name") or "").strip()
    prefix = raw.get("prefix")
    prefix = "" if prefix is None else str(prefix)
    env_var = str(raw.get("env_var") or "").strip()
    value_env = str(raw.get("value_env") or "").strip()

    if location == "header":
        if not _HEADER_NAME_RE.fullmatch(name):
            return None
        if len(prefix) > 16 or "\n" in prefix or "\r" in prefix:
            return None
        # header 承载：codex 自定义头与 DSH 都读 value_env；缺它就拼不出合法配置
        if not _ENV_NAME_RE.fullmatch(value_env):
            return None
        if env_var and not _ENV_NAME_RE.fullmatch(env_var):
            return None
    elif location == "query":
        if not _QUERY_NAME_RE.fullmatch(name):
            return None
        if not _ENV_NAME_RE.fullmatch(value_env):
            return None
    else:
        if not _ENV_NAME_RE.fullmatch(name):
            return None
        if not value_env:
            value_env = name
        if not _ENV_NAME_RE.fullmatch(value_env):
            return None
        env_var = value_env
    return {
        "location": location,
        "name": name,
        "prefix": prefix,
        "env_var": env_var,
        "value_env": value_env,
    }


def _js_scalar(expr: str) -> str:
    """把 JS 表达式写成 DSH patch 的 ``!!js '...'`` 标量（单引号转义）。"""
    return "!!js '" + expr.replace("'", "''") + "'"


def mcp_overrides(
    servers: Iterable[dict[str, Any]],
    disabled: Iterable[str] = (),
) -> tuple[str, ...]:
    """把内置 MCP 清单翻译成 ``-c`` 覆盖项。

    Args:
        servers: 每项含 name / transport / command / args / url / env_ref。
            完整性不足的条目会被跳过并告警（宁可少挂一个，也不要让 codex
            因为「只有 enabled=true、没有 transport」的配置直接起不来）。
        disabled: 需要显式禁用的宿主继承项；与内置清单同名的会自动排除
            （同名时以内置配置为准，不禁用）。

    Returns:
        tuple[str, ...]: 可直接拼进 ``CodexConfig(config_overrides=...)``。
    """
    out: list[str] = []
    declared: set[str] = set()

    for raw in servers or ():
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not valid_name(name) or name in declared:
            logger.warning("内置 MCP 标识非法或重复，已跳过: %r", name)
            continue

        transport = str(raw.get("transport") or "stdio").strip().lower()
        env_ref = _as_str_list(raw.get("env_ref"))
        raw_auth = raw.get("auth")
        auth = _normalize_auth(raw_auth)
        if raw_auth is not None and auth is None:
            # 显式带了 auth 但不合法：宁可跳过并告警，也不能静默按无鉴权挂载
            logger.warning("内置 MCP %s 凭据配置不合法，已跳过", name)
            continue
        entry: list[str] = []

        if transport == "sse":
            # 旧式 HTTP+SSE（2024-11-05）在 codex 侧不可用：CLI 的 --url 只认
            # streamable_http，实测 -c mcp_servers.x.transport="sse" 被忽略。
            # 必须跳过，不能静默把 /sse 当 /mcp 连（会 405 且极难排查）；
            # 这类端点由 mcp_config 在 DSH 基座下选用。
            logger.warning(
                "内置 MCP %s 是旧式 SSE 端点，codex 基座不支持，已跳过", name
            )
            continue
        if transport == "http":
            # codex 只认 streamable_http（CLI 的 --url 就是它）。
            url = str(raw.get("url") or "").strip()
            if not url:
                logger.warning("内置 MCP %s 缺服务地址，已跳过", name)
                continue
            entry.append(f"mcp_servers.{name}.url={toml_value(url)}")
            if auth and auth["location"] == "header":
                header_name = auth["name"]
                if (
                    header_name.lower() == "authorization"
                    and auth["prefix"] == "Bearer "
                    and auth["env_var"]
                ):
                    # codex 的 bearer_token_env_var 会自己补 "Bearer "
                    entry.append(
                        f"mcp_servers.{name}.bearer_token_env_var="
                        f"{toml_value(auth['env_var'])}"
                    )
                elif auth["value_env"]:
                    # 自定义头名/前缀：env_http_headers 指向存完整头值的环境变量
                    entry.append(
                        f"mcp_servers.{name}.env_http_headers="
                        f"{{{json.dumps(header_name)} = {json.dumps(auth['value_env'])}}}"
                    )
                else:
                    logger.warning(
                        "内置 MCP %s 凭据配置不完整（缺环境变量名），已跳过鉴权头", name
                    )
            elif auth and auth["location"] == "query":
                # codex 配置没有 URL query 凭据机制：跳过并告警，由调用方给用户提示
                logger.warning(
                    "内置 MCP %s 使用 URL query 承载凭据，codex 基座不支持，已跳过", name
                )
                continue
            elif auth and auth["location"] == "env":
                logger.warning(
                    "内置 MCP %s 是 HTTP 端点却配置了 env 承载，已跳过", name
                )
                continue
            elif env_ref:
                # 存量通道：旧版全局/用户凭据只走 Authorization: Bearer
                entry.append(
                    f"mcp_servers.{name}.bearer_token_env_var={toml_value(env_ref[0])}"
                )
                if len(env_ref) > 1:
                    logger.warning(
                        "内置 MCP %s 声明了多个凭据变量，codex 只取第一个 %s",
                        name, env_ref[0],
                    )
        else:
            if auth and auth["location"] != "env":
                logger.warning(
                    "内置 MCP %s 是 stdio 端点却配置了 %s 承载，已跳过",
                    name, auth["location"],
                )
                continue
            command = str(raw.get("command") or "").strip()
            if not command:
                logger.warning("内置 MCP %s 缺启动命令，已跳过", name)
                continue
            entry.append(f"mcp_servers.{name}.command={toml_value(command)}")
            entry.append(
                f"mcp_servers.{name}.args={toml_value(_as_str_list(raw.get('args')))}"
            )
            env_names: list[str] = []
            if auth and auth["location"] == "env":
                env_names = [auth["value_env"]]
            elif env_ref:
                env_names = env_ref
            if env_names:
                entry.append(f"mcp_servers.{name}.env_vars={toml_value(env_names)}")

        declared.add(name)
        out.append(f"mcp_servers.{name}.enabled=true")
        out.extend(entry)

    for name in sorted({str(n).strip() for n in (disabled or ())} - declared):
        if valid_name(name):
            out.append(f"mcp_servers.{name}.enabled=false")

    return tuple(out)


def mcp_audit(servers: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    """只含标识与传输方式的审计摘要（绝不带 command / url / env_ref）。"""
    return [
        {
            "name": str(s.get("name") or ""),
            "transport": str(s.get("transport") or "stdio"),
        }
        for s in (servers or ())
        if isinstance(s, dict) and valid_name(str(s.get("name") or ""))
    ]


# ---------------------------------------------------------------------------
# DSH 基座：--patch insert 覆盖层
# ---------------------------------------------------------------------------
# 实测（2026-11-14，dsh 0.2.1rc2）：
#   `dsh --profile headless --patch mcp.yml --dump-config` 里，
#       - insert:
#           - id: mcp-<name>
#             name: '@deepseek-ai/dsh-mcp-client'
#             config: { serverName, transport, command, args, env, url, headers }
#   会真的出现在 composed profile tree 中。
# ⚠️ 直接写 `- id: mcp-xxx`（不带 insert）会被拒：
#    "patch: entry \"mcp-xxx\" not found" —— patch 只能覆盖已有 id，
#    新增条目必须走 insert。这是上一轮误判「DSH 不支持 MCP」的直接原因。
# ⚠️ `!!js process.env.X` 是 dsh 的表达式标量，运行时才求值；真实凭据经
#    `DeepSeekHarnessConfig(env=...)` 注入子进程环境，patch 文件里只有变量名。

_DSH_ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{1,63}\Z")


def dsh_auth_env_name(server_name: str) -> str:
    """http/sse MCP 的 Authorization 派生变量名（值由业务层拼好 ``Bearer ``）。

    codex 的 ``bearer_token_env_var`` 会自己加 Bearer 前缀，dsh 的
    ``headers.Authorization`` 拿到什么就发什么 —— 为了让管理员在 .env 里
    只填裸 token，这里由 ``mcp_config`` 派生一个带前缀的变量供 patch 引用。
    """
    safe = re.sub(r"[^A-Z0-9_]", "_", str(server_name).upper())
    # 截到 64：render_dsh_mcp_patch 用 [A-Z][A-Z0-9_]{1,63} 过滤 env_ref，
    # 服务标识最长 64 字符，不截断会让长名字的鉴权头被静默丢掉。
    return ("DSH_MCP_AUTH_" + safe)[:64]


def render_dsh_mcp_patch(servers: Iterable[dict[str, Any]]) -> str:
    """把内置 MCP 清单渲染成 dsh 的 ``- insert:`` patch 文本。

    Returns:
        str: YAML 文本；没有有效条目时返回空串（调用方据此跳过生成 patch 文件，
            避免写出一个 ``- insert:`` 后为空、会被 dsh 拒绝的文件）。
    """
    entries: list[str] = []
    for raw in servers or ():
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not valid_name(name):
            logger.warning("DSH 内置 MCP 标识非法，已跳过: %r", name)
            continue
        transport = str(raw.get("transport") or "stdio").strip().lower()
        raw_auth = raw.get("auth")
        auth = _normalize_auth(raw_auth)
        if raw_auth is not None and auth is None:
            logger.warning("DSH 内置 MCP %s 凭据配置不合法，已跳过", name)
            continue
        env_ref = [
            str(v).strip() for v in _as_str_list(raw.get("env_ref"))
            if _DSH_ENV_NAME_RE.fullmatch(str(v).strip())
        ]

        block = [
            f"    - id: mcp-{name}",
            "      name: '@deepseek-ai/dsh-mcp-client'",
            "      config:",
            f"        serverName: {toml_value(name)}",
        ]
        if transport in ("http", "sse"):
            url = str(raw.get("url") or "").strip()
            if not url:
                logger.warning("DSH 内置 MCP %s 缺服务地址，已跳过", name)
                continue
            # DSH 的 @deepseek-ai/dsh-mcp-client 原生支持 sse（--dump-config
            # 实测 sse / http / streamable-http / stdio 四种都被接受）；
            # 旧版把 sse 也写成 streamable-http，等于浪费了原生能力。
            dsh_transport = "streamable-http" if transport == "http" else "sse"
            if auth and auth["location"] == "query":
                # 实测 dsh patch 支持 !!js 表达式标量：运行时拼 URL（token 不进 patch 文件）
                sep = "&" if "?" in url else "?"
                expr = (
                    json.dumps(url + sep + auth["name"] + "=")
                    + f" + encodeURIComponent(process.env.{auth['value_env']})"
                )
                block += [
                    f"        transport: {dsh_transport}",
                    f"        url: {_js_scalar(expr)}",
                ]
            elif auth and auth["location"] == "header":
                block += [
                    f"        transport: {dsh_transport}",
                    f"        url: {toml_value(url)}",
                    "        headers:",
                    f"          {auth['name']}: !!js process.env.{auth['value_env']}",
                ]
            else:
                if auth and auth["location"] == "env":
                    logger.warning(
                        "DSH 内置 MCP %s 是远端端点却配置了 env 承载，已跳过",
                        name,
                    )
                    continue
                block += [
                    f"        transport: {dsh_transport}",
                    f"        url: {toml_value(url)}",
                ]
                if env_ref:
                    block += [
                        "        headers:",
                        "          Authorization: !!js process.env."
                        + dsh_auth_env_name(name),
                    ]
                    if len(env_ref) > 1:
                        logger.warning(
                            "DSH 内置 MCP %s 声明了多个凭据变量，只取第一个 %s",
                            name, env_ref[0],
                        )
        else:
            if auth and auth["location"] != "env":
                logger.warning(
                    "DSH 内置 MCP %s 是 stdio 端点却配置了 %s 承载，已跳过",
                    name, auth["location"],
                )
                continue
            command = str(raw.get("command") or "").strip()
            if not command:
                logger.warning("DSH 内置 MCP %s 缺启动命令，已跳过", name)
                continue
            block += [
                "        transport: stdio",
                f"        command: {toml_value(command)}",
                f"        args: {toml_value(_as_str_list(raw.get('args')))}",
            ]
            env_names = env_ref
            if auth and auth["location"] == "env" and auth["value_env"] not in env_names:
                env_names = [auth["value_env"], *env_names]
            if env_names:
                block.append("        env:")
                block += [
                    f"          {var}: !!js process.env.{var}" for var in env_names
                ]
        entries.extend(block)

    if not entries:
        return ""
    return "\n".join(["- insert:", *entries]) + "\n"
