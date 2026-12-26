"""基于 openai-codex SDK 的异步结构化调用服务类。

设计目标：
    开箱即用   只传 prompt / schema，线程创建与资源释放全自动
    异步优先   全 async 接口，适配 FastAPI / Django(ASGI) / 异步数据库
    配置灵活   初始化时定默认值，每个请求可动态覆盖
    结构化输出 output_schema + Pydantic 校验，失败抛明确异常
    流式输出   stream() 逐段产出 StreamChunk，指标与结构化解析与 ask() 一致
    日志监控   记录耗时 / token 用量 / 错误，保留最近调用记录
    资源安全   async with 管理客户端与会话；超时/取消/异常均尽力中断后台 turn
    类型安全   Pydantic + typing 全量类型标注

环境要求：Python >= 3.9（asyncio.to_thread），可选依赖 pydantic（结构化输出）。

用法（FastAPI）：

    agent = CodexAgent(default_sandbox=Sandbox.read_only)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with agent:                      # 应用启动时打开客户端
            yield                              # 退出时自动关闭，防泄漏

    class Answer(BaseModel):
        summary: str

    @app.post("/ask")
    async def ask(req: AskRequest):
        return await agent.ask(req.prompt, response_model=Answer)

用法（Django >= 4.2 ASGI，如 conda django 环境）：

    # services.py —— 模块级单例，随进程生命周期复用同一个 codex 子进程
    agent = CodexAgent(default_sandbox=Sandbox.read_only)

    # 异步视图（asgi.py 用 get_asgi_application()）：
    from django.http import JsonResponse

    async def ask_view(request):
        result = await agent.ask(request.POST.get("prompt", ""))
        return JsonResponse({"answer": result})

    # 同步视图里用 asgiref 的 async_to_sync 桥接：
    from asgiref.sync import async_to_sync

    def ask_view_sync(request):
        result = async_to_sync(agent.ask)(request.POST.get("prompt", ""))
        return JsonResponse({"answer": result})

    注意：runserver 默认同步模式，异步视图建议配 daphne/uvicorn。

注意事项：
    - 关闭 agent 前应先退出所有 session（async with 顺序嵌套即可）；
      agent 关闭后 session 再调用会被前置拦截（SDK 会静默重启子进程）。
    - session 退出时会自动 thread_archive 归档其持久线程（ephemeral=False
      的线程不会自动回收，不归档会在 CLI 子进程里无限累积）。
    - **返工续接**用 session(thread_id=...) 恢复已有会话。因为退出即归档，
      恢复时内部会先 thread_unarchive 再 thread_resume（实测归档态直接
      resume 会被 CLI 拒绝）。恢复模式下 sandbox / cwd / model 等参数一律
      不生效、沿用原线程设置 —— 这是刻意的，详见 CodexSession._resume_thread。
    - **默认沙箱是 read_only**：模型只能读不能写。若任务需要落盘（如生成
      文件、写报告），必须显式传 sandbox=Sandbox.workspace_write，否则
      写操作会被沙箱拒绝。这是最常见的"模型说写好了但文件不存在"的原因。
    - timeout 覆盖"建轮 + 执行"全过程（thread.turn() 卡住同样会超时）；
      timeout=0 表示立即超时，需要不限时请传 None。
    - ask() / stream() 若在调用前就配置有误（如用了 response_model 却没装
      pydantic），同样会落一条 status=failed 的调用记录，便于统一监控。
    - stream() 若提前 break 退出，建议 await agen.aclose()，以便触发
      中断后台 turn，避免继续消耗配额。
    - agent 做全局单例即可；并发安全由 SDK 内部的 threading.Lock 与
      JSON-RPC 请求配对保证。
    - 同一 agent 实例不要跨事件循环使用（Django 里 sync/async 视图混用
      即是这种情况：async 视图在 ASGI 循环，sync 视图在 asgiref 循环）。
      内部有跨循环检测并抛出明确错误；混用场景请为 sync 路径单独建 agent。
    - pydantic v1 / v2 均可（结构化输出自动适配两代 API）。

直接运行（冒烟测试，会消耗配额）：

    python -m core.codex.service
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

from openai_codex import ApprovalMode, AsyncCodex, Sandbox
from openai_codex.generated.v2_all import (
    AgentMessageDeltaNotification,
    AgentMessageThreadItem,
    ItemCompletedNotification,
    MessagePhase,
    ReasoningEffort,
    ThreadTokenUsageUpdatedNotification,
    TurnCompletedNotification,
)

try:  # Pydantic 可选：只有用 response_model 时才必须装
    from pydantic import BaseModel

    _HAS_PYDANTIC = True
except ImportError:  # pragma: no cover
    BaseModel = None  # type: ignore[assignment, misc]
    _HAS_PYDANTIC = False

# 文本工具（路径压缩 / 截断）与 dsh 侧**共用同一份实现** —— 各写一份已经漂移过一次
# （dsh 压了路径、codex 只截断，界面风格不一致）。core.text 是纯函数模块、无框架依赖，
# 对本层的「不反向依赖 core.agent」原则没有影响。
from ..errors import HarnessConfigError, HarnessError
from ..events import AgentEvent, iter_agent_events
from ..skills import enforce_skill_selection as _enforce_skill_selection
from ..text import (  # noqa: E402  （放在 SDK import 之后，保持既有排版）
    shorten_paths as _shorten_paths,
    short_path as _short_path,
    truncate_line as _truncate_line,
)


# ---------------------------------------------------------------------------
# 异常体系：调用方可以精确捕获不同阶段的失败
# ---------------------------------------------------------------------------
class CodexServiceError(HarnessError):
    """本服务所有异常的基类（继承 HarnessError，配件统一错误分类）。"""


class CodexNotStartedError(CodexServiceError):
    """未通过 async with / start() 启动客户端就发起调用，或客户端已被关闭。"""

    kind = "not_started"


class CodexCallError(CodexServiceError):
    """turn 执行失败（模型报错、超时、被中断等）。"""


class CodexStructuredOutputError(CodexServiceError):
    """模型返回内容无法解析为符合 schema 的 JSON。"""

    kind = "parse"


# ---------------------------------------------------------------------------
# 启动保护
# ---------------------------------------------------------------------------
# 启动 codex 子进程的超时（秒）。
#
# 为什么必须有：start() 要拉起 codex 子进程并完成握手，正常数秒内结束；
# 一旦卡住（子进程起不来 / 握手不响应），没有超时就会让调用方**永久挂住**，
# 而且因为卡在 await 上，连 "codex agent started" 之前的任何日志都打不出来
# —— 表现为 worker 静默无响应，排查时没有任何线索。
# 取值与 DeepSeek Harness 封装的 initialize_timeout_seconds=90 同量级。
# None 表示不限时（保留旧行为）。
DEFAULT_START_TIMEOUT = 90.0


# ---------------------------------------------------------------------------
# 一轮的 input 组装（文本 + 技能）
# ---------------------------------------------------------------------------
def _skill_name_from_dir(skill_dir: Path) -> str:
    """读 SKILL.md frontmatter 的 name；读不到退回目录名。

    为什么不用目录名了事：codex 的技能清单以 frontmatter 的 `name` 为键，
    目录名与它不一致时，用目录名比对会把「其实已在」误判成「缺少」。
    """
    try:
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return skill_dir.name
    match = re.search(r"(?m)^name:\s*['\"]?([^'\"\n]+?)['\"]?\s*$", text[:1500])
    return match.group(1).strip() if match else skill_dir.name


def _compose_run_input(prompt: str, skills: Sequence[Any] | None) -> Any:
    """把提示词与技能组合成一轮的 input。

    无技能时**原样返回字符串** —— 保持既有的线格式与行为完全不变
    （历史调用方一行都不用改）。

    有技能时返回 InputItem 列表：文本在前、技能在后。

    为什么技能必须走 input 而不能只写进提示词：
        codex 的 `SkillInput` 会进「Skill roots」清单，由 CLI 去读该技能目录下的
        `SKILL.md` 并把内容注入上下文。只在提示词里写「请使用 X 技能」，模型
        只知道存在这么个名字、拿不到任何技能内容 —— 这是 skills 之前没生效的根因。

    Args:
        prompt: 本轮提示词。
        skills: SkillInput 序列；空/None 表示本轮不带技能。

    Returns:
        str | list: 可直接交给 `thread.turn()` / `thread.run()` 的 input。
    """
    if not skills:
        return prompt
    from openai_codex import TextInput

    return [TextInput(text=prompt), *skills]


# ---------------------------------------------------------------------------
# 调用记录：每次 ask 后更新，方便监控 / 埋点 / 异步写库
# ---------------------------------------------------------------------------
@dataclass
class CallRecord:
    """一次调用的关键指标。"""

    prompt: str = ""
    thread_id: str | None = None
    status: str = ""                    # completed / failed / timeout / cancelled / parse_failed ...
    duration_ms: int | None = None      # turn 耗时（SDK 报告）
    wall_time_ms: int = 0               # 本端实测耗时（含线程创建与排队）
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None
    total_tokens: int | None = None
    model_context_window: int | None = None
    error: str | None = None


@dataclass
class StreamChunk:
    """流式输出的单个数据块。

    type 取值：

        "delta"  本轮新增文本，text 有值（可增量拼接展现给用户）
        "item"   一个 thread item 完成，item 有值（仅 yield_items=True 时产生）
        "done"   收尾块：result 为最终解析结果，status / duration_ms / usage 为运行指标

    用法：

        buf = []
        async for chunk in agent.stream(prompt, response_model=Answer):
            if chunk.type == "delta":
                buf.append(chunk.text)          # 实时推送给前端
            elif chunk.type == "done":
                answer = chunk.result           # 已校验的 Pydantic 实例
    """

    type: str
    text: str = ""                      # delta 时的增量文本；done 时为完整最终回复
    result: Any = None                  # done 时：结构化结果 / 纯文本
    item: Any = None                    # item 时：完成的 ThreadItem
    status: str | None = None           # done 时：completed / failed / ...
    duration_ms: int | None = None      # done 时：SDK 报告的 turn 耗时
    usage: Any = None                   # done 时：ThreadTokenUsage


# ---------------------------------------------------------------------------
# 主类
# ---------------------------------------------------------------------------
class CodexAgent:
    """Codex 异步服务封装。

    生命周期两种用法（二选一）：
        1) async with agent: ...           # 推荐，上下文退出自动关闭
        2) await agent.start(); ... ; await agent.close()

    默认值在 __init__ 定，单次调用可用同名参数覆盖。
    关闭前请先退出所有 session（agent 关闭后 session 再调用会被拦截）。
    """

    def __init__(
        self,
        config: Any | None = None,                     # CodexConfig，透传给 AsyncCodex
        *,
        default_model: str | None = None,              # 默认模型；None = codex 自选
        default_sandbox: Sandbox = Sandbox.read_only,  # 默认沙箱：只读最安全
        # 默认 deny_all：无人值守场景下审批闸门只会让命令莫名被拒
        # （auto_review 的自动审查员会拒"高风险"命令，见 session() 的说明）
        default_approval_mode: ApprovalMode = ApprovalMode.deny_all,
        default_effort: ReasoningEffort = ReasoningEffort.medium,  # 默认思考程度
        developer_instructions: str | None = None,     # 线程级常驻约束（如"必须中文回答"）
        logger: logging.Logger | None = None,          # 注入业务方 logger；None 用内置
        max_records: int = 1000,                       # 内存中保留的调用记录条数上限
        start_timeout: float | None = DEFAULT_START_TIMEOUT,  # 启动子进程超时（秒）；None = 不限时
    ) -> None:
        self._config = config
        self._codex: AsyncCodex | None = None
        self._start_timeout = start_timeout
        self._developer_instructions = developer_instructions
        self._default_model = default_model
        self._default_sandbox = default_sandbox
        self._default_approval_mode = default_approval_mode
        self._default_effort = default_effort
        self._max_records = max(1, max_records)
        # 1.8.0：由 build_codex_agent 按 model_source 设置；直接构造默认 custom。
        self._model_source = "custom"
        # native 显式 codex_home 时由此覆盖（不改进程级环境变量）。
        self._codex_home: str | None = None
        # 用户问答处理器（Phase 5，默认 None = 不改变任何现有行为）。
        # 签名与 SDK 一致：(method, params) -> dict（同步，在 reader 线程内调用，
        # 回调内不要阻塞或等待其他通知，否则会卡住整个通知流）。
        self._user_input_handler: Any = None
        self.log = logger or logging.getLogger("codex_agent")
        self.last_record: CallRecord | None = None     # 最近一次调用指标
        self.records: list[CallRecord] = []            # 最近 N 条调用指标（内存态）
        self._bg_tasks: set = set()                    # 后台中断任务引用（防 GC 丢弃）
        self._loop: Any | None = None                  # 首次使用时的事件循环（跨循环检测）
        self._start_lock: asyncio.Lock | None = None   # 惰性创建：防并发 start() 双开子进程

    # ---------------- 生命周期 ----------------
    async def start(self) -> None:
        """启动 codex 子进程（幂等，并发安全）。

        只有 __aenter__ 成功后才把实例挂到 self._codex：否则一旦启动失败，
        会留下一个「非 None 但从未启动过」的僵尸客户端，让 start() 的幂等
        分支永久短路，之后所有调用都报出难以理解的底层错误。
        加锁是因为多个协程同时首次 start() 时，都会看到 _codex is None，
        各自创建一个 AsyncCodex —— 会泄漏多余的子进程。
        """
        if self._codex is not None:
            return
        # 在创建 AsyncCodex 之前绑定事件循环：若 start 与后续 ask 分处
        # 不同循环（如 Django sync 路径 async_to_sync(start)），此处先
        # 记录，后续跨循环调用会被 _check_loop 拦截
        self._check_loop()
        # 惰性创建锁：避免在无事件循环的上下文里构造（3.9 的 Lock 会绑循环）；
        # 判断与赋值之间无 await，单线程事件循环里天然原子
        if self._start_lock is None:
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            if self._codex is not None:      # 双检：等锁期间可能已被别人启动
                return
            client = AsyncCodex(self._config)
            # 用户问答（Phase 5）：只有在显式提供 handler 时才替换 SDK 默认处理器。
            # 默认 None → 完全不碰 → 走 SDK 原有 _default_approval_handler，
            # 行为与抽取前逐字一致。
            if getattr(self, "_user_input_handler", None) is not None:
                try:
                    client._client._sync._approval_handler = self._user_input_handler
                    self.log.info("codex 已挂载用户问答处理器")
                except AttributeError:
                    self.log.warning("codex 版本不支持注入问答处理器，已忽略")
            try:
                if self._start_timeout is None:
                    await client.__aenter__()
                else:
                    await asyncio.wait_for(
                        client.__aenter__(), timeout=self._start_timeout
                    )
            except asyncio.TimeoutError:
                # 超时后子进程可能已半启动，尽力回收；但清理自身的失败绝不能
                # 掩盖「启动超时」这个根因，所以这里全程吞异常。
                self._loop = None
                self.log.error(
                    "codex agent 启动超时（%ss），已放弃等待", self._start_timeout
                )
                try:
                    await asyncio.wait_for(
                        client.__aexit__(None, None, None), timeout=5.0
                    )
                except Exception:  # noqa: BLE001
                    pass
                raise CodexServiceError(
                    f"codex 子进程启动超时（{self._start_timeout}s）"
                ) from None
            except BaseException:
                # 回滚循环记录，允许在正确的事件循环里重试 start()；
                # 半启动的 client 尚未挂到 self._codex，close() 无法回收，需就地清理。
                self._loop = None
                try:
                    await asyncio.wait_for(
                        client.__aexit__(None, None, None), timeout=5.0
                    )
                except BaseException:  # noqa: BLE001 - 清理失败不得掩盖原始异常
                    pass
                raise
            self._codex = client
        self.log.info("codex agent started")

    async def close(self) -> None:
        """关闭 codex 子进程（幂等）。请先退出所有 session。"""
        if self._codex is not None:
            # 取消并回收尚未完成的后台中断任务，避免 pending 任务告警
            tasks = [t for t in self._bg_tasks if not t.done()]
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._bg_tasks.clear()
            codex, self._codex = self._codex, None
            self._loop = None        # 允许 close 后在新事件循环中重新 start
            self._start_lock = None  # 同上：旧锁可能绑定旧循环，重新惰性创建
            await codex.__aexit__(None, None, None)
            self.log.info("codex agent closed")

    def set_user_input_handler(self, handler: Any) -> None:
        """动态挂载 / 卸载用户输入处理器（1.1.0）。

        SessionManager 在 runtime 已启动的情况下用它把「管理器级路由」同步到
        底层 SDK 的审批回调上。handler 为 None 时恢复 SDK 默认处理器。
        """
        self._user_input_handler = handler
        client = self._codex
        if client is None:
            return
        sync = getattr(getattr(client, "_client", None), "_sync", None)
        if sync is None:
            return
        if handler is not None:
            sync._approval_handler = handler
        else:
            default = getattr(sync, "_default_approval_handler", None)
            if callable(default):
                sync._approval_handler = default

    # ---------------- 会话状态（P0，包内通用会话抽象用） ----------------

    def _session_home(self) -> Path:
        """codex 会话归档目录：CODEX_HOME/sessions + archived_sessions。"""
        import os

        return Path(
            getattr(self, "_codex_home", None)
            or os.getenv("CODEX_HOME")
            or str(Path.home() / ".codex")
        )

    def session_home_exists(self, session_id: str) -> bool:
        """home 里是否已有该 thread 的持久化记录（给 SessionManager 判快路径）。"""
        from ..session_home import home_has_session

        return home_has_session(
            self._session_home(), session_id,
            ("sessions", "archived_sessions"),
        )

    def export_session(self, session_id: str, *, portable: bool = False) -> bytes:
        """导出会话 payload；非 portable 返回空（就地引用，快路径不打包）。"""
        if not portable:
            return b""
        if getattr(self, "_model_source", "custom") == "native":
            # native 复用官方 CODEX_HOME：不把用户目录里的会话/配置打包进
            # SessionState.payload（避免导出认证文件或跨用户复制会话）。
            return b""
        from ..session_home import pack_home

        return pack_home(self._session_home(), ("sessions", "archived_sessions"))

    def import_session(self, state: Any) -> None:
        """把 portable payload 解包回 CODEX_HOME（跨机恢复的慢路径）。"""
        if getattr(self, "_model_source", "custom") == "native":
            raise HarnessConfigError(
                "codex native 模式禁止导入会话 payload：避免覆盖官方 CODEX_HOME 中的配置/凭据"
            )
        from ..session_home import unpack_home

        unpack_home(getattr(state, "payload", b"") or b"", self._session_home())

    async def check_auth(self, *, timeout: float | None = None) -> Any:
        """用官方 ``AsyncCodex.account()`` 查询当前 Codex 账号状态。

        - 不发起真实模型请求、不登录/退出/刷新凭据（refresh_token 默认 False）；
        - 只在无法确认 / 超时 / 异常时返回 unknown；不伪造成功；
        - 返回值只含账号类型（chatgpt / api_key / amazon_bedrock / gcp），
          不含邮箱、Token 或凭据文件内容。
        """
        from ..auth import AuthCheckResult, AuthStatus

        base = {"backend": "codex", "model_source": self._model_source}
        async def _read() -> Any:
            await self.start()
            client = self._codex
            if client is None:
                raise RuntimeError("codex client is not started")
            return await client.account()

        try:
            if timeout is None:
                resp = await _read()
            else:
                resp = await asyncio.wait_for(_read(), timeout=float(timeout))
        except asyncio.TimeoutError:
            return AuthCheckResult(
                **base, status=AuthStatus.UNKNOWN,
                message=f"认证状态查询超时（{timeout}s）",
            )
        except ImportError:
            return AuthCheckResult(
                **base, status=AuthStatus.UNSUPPORTED,
                message="未安装 openai-codex SDK，无法查询认证状态",
            )
        except Exception as exc:  # noqa: BLE001 - 检测失败不伪造成功，也不回显 SDK 文本
            return AuthCheckResult(
                **base, status=AuthStatus.UNKNOWN,
                message=f"认证状态查询失败：{type(exc).__name__}",
            )
        account = getattr(resp, "account", None)
        requires = getattr(resp, "requires_openai_auth", None)
        if account is None:
            if requires is True:
                return AuthCheckResult(
                    **base, status=AuthStatus.UNAUTHENTICATED,
                    message="Codex 报告需要登录，但当前没有账号",
                )
            return AuthCheckResult(
                **base, status=AuthStatus.UNKNOWN,
                message="Codex 未返回账号信息，无法确认认证状态",
            )
        root = getattr(account, "root", account)
        if isinstance(root, dict):
            kind = root.get("type")
        else:
            kind = getattr(root, "type", None)
        if not kind:
            return AuthCheckResult(
                **base, status=AuthStatus.UNKNOWN,
                message="Codex 账号信息缺少类型，无法确认认证状态",
            )
        kind_s = str(kind)
        auth_method = {
            "chatgpt": "chatgpt",
            "apiKey": "api_key",
            "amazonBedrock": "amazon_bedrock",
            "gcp": "gcp",
        }.get(kind_s, kind_s)
        return AuthCheckResult(
            **base, status=AuthStatus.AUTHENTICATED, auth_method=auth_method,
        )

    async def __aenter__(self) -> "CodexAgent":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    def _client(self) -> AsyncCodex:
        if self._codex is None:
            raise CodexNotStartedError(
                "客户端未启动：请使用 'async with agent:' 或先 await agent.start()"
            )
        return self._codex

    def _check_loop(self) -> None:
        """检测跨事件循环复用。

        asyncio.Lock / Task 等原语绑定首次使用的事件循环；Django 中
        sync 视图（asgiref 专属循环）与 async 视图（ASGI 服务器循环）
        是两个不同的循环，同一 agent 混用会抛 'bound to a different
        event loop'。这里提前给出带指引的明确错误，而不是深层的
        RuntimeError。close() 会重置记录，允许新循环中重新 start。
        """
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif loop is not self._loop:
            raise CodexServiceError(
                "同一 agent 实例被跨事件循环使用（常见于 Django sync/async "
                "视图混用）。请统一视图类型，或为 sync 路径单独创建一个 "
                "CodexAgent 实例。"
            )

    # ---------------- 单轮调用 ----------------
    async def ask(
        self,
        prompt: str,
        *,
        # ---- 结构化输出（都不传则返回纯文本；同时给时 response_model 优先）----
        response_model: type | None = None,    # Pydantic 模型类，返回其实例
        output_schema: dict | None = None,     # 原生 JSON Schema，返回 dict / list
        # ---- 每请求动态覆盖（None = 用 __init__ 里的默认值）----
        model: str | None = None,              # 本次调用用哪个模型（线程级生效）
        effort: ReasoningEffort | None = None,
        sandbox: Sandbox | None = None,
        approval_mode: ApprovalMode | None = None,
        cwd: str | None = None,
        developer_instructions: str | None = None,
        # ---- 本轮输入附加项 ----
        skills: Sequence[Any] | None = None,   # SkillInput 序列；技能内容由 CLI 读取并注入上下文
        # ---- 行为控制 ----
        timeout: float | None = None,          # 秒；超时抛 CodexCallError 并中断 turn
    ) -> Any:
        """发起一次独立问答。

        每次调用自动创建一次性线程（ephemeral=True，不落盘历史），
        调用结束即释放；超时/取消/异常时尽力中断后台 turn。

        返回值：
            response_model 给定 -> 校验后的 Pydantic 实例
            output_schema  给定 -> 解析后的 dict（顶层为 array 的 schema 返回 list）
            都不给         -> 模型原始文本（str）
        """
        self._client()          # 未启动则在此提前报错，避免白做后续准备
        self._check_loop()
        record = CallRecord(prompt=prompt)
        t0 = time.perf_counter()
        # 统一的「本轮截止时间」：timeout 必须覆盖「开线程 + 建轮 + 执行」全过程。
        # 为什么在这里算而不是交给 _execute_turn —— 否则 thread_start 卡住时
        # timeout 形同虚设，任务会永久停在「进行中」（与 _execute_turn 注释
        # 宣称的口径不符）。用 is not None 判断，避免 timeout=0 被误当成不限时。
        deadline = t0 + timeout if timeout is not None else None
        # 1) 前置解析 schema：pydantic 缺失等配置错误在开线程之前暴露，
        #    避免白白创建一个线程才发现参数不合法（同时落一条失败记录，
        #    否则这类配置错误在 agent.records 里会完全看不到）
        schema = self._resolve_schema_recorded(
            record, t0, response_model, output_schema
        )
        # 2) 开一次性线程：ephemeral 不落盘，结束即弃，天然防泄漏
        thread = await self._start_thread(
            record,
            t0,
            deadline=deadline,
            model=model,
            sandbox=sandbox,
            approval_mode=approval_mode,
            cwd=cwd,
            ephemeral=True,
            developer_instructions=developer_instructions,
        )

        # 3) 在该线程上执行 turn（指标记录 / 结构化解析 / 异常收口都在里面）
        return await self._execute_turn(
            thread,
            prompt,
            record=record,
            t0=t0,
            deadline=deadline,
            schema=schema,
            response_model=response_model,
            effort=effort if effort is not None else self._default_effort,
            model=None,          # ask() 的 model 已在线程级生效，无需 turn 级重复
            timeout=timeout,
            skills=skills,
        )

    # ---------------- 多轮会话（复用同一线程）----------------
    def session(
        self,
        *,
        thread_id: str | None = None,
        model: str | None = None,
        effort: ReasoningEffort | None = None,
        sandbox: Sandbox | None = None,
        # 默认 deny_all（= SDK 的 AskForApproval.never，从不请求审批）。
        # 为什么不留 None 走 SDK 默认 auto_review（2026-10-30 实测）：
        #   auto_review 会把"高风险"命令交给自动审查员，不通过就返回
        #   「The request was rejected because it was considered high risk」——
        #   平台 worker 无人值守，这条路径只会让命令莫名被拒、任务莫名失败
        #   （案例：thesis 的 PPT 步模型读 docx 被拒，连续失败后产物为空）。
        #   沙箱本身已是 full-access，审批层无需再设闸。
        approval_mode: ApprovalMode | None = ApprovalMode.deny_all,
        developer_instructions: str | None = None,
        cwd: str | None = None,
        skills: Any = None,
        allow_user_input: bool = False,
    ) -> "CodexSession":
        """创建一个多轮会话上下文。

        用法一（新会话，同一线程连续多轮，保留上文）：

            async with agent.session(effort=ReasoningEffort.high) as chat:
                a1 = await chat.ask("第一问")
                a2 = await chat.ask("基于上面继续，第二问")

        用法二（恢复已有会话，用于返工续接）：

            async with agent.session(thread_id=step.thread_id) as chat:
                a2 = await chat.ask("上次哪里不满意，改成……")

        thread_id 语义：
            有值 → 恢复该线程，会话上下文原样回来；
            **此时 model / effort / sandbox / approval_mode / cwd 一律不生效**，
                   沿用原线程自己的设置（原因见 _resume_thread 的说明）。
            无值 → 新建线程，其余参数按下面语义生效。

        为什么恢复时不透传参数（重要）：
            __init__ 里已把 None 解析成了 agent 默认值（默认 Sandbox.read_only）。
            若把 self._sandbox 传给 thread_resume，会**覆盖**原线程的
            workspace_write，返工时模型就写不了文件 —— 而症状是"模型说写好了
            但文件不存在"，极难排查。approval_mode 同理（resume 侧该参数语义
            是"覆盖"，只有 None 才表示沿用）。

        cwd 与 ask() 语义一致：None 表示沿用客户端级（CodexConfig）的工作目录。

        skills 参数为什么收了却不用：
            业务层为了兼容 dsh（它的技能根是**进程级**启动参数，必须在建会话时
            就给）会在 `session(skills=...)` 里一并传进来。codex 的对应能力是
            **会话内**的 `CodexSession.apply_skills()`（走 `skills/extraRoots/set`），
            在建会话阶段还没有可用的 client 句柄，所以这里只接收、不处理 ——
            收到就忽略，避免上层为两个基座写两套调用顺序。
        """
        # 统一沙盒档位兼容：业务层可能传 SandboxLevel（字符串枚举）而非 SDK Sandbox。
        # 只做「字符串 → SDK 枚举」的归一，None 仍走 agent 默认（full_access），
        # 因此不改变任何现有调用行为。
        if sandbox is not None and not isinstance(sandbox, Sandbox):
            from ..backends.codex import sandbox_level_to_codex

            sandbox = sandbox_level_to_codex(sandbox)
        return CodexSession(self, thread_id=thread_id, model=model, effort=effort,
                            sandbox=sandbox,
                            approval_mode=approval_mode,
                            developer_instructions=developer_instructions,
                            cwd=cwd,
                            allow_user_input=allow_user_input)

    # ---------------- 流式调用 ----------------
    def stream(
        self,
        prompt: str,
        *,
        response_model: type | None = None,
        output_schema: dict | None = None,
        model: str | None = None,
        effort: ReasoningEffort | None = None,
        sandbox: Sandbox | None = None,
        approval_mode: ApprovalMode | None = None,
        cwd: str | None = None,
        developer_instructions: str | None = None,
        skills: Sequence[Any] | None = None,   # SkillInput 序列；见 _compose_run_input 的说明
        timeout: float | None = None,
        yield_items: bool = False,
    ) -> AsyncIterator[StreamChunk]:
        """流式执行一次问答，边跑边产出 StreamChunk（返回异步迭代器）。

        与 ask() 的区别：ask() 等整轮跑完才返回最终结果；stream() 每收到
        一段增量文本就 yield 一个 type="delta" 的块，适合 SSE / WebSocket
        实时推送；最后一个块 type="done"，携带最终解析结果与运行指标。

        实现要点（也是 ask() 不能直接复用 _execute_turn 的原因）：
        handle.stream() 只产出通知事件，不产出 TurnResult，final_response /
        usage / duration_ms 都得自己从 item/completed、turn/tokenUsage/updated、
        turn/completed 三类事件里攒出来，否则指标埋点与结构化解析会整体失效。
        这里保证攒出来的结果与 ask() 语义完全一致。

        用法：

            async for chunk in agent.stream(
                prompt, cwd=workspace, sandbox=Sandbox.workspace_write
            ):
                if chunk.type == "delta":
                    await sse_send(chunk.text)
                elif chunk.type == "done":
                    answer = chunk.result

        注意：
            - 这是普通方法（调用即校验），返回异步迭代器；未启动 agent、
              跨循环、schema 配置错误都会在调用时立刻抛出，而不是等到
              首次迭代才暴露——与 hub.stream() 的约定一致。
            - 若提前 break 退出，建议配合 await agen.aclose()，
              以便触发中断后台 turn（见 _stream_iter 的 GeneratorExit 分支）。
        """
        self._client()                      # 未启动则在此提前报错
        self._check_loop()
        record = CallRecord(prompt=prompt)
        t0 = time.perf_counter()
        schema = self._resolve_schema_recorded(
            record, t0, response_model, output_schema
        )
        return self._stream_iter(
            prompt,
            record=record,
            t0=t0,
            schema=schema,
            response_model=response_model,
            model=model,
            effort=effort,
            sandbox=sandbox,
            approval_mode=approval_mode,
            cwd=cwd,
            developer_instructions=developer_instructions,
            timeout=timeout,
            yield_items=yield_items,
            skills=skills,
        )

    async def _stream_iter(
        self,
        prompt: str,
        *,
        record: CallRecord,
        t0: float,
        schema: dict | None,
        response_model: type | None,
        model: str | None,
        effort: ReasoningEffort | None,
        sandbox: Sandbox | None,
        approval_mode: ApprovalMode | None,
        cwd: str | None,
        developer_instructions: str | None,
        timeout: float | None,
        yield_items: bool,
        skills: Sequence[Any] | None = None,
        thread: Any | None = None,
        handle_sink: Any = None,
    ) -> AsyncIterator[StreamChunk]:
        """（内部）流式执行的迭代器实现；`thread` 有值时复用该会话线程。

        `thread` 参数是 CodexSession.stream 续接流式用的口子：会话线程已在
        __aenter__ 建好，这里跳过 thread_start、直接在上面 turn —— 其余
        （事件循环 / delta 提取 / 指标攒取 / 收尾）与一次性流式完全一致。
        """
        # 截止时间以「发起本轮」为起点，覆盖 thread_start + thread.turn()
        # 建轮 + 收事件全过程。**必须在 _start_thread 之前算**：放在它后面时
        # thread_start 卡住不受 timeout 约束，与这里的承诺不符。
        # 用 is not None 判断，避免 timeout=0 被误当成「不限时」
        deadline = time.perf_counter() + timeout if timeout is not None else None
        # 线程创建放在生成器内：若 _start_thread 失败，record 已在它内部
        # 落账，这里不能进入 try/finally，否则会重复记录
        if thread is None:
            thread = await self._start_thread(
                record,
                t0,
                deadline=deadline,
                model=model,
                sandbox=sandbox,
                approval_mode=approval_mode,
                cwd=cwd,
                ephemeral=True,
                developer_instructions=developer_instructions,
            )
        else:
            # 复用会话线程（CodexSession.stream）：thread_start 已由 session 完成，
            # 这里补上 record 的 thread_id 落账（_start_thread 里才有这行）
            record.thread_id = thread.id

        handle: Any = None
        events: Any = None      # SDK 事件流；显式 aclose，不等 GC
        items: list[Any] = []
        usage: Any = None
        completed: Any = None
        finished = False        # 是否已收到 turn/completed（决定收尾时要不要中断）
        try:
            run_kwargs: dict[str, Any] = {}
            effective_effort = (
                effort if effort is not None else self._default_effort
            )
            if effective_effort is not None:
                run_kwargs["effort"] = effective_effort
            if schema is not None:
                run_kwargs["output_schema"] = schema

            handle = await self._with_deadline(
                thread.turn(_compose_run_input(prompt, skills), **run_kwargs), deadline
            )
            if handle_sink is not None:
                handle_sink(handle)      # 交给会话持有，供 cancel() 中断
            events = handle.stream()
            while True:
                # 逐个事件按剩余截止时间等待：既实现整体超时，又能在调用方
                # 取消或 stream 结束时及时退出，避免空转到超时才返回
                try:
                    event = await self._with_deadline(events.__anext__(), deadline)
                except StopAsyncIteration:
                    break

                payload = event.payload
                if isinstance(payload, AgentMessageDeltaNotification):
                    delta = getattr(payload, "delta", None)
                    if delta:
                        yield StreamChunk(type="delta", text=delta)
                elif isinstance(payload, ItemCompletedNotification):
                    if payload.turn_id == handle.id:
                        items.append(payload.item)
                        if yield_items:
                            yield StreamChunk(type="item", item=payload.item)
                elif isinstance(payload, ThreadTokenUsageUpdatedNotification):
                    if payload.turn_id == handle.id:
                        usage = payload.token_usage
                elif isinstance(payload, TurnCompletedNotification):
                    if payload.turn.id == handle.id:
                        completed = payload

            if completed is None:
                if handle is not None:
                    # 流结束了却没等到 completed：turn 可能仍在 CLI 侧运行，
                    # 尽力中断，避免后台继续消耗配额
                    await self._safe_interrupt(handle)
                raise CodexCallError(
                    f"未收到 turn/completed 事件（thread={thread.id}），"
                    "流式输出可能被中断"
                )

            finished = True     # turn 已结束，后续收尾不应再发 interrupt
            turn = completed.turn
            text = final_response_from_items(items)
            record.status = getattr(turn.status, "value", str(turn.status))
            record.duration_ms = getattr(turn, "duration_ms", None)
            self._fill_usage(record, usage)

            turn_error = getattr(turn, "error", None)
            if turn_error is not None:
                raise CodexCallError(
                    f"turn 失败（thread={thread.id}）: "
                    f"{self._error_message(turn_error)}"
                )

            # 与 ask() 对齐：非 completed（如 interrupted）不能当成功收尾，
            # 否则调用方会拿到一个「看似成功但没有内容」的结果
            if record.status != "completed":
                raise CodexCallError(
                    f"turn 未正常完成（thread={thread.id}）: "
                    f"status={record.status}"
                )

            self.log.info(
                "stream ok thread=%s status=%s sdk_ms=%s tokens(total)=%s",
                thread.id, record.status, record.duration_ms, record.total_tokens,
            )

            result: Any = text
            if schema is not None:
                result = self._parse_structured(text, response_model)
            yield StreamChunk(
                type="done",
                text=text,
                result=result,
                status=record.status,
                duration_ms=record.duration_ms,
                usage=usage,
            )
        except asyncio.CancelledError:
            # ⚠️ 与下面的 GeneratorExit 分支同一口径：**已经拿到 done 之后**的取消
            # 不能再发 interrupt（turn 已结束，那是多余的 RPC），更不能把已经是
            # completed 的 record 改写成 cancelled（会让调用记录的指标失真）。
            if not finished:
                record.status = "cancelled"
                record.error = "cancelled by caller"
                if handle is not None:
                    self._spawn_interrupt(handle)
            self.log.warning("stream cancelled thread=%s", thread.id)
            raise
        except GeneratorExit:
            # 调用方提前 break / aclose()：尽力中断后台 turn，避免继续消耗配额。
            # 但拿到 done 块之后再 break 属于正常收尾（turn 已经结束），
            # 此时不能再发 interrupt —— 那是多余的 RPC，还会在日志里刷警告。
            if not finished:
                record.status = "cancelled"
                record.error = "stream closed by caller"
                if handle is not None:
                    try:
                        self._spawn_interrupt(handle)
                    except RuntimeError as exc:
                        self.log.warning(
                            "stream 提前关闭，无法中断后台 turn: %s", exc
                        )
            raise
        except asyncio.TimeoutError as exc:
            record.status = "timeout"
            record.error = f"timeout after {timeout}s"
            if handle is not None:
                await self._safe_interrupt(handle)
            self.log.error("stream timeout thread=%s (%ss)", thread.id, timeout)
            raise CodexCallError(
                f"流式调用超时（{timeout}s）: prompt={prompt[:80]!r}"
            ) from exc
        except CodexServiceError as exc:
            if isinstance(exc, CodexStructuredOutputError):
                record.status = "parse_failed"
            else:
                record.status = record.status or "failed"
            record.error = str(exc)
            self.log.error("stream failed thread=%s: %s", thread.id, exc)
            raise
        except Exception as exc:  # SDK 层未知异常
            record.status = "failed"
            record.error = f"{type(exc).__name__}: {exc}"
            if handle is not None:
                await self._safe_interrupt(handle)
            self.log.exception("stream unexpected error thread=%s", thread.id)
            raise CodexCallError(
                f"SDK 流式调用异常（{type(exc).__name__}）: {exc}"
            ) from exc
        finally:
            # 显式关闭 SDK 事件流：它在自己的 finally 里 unregister_turn_notifications，
            # 拖到 GC 才关会让通知路由表里一直挂着这一轮
            if events is not None:
                try:
                    await events.aclose()
                except Exception:  # noqa: BLE001
                    self.log.debug("关闭事件流时出错（已忽略）", exc_info=True)
            self._finish_record(record, t0)

    # ---------------- 内部工具 ----------------
    async def _start_thread(
        self,
        record: CallRecord,
        t0: float,
        *,
        deadline: float | None = None,      # 本轮截止时间（perf_counter 基准）；None = 不限时
        model: str | None,
        sandbox: Sandbox | None,
        approval_mode: ApprovalMode | None,
        cwd: str | None,
        ephemeral: bool,
        developer_instructions: str | None,
    ) -> Any:
        """创建线程并统一处理 thread_start 阶段的异常与指标。

        ask() 与 stream() 共用：两条路径的线程参数解析、错误语义、
        指标记录保持一致，避免复制粘贴导致的行为漂移。

        deadline 为什么要由调用方传进来：thread_start 是「本轮」的第一步，
        它不受 timeout 约束时，调用方传的 timeout 会被整体绕过 —— 卡在这里的
        任务会永久停在「进行中」，而 worker 的租约心跳还在续期，僵尸回收也
        不会认领它（`_reap_zombies` 只在租约过期时才动手）。所以截止时间必须
        由调用方统一算好、一路传下来。
        """
        codex = self._client()
        try:
            thread = await self._with_deadline(
                codex.thread_start(
                    # 统一用 is not None 兜底：枚举类参数若存在「合法但 falsy」
                    # 的成员（如 none / 空串），`or` 会把它静默换成默认值
                    sandbox=(
                        sandbox if sandbox is not None else self._default_sandbox
                    ),
                    model=model if model is not None else self._default_model,
                    approval_mode=(
                        approval_mode
                        if approval_mode is not None
                        else self._default_approval_mode
                    ),
                    cwd=cwd,
                    ephemeral=ephemeral,
                    developer_instructions=(
                        developer_instructions
                        if developer_instructions is not None
                        else self._developer_instructions
                    ),
                ),
                deadline,
            )
        except asyncio.CancelledError:
            # 调用方取消（如 HTTP 客户端断开）：记录后原样上抛，绝不吞掉
            record.status = "cancelled"
            record.error = "cancelled during thread_start"
            self._finish_record(record, t0)
            raise
        except asyncio.TimeoutError as exc:
            # 与 _execute_turn 的超时语义对齐：归为 timeout 而非 failed，
            # 否则监控里「建线程超时」会被记成普通失败，看不出是超时问题
            record.status = "timeout"
            record.error = "thread_start 超时"
            self.log.error("thread_start timeout: 线程创建未在截止时间内完成")
            self._finish_record(record, t0)
            raise CodexCallError("创建线程超时（超出本轮 timeout）") from exc
        except Exception as exc:
            record.status = "failed"
            record.error = f"thread_start 失败: {type(exc).__name__}: {exc}"
            self.log.error("thread_start failed: %s", record.error)
            self._finish_record(record, t0)
            raise CodexCallError(f"创建线程失败: {exc}") from exc
        record.thread_id = thread.id
        return thread

    def _resolve_schema(
        self, response_model: type | None, output_schema: dict | None
    ) -> dict | None:
        """把 response_model / output_schema 归一为一份 JSON Schema。

        同时给定时 response_model 优先（其 model_json_schema() 生效）。
        pydantic 未安装却用了 response_model 时，在此处（开线程之前）抛错。
        """
        if response_model is None:
            return output_schema
        if not _HAS_PYDANTIC:
            raise CodexServiceError(
                "使用 response_model 需要安装 pydantic：pip install pydantic"
            )
        # pydantic v2 用 model_json_schema()；v1 用 schema()
        if hasattr(response_model, "model_json_schema"):
            return response_model.model_json_schema()
        return response_model.schema()  # type: ignore[attr-defined]  # pydantic v1

    def _resolve_schema_recorded(
        self,
        record: CallRecord,
        t0: float,
        response_model: type | None,
        output_schema: dict | None,
    ) -> dict | None:
        """解析 schema，并把配置类错误也落进调用记录。

        _resolve_schema 抛错时本轮压根不会创建线程，若不在这一层补记录，
        agent.records / last_record 就会漏掉这类失败（例如忘装 pydantic），
        监控口径不完整。
        """
        try:
            return self._resolve_schema(response_model, output_schema)
        except CodexServiceError as exc:
            record.status = "failed"
            record.error = str(exc)
            self._finish_record(record, t0)
            raise

    @staticmethod
    async def _with_deadline(awaitable: Any, deadline: float | None) -> Any:
        """在整体截止时间内 await 一个协程；deadline=None 表示不限时。

        统一 ask() 与 stream() 的超时口径：timeout 从「发起本轮」开始计算，
        覆盖 thread.turn() 建轮 + 等待结果/事件的全过程，而不是只覆盖后半段
        （否则建轮阶段卡住时 timeout 形同虚设）。
        """
        if deadline is None:
            return await awaitable
        remaining = deadline - time.perf_counter()
        return await asyncio.wait_for(
            awaitable, timeout=max(remaining, 0.001)
        )

    async def _execute_turn(
        self,
        thread: Any,                       # AsyncThread
        prompt: str,
        *,
        record: CallRecord,
        t0: float,
        schema: dict | None,
        response_model: type | None,
        effort: ReasoningEffort | None,
        model: str | None,                 # turn 级模型覆盖（session 场景使用）
        timeout: float | None,
        skills: Sequence[Any] | None = None,
        deadline: float | None = None,     # 调用方算好的本轮截止时间（优先使用）
        handle_sink: Any = None,           # 可选：把 turn 句柄交给会话，供 cancel()
    ) -> Any:
        """在给定线程上执行一轮 turn：跑模型、记指标、解析结构化输出。

        agent.ask()（一次性线程）与 CodexSession.ask()（复用线程）共用此逻辑，
        保证两条路径的监控、异常语义完全一致。

        deadline 优先用调用方传入的：它由 ask()/session().ask() 在**开线程之前**
        统一计算，从而覆盖「thread_start + 建轮 + 执行」全过程。未传时（直接
        调用本方法的内部路径）退化为从此刻开始算，保持向后兼容。
        """
        handle: Any | None = None
        # 与 stream() 统一口径：建轮阶段卡住同样会超时，而不是把 timeout
        # 全耗在等结果上
        if deadline is None and timeout is not None:
            deadline = time.perf_counter() + timeout
        try:
            run_kwargs: dict[str, Any] = {}
            if effort is not None:
                run_kwargs["effort"] = effort
            if model is not None:
                run_kwargs["model"] = model
            if schema is not None:
                run_kwargs["output_schema"] = schema

            # thread.turn() 立即返回句柄；超时/取消/异常后仍可 handle.interrupt()
            # 中断 CLI 侧仍在运行的 turn，避免后台继续消耗配额
            handle = await self._with_deadline(
                thread.turn(_compose_run_input(prompt, skills), **run_kwargs), deadline
            )
            if handle_sink is not None:
                handle_sink(handle)      # 交给会话持有，供 cancel() 中断
            try:
                result = await self._with_deadline(handle.run(), deadline)
            except RuntimeError as exc:
                # SDK 在 turn.status == failed 时会抛 RuntimeError
                # （openai_codex._run._raise_for_failed_turn），单独识别，
                # 免得被归到「未知 SDK 异常」并刷一整段堆栈
                raise CodexCallError(
                    f"turn 失败（thread={thread.id}）: {exc}"
                ) from exc

            record.status = getattr(result.status, "value", str(result.status))
            record.duration_ms = result.duration_ms
            self._fill_usage(record, getattr(result, "usage", None))

            if result.error is not None:
                raise CodexCallError(
                    f"turn 失败（thread={thread.id}）: "
                    f"{self._error_message(result.error)}"
                )

            # SDK 只在 failed 时抛错；interrupted 等非 completed 状态会正常
            # 返回结果，这里不拦就会把「没跑完的轮次」当成成功、返回空文本
            if record.status != "completed":
                raise CodexCallError(
                    f"turn 未正常完成（thread={thread.id}）: "
                    f"status={record.status}"
                )

            text = result.final_response or ""
            self.log.info(
                "turn ok thread=%s status=%s sdk_ms=%s tokens(total/in/out)=%s/%s/%s",
                thread.id, record.status, record.duration_ms,
                record.total_tokens, record.input_tokens, record.output_tokens,
            )

            if schema is None:
                return text
            return self._parse_structured(text, response_model)
        except asyncio.CancelledError:
            # 调用方取消（如 HTTP 客户端断开）：尽力中断后台 turn 后原样上抛。
            # 注意 CancelledError 继承自 BaseException，except Exception 兜不住，
            # 必须显式分支处理，且绝对不能吞掉（否则调用方的取消语义被破坏）。
            record.status = "cancelled"
            record.error = "cancelled by caller"
            if handle is not None:
                # 本协程已进入取消流程，后续 await 可能立即再次被取消，
                # 因此把中断提交为独立后台任务（持有引用防 GC）
                self._spawn_interrupt(handle)
            self.log.warning("turn cancelled thread=%s", thread.id)
            raise
        except asyncio.TimeoutError as exc:
            record.status = "timeout"
            record.error = f"timeout after {timeout}s"
            if handle is not None:
                await self._safe_interrupt(handle)
            self.log.error("turn timeout thread=%s (%ss)", thread.id, timeout)
            raise CodexCallError(
                f"调用超时（{timeout}s）: prompt={prompt[:80]!r}"
            ) from exc
        except CodexServiceError as exc:
            # 区分两类失败：turn 本身失败 vs turn 成功但结构化解析失败。
            # 后者 turn 已返回 completed，若不覆盖，监控里会看到
            # status=completed 却 error 非空的自相矛盾记录。
            if isinstance(exc, CodexStructuredOutputError):
                record.status = "parse_failed"
            else:
                record.status = record.status or "failed"
            record.error = str(exc)
            self.log.error("turn failed thread=%s: %s", thread.id, exc)
            raise
        except Exception as exc:  # SDK 层未知异常：同样尝试中断后台 turn 后收口
            record.status = "failed"
            record.error = f"{type(exc).__name__}: {exc}"
            if handle is not None:
                await self._safe_interrupt(handle)
            self.log.exception("turn unexpected error thread=%s", thread.id)
            raise CodexCallError(
                f"SDK 调用异常（{type(exc).__name__}）: {exc}"
            ) from exc
        finally:
            self._finish_record(record, t0)

    def _spawn_interrupt(self, handle: Any) -> None:
        """把中断操作提交为后台任务。

        用于本协程已被取消的场景：直接 await 会立即再次收到 CancelledError，
        独立任务则能在事件循环中继续执行完毕。持有引用防止任务被 GC。
        """
        task = asyncio.create_task(self._safe_interrupt(handle))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _safe_interrupt(self, handle: Any) -> None:
        """超时/异常后尽力中断后台 turn；失败/超时只记日志，不掩盖原异常。"""
        try:
            # interrupt 本身也可能卡住，用短超时兜底，避免阻塞异常处理路径
            await asyncio.wait_for(handle.interrupt(), timeout=5.0)
            self.log.warning(
                "turn interrupted: thread=%s turn=%s",
                handle.thread_id, handle.id,
            )
        except Exception as exc:  # noqa: BLE001
            self.log.warning(
                "interrupt 失败，turn 可能仍在后台运行: %s", exc
            )

    def _finish_record(self, record: CallRecord, t0: float) -> None:
        """落盘调用指标：更新最近记录并按上限截断，防止长服务内存膨胀。"""
        record.wall_time_ms = int((time.perf_counter() - t0) * 1000)
        self.last_record = record
        self.records.append(record)
        if len(self.records) > self._max_records:
            del self.records[: len(self.records) - self._max_records]

    @staticmethod
    def _error_message(error: Any) -> str:
        """从 TurnError 提取可读信息：message 为主，附上 codexErrorInfo 标签。

        注意 codex_error_info 是 `CodexErrorInfo`（RootModel 包装的联合类型），
        内层才是 `CodexErrorInfoValue` 枚举或 `*CodexErrorInfo` 变体模型，
        所以必须经 `.root` 取；直接在它上面取 `.message` 永远是 None。
        """
        message = getattr(error, "message", None)
        tag = CodexAgent._error_tag(getattr(error, "codex_error_info", None))
        if message and tag:
            return f"{message}（{tag}）"
        if message:
            return str(message)
        return str(error)

    @staticmethod
    def _error_tag(info: Any) -> str | None:
        """从 CodexErrorInfo 取一个可读的错误标签（如 usageLimitExceeded）。"""
        if info is None:
            return None
        node = getattr(info, "root", info)      # RootModel -> 内层联合成员
        if isinstance(node, Enum):
            return str(node.value)
        name = type(node).__name__
        # 变体模型类名形如 ResponseTooManyFailedAttemptsCodexErrorInfo，去掉尾巴
        return name[: -len("CodexErrorInfo")] or name

    @staticmethod
    def _fill_usage(record: CallRecord, usage: Any) -> None:
        """从 ThreadTokenUsage 提取 token 指标，字段缺失时静默跳过。

        参数直接收 usage 而非 TurnResult：流式路径下没有 TurnResult 对象，
        只有从 turn/tokenUsage/updated 通知里取到的 usage，两条路径共用此逻辑。
        """
        if usage is None:
            return
        last = getattr(usage, "last", None)
        if last is not None:
            record.input_tokens = last.input_tokens
            record.output_tokens = last.output_tokens
            record.cached_input_tokens = last.cached_input_tokens
        total = getattr(usage, "total", None)
        if total is not None:
            record.total_tokens = total.total_tokens
        record.model_context_window = getattr(usage, "model_context_window", None)

    @staticmethod
    def _parse_structured(
        text: str,
        response_model: type | None,
    ) -> Any:
        """把模型文本解析为 dict / list / Pydantic 实例；失败抛明确异常。

        顶层既支持对象也支持数组：output_schema 为 array 类型时，
        模型返回的顶层 [...] 同样能被解析并交给 response_model 校验。
        """
        data = extract_json_value(text)
        if data is None:
            raise CodexStructuredOutputError(
                "无法从模型回复中解析出 JSON 对象或数组，原始回复：\n" + text[:2000]
            )
        if response_model is not None:
            try:
                # pydantic v2 用 model_validate()；v1 用 parse_obj()
                if hasattr(response_model, "model_validate"):
                    return response_model.model_validate(data)
                return response_model.parse_obj(data)  # type: ignore[attr-defined]
            except Exception as exc:
                raise CodexStructuredOutputError(
                    f"JSON 未通过 {response_model.__name__} 校验: {exc}\n"
                    f"解析得到: {json.dumps(data, ensure_ascii=False)[:1000]}"
                ) from exc
        return data


# ---------------------------------------------------------------------------
# 多轮会话：复用同一线程，保留上下文
# ---------------------------------------------------------------------------
class CodexSession:
    """由 CodexAgent.session() 创建的会话上下文。

    线程在 __aenter__ 创建、__aexit__ 收尾；ask() 的每一轮都跑在
    同一个线程上（复用上下文），指标同样汇入 agent.records。
    """

    def __init__(
        self,
        agent: CodexAgent,
        *,
        thread_id: str | None = None,
        model: str | None,
        effort: ReasoningEffort | None,
        sandbox: Sandbox | None,
        approval_mode: ApprovalMode | None,
        developer_instructions: str | None,
        cwd: str | None = None,
        allow_user_input: bool = False,
    ) -> None:
        self._agent = agent
        self._thread_id = thread_id      # 待恢复的会话标识；None = 新建
        # 交互式会话（1.1.0）：审批策略改为 on-request + 用户审批人，
        # 命令/文件改动需要权限时经 _approval_handler 停下来问用户。
        self._allow_user_input = bool(allow_user_input)
        # 统一 is not None：避免把「合法但 falsy」的枚举成员静默换成默认值，
        # 让显式传参被无声吞掉
        self._model = model if model is not None else agent._default_model
        self._effort = effort if effort is not None else agent._default_effort
        self._sandbox = sandbox if sandbox is not None else agent._default_sandbox
        self._approval_mode = (
            approval_mode
            if approval_mode is not None
            else agent._default_approval_mode
        )
        self._developer_instructions = (
            developer_instructions
            if developer_instructions is not None
            else agent._developer_instructions
        )
        self._cwd = cwd
        self._thread: Any | None = None      # AsyncThread，__aenter__ 时创建
        self.thread_id: str | None = None
        self._current_handle: Any | None = None  # 当前在跑的 turn 句柄，供 cancel() 中断
        self.turn_count = 0
        # 最近一轮的调用指标（token / 耗时 / 状态）。
        # 刻意挂在 session 上，而不是让调用方读 agent.last_record：
        # agent 是进程级单例，多会话并发时 last_record 会被别的会话覆盖，
        # 导致指标串号（A 任务记到 B 任务的 token）。session 各自独立则无此问题。
        self.last_record: CallRecord | None = None

    async def __aenter__(self) -> "CodexSession":
        if self._thread is not None:
            raise CodexServiceError(
                "session 已启动，不能对同一 session 重复进入 async with"
            )
        self._agent._check_loop()
        codex = self._agent._client()

        if self._thread_id:
            # 恢复已有会话（返工续接）：上下文原样回来，本地参数一律不透传
            thread = await self._resume_thread(codex, self._thread_id)
        elif self._allow_user_input:
            thread = await self._start_thread_user_approval(codex)
        else:
            thread = await codex.thread_start(
                sandbox=self._sandbox,
                model=self._model,
                approval_mode=self._approval_mode,
                ephemeral=False,           # 多轮会话期间保留；退出时由 __aexit__ 归档回收
                developer_instructions=self._developer_instructions,
                cwd=self._cwd,             # 与 ask(cwd=) 对齐；None 表示沿用客户端级
            )

        self._thread = thread
        self.thread_id = thread.id
        self._agent.log.info(
            "session %s thread=%s",
            "resumed" if self._thread_id else "started",
            thread.id,
        )
        return self

    async def cancel(self, reason: str = "user") -> None:
        """中断当前会话正在跑的一轮（best-effort，幂等）。

        与平台取消的区别（重要）：
            平台层的取消是「Redis 标志 + 租约」——它决定任务要不要继续，
            但**管不到已经发出去的模型调用**。本方法直接 `handle.interrupt()`
            中断 CLI 侧仍在运行的 turn，让配额不再继续消耗。

        未在跑时调用是安全空操作（不抛错）。

        取消语义只作用于**当前 in-flight 的那一轮**（句柄由 _sink_handle 挂在
        session 上，ask/stream 结束时清空）。不设额外的「已取消」标记：
        标记若不复位会静默秒杀同一会话后续的合法调用（平台层踩过这个坑）。
        """
        handle = self._current_handle
        if handle is None:
            self._agent.log.info("cancel 时无进行中的 turn（空操作）: %s", reason)
            return
        await self._agent._safe_interrupt(handle)
        self._agent.log.info("会话已中断: thread=%s reason=%s", self.thread_id, reason)

    async def apply_skills(self, skill_dirs: Sequence[str]) -> dict[str, Any]:
        """把技能目录**显式**交给 codex，不再依赖 cwd / .git 的隐式发现。

        为什么需要它（2026-10-19 零配额探针 `skills/list` 实证）：
            codex 的技能来源只有两处 —— 用户级 `~/.agents/skills` 与
            `~/.codex/skills`，以及**最近 `.git` 祖先**下的 `.agents/skills`。
            cwd 的其它祖先一律不看：临时目录里只造 `.agents/skills` 时探针技能
            不出现，补一个 `.git` 目录后立刻出现。所以「把技能塞进某个上级目录」
            不是稳定契约。app-server 另提供 `skills/extraRoots/set` 可显式追加。

        语义与限制（都经探针确认）：
            - `extraRoots` 是**覆盖式 set**：`set([B])` 会把上次的 `[A]` 顶掉，
              `set([])` 回到基线 —— 所以每次下发必须是「本步完整集合」；
            - **不去重**：若技能已从用户级/仓库级被发现，再传同一目录会让它在
              清单里出现两次。故本方法先读现状、只补缺的；
            - 只作用于本 client 进程，不写 `~/.codex/config.toml`。

        Args:
            skill_dirs: 技能目录绝对路径列表（每个目录内含 SKILL.md）。

        Returns:
            dict: supported / requested / visible / missing / duplicates / reason。
        """
        codex = self._agent._client()
        requested: list[str] = []
        for raw_dir in skill_dirs or ():
            if not raw_dir:
                continue
            try:
                path = Path(str(raw_dir)).resolve()
            except OSError:
                continue
            if path.is_dir():
                requested.append(str(path))

        try:
            # 私有形态：SDK 未为这两个 RPC 生成包装，只能走底层透传。
            # 层级：CodexAgent._client() → AsyncCodex（包装）→ ._client（AsyncCodexClient）
            #       → ._sync（CodexClient，真正的 JSON-RPC 传输）。
            # 拿不到就明确报「不支持」，不要假装成功（否则又是静默降级）。
            wrapper = codex._client
            call = wrapper._call_sync
            raw = wrapper._sync._request_raw
        except AttributeError:
            return {
                "supported": False,
                "requested": requested,
                "visible": [],
                "missing": [],
                "duplicates": [],
                "alreadyVisible": [],
                "reason": "当前 SDK 未暴露底层 RPC（_request_raw 不存在）",
            }

        def _names(resp: Any) -> list[str]:
            out: list[str] = []
            for entry in (resp or {}).get("data") or []:
                for item in entry.get("skills") or []:
                    name = item.get("name")
                    if name:
                        out.append(str(name))
            return out

        params: dict[str, Any] = {"forceReload": True}
        if self._cwd:
            params["cwds"] = [str(Path(self._cwd).resolve())]

        try:
            # ① 先读现状：只用于「本来就在默认发现里」的提示，**不再**决定传不传
            before = _names(await call(raw, "skills/list", params))
            # 目录名 ≠ 技能名时以 SKILL.md 的 name 为准（frontmatter 才是契约）
            wanted = {_skill_name_from_dir(Path(p)): p for p in requested}
            already_visible = sorted(name for name in wanted if name in set(before))

            # ② 必须下发**完整集合**（覆盖式语义）
            #
            # ⚠️ 这里曾经是「只补缺的」（把 before 里已出现的跳过），2026-10-19
            #    实测证明那是错的：
            #        上一轮注入的根**也会**出现在 before 里 → 被当成「默认发现
            #        已有」→ 不下发 → 紧接着的 set 把它覆盖掉 → 技能静默丢失。
            #        复现：apply([A]) 后 apply([A, B]) → A 消失（探针
            #        `.workbuddy/tmp/probe_root_shape.py` 的 A+B 用例）。
            #    覆盖式 set 下，「当前要什么」必须一次表达完整，不能做增量。
            #
            #    那"重复注入会不会让同一技能出现两次"？会，但这个问题交给调用方：
            #    只把**默认发现之外**的根传进来（内置技能不传、用户技能放
            #    storage 下）。这样同一技能不会既被默认发现又被注入。
            await call(raw, "skills/extraRoots/set", {"extraRoots": requested})
            # ③ 回读校验：上一步的追加已被这次 set 清掉，沿用旧结果会把
            #    「其实已不可见」的技能报成可见（日志/排查会被误导）。
            visible = _names(await call(raw, "skills/list", params))
        except Exception as exc:  # noqa: BLE001 —— 技能是增强项，不能拖垮整步
            return {
                "supported": False,
                "requested": requested,
                "visible": [],
                "missing": [],
                "duplicates": [],
                "alreadyVisible": [],
                "reason": f"skills RPC 失败: {type(exc).__name__}: {exc}",
            }

        duplicates = sorted({n for n in visible if visible.count(n) > 1})
        missing = sorted(set(wanted) - set(visible))
        return {
            "supported": True,
            "requested": requested,
            "visible": visible,
            "missing": missing,
            "duplicates": duplicates,
            # 这些技能本来就在默认发现里（不在本次注入范围）→ 说明调用方多传了
            "alreadyVisible": already_visible,
            "reason": "",
        }

    # ---- 交互式审批线程（1.1.0）------------------------------------------

    async def _start_thread_user_approval(self, codex: AsyncCodex) -> Any:
        """新建线程：审批策略 = on-request，审批人 = user（停下来等用户决定）。

        公共 ``ApprovalMode`` 枚举只有 deny_all / auto_review 两档，没有
        「交给用户审批」这一档；这里按 SDK 生成的 wire 参数直接创建线程
        （与 ``AsyncCodex.thread_start`` 同一条底层 RPC），SDK 未暴露时回退
        到常规 thread_start（保持旧行为，不阻断对话）。
        """
        try:
            await codex._ensure_initialized()
            from openai_codex._sandbox import _sandbox_mode
            from openai_codex.api import AsyncThread
            from openai_codex.generated.v2_all import (
                ApprovalsReviewer,
                AskForApproval,
                AskForApprovalValue,
                ThreadStartParams,
            )

            params = ThreadStartParams(
                approval_policy=AskForApproval(root=AskForApprovalValue.on_request),
                approvals_reviewer=ApprovalsReviewer.user,
                sandbox=_sandbox_mode(self._sandbox),
                model=self._model,
                cwd=self._cwd,
                ephemeral=False,
                developer_instructions=self._developer_instructions,
            )
            started = await codex._client.thread_start(params)
            return AsyncThread(codex, started.thread.id)
        except Exception as exc:  # noqa: BLE001 - 私有接口变动时回退旧行为
            self._agent.log.warning(
                "创建用户审批线程失败，回退常规审批档位: %s: %s",
                type(exc).__name__, exc,
            )
            return await codex.thread_start(
                sandbox=self._sandbox,
                model=self._model,
                approval_mode=self._approval_mode,
                ephemeral=False,
                developer_instructions=self._developer_instructions,
                cwd=self._cwd,
            )

    async def _resume_thread_user_approval(
        self, codex: AsyncCodex, thread_id: str,
    ) -> Any:
        """恢复线程并显式覆盖为「用户审批」策略（否则沿用线程旧设置）。"""
        await codex._ensure_initialized()
        from openai_codex.api import AsyncThread
        from openai_codex.generated.v2_all import (
            ApprovalsReviewer,
            AskForApproval,
            AskForApprovalValue,
            ThreadResumeParams,
        )

        params = ThreadResumeParams(
            thread_id=thread_id,
            approval_policy=AskForApproval(root=AskForApprovalValue.on_request),
            approvals_reviewer=ApprovalsReviewer.user,
        )
        resumed = await codex._client.thread_resume(thread_id, params)
        return AsyncThread(codex, resumed.thread.id)

    async def _resume_thread(self, codex: AsyncCodex, thread_id: str) -> Any:
        """恢复已有会话线程（返工续接用）。

        实测结论（探针 core/codex/probe_resume.py，9/9 通过）：
            - 归档态**不能**直接 resume，CLI 会明确拒绝：
              "session xxx is archived. Run `codex unarchive xxx` to unarchive it first."
            - 先 thread_unarchive 再 resume 即可恢复，上下文完整保留
              （跨进程、连续多轮反复均已验证）
            - 因为 __aexit__ 退出即归档，"先 unarchive 再 resume" 实际是
              **主路径**，而不是边缘兜底

        为什么不解析错误码：
            -32600 是 JSON-RPC 的通用 invalid request，归档只是其中一种成因。
            把判断绑在错误码或错误文案上，provider / CLI 一升级就会静默失效。
            直接 try → except → unarchive → 重试，语义上永远成立。

        为什么一个参数都不传（重要）：
            原线程已记录自己的 cwd / sandbox / model / 审批模式，恢复时沿用它们
            才是正确语义。若透传本地的 self._sandbox（__init__ 已把 None 解析成
            默认的 read_only），会把原线程的 workspace_write 覆盖掉，返工就会出现
            "模型说写好了但文件不存在"这类极难排查的症状。

        Args:
            codex: 已启动的 AsyncCodex 客户端。
            thread_id: 待恢复的线程标识。

        Returns:
            AsyncThread: 恢复后的线程对象。

        Raises:
            Exception: 线程确实不存在等不可恢复的异常会原样上抛（重试时暴露）。
        """
        async def _resume_once() -> Any:
            if self._allow_user_input:
                try:
                    return await self._resume_thread_user_approval(codex, thread_id)
                except (ImportError, AttributeError) as exc:
                    self._agent.log.warning(
                        "用户审批恢复接口不可用，回退常规恢复: %s", exc,
                    )
                return await codex.thread_resume(thread_id)
            # 非交互恢复（1.1.2）：显式把审批模式恢复成本轮的默认档位。
            # 否则线程上次以「用户审批（on-request）」创建、这次改为关闭交互
            # 时，恢复出的线程仍沿用旧审批策略，SDK 默认处理器还会自动 accept。
            try:
                return await codex.thread_resume(
                    thread_id, approval_mode=self._approval_mode,
                )
            except TypeError:
                # 旧版 SDK 不支持 resume 时覆盖审批模式：沿用线程原设置
                return await codex.thread_resume(thread_id)

        try:
            return await _resume_once()
        except Exception as exc:  # noqa: BLE001
            # 最常见成因是线程处于归档态；其他成因（如线程不存在）会在重试时
            # 如实抛出，不会被这里吞掉
            self._agent.log.info(
                "resume 失败，按归档态处理并重试：thread=%s err=%s: %s",
                thread_id, type(exc).__name__, exc,
            )
            try:
                await codex.thread_unarchive(thread_id)
            except Exception as unarchive_exc:  # noqa: BLE001
                # unarchive 也失败（线程可能压根不存在）时，抛出**原始**异常：
                # 否则真实原因会被 "unarchive failed" 掩盖，排查时看不到
                # 真正的问题（比如线程早已被清理）。
                self._agent.log.warning(
                    "unarchive 失败，回抛原始 resume 异常：thread=%s err=%s",
                    thread_id, unarchive_exc,
                )
                raise exc from unarchive_exc
            return await _resume_once()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        thread_id, self.thread_id = self.thread_id, None
        self._thread = None
        if thread_id is None:
            return                      # __aenter__ 从未成功，没有线程可收尾
        self._agent.log.info(
            "session closed thread=%s turns=%d", thread_id, self.turn_count
        )
        # 持久线程（ephemeral=False）不会自动回收：不归档的话，每个会话都
        # 会在 CLI 子进程里留下一个常驻线程（连同全部对话上下文），长驻
        # 服务里无限累积。这里 best-effort 归档；agent 已关闭时跳过——
        # SDK 的客户端方法会静默重启子进程，反而在关闭路径上拉起新进程。
        codex = self._agent._codex
        if codex is None:
            return
        try:
            await asyncio.wait_for(codex.thread_archive(thread_id), timeout=5.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._agent.log.warning(
                "thread_archive 失败（thread=%s 可能残留在子进程）: %s",
                thread_id, exc,
            )

    async def ask(
        self,
        prompt: str,
        *,
        response_model: type | None = None,
        output_schema: dict | None = None,
        model: str | None = None,           # turn 级模型覆盖（只影响本轮）
        effort: ReasoningEffort | None = None,
        timeout: float | None = None,
        skills: Sequence[Any] | None = None,   # 本轮挂载的技能（SkillInput 序列）
    ) -> Any:
        """在当前会话线程上追问一轮，保留之前的上下文。

        结构化输出参数与 CodexAgent.ask() 语义一致。

        skills 为什么放在这里而不是 session()：
            技能是**逐轮输入项**（SDK 的 SkillInput 属于 InputItem），
            不是会话属性。同一会话的不同轮次可以挂不同技能。
        """
        if self._thread is None:
            raise CodexServiceError(
                "会话未启动：请使用 'async with agent.session() as chat:'"
            )
        if self._agent._codex is None:
            # agent 已被 close：SDK 层会静默重启子进程导致行为不可预期，
            # 这里前置拦截，提示正确的关闭顺序
            raise CodexNotStartedError(
                "agent 客户端已关闭：请先退出 session 再 close agent，"
                "或重新 'async with agent:' 后再使用"
            )
        self._agent._check_loop()
        record = CallRecord(prompt=prompt, thread_id=self.thread_id)
        t0 = time.perf_counter()
        # 与 CodexAgent.ask() 同口径：截止时间在本轮一发起就算好，交给
        # _execute_turn 使用（会话路径的 thread 已存在、无 thread_start 阶段，
        # 这里统一是为了让两条路径的 timeout 语义完全一致，不留特例）
        deadline = t0 + timeout if timeout is not None else None
        schema = self._agent._resolve_schema_recorded(
            record, t0, response_model, output_schema
        )
        try:
            result = await self._agent._execute_turn(
                self._thread,
                prompt,
                record=record,
                t0=t0,
                deadline=deadline,
                schema=schema,
                response_model=response_model,
                effort=effort if effort is not None else self._effort,
                model=model,
                timeout=timeout,
                skills=skills,
                handle_sink=self._sink_handle,
            )
        finally:
            self.turn_count += 1
            self._current_handle = None
            self.last_record = record      # 供调用方取本轮 token / 耗时（session 级隔离）
        return result

    def _sink_handle(self, handle: Any) -> None:
        """把当前 turn 句柄存到会话上；cancel() 用它中断。"""
        self._current_handle = handle

    async def stream(
        self,
        prompt: str,
        *,
        effort: ReasoningEffort | None = None,
        timeout: float | None = None,
        skills: Sequence[Any] | None = None,
        yield_items: bool = False,
    ) -> AsyncIterator[StreamChunk]:
        """在当前会话线程上**流式**追问一轮（与 ask 同语义，边跑边产出增量）。

        与 ask() 的差别只在产出时机：ask 等整轮跑完返回最终文本；stream 逐段
        yield StreamChunk（type=delta 文本增量 / item 工具调用 / done 最终结果），
        适合 SSE / WebSocket 实时推送。指标（last_record）与 turn_count 收尾
        和 ask 完全一致。

        为什么**没有** model / sandbox / cwd 参数：会话线程已在 session()
        建线程时把它们固化（模型沿用线程创建时的值，与「恢复线程沿用原模型」
        的语义一致），流式追问不能也无需改变它们。effort 是 turn 级参数，保留。
        """
        if self._thread is None:
            raise CodexServiceError(
                "会话未启动：请使用 'async with agent.session() as chat:'"
            )
        if self._agent._codex is None:
            # agent 已被 close：SDK 层会静默重启子进程导致行为不可预期
            raise CodexNotStartedError(
                "agent 客户端已关闭：请先退出 session 再 close agent，"
                "或重新 'async with agent:' 后再使用"
            )
        self._agent._check_loop()
        record = CallRecord(prompt=prompt, thread_id=self.thread_id)
        t0 = time.perf_counter()
        try:
            async for chunk in self._agent._stream_iter(
                prompt,
                record=record,
                t0=t0,
                schema=None,
                response_model=None,
                model=None,
                effort=effort if effort is not None else self._effort,
                sandbox=None,
                approval_mode=None,
                cwd=None,
                developer_instructions=None,
                timeout=timeout,
                yield_items=yield_items,
                skills=skills,
                thread=self._thread,      # 复用会话线程，不重新 thread_start
                handle_sink=self._sink_handle,
            ):
                yield chunk
        finally:
            self.turn_count += 1
            self._current_handle = None
            self.last_record = record

    def stream_events(
        self,
        prompt: str,
        *,
        effort: ReasoningEffort | None = None,
        timeout: float | None = None,
        skills: Sequence[Any] | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """统一事件协议（v1）流式追问 —— 见 :mod:`agent_harness.events`。

        与 ``stream(yield_items=True)`` 同源（复用同一套 ``_stream_iter``，旧流
        逐字不变），只是把 delta / item / done 块归一成可 ``to_wire()`` 的
        ``AgentEvent``。新增旁路，供业务按消费者逐步迁移（双轨运行）。
        """
        session_id = str(self.thread_id or "")
        turn_id = (
            f"{session_id}:turn-{self.turn_count + 1}"
            if session_id else f"turn-{self.turn_count + 1}"
        )
        return iter_agent_events(
            self.stream(
                prompt,
                effort=effort,
                timeout=timeout,
                skills=skills,
                yield_items=True,
            ),
            backend="codex",
            session_id=session_id,
            turn_id=turn_id,
        )

    async def enforce_skill_selection(
        self,
        roots: Any = (),
        *,
        keep_system_skills: bool = False,
    ) -> dict[str, Any]:
        """按 ``roots`` 收敛技能开关：本轮注入根之内 = 启用，其余 = 禁用（仅 codex）。

        为什么 ``apply_skills`` 不够：``skills/extraRoots/set`` 只能追加根，排不掉
        codex 自带系统技能（``CODEX_HOME/skills/.system``）的默认发现 —— 不勾也
        照样「全部能用」。本方法经 SDK 的 ``skills/config/write`` 逐轮收敛；空
        ``roots`` 也会把非系统技能关掉。``keep_system_skills=True`` 保留系统技能。

        ⚠️ SDK 未为这两个 RPC 生成封装，只能走 ``_client()._client`` 的私有路径；
        整段收进包内，SDK 升级改名时只在这里降级为 ``supported=False``，不再
        扩散到业务代码。
        """
        try:
            wrapper = self._agent._client()._client
            call = wrapper._call_sync
            raw = wrapper._sync._request_raw
        except Exception as exc:  # noqa: BLE001 - 基座未起 / SDK 改动都降级
            return {
                "supported": False, "enabled": [], "changed": 0,
                "reason": f"SDK 未暴露技能 RPC: {type(exc).__name__}: {exc}",
            }
        cwd = str(self._cwd or "")

        async def _list(cwds: list[str]) -> Any:
            return await call(raw, "skills/list", {"forceReload": True, "cwds": cwds})

        async def _write(path: str, enabled: bool) -> Any:
            return await call(raw, "skills/config/write", {"enabled": enabled, "path": path})

        return await _enforce_skill_selection(
            list_skills=_list,
            write_skill=_write,
            roots=roots,
            cwd=cwd,
            keep_system_skills=keep_system_skills,
        )


# ---------------------------------------------------------------------------
# 流式结果还原：从攒下的 thread item 中取最终回复文本
# ---------------------------------------------------------------------------
def final_response_from_items(items: list[Any]) -> str:
    """从流式攒下的 thread item 里还原最终回复文本。

    取法与 SDK 内部 _run._final_assistant_response_from_items 等价：倒序找
    最后一个 phase=final_answer 的 agent message；若全都没有显式标注
    final_answer，则退而取最后一个未标注 phase 的 agent message。

    这里刻意不 import SDK 的私有实现——那是下划线开头的内部函数，
    一旦改名或移除本模块就会崩溃；等价重写只有十几行，风险更可控。
    """
    fallback: str | None = None
    for item in reversed(items):
        thread_item = item.root if hasattr(item, "root") else item
        if not isinstance(thread_item, AgentMessageThreadItem):
            continue
        if thread_item.phase == MessagePhase.final_answer:
            return thread_item.text
        if thread_item.phase is None and fallback is None:
            fallback = thread_item.text
    return fallback or ""


def summarize_thread_item(item: Any) -> str:
    """把 codex 的 ThreadItem 压成一行「在干什么」，用于工作台的过程展示。

    只挑对使用者有信息量的几类；其余（reasoning / plan / 图片 / 睡眠 / 上下文
    压缩 / review 模式切换…）返回空串，调用方据此跳过 —— 不往界面上灌噪音。

    为什么按 `type` 字面量分支、而不是 import 每个类做 isinstance：ThreadItem
    有十几种、SDK 每次升级都可能新增；字符串分支能让未知种类**安全降级**
    （返回空串），不会因为 SDK 多了一种 item 就让调用方崩掉。

    Args:
        item: SDK 的 ThreadItem（RootModel 包装，实际成员在 `.root`）。

    Returns:
        str: 形如 `运行命令 · ls -la`；无可展示信息时返回空串。
    """
    thread_item = item.root if hasattr(item, "root") else item
    kind = str(getattr(thread_item, "type", "") or "")

    if kind == "commandExecution":
        # 先把绝对路径压成文件名再截断 —— 与 dsh 侧同一套规则（core.text），
        # 否则两个基座的摘要风格会不一致（这里曾经只截断、不压路径）
        command = _truncate_line(
            _shorten_paths(getattr(thread_item, "command", "")), 200
        )
        exit_code = getattr(thread_item, "exit_code", None)
        # 退出码只在**非零**时提示：成功的命令不必打扰使用者
        suffix = f"（退出码 {exit_code}）" if exit_code not in (None, 0) else ""
        return f"运行命令 · {command}{suffix}" if command else "运行命令"

    if kind == "fileChange":
        changes = getattr(thread_item, "changes", None) or []
        # 路径只留末两段：完整路径动辄上百字符，界面上一行放不下，
        # 而使用者真正关心的是「在动哪个文件」（与 dsh 侧摘要同口径）
        names = [
            _short_path(getattr(change, "path", ""))
            for change in list(changes)[:5]
            if getattr(change, "path", None)
        ]
        detail = "、".join(names)
        if len(changes) > 5:
            detail = f"{detail} 等 {len(changes)} 个文件" if detail else f"{len(changes)} 个文件"
        return f"修改文件 · {detail}" if detail else "修改文件"

    if kind in ("mcpToolCall", "dynamicToolCall"):
        tool = str(getattr(thread_item, "tool", None) or "工具")
        server = getattr(thread_item, "server", None)
        return f"调用工具 · {server}/{tool}" if server else f"调用工具 · {tool}"

    if kind == "webSearch":
        query = _truncate_line(getattr(thread_item, "query", ""), 120)
        return f"联网搜索 · {query}" if query else "联网搜索"

    if kind == "collabAgentToolCall":
        return "协作子 Agent"
    if kind == "subAgentActivity":
        return "子 Agent 活动"
    if kind == "imageGeneration":
        return "生成图片"
    if kind == "imageView":
        return "查看图片"

    return ""


# ---------------------------------------------------------------------------
# JSON 提取：容忍 markdown 代码块 / 前后缀噪声；顶层对象或数组均可
# ---------------------------------------------------------------------------
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json_value(text: str) -> dict | list | None:
    """从模型回复文本中提取第一个 JSON 对象或数组。

    依次尝试：整体解析 -> markdown 代码块 -> 括号配对截取。
    全部失败返回 None。顶层为数组的 schema（type: array）同样支持。
    """
    text = text.strip()

    # 1) 整体就是 JSON
    try:
        value = json.loads(text)
        return value if isinstance(value, (dict, list)) else None
    except json.JSONDecodeError:
        pass

    # 2) markdown 代码块里藏着 JSON
    for match in _FENCE_RE.finditer(text):
        try:
            value = json.loads(match.group(1).strip())
            if isinstance(value, (dict, list)):
                return value
        except json.JSONDecodeError:
            continue

    # 3) 括号配对截取：对每个非字符串内的 { / [ 起点，
    #    截取一段与起始括号同类型且配平的片段再解析
    for start in _container_starts(text):
        span = _balanced_span(text, start)
        if span is None:
            continue
        try:
            value = json.loads(span)
            if isinstance(value, (dict, list)):
                return value
        except json.JSONDecodeError:
            continue
    return None


def _container_starts(text: str) -> list[int]:
    """找出所有不在字符串字面量内的 { 和 [ 位置（一次线性扫描）。"""
    starts: list[int] = []
    in_string = False
    escape = False
    for i, ch in enumerate(text):
        if in_string:
            # 转义只在字符串内部有意义：纯文本里的反斜杠（如 Windows 路径
            # C:\Users）不该吞掉下一个字符，否则会误判引号的开合
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "{[":
            starts.append(i)
    return starts


def _balanced_span(text: str, start: int) -> str | None:
    """截取从 start 开始、与起始括号同类型且配平的片段；无法配平返回 None。

    只对与起始字符同类型的括号计数（字符串感知）：
      起始 { 时 {"a": [1,2]} 中的 [ ] 属于内层，不影响 { } 配平；
      起始 [ 时 [{"a":1}] 中的 { } 同理。非法交叉（如 {]）会因
      json.loads 失败而被外层跳过。
    """
    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            # 同上：转义只在字符串内生效，避免文本里的反斜杠污染引号状态
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


# ---------------------------------------------------------------------------
# 冒烟测试：python -m core.codex.service（会真实请求模型并消耗配额）
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import sys

    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")

    if not _HAS_PYDANTIC:
        print("冒烟测试需要 pydantic（结构化输出演示）：pip install pydantic")
        raise SystemExit(1)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    class Answer(BaseModel):  # type: ignore[misc]
        summary: str

    async def _demo() -> None:
        async with CodexAgent(default_effort=ReasoningEffort.low) as agent:
            # 1) 结构化输出：自动派生 JSON Schema 并校验
            answer = await agent.ask(
                "用一句话解释 Python 的 GIL 是什么。",
                response_model=Answer,
                timeout=120,
            )
            print("结构化结果:", answer.summary)

            # 2) 纯文本输出
            text = await agent.ask("用一句话说明 asyncio 的适用场景。")
            print("文本结果:", text)

            # 3) 流式输出：逐段增量打印，末尾拿到结构化结果
            print("流式输出: ", end="")
            async for chunk in agent.stream(
                "用一句话说明什么是事件循环。", response_model=Answer
            ):
                if chunk.type == "delta":
                    print(chunk.text, end="", flush=True)
                elif chunk.type == "done":
                    print(f"\n流式结构化结果: {chunk.result.summary}")

            # 4) 多轮会话：同一线程保留上下文
            async with agent.session() as chat:
                await chat.ask("记住数字 42。")
                echo = await chat.ask("我刚才让你记住的数字是多少？只回答数字。")
                print("会话追问:", echo)

            # 5) 调用指标
            for i, rec in enumerate(agent.records, 1):
                print(
                    f"[{i}] {rec.status} wall={rec.wall_time_ms}ms "
                    f"sdk={rec.duration_ms}ms tokens={rec.total_tokens}"
                )

    raise SystemExit(asyncio.run(_demo()))
