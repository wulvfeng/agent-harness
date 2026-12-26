"""codex 基座适配：把 core.codex.CodexAgent 接到 core.agent 契约上。

适配成本近乎为零 —— `CodexAgent` / `CodexSession` 的接口本来就和契约一致：

    契约要求                          CodexAgent 提供
    -----------------------------    ------------------------------------
    agent.start() / close()          同名的 async 方法
    agent.session(thread_id=, cwd=)  同名方法，另支持 sandbox / effort 等
    chat.ask(prompt, timeout=, ...)  同名 async 方法
    chat.thread_id / last_record     同名属性（CallRecord）

所以本模块**不做形状转换**，只负责「按平台约定构造实例」——把原先散在
`apps/biz/genprojects/services.py` 里的沙箱覆盖与构造参数收拢到这里，
让两个基座的构造差异集中在 core.agent 内，业务层看不到。

接入点配置注入（每用户 key）
-------------------------------------------------------------------
`build_codex_agent(config=...)` 接受一个纯 dict（来自业务的 AgentEndpoint 行），
把 model / provider / base_url / api_key 通过 `CodexConfig(config_overrides=,
env=)` 在**运行时**注入到本次启动的 codex 子进程。config=None 时完全走
`~/.codex/config.toml` 的系统默认，向后兼容。

⚠️ 键名**待真 key 验证**：config_overrides 等价于 codex CLI 的 `-c key=value`，
键名沿用 codex config.toml 的规范（model / model_provider / model_providers.<id>.*），
但 codex 侧此前从未用过多 provider，具体键名需要拿一个可用 key 跑一遍确认。
api_key 走 `env`（等价于启动子进程前注入的环境变量）+ `model_providers.<id>.env_key`
指向它 —— 这是 codex 官方的「自定义 provider 用环境变量存 key」的标准做法。

⚠️ 2026-10-14：wire_api 的取值已经用二进制实证校准过（见 _WIRE_API_BY_PROTOCOL
的注释）—— 0.147 起只有 "responses" 合法，"chat" 注入即报错。
"""

from __future__ import annotations

from typing import Any

from ..mcp import (
    MCP_DISABLE_INHERITED_KEY,
    MCP_ENV_KEY,
    MCP_SERVERS_KEY,
    inherited_mcp_names,
    mcp_overrides,
)
from ..codex import CodexAgent

# API 协议 → codex wire_api 的映射。
#
# 为什么本地定义而不是 import 业务层常量：core.agent 是零耦合公共层，
# **不能反向 import apps**（constants 顶层又 import core.agent.base，会成环）。
# 协议→wire_api 本就是 codex 专属概念，事实源放这里；
# apps.biz.genprojects.constants 只保留协议取值/标签/允许基座（不要在那边
# 再写一份映射，改协议时两边一起改并互查）。
#
# ⚠️ 2026-10-14 修正：openai-chat 不再映射为 "chat"。
#    实证依据（openai-codex 0.147.0 的 codex.exe 二进制内错误信息）：
#        `wire_api = "chat"` is no longer supported.
#        How to fix: set `wire_api = "responses"` in your provider config.
#    即该版本起 codex 只讲 Responses wire —— 注入 "chat" 会让**加载自定义
#    供应商时直接配置报错**（任务还没跑就挂）。改为映射到 "responses"：
#    codex 侧两种协议实际都按 responses 发出，差异由上游网关消化；
#    只支持 /chat/completions 的网关请改用 dsh 基座（协议选 openai-chat）。
_WIRE_API_BY_PROTOCOL: dict[str, str] = {
    "openai-chat": "responses",      # 见上：codex 0.147 起 chat wire 已废弃
    "openai-responses": "responses",  # OpenAI Responses API
}

# 让 codex 在**初始化时**就按「无沙箱」模式启动。
#
# 为什么需要（实测结论，2026-09-15）：
#     Windows 上 codex 每次要执行 shell 命令前都会检查沙箱环境，状态不符就尝试
#     重建（创建专用账户 + 防火墙规则 + 12 条 WFP 过滤器），而那**需要管理员权限**
#     → 每次都弹 UAC；失败后标记又被重置，形成死循环（当日 setup required 达 26 次）。
#     带上这个覆盖后连跑多次都不再触发 setup，写文件依旧正常（日志计数 28 → 28）。
#
# 为什么用 config_overrides 而不是环境变量：
#     它等价于 CLI 的 `-c key=value`，只作用于**本 SDK 启动的这个 codex 子进程**，
#     不会写到 ~/.codex/config.toml，因此不影响用户平时在终端里使用 codex。
CODEX_SANDBOX_OVERRIDE = "sandbox_mode=danger-full-access"

# 禁用 codex 内置的 web_search 工具。
#
# 为什么必须显式关（2026-11-09 线上实证）：
#     codex 会把 `{"type": "web_search"}` 写进 responses 请求的 tools 数组。多数
#     上游网关（mimo 及各类中转）不支持这个 server-side tool，直接回：
#         responses_feature_not_supported:
#         tool type 'web_search' is not supported by this gateway phase
#     整轮对话在第一个 turn 就失败，任务直接进 [任务终态·失败]，重试 10 次也一样
#     （每次都在同一个位置炸，跟提示词、技能、模型都没关系）。
#
# 为什么本地一直正常、一部署到服务器就炸：
#     本机 ~/.codex/config.toml 里手工写了 `web_search = "disabled"`，而服务器是
#     全新环境、没有那份全局配置 → codex 走默认值（启用）→ 一跑就报错。
#     这类「只在本机好」的差异最难查，所以把开关写进 override，让它与宿主机无关。
#
# 值用裸词（与 sandbox_mode 同风格，等价于 TOML 的 "disabled"）。
CODEX_WEB_SEARCH_OVERRIDE = "web_search=disabled"

# 用户自定义 api_key 注入用的环境变量名（配合 model_providers.<id>.env_key 指向它）。
# 用一个固定的、不太可能被占用的名字，避免和用户环境里已有的变量撞车。
CODEX_USER_API_KEY_ENV = "CODEX_USER_API_KEY"


def _full_access_sandbox() -> Any:
    """取 Sandbox.full_access（函数内 import，避免模块级拉起 SDK）。"""
    from openai_codex import Sandbox

    return Sandbox.full_access


def _positive_int(raw: Any) -> int | None:
    """数值字段归一成正整数；非法值一律当没填。"""
    if raw in (None, ""):
        return None
    if isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _config_overrides(
    config: dict[str, Any] | None, *, native: bool = False,
) -> tuple[str, ...]:
    """把供应商配置翻译成 codex config_overrides。

    config 为 None 时只保留沙箱覆盖（系统默认路径，如冒烟的假 agent 链路）。
    各字段缺省/空白一律不注入 —— 让 codex 走自己的默认，而不是塞空串。

    2026-10-10 Provider 形态：config 顶层键为
        provider_id（codex 的 model_provider 命名空间）/ protocol（→ wire_api）/
        base_url / api_key / model。protocol → wire_api 的映射见本模块的
        _WIRE_API_BY_PROTOCOL（2026-10-14 起两种协议都映射为 responses：
        codex 0.147 已废弃 chat wire，注入即配置报错）。
    ⚠️ 这里的 model 只是**构建默认**：agent 由任务级 scope 按基座缓存，而模型是
        步骤级解析的 —— 实际模型由调用方在 `session(model=...)` 按会话传入
        （codex 线程级生效，见 core.agent.base.session 的契约说明）。
    ⚠️ 键名待真 key 验证：沿用 codex config.toml 的规范键名，但 codex 侧从未
        用过多 provider，需拿一个可用 key 跑一遍确认。
    """
    # 两个 override 都与供应商无关，所以放在最前面：config=None（系统默认路径）
    # 时也必须带上 —— 否则「冒烟/无接入点」这条分支又会把 web_search 打开。
    overrides = [CODEX_SANDBOX_OVERRIDE, CODEX_WEB_SEARCH_OVERRIDE]
    if not config:
        return tuple(overrides)

    if native:
        # native：只允许用 model=... 选择一个原生 Provider 支持的模型；不注入
        # model_provider / model_providers.* / api_key / base_url / 窗口覆盖，
        # 完全尊重 ~/.codex/config.toml（或 CODEX_HOME）里的原生 provider 配置。
        model = (config.get("model") or "").strip()
        if model:
            overrides.append(f"model={model}")
    else:
        model = (config.get("model") or "").strip()
        provider_id = (config.get("provider_id") or "").strip()
        protocol = (config.get("protocol") or "").strip()
        base_url = (config.get("base_url") or "").strip()
        api_key = (config.get("api_key") or "").strip()

        if model:
            overrides.append(f"model={model}")
        if provider_id:
            overrides.append(f"model_provider={provider_id}")
        if provider_id:
            # ⚠️ name 必填：codex 校验 model_providers.<id> 的 name 非空，缺失/为空
            # 直接 `error loading default config: provider name must not be empty`
            # —— 子进程起不来，表现为 TransportClosedError: Codex process closed stdout。
            # 为什么用 provider_id 而不是 endpoint 显示名：provider_id 受正则约束
            # （^[a-z][a-z0-9-]*$），纯 ASCII 恒安全；中文显示名进子进程参数有编码风险。
            # 超管环境一直没炸是巧合——~/.codex/config.toml 里手工定义过同名 provider
            # （带 name），-c override 与 TOML 合并后补上了；全新 provider_id 就会炸。
            overrides.append(f"model_providers.{provider_id}.name={provider_id}")
        if provider_id and protocol:
            wire_api = _WIRE_API_BY_PROTOCOL.get(protocol)
            if wire_api:
                overrides.append(f"model_providers.{provider_id}.wire_api={wire_api}")
        if provider_id and base_url:
            overrides.append(f"model_providers.{provider_id}.base_url={base_url}")
        if provider_id and api_key:
            overrides.append(f"model_providers.{provider_id}.env_key={CODEX_USER_API_KEY_ENV}")

        # ---- 模型窗口 / 输出上限（2026-12-16）----
        # 平台模型目录里填的 context_window / max_output_tokens 经配置顶层键透传
        # （远端容器模式下模型目录本身不下发）。codex CLI 对目录外的自定义模型
        # 会用内置元数据自报窗口（tokenUsage.model_context_window），导致平台填的
        # 窗口不生效；这里显式覆盖成 config.toml 的规范键，与平台配置保持一致。
        context_window = _positive_int(config.get("model_context_window"))
        if context_window:
            overrides.append(f"model_context_window={context_window}")
        max_output_tokens = _positive_int(config.get("model_max_output_tokens"))
        if max_output_tokens:
            overrides.append(f"model_max_output_tokens={max_output_tokens}")

    # ---- 内置 MCP（2026-11-14）----
    # 只有调用方**显式带上** mcp_servers 键才启用管控：config=None / 冒烟 /
    # 其它没接这套逻辑的调用方行为逐字不变，零回归。
    #
    # 宿主 ~/.codex/config.toml 里的 MCP 会被 codex 隐式继承（本机实测有
    # node_repl / cua_repl）。`-c mcp_servers={}` 不能清空继承表（merge 语义，
    # 实测无效），所以只能把「不在内置清单里」的项逐个 enabled=false。
    if MCP_SERVERS_KEY in config:
        servers = config.get(MCP_SERVERS_KEY) or []
        disabled: set[str] = set()
        if config.get(MCP_DISABLE_INHERITED_KEY):
            disabled = inherited_mcp_names() - {
                str(s.get("name") or "").strip()
                for s in servers
                if isinstance(s, dict)
            }
        overrides.extend(mcp_overrides(servers, disabled))

    return tuple(overrides)


def _env(
    config: dict[str, Any] | None, *, native: bool = False,
) -> dict[str, str] | None:
    """把 api_key 与内置 MCP 凭据装进子进程环境变量。

    - api_key：配合 ``model_providers.<id>.env_key`` 指向它；
    - ``mcp_env``：内置 MCP 的 ``env_vars`` / ``bearer_token_env_var`` 只声明
      **变量名**，真实值在这里于启动 agent 的那一刻才注入（不落盘、不进包）。

    没有任何值时返回 None —— CodexConfig(env=None) 走系统默认。
    """
    if not config:
        return None
    env: dict[str, str] = {}
    mcp_env = config.get(MCP_ENV_KEY)
    if isinstance(mcp_env, dict):
        for name, value in mcp_env.items():
            if isinstance(name, str) and name and isinstance(value, str):
                env[name] = value
    if not native:
        api_key = (config.get("api_key") or "").strip()
        if api_key:
            # 放最后：模型 key 的固定变量名不允许被 MCP 同名变量覆盖
            env[CODEX_USER_API_KEY_ENV] = api_key
    return env or None


def build_codex_agent(
    *,
    logger: Any = None,
    config: dict[str, Any] | None = None,
    user_input_handler: Any = None,
    **overrides: Any,
) -> CodexAgent:
    """构造 codex 基座实例（**未启动**）。

    只构造不启动：启动（含锁、超时与失败回滚）统一由 core.agent 的
    `TaskAgentScope.get()` 负责，保证两个基座的启动路径只有一处实现。

    Args:
        logger: 业务方 logger；None 用 CodexAgent 内置。
        config: 接入点配置（纯 dict）；None = 走 ~/.codex/config.toml 系统默认。
            顶层字段 model / provider / base_url / api_key 走 config_overrides 注入；
            `extra` 里的 `start_timeout` 映射到 CodexAgent 的启动超时参数；
            `extra.reasoning_effort` 是通用思考档位（off/low/medium/high/xhigh，
            默认 low），经 core.agent.effort 映射为 codex 原生值；同时识别存量
            手敲的原生值（none→off、minimal→low、high/xhigh 原样等），非法值回退 low。
            注意 minimal 在通用层无对应档，会归一到 low（避免与「关闭」混淆）。
            （sandbox_mode / approval_mode 暂不开放：沙箱已固定为 danger-full-access，
            审批档位注入需真 key 验证，避免瞎猜。）
        **overrides: 透传给 CodexAgent 的其余参数（优先级最高，供测试/特殊场景）。

    Returns:
        CodexAgent: 已构造、尚未 start 的实例。
    """
    from openai_codex import CodexConfig

    from ..model_source import (
        ModelSource,
        consume_framework_kwargs,
        effective_native_codex_home,
        model_source_from_config,
        validate_native_conflicts,
    )

    # 统一消费框架拥有的 model_source / codex_home 工厂参数，避免透传给 CodexAgent。
    effective_config, rest_overrides = consume_framework_kwargs("codex", config, overrides)
    source = model_source_from_config(effective_config)
    native = source is ModelSource.NATIVE
    if native:
        # 直接调用工厂也做一次冲突校验（build_agent 已校验；这里保证不绕过）。
        validate_native_conflicts("codex", effective_config, allow_model=True)
    env = _env(effective_config, native=native)
    native_home = ""
    if native:
        native_home = effective_native_codex_home(effective_config)
        # 始终把统一解析出的有效 Home 注入本次子进程 env（str / Path / 相对路径
        # 一视同仁）；不写 os.environ，不修改调用方 config。这样身份计算、
        # SessionHome、account() 与实际 SDK 启动看到的目录完全一致。
        env = dict(env or {})
        env["CODEX_HOME"] = native_home
    codex_config = CodexConfig(
        config_overrides=_config_overrides(effective_config, native=native),
        env=env,
    )

    # 思考档位默认 low（2026-11-17）。
    #
    # 为什么改默认值：生成类步骤是「多轮工具往返」的长链，medium 档在每一次
    # 工具调用之间都会额外推理一遍（token_usage.last 是最后一轮快照，而
    # total 是整轮累计 —— 实测 feature_plan 一步 last=6.7万 / total=135万，
    # 约 20 轮）。思考档位越高，这部分被放大的开销越大。low 对结构化规划/
    # 文档类步骤足够，且能显著压低累计 token 与墙钟耗时。
    #
    # 覆盖口径：接入点 extra.reasoning_effort 用通用档位（见 core.agent.effort），
    # 由 normalize_effort 翻译；overrides 优先级最高。非法值回退 low，避免拼错
    # 一个字符串就让整批任务起不来。只在函数内 import：core.agent 是零耦合层。
    from openai_codex.generated.v2_all import ReasoningEffort

    from ..effort import normalize_effort

    # effort 默认 low：配置层存的是通用档位（off/low/medium/high/xhigh），
    # 这里翻译成 codex 原生值。normalize_effort 也认存量手敲的 codex/dsh 原生值，
    # 非法值回退 low —— 它是 str 子类、构造不校验，必须先归一再构造。
    kwargs: dict[str, Any] = {}
    extra = (effective_config or {}).get("extra") or {}
    # extra 可能是非字典（底层函数允许测试/特殊场景直传），统一在 isinstance 块内读取，
    # 块外不碰 .get —— 否则字符串/列表类型的 extra 会在 .get 处抛 AttributeError。
    raw_effort: Any = None
    if isinstance(extra, dict):
        raw = extra.get("start_timeout")
        if raw not in (None, ""):
            try:
                value = float(raw)
                if value > 0:
                    kwargs["start_timeout"] = value
            except (TypeError, ValueError):
                pass
        raw_effort = extra.get("reasoning_effort")
    kwargs["default_effort"] = ReasoningEffort(
        normalize_effort(raw_effort, "codex")
    )
    kwargs.update(rest_overrides)

    agent = CodexAgent(
        config=codex_config,
        default_sandbox=_full_access_sandbox(),
        logger=logger,
        **kwargs,
    )
    agent._model_source = source.value
    if native:
        agent._codex_home = native_home
    # 用户问答（Phase 5）：可选注入，None 时保持 SDK 默认行为（全不询问）。
    # 与 dsh 侧一致地支持两种给法：显式形参优先，其次 config["user_input_handler"]
    # （注册表路径只能传 config，必须支持从 config 读取，否则问答在注册表下不可用）。
    handler = user_input_handler
    if handler is None and isinstance(effective_config, dict):
        handler = effective_config.get("user_input_handler")
    if handler is not None:
        agent._user_input_handler = handler
    return agent


# ---------------------------------------------------------------------------
# 统一沙盒档位 → codex Sandbox（Phase 5，2026-12-01）
# ---------------------------------------------------------------------------
def sandbox_level_to_codex(level: Any) -> Any:
    """把统一 `SandboxLevel` 翻译成 codex SDK 的 `Sandbox`。

    默认（None / 未知）返回 full_access —— **与平台现行默认一致**，
    保证不传 sandbox 时行为逐字不变。

    映射依据（已核对 openai_codex/_sandbox.py）：
        SandboxLevel.READ_ONLY        → Sandbox.read_only
        SandboxLevel.WORKSPACE_WRITE  → Sandbox.workspace_write
        SandboxLevel.FULL_ACCESS      → Sandbox.full_access
    """
    from openai_codex import Sandbox

    if level is None:
        return Sandbox.full_access
    if isinstance(level, Sandbox):
        # 调用方直接给了 SDK 枚举（容器侧 executor_server/agent_codex.py 就是这么传的）。
        # 显式放行，不依赖 value 字符串「碰巧」与统一枚举同名 —— 否则 SDK 一旦
        # 改动枚举值（例如 full_access 改成 danger-full-access）就会静默退化。
        return level
    value = getattr(level, "value", level)
    mapping = {
        "read-only": Sandbox.read_only,
        "workspace-write": Sandbox.workspace_write,
        "full-access": Sandbox.full_access,
    }
    return mapping.get(str(value), Sandbox.full_access)
