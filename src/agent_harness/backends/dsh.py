"""dsh 基座适配：把**同步阻塞**的 deepseek-harness SDK 桥接到 async 契约上。

官方包与来源
-------------------------------------------------------------------
    pip 包名   deepseek-harness-sdk（模块名 deepseek_harness）  ← 唯一正确来源
    pip 包名   deepseek-harness-runtime-bin                    ← 平台原生 wheel，含 dsh 可执行文件
    ⚠️ 绝不要把 PyPI 上的 `deepseek-harness` 加进来 —— 那是第三方个人包，
       与官方同名不同物，且会顶替 `deepseek_harness` 模块名（依赖混淆）。

本模块**不 import** 仓库根目录的 `dsh_sdk_runner.py`
-------------------------------------------------------------------
那份脚本属于另一个项目：它的配置回退链最后一步是 `import conf.env`（本仓库没有
这个模块），在本项目里会静默 ImportError 并回落到**写死的默认 API Key** ——
这是个真实隐患。本模块改为直接读 Django settings / 环境变量，不复用那条链。
另外 `dsh_sdk_runner.py` 是针对旧版 SDK（含 `stream()`）写的，而 0.1.5rc1 的
流式是通过 `on_notification` 回调实现、没有 `stream()` 方法，接口已经不同。

必须处理的坑（都在实测中确认过，不是推测）
-------------------------------------------------------------------
坑 1｜`cwd` 与 `model` 都是**运行时级**的，不是会话级
    SDK 只在 `client.initialize(cwd=...)` 时设定工作目录、在构造 config 时设定
    模型，`Session.run()` 的载荷里两者都没有。而平台的 workspace 是按**步骤**切
    的（`step_workspace_dir(task, step_key)`）→ 同一任务的相邻两步 cwd 就不同；
    模型也是步骤级解析的（任务级 → 步骤级 → 供应商默认）。
    不处理会导致产物写错目录、模型静默用错。故本适配器按 **(cwd, model)** 维护
    一个**运行时池**：同 cwd 不同模型各占一个子进程。
    （顺带：cwd 运行时级也正是「技能靠 cwd 向上找 .agents/skills」能生效的前提。）

坑 2｜`Session.run()` 的等待循环**不受 `request_timeout_seconds` 约束**
    README 说「普通轮次默认无上限，设 request_timeout_seconds 即可」——
    但读源码可知：该参数只作用于 `session/prompt` 这个 JSON-RPC 的**回执**，
    真正等整轮跑完的是 `while True: subscription.next()`（client.py:169-181），
    **它没有任何超时**。所以只设 request_timeout_seconds 是不够的。
    本适配器在 async 侧用 `asyncio.wait_for` 做真正的上限；超时后必须
    强制关闭运行时（见坑 3），否则线程永远挂着。

坑 3｜`asyncio.to_thread` 里的阻塞调用**无法被取消**
    `wait_for` 超时只会取消等待方，**工作线程照旧在跑**、且仍占着子进程。
    好在 `HarnessClient.close()` 第 127 行会显式 `_fail_waiters()`，把所有
    阻塞在 `subscription.next()` 的等待者唤醒并抛 `TransportClosedError`。
    所以超时路径 = 「关掉运行时 → 线程被解开 → 回收」。这也是为什么超时
    必须由本层接管，而不能只依赖 SDK 参数。

坑 4｜`provider` 不是枚举，而是「已声明路由」的注册表（2026-10-14 实测）
    运行时的 `initialize` 会校验 provider：
        hasAdapterFor(p) = llm.listProviders().some(e => e.id === p)
        未命中且 p !== "deepseek-official" → 抛
        `LlmError: no adapter registered for provider "p"`（NO_ADAPTER）
    而自带的 sdk 组合**只注册了 deepseek-official 一条**（pi-ai 适配器虽已挂载，
    但没声明任何路由）。**所以把平台 provider_id 直传给运行时必然炸** ——
    任务会在启动握手阶段就失败落库，看起来像"模型侧出问题"，其实与 key/网络无关。
    本层改为：为每个接入点生成一份 `--patch` 覆盖文件，给 llm-pi-ai 插件
    **声明**一条以 provider_id 命名的路由（wire 由协议决定），从而让
    openai-chat / anthropic 两类协议在 dsh 上都能真正跑通。
    详见 `_render_route_patch`。

坑 5｜技能根是**插件 config**，只能在子进程启动时给定（2026-10-19 读运行时内嵌文档确认）
    `@deepseek-ai/dsh-skill-filesystem` 的 `customSkillDirs` 是插件配置项
    （schema 里 `dshHome`/`agentsHome` 必填，`customSkillDirs` 默认 []），
    插件在装配时读一次，进程起来后改无效 —— 与 codex 的会话期
    `skills/extraRoots/set` 相反。技能根优先级：
        100 `<project>/.dsh/skills`、200 `<project>/.agents/skills`、
        300 `customSkillDirs`、400 `<dshHome>/skills`、500 `<agentsHome>/skills`
    （projectRoot = 最近含 `.git` 的祖先；`includeDefaultRoots` 默认 true，
    所以 customSkillDirs 只能**追加**，不能排除默认根。）
    本层因此：① 把技能根归一成**根**清单（业务层给的是单个技能目录，
    dsh 扫的是 `<root>/<技能名>/SKILL.md`，直接塞技能目录一个都扫不到）；
    ② 写成独立 provider 的 `--patch`（providerName=platform，不动默认条目）；
    ③ 把根清单**并入槽位 key**，换技能集就换进程，避免复用旧配置。
    详见 `_skills_patch_path` / `_render_skills_patch` / `_normalize_skill_roots`。

能力差异（与 codex 基座对照）
-------------------------------------------------------------------
    skills            codex：会话内 `apply_skills()` → `skills/extraRoots/set`
                      （可热改、覆盖式）；dsh：启动期 `customSkillDirs`（坑 5）。
                      两边都由业务层用 `apply_skills(dirs)` 统一调用、同结构返回；
                      dsh 的 visible 只报「本次追加的技能」（visibleScope=injected）。
    结构化输出         codex 支持 output_schema；dsh 不支持 → 本层不实现。
    token 统计         RunResult 无 usage 字段 → 尽力从事件里挖，挖不到记 None。
                      （调用方 `_persist_success` 用 getattr 鸭子类型取值，
                        None 是合法值，不会报错也不会给出误导性的 0。）
    指标对象           `_persist_success` 读 4 个属性：input_tokens /
                      output_tokens / total_tokens / duration_ms。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from ..auth import AuthCheckResult, AuthStatus
from ..errors import HarnessConfigError, HarnessError
from ..events import AgentEvent, iter_agent_events
from ..mcp import (
    MCP_ENV_KEY,
    MCP_SERVERS_KEY,
    render_dsh_mcp_patch,
)
from ..text import (
    shorten_paths as _shorten_paths,
    short_path as _short_path,
    truncate_line as _truncate_line,
)
from ..model_source import (
    ModelSource,
    effective_native_dsh_home,
    model_source_from_config,
    validate_native_conflicts,
)
from .dsh_stream_bridge import (
    DEFAULT_STREAM_COALESCE_MS,
    STREAM_BRIDGE_EVENT_TYPE,
    STREAM_BRIDGE_PLUGIN_NAME,
    install_stream_bridge,
    normalize_stream_mode,
    render_stream_bridge_plugin,
)
from .dsh_stream_state import DshStreamReconciler, merge_delta_chunks

logger = logging.getLogger(__name__)

# 0.5.0：DSH_HOME 级启动串行锁（进程内共享）。
# 为什么从「每 runtime 一把」升级为「每 home 一把」：RuntimePool 会按会话持有
# 多个 DshRuntime，它们共享同一个 DSH_HOME；dsh 启动时会往 $DSH_HOME/profiles/
# 写/维护内容 —— 只有锁住同一个 home 才能避免并发初始化竞态。
# key 带事件循环 id：asyncio.Lock 绑定首次等待的 loop，测试里每个 asyncio.run
# 是独立 loop，不带 loop 会跨 loop 复用报错。
_HOME_START_LOCKS: dict[tuple[str, int], asyncio.Lock] = {}


def _home_start_lock(home: Path) -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    key = (str(home), loop_id)
    lock = _HOME_START_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _HOME_START_LOCKS[key] = lock
    return lock

__all__ = [
    "DshRuntime",
    "DshSession",
    "DshCallRecord",
    "DshError",
    "build_dsh_agent",
    "merge_endpoint_config",
    "BUILTIN_PROVIDER",
    "ENDPOINT_API_KEY_ENV",
]


# ---------------------------------------------------------------------------
# 默认配置（均可被 Django settings 的 GEN_DSH_* 覆盖）
# ---------------------------------------------------------------------------

DEFAULT_PROFILE = "sdk"
DEFAULT_MODEL = "deepseek-v4-flash"

# 运行时自带的**唯一**一条内置路由（profile=sdk 的组合里只有它被注册）。
#
# 它由 `@deepseek-ai/dsh-llm-deepseek` 提供，是**通用 OpenAI 兼容适配器**：
# base_url 可指向任意 OpenAI 兼容网关，model id 原样透传到 wire（不校验、不查目录）。
# 平台没配 provider_id 时回落到它（等价于旧行为）。
BUILTIN_PROVIDER = "deepseek-official"

# 系统默认 provider（= 内置路由；两者必须同一个值，故直接引用）
DEFAULT_PROVIDER = BUILTIN_PROVIDER

# 生成的路由声明里 `apiKeyEnv` 指向的环境变量名（key 由此注入子进程 env，不进配置文件）。
#
# 刻意**不用** `DSH_` / `DEEPSEEK_` 前缀：`DSH_*` 是 dsh 的 bootstrap 保留前缀
# （发现型 .env 一律不得设置），换掉可避免与运行时的启动环境快照互相干扰。
ENDPOINT_API_KEY_ENV = "GEN_ENDPOINT_API_KEY"

# ---- 实时文本增量桥接（实现见 dsh_stream_bridge / dsh_stream_state）----
# dsh 运行时内部有瞬态帧 `agent/assistant-stream`（text-delta 等），但官方
# Python SDK 的 sdk profile 只转发持久 session.event，不转发该帧。启动期通过
# `--patch` 注入纯 JS 插件把 text-delta 帧包装成 `session.event` 通知写到
# stdout；事件类型用平台私有名。常量在此 re-export 以兼容既有引用。
# （STREAM_BRIDGE_PLUGIN_NAME / STREAM_BRIDGE_EVENT_TYPE 来自 dsh_stream_bridge）

# 协议 → pi-ai 路由的 wire api（协议取值的事实源在 apps.biz.genprojects.constants 的
# PROTOCOL_* 常量与 PROTOCOL_ALLOWED_BACKENDS 矩阵；本模块零耦合不能 import apps，
# 故复刻取值并互查 —— smoke_endpoint_probe 会断言两边覆盖同一组协议）。
#
# ⚠️ 为什么要复刻这张表、而不是像以前那样「协议 → 内置 provider 名」：
#     dsh 运行时的 provider **不是**一张固定枚举，而是「已声明路由」的注册表
#     （`llm.listProviders()`）。运行时自带的组合只注册了 deepseek-official 一条，
#     pi-ai 目录里的 anthropic / openai / kimi-coding / moonshotai 等
#     **一条都没注册** —— 直接传这些名字同样会被拒。
#     （2026-10-14 实测：anthropic / openai / kimi-coding / moonshotai / minimax /
#       xai / google / openrouter / doubao 全部报 no adapter registered。）
#     所以正确做法是按**协议决定 wire**、再为接入点**声明**一条路由，见
#     `_render_route_patch` 的说明。
_DSH_API_BY_PROTOCOL: dict[str, str] = {
    "openai-chat": "openai-completions",   # OpenAI Chat Completions（含各类兼容网关）
    "openai-responses": "openai-responses",  # OpenAI Responses API（dsh 原生支持，
    #   2026-10-16 二进制实证：runtime 内含 openai-responses api 标识）
    "anthropic": "anthropic-messages",     # Anthropic Messages（/v1/messages）
}

# 启动握手超时。SDK 自带默认就是 30s，这里显式写出便于排查。
# 注意它**只**保护 initialize 握手，不保护整轮生成（见模块 docstring 坑 2）。
DEFAULT_INITIALIZE_TIMEOUT = 30.0

# 整轮生成的兜底超时（秒）。
#
# 为什么给这么长：渲染类步骤（逐 cut 出图、逐段出视频、混音合成）单步动辄
# 几小时 —— 一集 10 段 × 27 分钟（standard 档）就是 4.5 小时。业务侧对这些
# 步骤填「0 / 空」表示不限时，但**对 dsh 不能真的不限时**：那个等待循环没有
# 内建超时，一旦卡住就只能人工介入（与我们在 codex 侧修掉的 bug 同类）。
# 故这里给一个"实际上碰不到"的上限：12 小时，足够 6 集连跑。
# 真卡死靠用户取消（cancel 标志）收场，不靠这个数字。
DEFAULT_TURN_TIMEOUT = 43200.0

# 关闭运行时的等待上限。SDK 内部对 shutdown 请求 + 进程 wait 各用
# shutdown_timeout_seconds（默认 1.0，共约 3 次）→ 这里给足余量。
DEFAULT_SHUTDOWN_TIMEOUT = 5.0
# 关闭时等待「进行中的启动任务」落地的最长时间（1.1.6）：避免启动线程被外部
# 卡死时把 close() 无限拖住；超时后启动任务仍会在完成时自行回收实例。
DEFAULT_SPAWN_CLOSE_WAIT = 1.0

# 运行时池上限（同时存活的 dsh 子进程数）。
#
# 为什么要池、为什么要限：cwd 与 model 都是运行时级的（坑 1），不同步骤要不同
# cwd、不同步骤还可能配不同模型，于是每个 (cwd, model) 组合一个子进程；
# 而每个子进程是一个几十 MB 的原生可执行文件。
# 不限的话，`--concurrency 3` × 多步骤会迅速堆出一堆常驻进程。
#
# 默认 3（2026-10-19 由 2 上调）：技能根进了槽位 key 之后，**同一任务内技能集
# 不同的步骤会各占一个进程**（见坑 5）。上限 2 时一个 3 步任务就会触发淘汰，
# 每步都要重付一次启动耗时；3 能覆盖常见任务形态且不至于失控。
# 部署侧可用 `GEN_DSH_MAX_RUNTIMES` 覆盖（8C16G 建议 3~4）。
DEFAULT_MAX_RUNTIMES = 3

# 沙箱 / 审批模式：dsh 运行时从环境变量 `DSH_PERMISSION_MODE` 读它，默认
# `workspace-write`（此时 approval policy = `ask`）。
#
# 为什么平台必须改成 danger-full-access（2026-10-14 实测）：
#   平台 worker 是**无人值守**的，`ask` 策略下模型的升级申请只会得到
#   `outcome=unavailable` —— 表现为任务莫名失败且看不出原因：
#     - 交付物目录 `<步骤>/output` 就在工作目录的**父级**，workspace-write 下
#       根本不可写 → 模型只能把产物写进 `<步骤>/workspace/` 里；
#     - 需要跑脚本的步骤（如 PPT 生成要调 Python）会因 pwsh 在
#       workspace-write 下报 `--profile <name> is required` 而失败。
#   与 codex 侧的 `Sandbox.full_access` 口径一致：生成类任务本来就要「能写
#   任意路径、能跑脚本」。运行时见到 danger-full-access 会把审批策略切成
#   `never`（不再需要任何审批）。
DEFAULT_PERMISSION_MODE = "danger-full-access"

# 实时输出：边跑边取事件的轮询间隔（秒）。
# 为什么轮询而不是 `asyncio.wait({queue.get(), run_task})`：后者要反复建/取消
# 取件协程，逻辑绕且容易漏事件；轮询的代价只是最多 50ms 的额外延迟 ——
# 远小于人眼可感，也小于调用方 100ms 的批量节流粒度。
_EVENT_POLL_INTERVAL = 0.05

# 工具摘要（文本类参数，如命令）的最大字符数。
# 为什么要压得很短：一条 pwsh 的 command 常含整段脚本、参数里还塞着绝对路径，
# 原样铺到工作台就是几屏噪音，真正的「进展」反而被淹没。
_TOOL_SUMMARY_MAX_CHARS = 120

# 工具参数的「关键字段」优先级（按顺序取第一个命中的）：
#   先找**目标对象**（文件名/URL）—— 这才是「在动哪个文件」的核心信息；
#   再找**动作文本**（命令/查询/技能名）。
# 取不到就退化成「只列参数键名」，**绝不把整坨 JSON 倒给界面**。
_TOOL_TARGET_KEYS = (
    "file_path", "filePath", "path", "filename", "file", "target", "url", "uri",
)
_TOOL_TEXT_KEYS = (
    "command", "cmd", "script", "query", "pattern", "name", "skill", "prompt",
)

# 注：命令里的「绝对路径压缩」规则在 `core/text.py`（与 codex 侧共用同一份实现 ——
# 两边各自维护时已经漂移过一次：dsh 压了路径、codex 只截断）。

# 关闭单个槽位时，wait_for 的额外余量（防止 close 本身卡住）
_CLOSE_SLACK = 5.0


class DshError(HarnessError):
    """dsh 基座调用失败的基类（继承 HarnessError，兼容既有 except DshError）。"""


class DshTurnError(DshError):
    """一轮 turn 以错误收尾（finish_reason == 'error'）。"""


# ---------------------------------------------------------------------------
# 调用记录（满足调用方的鸭子类型取值）
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class DshCallRecord:
    """一轮调用的指标记录。

    字段名刻意与 codex 侧的 CallRecord **对齐调用方实际读的那 4 个属性**
    （input_tokens / output_tokens / total_tokens / duration_ms），
    其余属性 dsh 拿不到就保持 None —— 而不是填 0（0 会被误读成「真的用了 0」）。
    """

    prompt: str = ""
    status: str = "running"          # running / success / failed / timeout / cancelled
    error: str | None = None
    thread_id: str = ""              # dsh 侧即 session_id
    model: str = ""
    duration_ms: int | None = None

    # 以下四项由 _extract_usage 尽力填充；挖不到就是 None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    # dsh 运行时 usage 不上报窗口，由 DshRuntime 按路由声明口径补进记录
    # （目录 context_window 优先，回落顶层 model_context_window；都没有为 None）。
    model_context_window: int | None = None

    finish_reason: str | None = None
    event_count: int = 0


# ---------------------------------------------------------------------------
# 单个运行时槽位（= 一个 dsh 子进程，绑定一个 cwd）
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Slot:
    """一个 (cwd, model, 技能根) 组合对应一个 dsh 运行时子进程（坑 1 / 坑 5）。"""

    cwd: str
    model: str = ""                  # 本槽位子进程用的模型（空 = 配置默认）
    # 本子进程启动时注入的技能根（**进程级**，起来后改不了 → 必须进槽位 key，
    # 否则「同一 cwd 换了技能集」会复用旧进程，表现为技能悄悄不生效）
    skill_roots: tuple[str, ...] = ()
    # 沙盒/权限档位（进程级 DSH_PERMISSION_MODE，同样必须进槽位 key：
    # 同一 cwd 换沙盒必须换子进程，否则权限改不动）
    permission_mode: str = ""
    harness: Any = None              # DeepSeekHarness | None
    lock: asyncio.Lock | None = None  # 惰性建：Lock 绑事件循环，构造时可能还没有
    inflight: int = 0                # 正在跑的会话数；>0 时不允许被淘汰
    # 配置已过期（1.1.3）：处理器变更时正在跑的槽位不打断，标记 stale；
    # 释放后（inflight 归零）立即关闭，绝不再分配给新会话
    stale: bool = False
    last_used: float = field(default_factory=time.monotonic)


# ---------------------------------------------------------------------------
# 运行时
# ---------------------------------------------------------------------------


class DshRuntime:
    """按 `settings.GEN_AGENT_BACKEND=dsh` 选中的基座运行时。

    与 codex 基座的差别：codex 是「一个进程级实例 + 多个会话」；dsh 因为
    cwd 与 model 都是运行时级参数（坑 1），实际是「**每个 (cwd, model) 组合
    一个实例**」的小池子。对外仍暴露契约要求的 `start() / close() / session()`。
    """

    def __init__(self, config: dict[str, Any], *, logger_: logging.Logger | None = None) -> None:
        self._config = config
        self.log = logger_ or logger
        # 1.8.0：模型来源；native 必须由 build_dsh_agent / 调用方显式设置。
        self._model_source = model_source_from_config(config)
        if self._model_source is ModelSource.NATIVE:
            validate_native_conflicts("dsh", config, allow_model=True)
        self._slots: "OrderedDict[tuple[str, str, tuple[str, ...], str], _Slot]" = OrderedDict()
        self._pool_lock: asyncio.Lock | None = None
        # 启动串行锁：多个运行时共享同一个 DSH_HOME，而 dsh 启动时会往
        # $DSH_HOME/profiles/ 下写/维护东西 → 并发初始化同一个 home 有竞态风险。
        # 启动阶段串行，启动完成后各槽位可真正并行跑。
        # ⚠️ 锁在模块级按 home 共享（见 `_home_start_lock`）—— 0.5.0 起
        #    RuntimePool 会为每个会话各建一个 DshRuntime，实例级锁挡不住
        #    跨 runtime 的并发启动。
        self._skills_warned = False
        # 「路由声明缺地址」的告警去重（按 provider 名）
        self._route_warned: set[str] = set()
        self._closed = False
        # 用户问答回调（可选）。None = 保持原行为：运行时的内置 answerer 兜底，
        # 与 0.2.1rc2 时代逐字一致；给了 handler 才会上报 capabilities.user_input。
        # 回调签名：Callable[[UserQuestionRequest, threading.Event], UserQuestionAnswer | dict]
        # ⚠️ 回调在 SDK 的独立线程里执行（不在 reader 线程），可以安全阻塞。
        self._user_input_handler = config.get("user_input_handler")
        # 已从池中摘除、正在后台关闭的槽位任务（1.1.3；close() 时一并等待）
        self._closing_slots: set[asyncio.Task[Any]] = set()
        # 退役槽位（1.1.5）：已从活跃 `_slots` 摘除但仍被进行中会话占用的
        # 过期槽位。统一登记后 `close()` 才能关闭它们（否则只在释放时关闭，
        # Runtime.close() 之后旧子进程仍然存活）。最后一个会话释放时移出。
        self._retired_slots: list[_Slot] = []
        # 进行中的启动任务（1.1.6）：统一追踪，close() 时会等待/回收其迟到结果，
        # 避免启动与关闭并发时子进程脱离池后仍存活。
        self._spawn_tasks: set[asyncio.Task[Any]] = set()
        # 流式桥接运行状态（1.2.0）：已安装（spawn 时） / 实际收到过增量（日志去重）
        self._stream_bridge_installed = False
        self._stream_bridge_observed = False

    # ---- 契约：start / close -------------------------------------------

    async def start(self) -> None:
        """契约要求的「启动基座」。

        **对 dsh 是一个几乎空的操作**，这是刻意的：
        cwd 要到 `session(cwd=...)` 才知道（坑 1），此时无法预启动任何运行时。
        真正的子进程在首次 `session()` 时按 cwd 惰性拉起。

        代价：每个任务首次用到 dsh 时都要付一次启动耗时（agent 已是任务级
        生命周期，任务结束即关）。这是 cwd 运行时级这一设计带来的固有成本，
        无法规避。

        保留非空实现是为了：① 满足契约；② 提前校验配置与依赖，
        让「装错了包 / dsh_home 不可写」这类问题在任务一开始就暴露，
        而不是跑到一半才炸。
        """
        self._validate_environment()

    async def close(self) -> None:
        """关闭池中所有运行时子进程（幂等）。任务级 scope 结束时调用。

        1.1.5：除活跃槽位外，也关闭已退役但仍在会话占用中的槽位
        （``_retired_slots``），避免 ``close()`` 之后旧子进程继续存活。
        1.1.6：等待进行中的启动任务落地（限时）：启动线程完成后会复查
        ``_closed`` 并立即关闭刚拉起的实例，不会把子进程留在池外。
        """
        self._closed = True
        async with self._pool_lock_ensure():
            slots = list(self._slots.values())
            for slot in self._retired_slots:
                if not any(s is slot for s in slots):
                    slots.append(slot)
            self._slots.clear()
            self._retired_slots.clear()
            starting = list(self._spawn_tasks)
        # 先登记全部清理任务，再等待。外层 close 被取消也不会取消资源回收。
        for slot in slots:
            self._schedule_close(slot)
        if starting:
            configured = self._config.get("spawn_close_wait")
            wait = DEFAULT_SPAWN_CLOSE_WAIT if configured is None else float(configured)
            _, pending = await asyncio.wait(starting, timeout=wait)
            if pending:
                self.log.warning("DSH 仍有 %d 个启动任务，将在完成后回收", len(pending))
        closing = list(self._closing_slots)
        if closing:
            # 每个 _close_harness 已独立限时；wait 不向子任务传播取消。
            await asyncio.wait(closing)
        if slots:
            self.log.info("dsh 运行时池已关闭（%d 个）", len(slots))

    async def set_user_input_handler(self, handler: Any) -> None:
        """动态同步用户输入处理器（1.1.0 / 1.1.2）。

        问答 / 审批能力是 dsh 子进程**启动握手**时的参数（``on_user_question``
        与 ``approvalRequests``），子进程启动时会把回调方法引用绑定进去。
        因此只要处理器身份发生变化（启用 / 关闭 / 换对象），空闲槽位立刻
        摘除并关闭；正在跑的槽位不打断，但标记 ``stale``，释放后立即关闭，
        且不会再被新会话复用（1.1.3）。正常对话里同一 SessionManager 跨轮次
        传的是同一个 Router，本方法早退，不会触发重建。
        """
        old = self._user_input_handler
        if old is handler:
            return
        self._user_input_handler = handler
        idle: list[_Slot] = []
        async with self._pool_lock_ensure():
            for key, slot in list(self._slots.items()):
                if slot.inflight == 0:
                    self._slots.pop(key, None)
                    idle.append(slot)
                else:
                    # 忙槽位留在池中仅用于「释放时识别并关闭」：_acquire 遇到
                    # stale 槽位不会复用，而是另建新槽位（见 _acquire）
                    slot.stale = True
        for slot in idle:
            await self._close_slot(slot)

    def _start_approval_pump(self, harness: Any, ui_handler: Any) -> None:
        """启动 dsh 审批请求泵线程（1.1.0 / 1.1.5）。

        ``approval_requests=True`` 时运行时的 ``approval/request`` 服务端请求
        进入 ``client.next_request()`` 队列，必须在独立线程里持续取走并应答，
        否则运行时会一直等回执（表现为轮次卡死）。没有处理器 / 关闭时运行
        时交付异常 → 线程自然退出。

        ⚠️ 1.1.5：审批请求必须由**进程启动时的处理器**（``ui_handler``）应答，
        不能在每次请求时读全局 ``_user_input_handler``。否则旧进程 A 在处理器
        已切换为新 B 后发出的审批请求会被 B 处理（跨会话/跨用户错误授权）。
        旧进程的失效由 ``stale`` 槽位机制处理：它不再接新会话、释放即关闭；
        启动期处理器已解除绑定（无桥）时 fail-closed 返回 cancelled/rejected。
        """
        client = getattr(harness, "client", None)
        if client is None or not callable(getattr(client, "next_request", None)):
            return
        # 绑定启动期处理器（与 on_user_question 一样是进程级绑定，不随全局切换）
        approver = getattr(ui_handler, "dsh_approval_handler", None)

        def pump() -> None:
            while True:
                try:
                    request = client.next_request()
                except BaseException:  # noqa: BLE001 - 运行关闭（TransportClosedError 等）
                    return
                method = str(getattr(request, "method", "") or "")
                request_id = getattr(request, "id", None)
                try:
                    if method == "approval/request":
                        if callable(approver):
                            payload = getattr(request, "payload", None)
                            result = approver(payload if isinstance(payload, dict) else {})
                        else:
                            result = {"outcome": "rejected"}
                    else:
                        client.respond_error(
                            request_id, code=-32601,
                            message="Unsupported client request",
                        )
                        continue
                    client.respond(request_id, result)
                except Exception:  # noqa: BLE001
                    self.log.warning(
                        "dsh 审批请求处理失败（method=%s）", method, exc_info=True,
                    )
                    try:
                        client.respond_error(
                            request_id, code=-32603,
                            message="approval handler failed",
                        )
                    except Exception:  # noqa: BLE001 - 连接已断
                        pass

        threading.Thread(
            target=pump, name="dsh-approval-pump", daemon=True,
        ).start()

    # ---- 会话状态（P0，包内通用会话抽象用） -----------------------------

    def _effective_home(self) -> str:
        """统一的有效 DSH_HOME：native 走公共解析器，custom 保留旧选择行为。

        ``build_dsh_agent`` 会把解析结果写入 ``config["dsh_home"]``；但直接构造
        ``DshRuntime(config=...)`` 时可能只有 ``extra.dsh_home`` 或仅依赖环境
        ``DSH_HOME``。统一在这里解析，保证 Session Home / 环境校验 / patch 目录 /
        子进程启动参数全部与身份计算使用同一目录。
        """
        if self._model_source is ModelSource.NATIVE:
            return effective_native_dsh_home(self._config)
        return str(self._config.get("dsh_home") or "")

    def _session_home(self) -> Path:
        """dsh 会话状态目录：DSH_HOME（session 元数据 + profiles + patches）。"""
        return Path(self._effective_home() or str(Path.home() / ".dsh"))

    def session_home_exists(self, session_id: str) -> bool:
        """home 里是否已有该 session_id 的持久化记录。"""
        from ..session_home import home_has_session

        return home_has_session(self._session_home(), session_id, ("sessions", "session", "sessions_store"))

    def export_session(self, session_id: str, *, portable: bool = False) -> bytes:
        """导出会话 payload；非 portable 返回空（就地引用）。"""
        if not portable:
            return b""
        if self._model_source is ModelSource.NATIVE:
            # native 复用官方 DSH_HOME：profiles/patches 属于用户配置，可能含
            # 认证/Provider 信息；绝不打包进 SessionState.payload。
            return b""
        from ..session_home import pack_home

        # dsh 的 session 状态可能在 DSH_HOME 根下多个子目录，打包整个 home
        # 但排除 skills（可重新下发）与凭据类文件（不跨机搬运）。
        return pack_home(self._session_home(), ("sessions", "session", "sessions_store", "profiles", "patches"))

    def import_session(self, state: Any) -> None:
        """把 portable payload 解包回 DSH_HOME。"""
        if self._model_source is ModelSource.NATIVE:
            raise HarnessConfigError(
                "dsh native 模式禁止导入会话 payload：避免覆盖官方 DSH_HOME 中的 profiles/patches/凭据"
            )
        from ..session_home import unpack_home

        unpack_home(getattr(state, "payload", b"") or b"", self._session_home())

    async def check_auth(self, *, timeout: float | None = None) -> AuthCheckResult:
        """DSH SDK（含锁定的 0.3.0rc2）没有认证状态查询接口 → 明确 unsupported。

        native 模式依赖 DSH 自己的登录/凭据；本包不读取 .credentials.yaml，
        不伪造 authenticated / unauthenticated。"""
        return AuthCheckResult(
            backend="dsh",
            model_source=self._model_source.value,
            status=AuthStatus.UNSUPPORTED,
            message="DeepSeek Harness SDK 未提供官方认证状态查询接口",
        )

    # ---- 契约：session --------------------------------------------------

    def session(
        self,
        *,
        thread_id: str | None = None,
        cwd: str | None = None,
        model: str | None = None,
        skills: Any = None,
        sandbox: Any = None,
        allow_user_input: bool = False,
        **kwargs: Any,
    ) -> "DshSession":
        """创建（或续接）一个 dsh 会话。

        Args:
            thread_id: dsh 的 session_id。有值 → 续接同一会话（DSH_HOME 里
                持久化了会话状态，同 id 即恢复上下文）；空 → 新建。
                ⚠️ 续接语义上模型沿用会话创建时的；调用方（services 层的
                `_reusable_thread_id`）保证「模型不一致就丢弃旧会话」后再来。
                续接的实现通道（0.2.1rc2 起）：prompt 该 id 报 already exists
                时由 `ask()` 自动改走 `session/resume` 恢复历史再续跑；resume
                被拒绝才降级为新会话重跑（见 ask 内的说明）。
            cwd: 工作目录。**dsh 把它提升为运行时级参数**（坑 1），
                故不同 cwd 会各自拉起一个子进程。
            model: 本会话用的模型。**同为运行时级参数**（坑 1）：不同模型
                各占一个 (cwd, model) 槽位、各自拉起子进程；空 = 配置默认。
            skills: 技能目录清单（业务层给的是**单个技能目录**，这里归一成
                dsh 的 `customSkillDirs` **根**清单）。为什么必须在建会话时给：
                `@deepseek-ai/dsh-skill-filesystem` 的 config 是**进程级**的，
                子进程起来后改不了（与 codex 的会话期 `extraRoots` 相反）。
                技能根因此进了槽位 key —— 技能集不同的步骤会各自拉起进程。
            sandbox: 统一沙盒档位（SandboxLevel 或字符串 read-only /
                workspace-write / full-access）。dsh 映射为 `DSH_PERMISSION_MODE`
                **进程级**参数，因此不同档位各占一个槽位（换档必须换子进程）。
                不传（None）→ 沿用配置默认（平台默认 danger-full-access）。
            **kwargs: 兼容契约的基座特有参数（dsh 不支持的静默丢弃并记 debug）。
        """
        if cwd is None:
            raise DshError("dsh 基座要求显式传 cwd（工作目录是它的运行时级参数）")
        ignored = [k for k in kwargs if kwargs[k] is not None]
        if ignored:
            self.log.debug("dsh 基座忽略以下参数（不支持）: %s", ", ".join(sorted(ignored)))
        return DshSession(
            self,
            thread_id=thread_id or "",
            cwd=cwd,
            model=(model or "").strip(),
            skill_roots=_normalize_skill_roots(skills),
            permission_mode=_sandbox_to_permission_mode(sandbox),
        )

    # ---- 池管理 ---------------------------------------------------------

    def _pool_lock_ensure(self) -> asyncio.Lock:
        if self._pool_lock is None:
            # 判断与赋值之间无 await，单线程事件循环里天然原子
            self._pool_lock = asyncio.Lock()
        return self._pool_lock

    def _start_lock_for_home(self) -> asyncio.Lock:
        """DSH_HOME 级启动锁（跨 runtime 共享，见模块级 `_HOME_START_LOCKS`）。"""
        return _home_start_lock(self._session_home())

    async def _acquire(
        self,
        cwd: str,
        model: str = "",
        skill_roots: tuple[str, ...] = (),
        permission_mode: str = "",
    ) -> _Slot:
        """取（必要时建）(cwd, model, 技能根, 权限档) 组合对应的槽位。

        技能根进 key 的原因（坑 5）：`customSkillDirs` 只能在**启动**时给定，
        同一 cwd 换一组技能必须换一个进程；否则会复用旧进程、技能静默不生效。
        权限档（沙盒）同理：`DSH_PERMISSION_MODE` 是进程级环境变量。
        """
        key: tuple[str, str, tuple[str, ...], str] = (
            str(Path(cwd).resolve()),
            model,
            tuple(skill_roots),
            permission_mode,
        )
        lock = self._pool_lock_ensure()
        async with lock:
            if self._closed:
                # close() 之后**不能再拉起子进程**：任务级 scope 已结束，此时新建
                # 槽位等于在一个"已释放"的运行时上重新 spawn 一个 dsh —— 没有任何人
                # 会再负责回收它（slots 已被清空、scope.close 也只会跑一次），
                # 表现为子进程残留。此前 `_closed` 只在 __init__/close 里写、全文件
                # 无读取点，这个语义等于不存在。
                raise DshError("dsh 运行时已关闭（任务已结束），不能再创建会话")
            slot = self._slots.get(key)
            if slot is not None and slot.stale:
                # 1.1.3：已失效的槽位绝不复用（即使它仍被旧会话占用）。摘除后
                # 另建新槽位；旧槽位进入退役登记，由 _release 在最后一个会话
                # 释放时关闭，或在 Runtime.close() 时统一关闭（1.1.5）。
                self._slots.pop(key, None)
                self._retire_locked(slot)
                slot = None
            if slot is None:
                slot = _Slot(
                    cwd=key[0], model=model, skill_roots=key[2],
                    permission_mode=key[3], lock=asyncio.Lock()
                )
                self._slots[key] = slot
            self._slots.move_to_end(key)
            slot.inflight += 1
            slot.last_used = time.monotonic()
            await self._evict_locked(keep=key)

        try:
            await self._ensure_started(slot)
        except BaseException:
            # 启动失败必须归还占用，否则这个槽位永远不会被淘汰（inflight 泄漏）
            async with self._pool_lock_ensure():
                slot.inflight = max(0, slot.inflight - 1)
                if slot.inflight == 0 and slot.stale:
                    # 启动期间处理器切换（stale）导致失败：清理掉这个未启动的
                    # 过期槽位，避免以 inflight=0 留在活跃池/退役表里
                    for k, current in list(self._slots.items()):
                        if current is slot:
                            self._slots.pop(k, None)
                            break
                    self._retired_slots[:] = [
                        s for s in self._retired_slots if s is not slot
                    ]
            raise
        return slot

    async def _release(self, slot: _Slot) -> None:
        close_after = False
        async with self._pool_lock_ensure():
            slot.inflight = max(0, slot.inflight - 1)
            slot.last_used = time.monotonic()
            if slot.inflight == 0 and slot.stale:
                # 1.1.3：过期槽位的最后一个会话已结束 → 从池中摘除并异步关闭。
                # 按身份摘除（不按 key）：同 key 可能已经建了新槽位。
                for key, current in list(self._slots.items()):
                    if current is slot:
                        self._slots.pop(key, None)
                        break
                self._retired_slots[:] = [
                    s for s in self._retired_slots if s is not slot
                ]
                close_after = True
        if close_after:
            self._schedule_close(slot)

    def _retire_locked(self, slot: _Slot) -> None:
        """登记退役槽位（调用方需持有池锁；按身份去重）。"""
        if not any(s is slot for s in self._retired_slots):
            self._retired_slots.append(slot)

    async def _evict_locked(self, *, keep: "tuple[str, str, tuple[str, ...], str]") -> None:
        """超出池上限时，按 LRU 淘汰**空闲**槽位。

        只淘汰 inflight == 0 的：正在跑的会话不能被抽掉子进程。
        若全都忙，则容忍临时超限（不阻塞新会话）—— 这是刻意的取舍：
        宁可短时多占内存，也不让任务因为「池满」而失败或排队。
        """
        limit = int(self._config.get("max_runtimes") or DEFAULT_MAX_RUNTIMES)
        if len(self._slots) <= limit:
            return
        victim_keys: list[tuple[str, str, tuple[str, ...], str]] = []
        victim_slots: list[_Slot] = []
        for key, slot in list(self._slots.items()):
            if len(self._slots) - len(victim_keys) <= limit:
                break
            if key == keep or slot.inflight > 0:
                continue
            victim_keys.append(key)
            victim_slots.append(slot)
        for key in victim_keys:
            self._slots.pop(key, None)
        if victim_keys:
            self.log.debug("dsh 运行时池淘汰 %d 个空闲槽位", len(victim_keys))
        # 关闭动作放到锁外执行（close 会阻塞），这里只 pop 出池、异步收尾
        for slot in victim_slots:
            self._schedule_close(slot)

    async def _ensure_started(self, slot: _Slot) -> None:
        assert slot.lock is not None, "槽位锁未初始化"
        async with slot.lock:
            if slot.harness is not None:
                return
            if self._closed:
                raise DshError("dsh 运行时已关闭（任务已结束），不能再创建会话")
            if slot.stale:
                raise DshError("dsh 槽位配置已失效（处理器已变更），不能继续启动")
            abandoned = asyncio.Event()
            async with self._pool_lock_ensure():
                if self._closed or slot.stale:
                    raise DshError("dsh 运行时已关闭或槽位已失效")
                task = asyncio.create_task(self._spawn_harness(slot, abandoned))
                self._spawn_tasks.add(task)
                task.add_done_callback(self._spawn_done)
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # 等待者可以立即退出，启动线程仍持有 home 启动权。
                abandoned.set()
                raise
            self.log.info(
                "dsh 运行时已启动: cwd=%s model=%s profile=%s",
                slot.cwd, slot.model or self._config.get("model"), self._config.get("profile"),
            )

    def _spawn_done(self, task: asyncio.Task[Any]) -> None:
        self._spawn_tasks.discard(task)
        if not task.cancelled():
            task.exception()  # 等待方可能已经取消，仍需取走后台异常。

    async def _spawn_harness(self, slot: _Slot, abandoned: asyncio.Event) -> None:
        """由独立任务持有 home 锁，直到实际启动完成或迟到实例被回收。"""
        async with self._start_lock_for_home():
            # 排队时调用方可能已经离开，此时无需再创建进程。
            if abandoned.is_set():
                return
            if self._closed or slot.stale:
                raise DshError("dsh 运行时已关闭或槽位已失效")

            future = asyncio.get_running_loop().run_in_executor(None, self._spawn_blocking, slot)
            try:
                harness = await asyncio.shield(future)
                async with self._pool_lock_ensure():
                    if not (abandoned.is_set() or self._closed or slot.stale):
                        slot.harness = harness
                        return
            except asyncio.CancelledError:
                # asyncio.run 退出时可能直接取消后台任务。线程仍在执行，
                # 保留启动锁，取得未交付的实例并回收后再传播取消。
                try:
                    harness = await asyncio.shield(future)
                except Exception:
                    self.log.debug("取消后 DSH 启动失败", exc_info=True)
                else:
                    await self._close_harness(harness, cwd=slot.cwd)
                raise

            await self._close_harness(harness, cwd=slot.cwd)
            if not abandoned.is_set():
                reason = "运行时已关闭" if self._closed else "槽位配置已失效"
                raise DshError(f"dsh {reason}，已关闭刚启动的实例")

    def _patch_dir(self) -> Path:
        """生成 patch 的目录：custom = DSH_HOME/patches；native = 包自有缓存目录。

        native 复用用户真实 DSH_HOME 时，不能把 stream-bridge / skills / MCP 的
        自动生成文件写进官方 home（避免修改用户已有官方配置），因此改写到
        ``$AGENT_HARNESS_CACHE_DIR 或 ~/.agent-harness`` 下按 home 摘要隔离的目录。
        """
        cfg = self._config
        explicit = cfg.get("patch_dir")
        if explicit:
            return Path(str(explicit))
        if self._model_source is ModelSource.NATIVE:
            cache = os.environ.get("AGENT_HARNESS_CACHE_DIR") or str(
                Path.home() / ".agent-harness"
            )
            home = os.path.normcase(self._effective_home())
            digest = hashlib.sha256(home.encode("utf-8")).hexdigest()[:12]
            return Path(cache) / "dsh-patches" / digest
        return Path(cfg["dsh_home"]) / "patches"

    def _route_patch_path(self, slot: _Slot) -> str | None:
        """为本槽位生成/复用「路由声明」覆盖文件，返回其绝对路径（None = 不需要）。

        为什么是**每个槽位**一份而不是每个 runtime 一份：
            声明里必须列出本槽位实际使用的模型（手声明路由不列模型会被拒：
            `llm-pi-ai: provider "X" resolves no models`），而模型是运行时级参数
            （坑 1）—— 一个 runtime 里的不同槽位模型可能不同，`--patch` 又是
            **进程级**启动参数，所以只能一槽一份。

        为什么写进 DSH_HOME 而不是临时目录：
            覆盖文件是纯声明（不含 key），放 DSH_HOME 下的 patches/ 便于排查；
            文件名按「内容指纹」去重，重启后同一接入点直接复用、不做多余写盘。
            写盘走「临时文件 + os.replace」，避免多个 worker 线程互相看到半截内容。
        """
        cfg = self._config
        if self._model_source is ModelSource.NATIVE:
            # native 不声明 custom 路由，不改写 DSH_HOME 的 patches。
            return None
        provider = str(cfg.get("provider") or "").strip()
        # 内置路由无需声明；显式把 provider 配成 deepseek-official 时也一样
        # （pi-ai 再去认领这个名字会以 DUPLICATE_ADAPTER 失败）。
        if not provider or provider == BUILTIN_PROVIDER:
            return None
        api = str(cfg.get("api") or "").strip()
        if not api:
            return None

        model = (slot.model or str(cfg.get("model") or "")).strip()
        base_url = cfg.get("base_url")
        if not isinstance(base_url, str) or not base_url.strip():
            base_url = None
            # 不拦：目录内的 provider（anthropic / openai / ...）有自己的默认地址，
            # 留空是合法用法；只有目录外的自造名字才会因此报错，值得提前提醒一句。
            # 每个 provider 只提醒一次（子进程按 (cwd, model) 拉起，不节流会刷屏）。
            if provider not in self._route_warned:
                self._route_warned.add(provider)
                self.log.warning(
                    "dsh 路由 %s 未填接入地址：将使用该 provider 的运行时默认地址"
                    "（目录外的自造 provider 会因无地址而失败，请在「我的 Agent 配置」里补上）",
                    provider,
                )
        text = _render_route_patch(
            provider=provider,
            api=api,
            base_url=base_url,
            model=model,
            display_name=cfg.get("provider_name") or provider,
            model_catalog=cfg.get("model_catalog") or [],
            model_context_window=cfg.get("model_context_window"),
            model_max_output_tokens=cfg.get("model_max_output_tokens"),
        )

        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
        try:
            patch_dir = self._patch_dir()
            patch_dir.mkdir(parents=True, exist_ok=True)
            path = patch_dir / f"route-{provider}-{digest}.yml"
            if not path.exists() or path.read_text("utf-8") != text:
                tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
                tmp.write_text(text, "utf-8")
                os.replace(tmp, path)
        except OSError as exc:
            # 写不进就当作没有这份声明，让下面照常启动 —— 失败信息会由运行时
            # 以 NO_ADAPTER 抛出，比在这里抛更贴近事实（也可能 patches 目录不可写
            # 但路由其实早已就绪）。
            self.log.error("写入 dsh 路由声明失败（%s）：%s", patch_dir, exc)
            return None
        return str(path)

    def _skills_patch_path(self, slot: _Slot) -> str | None:
        """为本槽位生成/复用「技能根追加」覆盖文件（None = 本步没有技能）。

        为什么必须做成**启动期**文件（坑 5）：
            `@deepseek-ai/dsh-skill-filesystem` 的 `customSkillDirs` 是**插件
            config**，插件在子进程装配时读取，起来后再改无效（与 codex 的
            `skills/extraRoots/set` 会话期可改相反）。所以技能根进了槽位 key：
            换一组技能就换一个子进程，绝不会复用旧配置。

        为什么**新增一个 provider** 而不是按同 id 覆盖默认条目：
            默认 preset 的 `skill-filesystem` 条目带 `dshHome` / `agentsHome`
            （schema 里必填、无默认值）和 `!!js` 表达式。同 id 覆盖 config 时
            是深合并还是整块替换取决于运行时实现 —— 一旦是替换，就会丢掉这两个
            必填项，插件加载直接失败。改成独立 provider（providerName=platform）
            后默认条目原样保留，两个 provider 各扫自己的根，风险最低。

        只追加不排除：默认根（project / user）仍然生效；本文件只加 rank 300
        的 custom 根。业务层保证传进来的都是「默认发现之外」的根（storage 下），
        因此不会与默认根重合、不会让同一技能出现两次。
        """
        if not slot.skill_roots:
            return None
        cfg = self._config
        text = _render_skills_patch(
            slot.skill_roots,
            dsh_home=self._effective_home() or str(cfg.get("dsh_home") or ""),
            agents_home=str(cfg.get("agents_home") or ""),
        )
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
        try:
            patch_dir = self._patch_dir()
            patch_dir.mkdir(parents=True, exist_ok=True)
            path = patch_dir / f"skills-{digest}.yml"
            if not path.exists() or path.read_text("utf-8") != text:
                tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
                tmp.write_text(text, "utf-8")
                os.replace(tmp, path)
        except OSError as exc:
            self.log.error("写入 dsh 技能根声明失败（%s）：%s", patch_dir, exc)
            return None
        return str(path)

    def _mcp_patch_path(self) -> str | None:
        """为本运行时生成/复用「内置 MCP」insert 覆盖文件（None = 不挂载）。

        为什么不需要进槽位 key（与技能根不同）：MCP 清单是 **DshRuntime 实例级**
        配置 —— TaskAgentScope 每任务新建一个 DshRuntime，config 只在构建时给
        一次，同一实例内所有槽位共享同一份清单，跨任务自然换实例。技能根则是
        **会话级**（session(skills=...) 每步可变），只有它必须进 key。

        patch 文件里只有变量名（``!!js process.env.X``），真实凭据经 env 注入
        子进程 —— 所以 digest 只看文本，凭据轮换不需要改文件名，且落盘内容
        永远不含机密。
        """
        cfg = self._config
        servers = cfg.get(MCP_SERVERS_KEY) or []
        if not servers:
            return None
        text = render_dsh_mcp_patch(servers)
        if not text:
            return None
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
        try:
            patch_dir = self._patch_dir()
            patch_dir.mkdir(parents=True, exist_ok=True)
            path = patch_dir / f"mcp-{digest}.yml"
            if not path.exists() or path.read_text("utf-8") != text:
                tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
                tmp.write_text(text, "utf-8")
                os.replace(tmp, path)
        except OSError as exc:
            self.log.error("写入 dsh MCP 声明失败（%s）：%s", patch_dir, exc)
            return None
        return str(path)

    def _stream_bridge_patch_path(self) -> str | None:
        """按流式模式生成/复用「实时文本增量桥接」启动期 patch（None = 不用/失败）。

        - ``off``：不注入插件，保持旧行为（step 结束整段输出）；
        - ``auto`` / ``bridge``：安装内容寻址的桥接插件并返回 patch 路径。
          ``auto`` 语义上应优先原生增量通道，但当前 dsh SDK 尚无该能力，故等价
          于 ``bridge``；安装失败自动降级为非流式，不阻断对话。

        文件安装（锁/重试/内容寻址）见 :mod:`agent_harness.backends.dsh_stream_bridge`。
        """
        cfg = self._config
        mode = normalize_stream_mode(cfg.get("stream_mode"))
        if mode == "off":
            self._stream_bridge_installed = False
            self.log.info("dsh 流式桥接已禁用（stream_mode=off），按完整消息整段输出")
            return None
        patch_path = install_stream_bridge(
            self._effective_home() or str(cfg.get("dsh_home") or ""), log=self.log,
            patch_dir=self._patch_dir(),
        )
        if patch_path:
            self._stream_bridge_installed = True
            self.log.info(
                "dsh 流式桥接插件已就绪: mode=%s patch=%s", mode, patch_path
            )
            return patch_path
        self._stream_bridge_installed = False
        self.log.warning(
            "dsh 流式桥接不可用（mode=%s）：降级为按完整消息整段输出", mode
        )
        return None

    def _spawn_blocking(self, slot: _Slot) -> Any:
        """同步构造并启动一个 DeepSeekHarness（在 worker 线程里执行）。

        启动包含一次 initialize 握手，受 initialize_timeout_seconds 保护；
        超时由 SDK 自己 close 并抛 TimeoutError（client.py:158-160），
        所以这一步**不会无限等待** —— 与 codex 侧那道补上的超时同效。
        """
        from deepseek_harness import DeepSeekHarness, DeepSeekHarnessConfig

        cfg = self._config
        native = self._model_source is ModelSource.NATIVE
        # native 不生成 custom 路由声明；其余 patch（stream/skills/MCP）照常，
        # 但写进包自有 patch 目录（_patch_dir），不修改官方 DSH_HOME。
        patch_path = None if native else self._route_patch_path(slot)
        # 技能根也是**启动期**参数（坑 5）：没有技能时返回 None，不进 patches
        skills_patch = self._skills_patch_path(slot)
        # 内置 MCP 同样是启动期 insert patch；清单为空时 None，不进 patches
        mcp_patch = self._mcp_patch_path()
        # 实时文本增量桥接（--patch 注入小插件把 assistant-stream 帧转成通知）；
        # 写盘失败返回 None → 降级为旧的整段输出，不阻断对话
        stream_patch = self._stream_bridge_patch_path()
        api_key = None if native else cfg.get("api_key")
        # 子进程环境变量（SDK 会 merge 进 os.environ 后再传给运行时）。
        # ⚠️ `DSH_PERMISSION_MODE` 是 dsh **官方定义**的配置名，必须原样使用 ——
        # 与下面 ENDPOINT_API_KEY_ENV 注释里「自定义变量避开 DSH_ 前缀」不冲突：
        # 那条讲的是别拿自定义名去撞 dsh 的命名空间，这里用的正是它自己的名字。
        # 沙盒档位：槽位显式指定优先（per-session sandbox），否则回落配置默认
        # （平台默认 danger-full-access —— 不传 sandbox 时行为逐字不变）。
        env = {
            "DSH_PERMISSION_MODE": slot.permission_mode
            or cfg.get("permission_mode")
            or DEFAULT_PERMISSION_MODE,
        }
        # 可选 per-runtime 环境注入：容器侧用它给内置路由（deepseek-official）
        # 注入 DEEPSEEK_API_KEY / DEEPSEEK_BASE_URL。声明式路由不需要（key 走
        # 下面 apiKeyEnv 指向的 ENDPOINT_API_KEY_ENV）。
        # ⚠️ 主机侧从不传 extra_env → 默认空，行为逐字不变；只接受 str→str，
        #    避免下发包里的任意 JSON 混进子进程环境。放在 api_key 注入之前，
        #    保证 ENDPOINT_API_KEY_ENV 的优先级不会被覆盖。
        extra_env = cfg.get("extra_env")
        if isinstance(extra_env, dict):
            for name, value in extra_env.items():
                if isinstance(name, str) and isinstance(value, str) and name:
                    env[name] = value
        # 内置 MCP 凭据：patch 里只有 ``!!js process.env.X``，真实值在这里
        # 于运行时启动那一刻注入子进程。放在 api_key 之前，保证固定的
        # ENDPOINT_API_KEY_ENV 不会被同名变量顶掉。
        mcp_env = cfg.get(MCP_ENV_KEY)
        if isinstance(mcp_env, dict):
            for name, value in mcp_env.items():
                if isinstance(name, str) and isinstance(value, str) and name:
                    env[name] = value
        if api_key:
            # key 走声明里 apiKeyEnv 引用的环境变量注入子进程，绝不写进覆盖文件
            env[ENDPOINT_API_KEY_ENV] = api_key

        # 用户问答 / 审批（1.1.0）：处理器存在时才向 SDK 声明能力 ——
        #   - on_user_question：模型调用 ask_user_question 时回调（独立线程执行）；
        #   - approval_requests=True：运行时把 approval/request 发到 next_request()
        #     队列，由下面的审批泵线程应答（需并行线程，否则会卡住轮次）。
        # 没有处理器（无人值守任务）时两项都不出现，行为与历史逐字一致。
        ui_handler = self._user_input_handler
        ui_kwargs: dict[str, Any] = {}
        if ui_handler is not None:
            question_handler = getattr(ui_handler, "dsh_question_handler", ui_handler)
            ui_kwargs["on_user_question"] = question_handler
            ui_kwargs["approval_requests"] = True
        if native:
            dsh_home = self._effective_home()
        else:
            dsh_home = cfg["dsh_home"]
        harness_kwargs: dict[str, Any] = {
            "reasoning_effort": cfg.get("reasoning_effort"),
            "max_tokens": cfg.get("max_tokens"),
            # 工作区：模型写产物的地方（技能也靠它向上查找 .agents/skills）
            "cwd": slot.cwd,
            "profile": cfg.get("profile") or DEFAULT_PROFILE,
            "dsh_home": dsh_home,
            # 显式传 dsh_bin 时才会跳过捆绑运行时；官方的
            # deepseek-harness-runtime-bin 已随 wheel 装好 → 保持 None 用内置的
            "dsh_bin": cfg.get("dsh_bin"),
            # 只保护握手回执；整轮上限由本模块的 wait_for 兜底（坑 2）
            "initialize_timeout_seconds": cfg["initialize_timeout"],
            "request_timeout_seconds": cfg.get("request_timeout"),
            "shutdown_timeout_seconds": cfg["shutdown_timeout"],
            # --patch 层按顺序叠加：流式桥接 + 路由声明 + 技能根追加 + 内置 MCP insert。
            # 各层 id 互不相同（插入条目都是新 id，不覆盖任何已有行），
            # 所以顺序不影响结果；insert 层放最后便于排查 dump-config。
            "patches": tuple(
                p for p in (stream_patch, patch_path, skills_patch, mcp_patch) if p
            ),
            "env": env,
            **ui_kwargs,
        }
        if native:
            # native：provider / api_key / base_url 全部不传 —— 用 SDK 自带默认
            # provider（deepseek-official）与 DSH 自己的认证配置；显式 model 仅作为
            # 原生模型 id 传给 initialize（能力声明 native_model_override=True）。
            model = (slot.model or cfg.get("model") or "").strip()
            if model:
                harness_kwargs["model"] = model
        else:
            harness_kwargs.update(
                provider=cfg["provider"],
                # 模型是运行时级参数（坑 1）：槽位自带（session 传入）；空 = 配置默认
                model=slot.model or cfg["model"],
                # 内置 deepseek-official 路由从环境读 key；声明式路由从 apiKeyEnv 读
                api_key=api_key,
                base_url=cfg.get("base_url"),
            )
        harness_cfg = DeepSeekHarnessConfig(**harness_kwargs)
        if patch_path:
            self.log.info(
                "dsh 路由声明已就绪: provider=%s api=%s model=%s patch=%s",
                cfg["provider"], cfg.get("api"), slot.model or cfg["model"], patch_path,
            )
        harness = DeepSeekHarness(config=harness_cfg)
        harness.start()
        if ui_handler is not None:
            self._start_approval_pump(harness, ui_handler)
        return harness


    def _schedule_close(self, slot: _Slot) -> None:
        """后台关闭已从池中摘除的过期槽位（1.1.3；不阻塞会话释放）。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._close_slot(slot))
        self._closing_slots.add(task)
        task.add_done_callback(self._closing_slots.discard)

    async def _close_harness(self, harness: Any, *, cwd: str = "") -> None:
        """关闭一个 dsh 实例（限时；异常只记日志）。"""
        if harness is None:
            return
        timeout = float(self._config.get("shutdown_timeout") or DEFAULT_SHUTDOWN_TIMEOUT)
        try:
            await asyncio.wait_for(
                asyncio.to_thread(harness.close), timeout=timeout + _CLOSE_SLACK
            )
        except asyncio.TimeoutError:
            # 线程无法取消，只能放弃等待并告警（close 内部还有 terminate/kill 兜底）
            self.log.warning(
                "关闭 dsh 运行时超时（%.1fs），放弃等待 —— 子进程可能残留: cwd=%s",
                timeout + _CLOSE_SLACK,
                cwd,
            )
        except Exception:  # noqa: BLE001
            self.log.exception("关闭 dsh 运行时失败: cwd=%s", cwd)

    async def _close_slot(self, slot: _Slot) -> None:
        harness, slot.harness = slot.harness, None
        if harness is None:
            return
        await self._close_harness(harness, cwd=slot.cwd)

    async def force_reset(self, slot: _Slot, *, reason: str) -> None:
        """强制重置槽位：关掉子进程，从而**解开卡在工作线程里的那一轮**（坑 3）。

        为什么必须这么做：`asyncio.to_thread` 的工作线程无法被取消，超时后它
        仍阻塞在 `subscription.next()` 上。`HarnessClient.close()` 会调用
        `_fail_waiters()`，向所有订阅者投递 TransportClosedError，
        该线程随即被唤醒并结束 —— 这是唯一能把线程真正收回来的手段。
        """
        self.log.warning("dsh 运行时强制重置（%s）: cwd=%s", reason, slot.cwd)
        await self._close_slot(slot)

    def warn_skills_unsupported(self) -> None:
        """`ask(skills=...)` 对 dsh 恒为冗余参数 —— 每次启动只记一条 debug。

        **这不是异常，别当告警看**：
            调用方（`services.execute_step`）传的是 codex 语义的 `SkillInput` 列表
            （`_resolve_skills(step)` 的产物，含 path/name 等），而 dsh 要的是
            **目录**、且只在**进程启动期**（`customSkillDirs`）读一次。两者本来
            就不通用，所以这个参数对 dsh 永远是白传的。
            技能真正生效的通道见 `apply_skills()`：建会话时 `session(skills=...)`
            已经把技能根写进 `--patch`，进入到这里时**早已生效**。

        为什么降到 debug（2026-10-28 实测反馈）：
            它此前是 info，于是每个任务的第一步都会在日志里多出一行读起来像
            "技能没生效"的文本，实际一切正常 —— 反而干扰"这条任务到底有没有问题"
            的判断。排查时把日志调到 debug 仍能看到。

        注意与 `apply_skills` 的区别（很容易被日志带偏）：
            dsh **支持**技能（启动期 `customSkillDirs`，见坑 5），只是
            **不支持在 ask 这一轮里挂技能**。别把这条读成"dsh 不能用技能"。
        """
        if not self._skills_warned:
            self._skills_warned = True
            self.log.debug(
                "dsh 忽略 ask(skills=...)：技能由启动期 customSkillDirs 决定"
                "（传入的是 codex 的 SkillInput，本来就不适用），技能已在 session 阶段注入"
            )

    # ---- 环境校验 -------------------------------------------------------

    def _validate_environment(self) -> None:
        """在 worker 启动阶段就暴露「包没装 / home 不可写」这类问题。"""
        try:
            import deepseek_harness  # noqa: F401
        except ImportError as exc:  # pragma: no cover - 取决于部署环境
            raise DshError(
                "未安装 DeepSeek Harness 官方 SDK。请执行 `uv sync` 或 "
                "`pip install deepseek-harness-sdk`（注意：不是 PyPI 上的 "
                "deepseek-harness，那是第三方同名包）"
            ) from exc

        raw_home = self._effective_home()
        dsh_home = Path(raw_home) if raw_home else Path(self._config["dsh_home"])
        try:
            dsh_home.mkdir(parents=True, exist_ok=True)
        except OSError as exc:  # pragma: no cover
            raise DshError(f"无法创建 DSH_HOME（{dsh_home}）：{exc}") from exc


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------


def _stream_coalesce_ms(cfg: Any) -> int:
    """高频增量合并窗口（毫秒）：0=关闭；默认 30ms，上限 1000ms。"""
    raw = cfg.get("stream_coalesce_ms") if isinstance(cfg, dict) else None
    if raw in (None, ""):
        return DEFAULT_STREAM_COALESCE_MS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_STREAM_COALESCE_MS
    if value <= 0:
        return 0
    return min(value, 1000)


class DshSession:
    """dsh 会话：把同步的 `Session.run()` 包成 async，并补齐超时语义。

    生命周期：
        __aenter__  取到 (cwd, model) 对应的运行时槽位（必要时拉起子进程）
        ask(...)    跑一轮；同一实例可多次 ask（多轮追问）
        __aexit__   只归还槽位占用，**不关运行时**（它是全局共享的池资源）
    """

    def __init__(
        self,
        runtime: DshRuntime,
        *,
        thread_id: str,
        cwd: str,
        model: str = "",
        skill_roots: tuple[str, ...] = (),
        permission_mode: str = "",
    ) -> None:
        self._runtime = runtime
        self.thread_id = thread_id
        self._cwd = cwd
        self._model = model
        # 启动期注入的技能根（dsh 的 customSkillDirs 是插件 config，进程级；坑 5）
        self._skill_roots = tuple(skill_roots)
        self._permission_mode = permission_mode
        self._slot: _Slot | None = None
        self.last_record: DshCallRecord | None = None

    async def __aenter__(self) -> "DshSession":
        # 技能根 / 权限档进槽位 key：同 cwd 换任一项都必须换子进程（进程级参数）
        self._slot = await self._runtime._acquire(
            self._cwd, self._model, self._skill_roots, self._permission_mode
        )
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._slot is not None:
            await self._runtime._release(self._slot)
            self._slot = None

    async def cancel(self, reason: str = "user") -> None:
        """中断当前会话（best-effort，dsh 语义降级）。

        ⚠️ dsh 的 SDK wire **没有 turn 级 cancel**（server/README 明写
        "no per-session close or prompt-cancel"），所以这里无法优雅中断单轮，
        只能**关闭运行时子进程**——它会解开卡在工作线程里的那一轮
        （`HarnessClient.close()` 向订阅者投递 TransportClosedError）。
        同一个 runtime 可能被别的会话共用，这不影响它们（只是各自重建子进程）。

        调用方无需分支：codex 是优雅中断，dsh 是杀进程，接口一致。
        """
        slot = self._slot
        if slot is None:
            return
        await self._runtime.force_reset(slot, reason=f"cancel:{reason}")
        self._slot = None   # 槽位已关，退出时不再归还（避免重复 release）

    async def apply_skills(self, skill_dirs: Any = None) -> dict[str, Any]:
        """报告本会话的技能注入状态（dsh 的技能根只能在**启动时**给定）。

        为什么这里不"执行注入"：
            `@deepseek-ai/dsh-skill-filesystem` 的 `customSkillDirs` 是插件
            config，插件在子进程装配时读取（坑 5）。本适配层在
            `session(skills=...)` 阶段就已把技能根归一好、写成 `--patch`、
            并纳入槽位 key —— 走到这里时**已经生效**，不需要也没法再改。

        语义对齐 codex 侧：业务层拿同一个 dict 结构打日志/判断，两边不用分支。
        差别只在 `visible`：codex 报「该进程当前能看见的全部技能」（含默认发现），
        dsh 只能报「本次通过 customSkillDirs 追加的技能」——默认根里的技能是
        插件内部行为，没有对等 RPC 可查。因此额外给 `visibleScope="injected"`
        说明口径，避免被误读成"整个进程只看见这几个"。

        Args:
            skill_dirs: 本步骤声明的**单个技能目录**清单（与 codex 侧同一份输入）。

        Returns:
            dict: 与本会话启动时的根一致 → supported=True；
            不一致 → supported=False + 可操作的 reason（说明这步的技能没进来）。
        """
        requested = [str(d) for d in (skill_dirs or ()) if str(d or "").strip()]
        want = _normalize_skill_roots(requested)
        if want != self._skill_roots:
            return {
                "supported": False,
                "requested": requested,
                "visible": [],
                "missing": [],
                "duplicates": [],
                "visibleScope": "injected",
                "reason": (
                    "技能根与本会话启动时不一致：dsh 的 customSkillDirs 只能在启动时"
                    "给定，需重建会话。业务层应在 session(skills=...) 传同一份清单"
                ),
            }

        visible: list[str] = []
        for root in self._skill_roots:
            try:
                children = list(Path(root).iterdir())
            except OSError:
                continue
            for child in children:
                try:
                    if (child / "SKILL.md").is_file():
                        visible.append(child.name)
                except OSError:
                    continue
        visible.sort()
        return {
            "supported": True,
            "requested": requested,
            "visible": visible,
            "missing": [],
            "duplicates": [],
            "visibleScope": "injected",
            "reason": "",
        }

    async def ask(
        self,
        prompt: str,
        *,
        timeout: float | None = None,
        skills: Any = None,
        _on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> str:
        """在当前会话上跑一轮，返回模型的最终文本。

        Args:
            prompt: 本轮提示词。
            timeout: 本轮超时（秒）。**传 None 时不会真的不限时** —— 会落到
                配置的 GEN_DSH_TURN_TIMEOUT（默认 5400s）作为兜底。
                原因见模块 docstring 坑 2：SDK 那个等待循环没有内建超时，
                真的不限时等于把 worker 变成「卡住就只能人工介入」。
            skills: 契约透传参数；dsh 不支持，忽略并记一次提示。
            _on_event: **私有**参数，仅供 `stream()` 使用：运行时每产生一条本会话
                的会话事件就同步回调一次。⚠️ 回调在 worker 线程里触发（见
                `_run_blocking`），传入方必须自己做线程安全转发。

        Raises:
            DshError: 基座未就绪、会话被强制重置等。
            DshTurnError: 本轮以 finish_reason='error' 收尾。
            TimeoutError: 超过本轮上限（此时运行时会已被强制重置）。
        """
        if skills:
            self._runtime.warn_skills_unsupported()
        if self._slot is None or self._slot.harness is None:
            raise DshError("dsh 会话未就绪：请先 await session.__aenter__()")

        cfg = self._runtime._config
        default_turn_timeout = cfg.get("turn_timeout")
        effective = (
            float(timeout)
            if timeout is not None and float(timeout) > 0
            else float(default_turn_timeout or DEFAULT_TURN_TIMEOUT)
        )

        # 本会话实际用的模型：session 传入优先，空 = 配置默认（坑 1）
        model_name = self._model or str(cfg.get("model") or DEFAULT_MODEL)
        record = DshCallRecord(
            prompt=prompt,
            thread_id=self.thread_id,
            model=model_name,
            # 运行时 usage 不上报窗口；按路由声明口径补进记录，供 usage 消费方
            # 计算「上下文占用」（与 codex 的 usage.model_context_window 同口径）。
            model_context_window=_resolve_context_window(cfg, model_name),
        )
        self.last_record = record
        t0 = time.perf_counter()

        slot = self._slot
        harness = slot.harness

        # session_id 复用语义（2026-10-25 随 SDK 0.2.1rc2 更新）：
        #   空 id   → SDK 现场生成新会话（首次执行走这条）；
        #   非空 id → runtime 会尝试 create 该 id，而会话**已持久化在 DSH_HOME** 时
        #             create 冲突，报 `session "..." already exists`。
        # SDK 0.2.1rc2 起封装了 session/resume（resume_session）：冲突时先恢复
        # 持久化历史、再续跑同一会话（不丢上下文）；resume 被拒绝（会话不存在 /
        # 不可读 / 已在本进程打开）才降级为「新会话重跑」。降级保留的原因：
        # resume 是**可能失败**的通道，而「保证步骤能跑完」优先于「保住上下文」。
        async def _run_once(sid: str) -> tuple[str, Any]:
            task = asyncio.ensure_future(
                asyncio.to_thread(self._run_blocking, harness, sid, prompt, _on_event)
            )
            try:
                return await asyncio.wait_for(asyncio.shield(task), timeout=effective)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                # 关键（坑 3）：线程取消不掉，先把孤儿任务的异常吞掉再上抛，
                # 否则 asyncio 会打 "exception was never retrieved"。
                _swallow_orphan(task)
                raise

        async def _run_guarded(sid: str) -> tuple[str, Any]:
            """跑一轮，并把**超时 / 取消**统一收口（关运行时回收子进程 + 落账 + 上抛）。

            为什么单独抽一层、而不是把收口写在主路径上：返工 / 重跑时传回旧
            thread_id，create 冲突（already exists）→ **走续接 / 重试分支**是常规
            路径而不是边缘情况。此前收口只覆盖主路径，重试时超时会被
            `except Exception` 吞成 DshError、取消（BaseException）则直接冒泡，
            两条都跳过 force_reset —— 工作线程与子进程不回收，绕过了模块
            docstring「坑 3」的硬约定。首次执行、resume 后续跑、降级重跑
            三条路都必须经过这里。
            """
            try:
                return await _run_once(sid)
            except asyncio.TimeoutError:
                record.status = "timeout"
                record.error = f"dsh 本轮超时（{effective:.0f}s）"
                record.duration_ms = int((time.perf_counter() - t0) * 1000)
                # 必须关掉运行时把它解开并回收子进程（坑 3）
                await self._runtime.force_reset(slot, reason=f"turn timeout {effective:.0f}s")
                raise TimeoutError(record.error)
            except asyncio.CancelledError:
                # 调用方取消（如 worker 被要求停机）：同样要收口，并把取消原样上抛
                record.status = "cancelled"
                record.error = "cancelled during dsh turn"
                record.duration_ms = int((time.perf_counter() - t0) * 1000)
                await self._runtime.force_reset(slot, reason="cancelled")
                raise

        async def _resume_guarded(sid: str) -> None:
            """只做 session/resume 恢复（不发输入），超时 / 取消与 _run_guarded 同一套收口。

            为什么 resume 必须与「续跑本轮」**分开**（2026-10-25 复查修正）：
            捆在一起时，「resume 成功、但本轮中途崩溃」的异常会被误判成
            "resume 失败"而再次降级为新会话 —— 同一次 ask 里提示词被执行两遍，
            第一遍的半成品留在产物目录里与第二遍混写，日志也谎报 resume 失败。
            分开后：resume 阶段的异常只来自 resume 本身，降级判断是准确的；
            resume 成功后本轮失败则按普通失败收口，绝不二次换会话。

            超时同样要 force_reset（坑 3）：to_thread 里的工作线程取消不掉，
            只有关掉客户端才能把它从阻塞中解开 —— 与 _run_guarded 的语义一致。
            超时后**不降级**：force_reset 已杀死本槽位 harness，降级的新会话
            跑在死客户端上必然 TransportClosedError —— 直接按步骤超时上抛，
            让 worker 的重试机制用新槽位重跑才是正路。
            """
            task = asyncio.ensure_future(asyncio.to_thread(harness.resume_session, sid))
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=effective)
            except asyncio.TimeoutError:
                _swallow_orphan(task)
                record.status = "timeout"
                record.error = f"dsh resume 超时（{effective:.0f}s）"
                record.duration_ms = int((time.perf_counter() - t0) * 1000)
                await self._runtime.force_reset(slot, reason=f"resume timeout {effective:.0f}s")
                raise TimeoutError(record.error)
            except asyncio.CancelledError:
                _swallow_orphan(task)
                record.status = "cancelled"
                record.error = "cancelled during dsh resume"
                record.duration_ms = int((time.perf_counter() - t0) * 1000)
                await self._runtime.force_reset(slot, reason="cancelled")
                raise

        session_id = self.thread_id
        try:
            new_sid, result = await _run_guarded(session_id)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            # 超时 / 取消已在 _run_guarded 里收口，原样上抛即可。
            # ⚠️ 这个分支必须排在 `except Exception` 之前：CancelledError 继承
            # BaseException，而 TimeoutError 是 Exception —— 不显式接住的话
            # 前者会绕过收口、后者会被下面的分支误当成"普通失败"。
            raise
        except Exception as exc:
            if session_id and "already exists" in str(exc):
                # 会话已持久化 → 不能重复 create。先 resume 恢复历史（不发输入）；
                # resume 被拒绝（不存在 / 不可读 / 已被占用）才降级为新会话重跑。
                # 0.2.1rc2 实测：0.1.5rc1 留下的 v0 旧会话在迁移时会踩官方打包缺陷
                # （worker.cjs 无法从快照加载，见探针记录），所以降级不是死代码。
                #
                # resume 成功后：同一会话上跑本轮。SDK 的 start_session 只是无 RPC
                # 的构造器，随后 session.run → session/prompt 会命中运行时里**已打开**
                # 的会话记录（getOrCreateSession），不会再 create、不会再冲突。
                try:
                    await _resume_guarded(session_id)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    # resume 超时 / 取消已在 _resume_guarded 内收口（force_reset +
                    # 落账），按步骤超时 / 取消上抛 —— **不降级**：此时 harness 已被
                    # 重置，降级的新会话必死在死客户端上（见 _resume_guarded 的说明）。
                    raise
                except Exception as resume_exc:
                    self._runtime.log.warning(
                        "dsh 会话 %s resume 失败，降级为新会话重跑: %s: %s",
                        session_id, type(resume_exc).__name__, resume_exc,
                    )
                    # 降级路径：新会话重跑（超时 / 取消已在 _run_guarded 内收口；
                    # 普通异常必须落账并包成 DshError —— 与首跑失败同一口径）
                    try:
                        new_sid, result = await _run_guarded("")
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        raise
                    except Exception as retry_exc:
                        record.status = "failed"
                        record.error = f"{type(retry_exc).__name__}: {retry_exc}"
                        record.duration_ms = int((time.perf_counter() - t0) * 1000)
                        self._runtime.log.error("dsh 降级新会话重跑仍失败: %s", record.error)
                        raise DshError(f"dsh 调用失败: {retry_exc}") from retry_exc
                else:
                    # 续跑路径：本轮的任何失败都按普通失败落账上抛 —— 不再二次
                    # 降级，否则同一次 ask 会把提示词跑两遍（见 _resume_guarded）。
                    try:
                        new_sid, result = await _run_guarded(session_id)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        raise
                    except Exception as turn_exc:
                        record.status = "failed"
                        record.error = f"{type(turn_exc).__name__}: {turn_exc}"
                        record.duration_ms = int((time.perf_counter() - t0) * 1000)
                        self._runtime.log.error("dsh 续跑本轮失败: %s", record.error)
                        raise DshError(f"dsh 调用失败: {turn_exc}") from turn_exc
            else:
                record.status = "failed"
                record.error = f"{type(exc).__name__}: {exc}"
                record.duration_ms = int((time.perf_counter() - t0) * 1000)
                self._runtime.log.error("dsh 本轮失败: %s", record.error)
                raise DshError(f"dsh 调用失败: {exc}") from exc

        self.thread_id = new_sid or self.thread_id
        record.thread_id = self.thread_id
        record.duration_ms = int((time.perf_counter() - t0) * 1000)
        record.finish_reason = getattr(result, "finish_reason", None)
        events = getattr(result, "events", None) or []
        record.event_count = len(events)
        _fill_usage(record, events)

        if record.finish_reason == "error":
            record.status = "failed"
            detail = _turn_error_detail(events)
            record.error = f"finish_reason=error: {detail}" if detail else "finish_reason=error"
            raise DshTurnError(
                f"dsh 本轮以 error 收尾：{detail}"
                if detail
                else "dsh 本轮以 error 收尾（运行时未回传错误详情，请查 dsh 侧日志）"
            )
        if record.finish_reason in ("aborted", "interrupted"):
            # 0.2.1rc2 起 turn/end 的 reason.kind 还有这两类「没跑完」的收尾
            # （core/session 的 TurnEndReasonMap；completed/blocked/forked 到不了
            # 本项目的路径）：
            #     aborted     本轮被取消（父会话取消 / hook 中止）；
            #     interrupted 崩溃孤儿回合被 session/resume 修复时的闭合标记。
            # 两者都说明本轮没有正常完成，产物不可信 —— 必须按失败落库，
            # 不能沿用旧口径「非 error/max-tokens 即成功」（那是静默错误）。
            record.status = "failed"
            record.error = f"finish_reason={record.finish_reason}"
            raise DshTurnError(
                f"dsh 本轮未正常完成（finish_reason={record.finish_reason}）"
            )
        if record.finish_reason == "max-tokens":
            self._runtime.log.warning(
                "dsh 本轮因输出上限被截断（finish_reason=max-tokens），产物可能不完整"
            )
        record.status = "success"
        return str(getattr(result, "final_response", "") or "")

    async def stream(
        self,
        prompt: str,
        *,
        timeout: float | None = None,
        skills: Any = None,
        yield_items: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """在当前会话上流式跑一轮：边跑边产出 `delta` / `tool` / `done` 块。

        数据来源（2026-12 实测）：`Session.run(on_notification=...)` 会随
        运行时产生的事件同步回调。正文有两条路径：
        - 启动期注入的桥接插件（`_stream_bridge_patch_path`）把运行时内部的
          `agent/assistant-stream` 文本增量转成 `codeforge/assistant-chunk`
          通知 → 逐片 `{"type": "delta", "text": ...}`（真 token 级流式）；
        - step 结束时落库的 `assistant/message` 作为该 step 正文的最终真相：
          与已流式文本一致则只取 `tool-call` 块生成工具事件；不一致/无增量时
          按对账结果发 `text_replace` 或整段 `delta`（桥接缺失时兼容旧行为）。

        P3：可选合并窗口（`stream_coalesce_ms`，默认 30ms）会合并后续高频小
        delta（首片立即发送；工具 / text_replace / done 前强制刷新）。

        `reasoning`（思考）刻意不透传（量大、噪音多）。

        与 ask() 的差别**只在产出时机**：超时、取消、会话冲突降级、落账全部
        复用 ask()（本方法只是把事件取出来 yield），所以那些语义逐字一致。

        跨线程（关键）：`run()` 跑在 worker 线程（`asyncio.to_thread`，见坑 3），
        `on_notification` 也在那个线程里触发 —— 必须经 `loop.call_soon_threadsafe`
        把事件送回事件循环后再 yield，**不能在回调里直接 yield**。

        Args:
            prompt / timeout / skills: 同 ask()。
            yield_items: 仅为与 codex 的契约对齐而保留（codex 用它控制是否产出
                ThreadItem）；dsh 恒产工具事件，此参数被忽略。
        """
        # skills 的「不支持」提示由 ask 内部统一处理，这里不再重复调用
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        reconciler = DshStreamReconciler(tool_summary=_tool_summary)
        cfg = getattr(self._runtime, "_config", None)
        window = _stream_coalesce_ms(cfg) / 1000.0
        saw_bridge = False

        def _forward(event: dict[str, Any]) -> None:
            # worker 线程 → 事件循环的唯一安全入口
            loop.call_soon_threadsafe(queue.put_nowait, event)

        # 高频增量合并：首个片段立即发送，后续小片段在时间窗口内合并成一个 delta；
        # 工具 / text_replace / done 等非增量块前强制刷新，保证事件时序不乱。
        pending: list[dict[str, Any]] = []
        first_sent = False
        deadline: float | None = None

        def _flush_pending() -> list[dict[str, Any]]:
            nonlocal deadline
            out: list[dict[str, Any]] = []
            if pending:
                out = merge_delta_chunks(pending)
                pending.clear()
            deadline = None
            return out

        async def _emit_event_chunks(event: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
            nonlocal first_sent, deadline
            chunks = reconciler.feed(event)
            for chunk in chunks:
                if window <= 0:
                    yield chunk
                    continue
                if chunk.get("type") == "delta":
                    if not first_sent and not pending:
                        first_sent = True
                        yield chunk
                        deadline = time.monotonic() + window
                    else:
                        pending.append(chunk)
                        if deadline is None:
                            deadline = time.monotonic() + window
                else:
                    for merged in _flush_pending():
                        yield merged
                    first_sent = False
                    deadline = None
                    yield chunk

        run_task = asyncio.ensure_future(
            self.ask(prompt, timeout=timeout, skills=skills, _on_event=_forward)
        )
        try:
            # 边等边把事件送出去（轮询队列；`Queue.get` 被超时取消时元素会留在
            # 队列里，不会丢事件 —— 见 _EVENT_POLL_INTERVAL 的说明）
            while not run_task.done():
                wait_timeout = _EVENT_POLL_INTERVAL
                if window > 0 and deadline is not None:
                    wait_timeout = min(
                        wait_timeout, max(0.0, deadline - time.monotonic())
                    )
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=wait_timeout)
                except asyncio.TimeoutError:
                    if (
                        window > 0
                        and deadline is not None
                        and time.monotonic() >= deadline
                    ):
                        for merged in _flush_pending():
                            yield merged
                    continue
                if (
                    isinstance(event, dict)
                    and event.get("type") == STREAM_BRIDGE_EVENT_TYPE
                ):
                    saw_bridge = True
                    runtime = self._runtime
                    if runtime is not None and not getattr(
                        runtime, "_stream_bridge_observed", False
                    ):
                        try:
                            runtime._stream_bridge_observed = True
                        except Exception:  # noqa: BLE001
                            pass
                        logger.info(
                            "dsh 流式桥接已生效：收到首个增量事件（session=%s）",
                            self.thread_id,
                        )
                async for chunk in _emit_event_chunks(event):
                    yield chunk
                if (
                    window > 0
                    and deadline is not None
                    and time.monotonic() >= deadline
                ):
                    for merged in _flush_pending():
                        yield merged
            # 收尾：把 done 之前仍排队的事件吐完，保证「说话 → 工具 → 说话」时序完整
            while not queue.empty():
                event = queue.get_nowait()
                async for chunk in _emit_event_chunks(event):
                    yield chunk
            for merged in _flush_pending():
                yield merged
            result = await run_task
        except BaseException:
            # 取消 / 超时 / 任何异常：ask 内部已做过 force_reset 与落账，
            # 这里只负责别把孤儿任务留在事件循环里
            if not run_task.done():
                run_task.cancel()
                _swallow_orphan(run_task)
            raise
        if (
            not saw_bridge
            and getattr(self._runtime, "_stream_bridge_installed", False)
        ):
            logger.debug(
                "dsh 流式桥接本轮未收到增量（session=%s）：可能无文本步骤或插件未生效，已按完整消息输出",
                self.thread_id,
            )
        yield {"type": "done", "text": str(result or "")}

    def stream_events(
        self,
        prompt: str,
        *,
        timeout: float | None = None,
        skills: Any = None,
    ) -> AsyncIterator[AgentEvent]:
        """统一事件协议（v1）流式追问 —— 见 :mod:`agent_harness.events`。

        与 ``stream()`` 同源（旧流逐字不变），把 delta / tool / done 归一成
        ``AgentEvent``。dsh 的 done 块不带 usage，经 ``usage_provider`` 取本轮
        ``last_record``（ask 收尾已落账）补成 ``usage.updated``。
        """
        session_id = str(getattr(self, "thread_id", "") or "")
        turn = int(getattr(self, "_events_turn", 0)) + 1
        self._events_turn = turn
        turn_id = f"{session_id}:turn-{turn}" if session_id else f"turn-{turn}"
        return iter_agent_events(
            self.stream(prompt, timeout=timeout, skills=skills, yield_items=True),
            backend="dsh",
            session_id=session_id,
            turn_id=turn_id,
            usage_provider=lambda: getattr(self, "last_record", None),
        )

    async def enforce_skill_selection(
        self,
        roots: Any = (),
        *,
        keep_system_skills: bool = False,
    ) -> dict[str, Any]:
        """dsh 不支持逐轮收敛技能开关：技能根是启动期 ``customSkillDirs``。

        与 codex 同名方法保持同一返回形状，业务侧无需 ``if agent == "codex"``；
        ``supported=False`` 时调用方回落 ``apply_skills`` 的报告。
        """
        return {
            "supported": False,
            "enabled": [],
            "changed": 0,
            "reason": "dsh 的技能由会话启动期技能根决定，不支持逐轮开关收敛",
        }

    def _run_blocking(
        self,
        harness: Any,
        session_id: str,
        prompt: str,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[str, Any]:
        """在 worker 线程里执行同步的 DSH 调用（整体不可取消，见坑 3）。

        事件透传：`Session.run` 支持 `on_notification` 回调，运行时每产生一条
        会话事件（`session.event`）都会同步回调一次 —— 这是 dsh 侧实时输出的
        **唯一**通道（`RunResult.events` 要等整轮跑完才拿到，做不到实时）。

        ⚠️ 回调在**本线程**（worker 线程）里触发；本方法只负责筛出「本会话的
        会话事件」并原样交给 `on_event`，线程安全转发由调用方负责。

        ⚠️ `start_session` 只是**无 RPC 的构造器**（SDK 源码实证）：真正的
        create/冲突发生在 `run()` → `session/prompt` 里。resume 成功后再用同 id
        走本方法是安全的 —— 运行时里该会话已打开，`session/prompt` 会直接
        复用（getOrCreateSession），不会再次 create、不会再冲突。
        """
        session = harness.start_session(session_id or None)
        result = session.run(
            prompt, on_notification=_session_event_forwarder(session, on_event)
        )
        return session.id, result


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _swallow_orphan(task: "asyncio.Future[Any]") -> None:
    """消费掉无法取消的孤儿任务的异常，避免 asyncio 打未取回异常告警。"""

    def _done(t: "asyncio.Future[Any]") -> None:
        try:
            t.exception()
        except BaseException:  # noqa: BLE001 - CancelledError / 任意异常都直接吞掉
            pass

    task.add_done_callback(_done)


# ---------------------------------------------------------------------------
# 路由声明：给已挂载的 llm-pi-ai 插件声明一条以 provider_id 命名的路由
# ---------------------------------------------------------------------------
#
# 背景（2026-10-14 实测，非推测）
# ---------------------------------------------------------------------------
#     dsh 运行时的 provider 是一张**已声明路由**的注册表：
#         initialize → hasAdapterFor(p) = llm.listProviders().some(e => e.id === p)
#     自带的 sdk 组合（bundle = dsh-base + dsh-sdk-app）只注册了
#     `deepseek-official`（由 @deepseek-ai/dsh-llm-deepseek 提供，是通用
#     OpenAI 兼容适配器）；`@deepseek-ai/dsh-llm-pi-ai` 虽**已被挂载**
#     （再 insert 会报 `duplicate loader entry id: llm-pi-ai`），但**没有声明
#     任何路由** → pi-ai 目录里的 anthropic / openai / kimi-coding / moonshotai /
#     minimax / xai / google / openrouter 一条都不可用。
#
# 做法：用 `--patch`（SDK 的 `DeepSeekHarnessConfig.patches`）给 llm-pi-ai 追加一份
# providers 配置，声明出接入点自己的路由。实测 `doubao`（手声明）与 `anthropic`
# （目录内）在声明后都能通过 initialize。
#
# 声明里三个必须注意的点
# ---------------------------------------------------------------------------
#   1. **必须列 models**：手声明路由不列会被拒 ——
#      `llm-pi-ai: provider "X" resolves no models; the installed catalog does
#       not describe this route, so its models must be listed in configuration`。
#      故按槽位实际模型生成（也是本函数按槽位调用的原因）。
#   2. **api 必填**（手声明路由要显式给出 wire），由协议映射而来。
#   3. **key 不进配置文件**：声明只写 `apiKeyEnv: GEN_ENDPOINT_API_KEY`，
#      真实 key 由 `_spawn_blocking` 注入子进程环境变量。

# provider_id 的合法形态（与 apps 侧 `_PROVIDER_ID_RE` 同口径，本模块零耦合故复刻；
# 它同时决定「能不能安全地当作 YAML 键裸写」）。
_PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")


def _yaml_scalar(value: Any) -> str:
    """把任意标量渲染成 YAML 安全的双引号字符串。

    JSON 是 YAML 1.2 的子集，`json.dumps` 的转义规则对 YAML 同样合法 —— 这样
    base_url / model 里出现引号、冒号、`#`、换行、`!!js` 之类的内容都不可能
    逃逸出字符串（手拼 YAML 正是最容易在这里出事）。
    """
    return json.dumps(str(value), ensure_ascii=False)


def _catalog_entry(model_catalog: Any, model: str) -> dict[str, Any] | None:
    """从平台侧模型目录里取出当前模型的条目（拿不到就 None）。"""
    if not model or not isinstance(model_catalog, list):
        return None
    for item in model_catalog:
        if isinstance(item, dict) and str(item.get("id") or "").strip() == model:
            return item
    return None


def _positive_int(raw: Any) -> int | None:
    """把目录里的数值字段归一成正整数；非法值一律当没填。"""
    if raw in (None, ""):
        return None
    if isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _resolve_context_window(cfg: dict[str, Any], model: str) -> int | None:
    """取与路由声明一致的上下文窗口（目录条目优先，回落顶层键）。

    dsh 运行时不在 usage 里回报窗口，这里按 ``_render_route_patch`` 写进
    路由声明的同一口径补进 ``DshCallRecord``，让调用方拿到 ``usage`` 的
    ``model_context_window``；两者都没配则返回 None（不猜数字）。
    """
    entry = _catalog_entry(cfg.get("model_catalog"), model)
    window = _positive_int((entry or {}).get("context_window"))
    if window is None:
        window = _positive_int(cfg.get("model_context_window"))
    return window


def _render_route_patch(
    *,
    provider: str,
    api: str,
    base_url: str | None,
    model: str,
    display_name: str | None = None,
    model_catalog: Any = None,
    model_context_window: Any = None,
    model_max_output_tokens: Any = None,
) -> str:
    """渲染 llm-pi-ai 的路由声明覆盖文件（YAML 顶层数组）。

    只声明一条路由：名字 = 平台 provider_id（与 codex 侧的 model_providers.<id>
    同名，用户改一处两处都变），wire = 协议对应的 api，地址 = 接入点 base_url。

    `contextWindow` / `maxTokens` 从平台侧模型目录（`model_catalog`）取，取不到就
    回落配置顶层键（远端容器模式下目录不下发，平台改为顶层透传）；都没有就不写
    （让运行时的默认值兜底）—— 不猜数字：编错了会影响压缩时机。
    """
    entry = _catalog_entry(model_catalog, model)
    lines = [
        "# 由 codegen:dsh_backend 自动生成，请勿手工编辑（每次启动按内容指纹重写）。",
        "# 作用：给已挂载的 @deepseek-ai/dsh-llm-pi-ai 插件声明一条路由，",
        "#       否则运行时只认内置的 deepseek-official，其它 provider 一律",
        "#       NO_ADAPTER（详见 core/agent/dsh_backend.py 的坑 4）。",
        "- id: llm-pi-ai",
        "  config:",
        "    providers:",
        f"      {provider}:",
        f"        displayName: {_yaml_scalar(display_name or provider)}",
        f"        apiKeyEnv: {_yaml_scalar(ENDPOINT_API_KEY_ENV)}",
        f"        api: {_yaml_scalar(api)}",
    ]
    if base_url:
        lines.append(f"        baseURL: {_yaml_scalar(base_url)}")
    lines.append("        models:")
    lines.append(f"          - id: {_yaml_scalar(model)}")
    lines.append(f"            name: {_yaml_scalar((entry or {}).get('name') or model)}")
    context_window = _positive_int((entry or {}).get("context_window"))
    if context_window is None:
        context_window = _positive_int(model_context_window)
    if context_window is not None:
        lines.append(f"            contextWindow: {context_window}")
    max_tokens = _positive_int((entry or {}).get("max_output_tokens"))
    if max_tokens is None:
        max_tokens = _positive_int(model_max_output_tokens)
    if max_tokens is not None:
        lines.append(f"            maxTokens: {max_tokens}")
    return "\n".join(lines) + "\n"


def _sandbox_to_permission_mode(sandbox: Any) -> str:
    """统一沙盒档位 → dsh 的 permission_mode 字符串。

    dsh 的三档 preset（cordis.patch.yml 已注册）与统一枚举一一对应：
        read-only / workspace-write / danger-full-access
    ⚠️ 空值返回 ""（= 沿用配置默认），**不**强制成某个值 ——
    保证不传 sandbox 时行为与抽取前逐字一致（平台默认 danger-full-access）。
    """
    if sandbox is None:
        return ""
    value = str(getattr(sandbox, "value", sandbox) or "").strip()
    # 统一枚举用 full-access，dsh 内部命名是 danger-full-access
    mapping = {
        "read-only": "read-only",
        "workspace-write": "workspace-write",
        "full-access": "danger-full-access",
        "danger-full-access": "danger-full-access",
    }
    return mapping.get(value, "")


def _normalize_skill_roots(skill_dirs: Any) -> tuple[str, ...]:
    """把业务层的「技能目录清单」归一成 dsh 的 `customSkillDirs` **根**清单。

    为什么必须转父目录（这条搞错就是全静默失效）：
        codex 的 `skills/extraRoots` 接受**单个技能目录**（目录里直接是
        SKILL.md），实测可用；而 dsh 的 `customSkillDirs` 是**根**语义 ——
        它扫 `<root>/<技能名>/SKILL.md`。把技能目录原样塞给 dsh，一个技能都
        扫不到，而且**没有任何报错**。

    兼容两种输入：目录里有 SKILL.md → 取它的父目录；否则当作它已经是根。

    去重 + 排序：同一根下的多个技能只声明一次；排序保证同一组技能永远算出
    同一个槽位 key（否则集合遍历序会让同一步骤反复拉起新进程）。
    """
    roots: set[str] = set()
    for raw in skill_dirs or ():
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            path = Path(text).resolve()
        except OSError:
            continue
        if not path.is_dir():
            continue
        roots.add(str(path.parent) if (path / "SKILL.md").is_file() else str(path))
    return tuple(sorted(roots))


def _agents_home(configured: str) -> str:
    """解析 agentsHome：显式配置 > 环境变量 > `~/.agents`（与插件默认一致）。"""
    text = (configured or "").strip()
    if text:
        return text
    return os.environ.get("DSH_AGENTS_HOME", "").strip() or str(Path.home() / ".agents")


def _render_skills_patch(
    roots: tuple[str, ...],
    *,
    dsh_home: str,
    agents_home: str,
) -> str:
    """渲染「技能根追加」声明（YAML 顶层数组，与路由声明同一套 `--patch` 格式）。

    字段真源（2026-10-19 从运行时二进制内嵌的插件文档读出，不是猜的）：
        | 字段                | 默认                       | 含义 |
        | providerName        | filesystem                 | 注册到 ctx.skills 的提供方名（需唯一）|
        | includeDefaultRoots | true                       | 在 customSkillDirs 周围包含项目根与用户根 |
        | dshHome             | $DSH_HOME 或 ~/.dsh        | 扫描其 skills 子目录 |
        | agentsHome          | $DSH_AGENTS_HOME 或 ~/.agents | 兼容 skill 扫描 |
        | customSkillDirs     | []                         | 追加的本地技能根（rank 300）|

    根优先级：100 `<project>/.dsh/skills`、200 `<project>/.agents/skills`、
              300 custom、400 `<dshHome>/skills`、500 `<agentsHome>/skills`。

    为什么必须写全 dshHome / agentsHome：
        schema 里这两项是**必填**（无 default，靠预设里的 `!!js` 注入）。新
        provider 不继承默认条目的值，缺了会直接校验失败 → 子进程起不来。

    为什么 providerName 用 `platform`：
        `filesystem` 已被默认 provider 占用，重名注册会冲突。

    为什么必须 `includeDefaultRoots: false`（否则技能会重复两次）：
        默认 provider 已经在扫「项目根(200) + 用户根(500)」，本 provider 若也
        带上默认根，同一技能会被两个 provider 各报一次 —— 清单里出现两条，
        既浪费 catalog 预算又可能让模型选到不同版本。这里只让它扫
        `customSkillDirs`，与默认 provider 严格分工、互不重叠。
    """
    lines = [
        "# 由 codegen:dsh_backend 自动生成，请勿手工编辑（每次启动按内容指纹重写）。",
        "# 作用：给 @deepseek-ai/dsh-skill-filesystem 追加技能根（providerName=platform，",
        "#       rank 300）。只扫 customSkillDirs（includeDefaultRoots=false），",
        "#       避免与默认 provider 重复上报同一技能。",
        "- id: skill-filesystem-platform",
        "  name: '@deepseek-ai/dsh-skill-filesystem'",
        "  config:",
        "    providerName: platform",
        "    includeDefaultRoots: false",
        f"    dshHome: {_yaml_scalar(dsh_home)}",
        f"    agentsHome: {_yaml_scalar(_agents_home(agents_home))}",
        "    customSkillDirs:",
    ]
    for root in roots:
        lines.append(f"      - {_yaml_scalar(root)}")
    return "\n".join(lines) + "\n"


# 事件里可能出现的 usage 键名（协议未固化，故都试一遍）
_INPUT_KEYS = ("input_tokens", "inputTokens", "prompt_tokens", "promptTokens")
_OUTPUT_KEYS = ("output_tokens", "outputTokens", "completion_tokens", "completionTokens")
_TOTAL_KEYS = ("total_tokens", "totalTokens")


def _find_usage(events: Any) -> dict[str, Any] | None:
    """从事件里尽力找出 usage 字典（倒序找最近的）。

    取不到完全没关系：调用方用 getattr 鸭子类型取值，None 是合法结果。
    刻意不伪造 0 —— 0 会被误读成「确实用了 0 个 token」。
    """
    if not isinstance(events, list):
        return None
    for event in reversed(events):
        if not isinstance(event, dict):
            continue
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        for candidate in (data.get("usage"), data.get("tokens")):
            if isinstance(candidate, dict):
                return candidate
    return None


def _pick(usage: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = usage.get(key)
        if isinstance(value, int):
            return value
    return None


def _fill_usage(record: DshCallRecord, events: Any) -> None:
    usage = _find_usage(events)
    if not usage:
        return
    record.input_tokens = _pick(usage, _INPUT_KEYS)
    record.output_tokens = _pick(usage, _OUTPUT_KEYS)
    record.total_tokens = _pick(usage, _TOTAL_KEYS)


# turn/end 的错误消息可能很长（常带 request id），截断避免刷屏/撑爆日志
_MAX_TURN_ERROR_CHARS = 400


def _turn_error_detail(events: Any) -> str:
    """从运行时事件里提取本轮失败原因（`turn/end` 事件的 `reason.error`）。

    为什么需要它（2026-10-14 实测）：SDK 的 `RunResult` 只有 `finish_reason`，
    **没有** error 字段；运行时的 stderr 也被 SDK 收进内存 deque
    （`client.py::_stderr_lines`），既不落盘、也不对外暴露 —— 所以旧文案
    「详见运行时 stderr 日志」实际上**取不到任何东西**，用户只能干瞪眼。
    真正的失败码（`RATE_LIMIT` 配额用尽/限流、鉴权失败、空响应…）只在这里。

    Returns:
        str: 形如 `[RATE_LIMIT] 429: {...}`；取不到时返回空串。
    """
    for event in reversed(events or []):
        if not isinstance(event, dict) or event.get("type") != "turn/end":
            continue
        reason = (event.get("data") or {}).get("reason") or {}
        error = reason.get("error") or {}
        message = str(error.get("message") or "").strip()
        code = str(error.get("code") or "").strip()
        if not message and not code:
            continue
        if len(message) > _MAX_TURN_ERROR_CHARS:
            message = message[:_MAX_TURN_ERROR_CHARS] + "…"
        return f"[{code}] {message}" if code else message
    return ""


def _session_event_forwarder(
    session: Any, on_event: Callable[[dict[str, Any]], None] | None
) -> Callable[[Any], None] | None:
    """构造 dsh 的 `on_notification` 回调：只把**本会话的会话事件**交出去。

    Notification 里混着多种消息（inbox 回执、`session.status`、`session.event`…），
    只有 `session.event` 且 sessionId 匹配的才描述「本会话正在发生什么」。
    除 dsh 自身的持久事件外，这里也会收到启动期桥接插件转出的
    `codeforge/assistant-chunk`（method 同为 `session.event`、sessionId 为
    当前会话），由 `_map_events` 统一映射。
    返回 None 表示不需要事件 —— SDK 会跳过回调，省一次筛选开销。
    """
    if on_event is None:
        return None

    def _handle(notification: Any) -> None:
        if getattr(notification, "method", None) != "session.event":
            return
        payload = getattr(notification, "payload", None)
        if not isinstance(payload, dict):
            return
        if payload.get("sessionId") != getattr(session, "id", None):
            return
        event = payload.get("event")
        if isinstance(event, dict):
            on_event(event)

    return _handle


def _map_events(event: Any, state: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """向后兼容的单事件映射入口（主仓库 smoke_stream_events 仍引用）。

    新代码请直接使用 :class:`DshStreamReconciler`（按 (turn, step, attemptId,
    index) 去重、重试修正与最终对账）。传 ``state`` 时把 reconciler 挂在
    ``state["_reconciler"]`` 上保持跨事件状态；不传时按无状态单事件映射。
    """
    if state is None:
        return DshStreamReconciler(tool_summary=_tool_summary).feed(event)
    reconciler = state.get("_reconciler")
    if not isinstance(reconciler, DshStreamReconciler):
        reconciler = DshStreamReconciler(tool_summary=_tool_summary)
        state["_reconciler"] = reconciler
    return reconciler.feed(event)


def _parse_tool_arguments(raw: Any) -> dict[str, Any] | None:
    """把 tool-call 的 arguments 解析成 dict（解析不了返回 None）。"""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _tool_summary(block: dict[str, Any]) -> str:
    """把 dsh 的 tool-call 块压成一行**关键信息**：`工具名 · 要点`。

    为什么不能把 arguments 原样贴出来（2026-10-15 用户反馈）：一个 `edit` 调用的
    参数里塞着整份文件内容（old_string / new_string），一个 `pwsh` 调用塞着整段
    脚本 —— 铺到界面上就是几屏 JSON 噪音，把真正的进展淹没。这里按优先级只取
    **一个**最有信息量的字段：

        file_path / path / url …  → 目标对象（只留末两段路径）
        command / script / query  → 动作文本（压平 + **路径压缩** + 截断）
        name / skill …            → 技能/工具名（本身就是要点）
        其余                      → 只列参数**键名**，例如 `file_path, old_string`

    宁可信息少，也不把原始 JSON 倒出来。
    """
    name = str(block.get("name") or "tool").strip()
    args = _parse_tool_arguments(block.get("arguments"))
    if not args:
        # 参数不是 JSON（少数工具直接给纯文本）：压平 + 路径压缩 + 截断后照常展示 ——
        # 总比只剩一个工具名有用；依然是「不打整坨」的原则
        raw = block.get("arguments")
        if isinstance(raw, str) and raw.strip():
            return f"{name} · {_truncate_line(_shorten_paths(raw), _TOOL_SUMMARY_MAX_CHARS)}"
        return name

    for key in _TOOL_TARGET_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return f"{name} · {_short_path(value)}"

    for key in _TOOL_TEXT_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            text = _truncate_line(_shorten_paths(value), _TOOL_SUMMARY_MAX_CHARS)
            return f"{name} · {text}"

    # 兜底：连一个可读字符串都没有 → 只报参数键名（比整坨 JSON 强得多）
    keys = ", ".join(list(args)[:4])
    return f"{name} · {keys}" if keys else name


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------


def _blank_to_none(value: Any) -> Any:
    """把「未配置」的各种表示（空串 / 0 / None）统一成 None。

    为什么必须做（都是会真出问题的点）：
        空串 api_key   → 会被 SDK 写进子进程的 DEEPSEEK_API_KEY，
                         **把环境里真实存在的 Key 覆盖成空** → 认证失败；
        空串 dsh_bin   → `Path('').resolve()` 得到当前目录，SDK 会拿它当
                         可执行文件去启动 → 报错且难定位；
        0 或空串 max_tokens / reasoning_effort → SDK 明确要求「正数」/「非空」，
                         把 0/空串当有效值传过去会被初始化直接拒绝；
        0 的 request_timeout → deadline = 当前时刻 → 请求**立即超时**。
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value if value else None
    return value


def _read_settings(settings_obj: Any = None) -> dict[str, Any]:
    """读 dsh 配置（未配置项走默认值）。

    为什么在这里读而不是模块级：本模块会在没有 Django 的场合被 import
    （类型检查、单测），settings 必须在**真正构造实例时**才访问。

    兼容关键（2026-12-01 抽包）：
        - 平台调用不传 settings_obj → 原样读 Django settings，行为逐字不变；
        - 独立包调用（无 Django）→ 回落 os.environ + 当前工作目录，默认值一致。
    """
    if settings_obj is not None:
        settings = settings_obj
        use_django_home = True
    else:
        try:
            from django.conf import settings as _ds

            # 只有真正配置过 Django 才用它的 settings，避免 ImproperlyConfigured。
            # configured 在不同 Django 版本是属性/方法，用 try 访问 BASE_DIR 判定。
            try:
                _ds.BASE_DIR  # noqa: B018 —— 仅探测是否已配置
                settings = _ds
                use_django_home = True
            except Exception:
                settings = None
                use_django_home = False
        except ImportError:
            settings = None
            use_django_home = False

    if settings is not None:
        base_dir = getattr(settings, "BASE_DIR", None)

        def _get(name: str, default: Any) -> Any:
            return getattr(settings, name, default)
    else:
        base_dir = None

        def _get(name: str, default: Any) -> Any:
            return os.environ.get(name, default)

    dsh_home = _blank_to_none(_get("GEN_DSH_HOME", None))
    if not dsh_home:
        if use_django_home and base_dir:
            # 默认放在 django-master/.dsh —— SDK 明确拒绝隐式使用 ~/.dsh
            dsh_home = Path(base_dir) / ".dsh"
        else:
            # 独立包：环境变量指定，否则当前工作目录下的 .dsh
            dsh_home = Path.cwd() / ".dsh"

    return {
        "dsh_home": str(dsh_home),
        "provider": _get("GEN_DSH_PROVIDER", DEFAULT_PROVIDER) or DEFAULT_PROVIDER,
        # 声明式路由的 wire（None = 走内置路由，不需要声明）。由接入点的协议解析而来。
        "api": None,
        # 接入点显示名 / 平台侧模型目录：仅用于把路由声明写得更完整（可选）
        "provider_name": None,
        "model_catalog": [],
        "model": _get("GEN_DSH_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL,
        "profile": _get("GEN_DSH_PROFILE", DEFAULT_PROFILE) or DEFAULT_PROFILE,
        "reasoning_effort": _blank_to_none(_get("GEN_DSH_REASONING_EFFORT", None)),
        "max_tokens": _blank_to_none(_get("GEN_DSH_MAX_TOKENS", None)),
        "dsh_bin": _blank_to_none(_get("GEN_DSH_BIN", None)),
        "api_key": _blank_to_none(_get("GEN_DSH_API_KEY", None)),
        "base_url": _blank_to_none(_get("GEN_DSH_BASE_URL", None)),
        "initialize_timeout": float(
            _blank_to_none(_get("GEN_DSH_INITIALIZE_TIMEOUT", None))
            or DEFAULT_INITIALIZE_TIMEOUT
        ),
        "request_timeout": _blank_to_none(_get("GEN_DSH_REQUEST_TIMEOUT", None)),
        "turn_timeout": float(
            _blank_to_none(_get("GEN_DSH_TURN_TIMEOUT", None)) or DEFAULT_TURN_TIMEOUT
        ),
        "shutdown_timeout": float(
            _blank_to_none(_get("GEN_DSH_SHUTDOWN_TIMEOUT", None))
            or DEFAULT_SHUTDOWN_TIMEOUT
        ),
        "max_runtimes": int(
            _blank_to_none(_get("GEN_DSH_MAX_RUNTIMES", None)) or DEFAULT_MAX_RUNTIMES
        ),
        # 沙箱 / 审批模式（见 DEFAULT_PERMISSION_MODE 的说明）。留空 → 平台默认值，
        # 刻意不放进接入点的 extra 白名单：它是**平台级**取舍（worker 无人值守），
        # 不该由单个用户的供应商配置决定。
        "permission_mode": _blank_to_none(_get("GEN_DSH_PERMISSION_MODE", None))
        or DEFAULT_PERMISSION_MODE,
        # 流式桥接模式：auto（优先原生→插件→降级整段）/ bridge / off。
        # 平台级取舍，不经接入点 extra 透传。
        "stream_mode": normalize_stream_mode(
            _blank_to_none(_get("GEN_DSH_STREAM_MODE", None))
        ),
        # 高频增量合并窗口（毫秒）：0=关闭；默认 30ms。
        # ⚠️ 不能经过 _blank_to_none：数字 0 是合法取值（关闭合并窗口），
        #    被归一成 None 会静默回落到默认 30ms。空值/非法值由
        #    _stream_coalesce_ms 自行处理。
        "stream_coalesce_ms": _stream_coalesce_ms({
            "stream_coalesce_ms": _get("GEN_DSH_STREAM_COALESCE_MS", None)
        }),
    }


def _merge_endpoint_config(
    base: dict[str, Any], endpoint: dict[str, Any], *, native: bool = False,
) -> dict[str, Any]:
    """把「该用户在该基座的激活接入点」叠加到系统默认配置之上。

    为什么叠加而不是替换：接入点只填了用户关心的几个字段（key / 模型 / 地址），
    其余（DSH_HOME、超时、池上限等）仍应沿用 settings 里的系统默认 ——
    否则每个用户都得把整套参数配全，违背「只填 key 就行」的初衷。

    空串 / 0 一律视为「未填」（复用 `_blank_to_none`），不覆盖系统默认。
    时间与池上限字段做与 `_read_settings` 相同的类型归一。

    provider 的语义（2026-10-14 修正，见模块 docstring 坑 4）
    ---------------------------------------------------------
        dsh 的 provider = **运行时已声明的路由名**。平台配的 `provider_id` 就是这条
        路由的名字（`_spawn_blocking` 会生成对应的 `--patch` 声明），
        **不是**可以随便直传给运行时的名字 —— 传未声明的名字会被
        `NO_ADAPTER` 直接拒绝，任务在启动握手阶段就失败。
        `provider_id` 为空（老数据）才回落到设置里的内置路由。

    Raises:
        DshError: provider_id 形态非法，或协议在 dsh 上不可用
            （dsh 支持全部三种协议：openai-chat / openai-responses / anthropic，
            未知协议才会被拒）。在这里**fail fast**是刻意的：静默换一条路由
            会让请求发往完全不相干的端点，错误信息指向上游 4xx，极难定位。
    """
    if native:
        # native：只保留非模型连接配置（extra/profile/timeouts/MCP 等）；
        # 清掉 base 中来自包内 settings 的 custom 模型默认值，绝不污染官方环境。
        validate_native_conflicts("dsh", endpoint, allow_model=True)
        # 统一 Home 解析：多个显式来源冲突在进入合并前就报错。
        effective_native_dsh_home(endpoint)
        merged = dict(base)
        drop = (
            "api_key", "base_url", "provider", "provider_id", "provider_name",
            "api", "model", "model_catalog", "model_context_window",
            "model_max_output_tokens", "protocol", "model_provider",
        )
        for key in drop:
            merged.pop(key, None)
        merged["model_catalog"] = []
        merged["model_source"] = "native"
        sanitized = {k: v for k, v in endpoint.items() if k not in drop}
        # 递归走非 native 分支处理 extra / MCP / 数值参数；此时已无连接字段。
        result = _merge_endpoint_config(merged, sanitized, native=False)
        model = _blank_to_none(endpoint.get("model"))
        if model is not None:
            result["model"] = model
        result["model_source"] = "native"
        result["dsh_home"] = effective_native_dsh_home(endpoint)
        return result

    merged = dict(base)

    # 顶层字段：base_url / api_key / model / dsh_home 直接透传
    for key in ("base_url", "api_key", "model", "dsh_home"):
        value = _blank_to_none(endpoint.get(key))
        if value is not None:
            merged[key] = value

    protocol = (endpoint.get("protocol") or "").strip()
    provider_id = _blank_to_none(endpoint.get("provider_id"))
    if provider_id is not None:
        if not _PROVIDER_ID_RE.match(provider_id):
            raise DshError(
                f"供应商 provider_id「{provider_id}」不合法：必须小写字母开头、"
                "仅含小写字母/数字/连字符（dsh 会把它当作路由名写入声明）"
            )
        merged["provider"] = provider_id
        merged["provider_name"] = _blank_to_none(endpoint.get("name"))
        # 协议决定 wire；声明式路由必须显式给出 api
        api = _DSH_API_BY_PROTOCOL.get(protocol)
        if api is None:
            raise DshError(
                f"协议「{protocol or '(未填)'}」无法用于 dsh 基座："
                "dsh 支持 openai-chat（OpenAI 兼容网关）、openai-responses"
                "（Responses API，原生）与 anthropic（Anthropic Messages）"
                "三种协议，请检查协议取值"
            )
        merged["api"] = api
        # 模型目录只用于把声明写得更完整（上下文窗口/输出上限），拿不到就省略
        catalog = endpoint.get("model_catalog")
        merged["model_catalog"] = catalog if isinstance(catalog, list) else []
        # 远端容器模式下平台不下发模型目录，改为顶层键透传窗口/输出上限
        # （与 codex 侧的 model_context_window / model_max_output_tokens 同名同语义）
        for key in ("model_context_window", "model_max_output_tokens"):
            value = _positive_int(endpoint.get(key))
            if value is not None:
                merged[key] = value
        # 声明式路由**不能**继承系统默认 base_url（GEN_DSH_BASE_URL 通常指向
        # DeepSeek 官方）：用户没填地址时清掉，让该路由用自己的默认地址
        # （目录内路由 = preset 的 baseURL；目录外路由则必须在平台上填全地址）。
        # 不清的后果：anthropic / 其它网关的请求静默发往 DeepSeek 官方端点，
        # 报 404 或参数错误，极难定位。
        if not _blank_to_none(endpoint.get("base_url")):
            merged["base_url"] = None
    elif protocol and protocol not in _DSH_API_BY_PROTOCOL:
        # 没配 provider_id 时本会回落到内置路由，但协议本身与内置路由的 wire 不符
        raise DshError(
            f"协议「{protocol}」无法用于 dsh 基座（未配 provider_id 时只能回落到"
            f"内置的 {BUILTIN_PROVIDER} 路由）：dsh 只支持 openai-chat 与 anthropic"
        )

    extra = endpoint.get("extra") or {}
    if not isinstance(extra, dict):
        extra = {}

    # 字符串类 extra（DSH 独有）：profile / dsh_home / dsh_bin 原样透传。
    # reasoning_effort 例外：配置层存的是通用档位（off/low/medium/high/xhigh），
    # 这里经 core.agent.effort 映射成 dsh 原生值（off/low/high/max）；同时兼容
    # 存量手敲的原生值，非法值回退 low —— 与 codex 基座同一套口径。
    from ..effort import normalize_effort

    for key in ("profile", "dsh_home", "dsh_bin"):
        value = _blank_to_none(extra.get(key))
        if value is not None:
            merged[key] = value
    raw_effort = _blank_to_none(extra.get("reasoning_effort"))
    if raw_effort is not None:
        # 只在 extra 确实配了时才覆盖；没配则保留 _read_settings() 从
        # GEN_DSH_REASONING_EFFORT 读到的系统默认（原逻辑就是这个语义）。
        merged["reasoning_effort"] = normalize_effort(raw_effort, "dsh")

    # 数值类 extra：做与 _read_settings 一致的类型归一，并**容错**。
    # 非法值（"abc"）或非正数（0 已被 _blank_to_none 归一为 None，这里主要挡负数）
    # 一律忽略、沿用系统默认 —— 用户配错一条 key 不该让整个任务在构建阶段崩掉。
    # 与 codex 侧的 start_timeout 容错保持对称。
    for key, coerce in (
        ("initialize_timeout", float),
        ("turn_timeout", float),
        ("shutdown_timeout", float),
        ("max_runtimes", int),
        ("max_tokens", int),
    ):
        value = _blank_to_none(extra.get(key))
        if value is None:
            continue
        try:
            converted = coerce(value)
        except (TypeError, ValueError):
            continue
        if isinstance(converted, (int, float)) and not isinstance(converted, bool) and converted <= 0:
            continue
        merged[key] = converted

    # request_timeout 允许 None（= 不限握手回执），无需默认
    request_timeout = _blank_to_none(extra.get("request_timeout"))
    if request_timeout is not None:
        merged["request_timeout"] = request_timeout

    # ---- 内置 MCP（2026-11-14）----
    # dsh 的 MCP 是 `@deepseek-ai/dsh-mcp-client` 插件行，靠 --patch 的 insert
    # 在启动期装配（见 mcp_overrides.render_dsh_mcp_patch 的实测说明）。
    # 与 codex 侧同口径：**显式带上** mcp_servers 键才算启用管控；容器侧
    # DshRuntime(config=显式字典) 不带这两个键 → 不生成 patch，零回归。
    if MCP_SERVERS_KEY in endpoint:
        merged[MCP_SERVERS_KEY] = list(endpoint.get(MCP_SERVERS_KEY) or [])
        merged[MCP_ENV_KEY] = dict(endpoint.get(MCP_ENV_KEY) or {})

    return merged


# 公开别名（0.4.0）：容器侧 executor_server/agent_dsh.py 曾直接 import 私有名
# _merge_endpoint_config；从此走公开名，旧名保留为同对象别名不破坏既有引用。
merge_endpoint_config = _merge_endpoint_config


def _resolve_dsh_factory_config(
    *,
    config: dict[str, Any] | None = None,
    settings_obj: Any = None,
    user_input_handler: Any = None,
    overrides: Any = None,
) -> dict[str, Any]:
    """纯计算地解析 build_dsh_agent 最终传给 DshRuntime 的配置（不构造实例、不启动 SDK）。

    1.8.0 第五轮：Scope 的身份计算与实际工厂共用这一份合并优先级，避免
    config 入口与 overrides 入口各算一套身份。调用方原始 config / overrides 不被修改。
    """
    merged = _read_settings(settings_obj)
    from ..model_source import (
        ModelSource,
        consume_framework_kwargs,
        effective_native_dsh_home,
        model_source_from_config,
        validate_factory_overrides,
        validate_native_conflicts,
    )

    # 统一消费框架拥有的 model_source / Home 工厂参数：
    # 有效配置同时用于身份、缓存、SDK 启动与 Session Home，避免 overrides 被静默忽略。
    effective_config, rest_overrides = consume_framework_kwargs("dsh", config, overrides)
    source = model_source_from_config(effective_config)
    native = source is ModelSource.NATIVE
    if native:
        validate_factory_overrides("dsh", effective_config, rest_overrides, allow_model=True)
        # 包内 settings 的 GEN_DSH_* 模型连接默认值不得污染 native；
        # DSH_HOME 改用官方发现：显式 dsh_home > 环境 DSH_HOME > ~/.dsh。
        for key in (
            "api_key", "base_url", "provider", "provider_id", "provider_name",
            "api", "model", "model_catalog", "model_context_window",
            "model_max_output_tokens", "protocol", "model_provider",
        ):
            merged.pop(key, None)
        merged["model_catalog"] = []
        merged["dsh_home"] = effective_native_dsh_home(effective_config)
        merged["model_source"] = source.value
    if effective_config:
        merged = _merge_endpoint_config(merged, effective_config, native=native)
    merged.update(rest_overrides)
    if native:
        validate_native_conflicts("dsh", merged, allow_model=True)
        if model_source_from_config(merged) is not source:
            raise HarnessConfigError(
                "model_source 冲突：最终配置与已校验的模型来源不一致"
            )
        merged["dsh_home"] = effective_native_dsh_home(effective_config)
        merged["model_source"] = source.value
    if user_input_handler is not None:
        merged["user_input_handler"] = user_input_handler
    return merged


def build_dsh_agent(
    *,
    logger: Any = None,
    config: dict[str, Any] | None = None,
    settings_obj: Any = None,
    user_input_handler: Any = None,
    **overrides: Any,
) -> DshRuntime:
    """构造 dsh 基座实例（**未启动**）。

    与 codex 侧一致：只构造不启动，启动（锁/超时/失败回滚）统一由
    core.agent 的 `TaskAgentScope.get()` 负责。

    Args:
        logger: 业务方 logger；None 用内置。
        config: 接入点配置（纯 dict）；None = 走 settings 系统默认。
        user_input_handler: 可选问答回调；None = 保持 SDK 默认（不询问）。
        **overrides: 透传覆盖（优先级最高，供测试/特殊场景用）。

    配置解析见 `_resolve_dsh_factory_config`；真实子进程环境检查在 `start()` 阶段
    惰性进行（`deepseek_harness` 按需导入，构造期不强制拉起 SDK）。
    """
    merged = _resolve_dsh_factory_config(
        config=config,
        settings_obj=settings_obj,
        user_input_handler=user_input_handler,
        overrides=overrides,
    )
    return DshRuntime(merged, logger_=logger or logger)
