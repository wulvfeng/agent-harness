"""AcpRuntime（阶段 C，1.7 生命周期/能力协商/恢复分类修复）。

一个 AcpRuntime = 一个 ACP 子进程（官方 SDK spawn_agent_process 管理的
ClientSideConnection）。start() 懒启动子进程 + initialize 握手；session()
返回 AcpSession（每个 thread_id 一个 ACP session）；close() 幂等关闭连接与
子进程（含 Windows 后代清理，见 transport.terminate_process_tree）。

关键纪律：
- start() 并发安全、close() 幂等；初始化/会话创建/恢复/关闭全部有界等待；
- 协商能力按实例保存（AcpNegotiatedCapabilities），绝不写回全局注册表；
- 会话安全状态（取消未确认/连接故障）按**真实原生 session ID** 管理，
  多个包装对象共享同一锁与安全状态；
- load_session 按异常分类：仅「不支持 / 会话不存在」返回可解释的新建信号，
  认证/权限/连接/协议错误一律抛 AcpResumeError，不得静默新建。
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import logging
import os
from contextlib import contextmanager, suppress
from typing import Any, Iterator
from urllib.parse import parse_qsl, unquote, urlsplit

from .capabilities import AcpNegotiatedCapabilities, parse_initialize_response
from .client import UpdateRouter
from .config import (
    auth_method_id,
    close_timeout,
    max_sessions,
    mcp_servers_config,
    permission_handler,
    permission_timeout,
    queue_max_bytes,
    queue_maxsize,
    session_close_policy,
    session_timeout,
    start_timeout,
)
from .permissions import build_client_handler
from .presets import AcpPreset, resolve_launch_env, resolve_preset
from .session import AcpSession, AcpSessionConflictError
from .transport import (
    AcpResumeError,
    classify_resume_error,
    initialize_connection,
    require_sdk,
    spawn_agent,
)
from ...errors import HarnessTurnFailedError, HarnessUnsupportedCapabilityError

logger = logging.getLogger(__name__)

_UNSET_CLOSE_TOKEN = object()


class AcpRuntime:
    """ACP 基座运行时（满足 AgentRuntime 协议）。"""

    def __init__(
        self,
        backend: str,
        config: dict[str, Any] | None = None,
        logger_: Any = None,
    ) -> None:
        self.backend = backend
        self.config = config or {}
        self._log = logger_ or logger
        from ...model_source import (
            ModelSource,
            model_source_from_config,
            validate_native_conflicts,
        )
        self._model_source = model_source_from_config(self.config)
        if self._model_source is ModelSource.NATIVE:
            # native：不注入 custom 模型连接 / 凭据环境；认证交给 Agent 自己。
            validate_native_conflicts(backend, self.config, allow_model=False)
        self._preset: AcpPreset = resolve_preset(backend, self.config)
        self._max_sessions = max_sessions(self.config)
        self._router = UpdateRouter(
            maxsize=queue_maxsize(self.config),
            max_bytes=queue_max_bytes(self.config),
        )
        self._spawned: Any = None  # transport.AcpSpawned
        self._sessions: dict[str, AcpSession] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        #: 第六轮 P1-1：按原生 sessionId 跟踪活动上下文与在途轮次引用；
        # 仅最后一个引用释放时才清理共享队列/锁/缓存。
        self._active_contexts: dict[str, set[AcpSession]] = {}
        self._active_turns: dict[str, set[AcpSession]] = {}
        #: 按原生 session ID 记录不可安全复用的会话（取消未确认 / 连接故障）；
        # 有界 LRU + 分代：容量耗尽后提升代际，旧代 ID 统一保守不可恢复，
        # 不会因有限内存淘汰而重新信任被隔离的 ID（P1-1）。
        self._unsafe_sessions: set[str] = set()
        self._unsafe_order: collections.deque[str] = collections.deque()
        self._unsafe_max = self._max_unsafe_sessions()
        self._unsafe_epoch = 0
        #: 固定大小布隆过滤器（64KB）：跨代记住曾被隔离的 ID 哈希，防止有限
        #: 内存淘汰后 new_session 返回重复旧 ID 时把风险标记清除/重新信任。
        self._unsafe_bloom = bytearray(65536)
        #: 当前代际内新建/确认安全会话（有界 LRU；缺失即保守视为不可恢复）
        self._safe_epochs: collections.OrderedDict[str, int] = collections.OrderedDict()
        self._safe_epochs_max = max(
            64, self._unsafe_max * 4, self._max_sessions * 4,
        )
        self._session_seq = 0
        self._started = False
        self._closing = False
        self._closing_count = 0
        #: 活跃 close() 的内部清理任务（start 等待关停完成时使用，不持锁等待）
        self._close_tasks: set[asyncio.Task[Any]] = set()
        #: 正在执行最终远端/本地清理的会话 ID → 归属令牌（仅持有者可清除）
        self._closing_sids: dict[str, object] = {}
        #: 仅在途（inflight）远端关闭操作：sid -> {spawned, conn, task, status, error_type, token}。
        #: 完成后立即移除至紧凑终态表，不长期持有已结束 Task / conn / spawned。
        # Only live recovery calls retain a token. Closing an ID invalidates its batch.
        self._recoveries: dict[str, set[object]] = {}
        self._close_records: dict[str, dict[str, Any]] = {}
        #: 已终态去重信息（紧凑、有界 LRU；不含 Task/conn/spawned）
        self._close_done: collections.OrderedDict[str, dict[str, str]] = collections.OrderedDict()
        self._close_done_max = max(64, min(4096, self._max_sessions * 4))
        #: 固定大小布隆（64KB，每物理连接生命周期）：终态记录淘汰后仍能识别
        #: 历史已关闭 ID，避免无条件重发旧 close；新会话生命周期通过
        #: `_fresh_close_ids` / 关闭令牌显式强制发送，不受误判影响。
        self._closed_bloom = bytearray(65536)
        #: 新建/加载/恢复成功的近期会话 ID（有界）：保证新生命周期关闭不被去重误跳
        self._fresh_close_ids: collections.OrderedDict[str, None] = collections.OrderedDict()
        self._fresh_close_max = self._close_done_max
        #: `_close_locked` 清理活跃会话时临时强制发送（不依赖 wrapper 令牌）
        self._force_close_ids: set[str] = set()
        self._lifecycle_lock = asyncio.Lock()
        #: 生命周期代际：close 时递增；旧本地句柄永久失效（P1-1 第五轮）
        self._generation = 0
        # P1-8：静态声明（由注册表在 build 后注入）+ 实例协商结果（三层能力）
        self._declared_capabilities: Any = None
        self.initialize_response: Any = None
        self.negotiated_capabilities: AcpNegotiatedCapabilities = AcpNegotiatedCapabilities()
        # P2-4：会话退出策略（auto/close/keep）
        self.session_close_policy = session_close_policy(self.config)
        # P1-6：显式 MCP 服务器清单（校验后在 new/load/resume 时传给 Agent）
        self._raw_mcp_servers = mcp_servers_config(self.config)

    def _max_unsafe_sessions(self) -> int:
        raw = None
        try:
            section = self.config.get("acp") if isinstance(self.config.get("acp"), dict) else self.config
            raw = section.get("max_unsafe_sessions")
        except Exception:  # noqa: BLE001
            raw = None
        try:
            val = int(raw) if raw is not None else 4096
        except (TypeError, ValueError):
            val = 4096
        return max(16, val)

    def _adapter_hint(self) -> str:
        if self.backend == "codex-acp":
            return (
                "请安装 @agentclientprotocol/codex-acp 适配器，或通过 "
                "acp.codex_acp_command / acp.codex_acp_args 指定可执行文件与参数"
            )
        if self.backend == "dsh-acp":
            return (
                "请安装 deepseek-harness-sdk（提供 dsh 命令），或通过 "
                "acp.dsh_command 指定 dsh 可执行文件路径"
            )
        return ""

    # ---- 能力 ----------------------------------------------------------

    def set_declared_capabilities(self, capabilities: Any) -> None:
        """注册表注入静态能力声明（仅影响本实例，不回写全局 spec）。"""
        self._declared_capabilities = capabilities

    @property
    def declared_capabilities(self) -> Any:
        if self._declared_capabilities is not None:
            return self._declared_capabilities
        from .capabilities import default_acp_capabilities

        return default_acp_capabilities()

    @property
    def effective_capabilities(self) -> Any:
        """当前实例的**有效能力**（静态声明 ∩ 握手协商 ∩ 宿主允许）。"""
        from ...capabilities import effective_capabilities

        return effective_capabilities(
            self.declared_capabilities, self.negotiated_capabilities,
        )

    @property
    def auth_methods(self) -> tuple[str, ...]:
        return tuple(self.negotiated_capabilities.auth_methods)

    async def check_auth(self, *, timeout: float | None = None) -> Any:
        """标准 ACP 没有认证状态查询接口 → 明确 unsupported（不猜测）。"""
        from ...auth import AuthCheckResult, AuthStatus

        return AuthCheckResult(
            backend=self.backend,
            model_source=self._model_source.value,
            status=AuthStatus.UNSUPPORTED,
            message="ACP 协议未提供认证状态查询接口（认证方式见 auth_methods）",
        )

    # ---- 生命周期 ------------------------------------------------------

    async def start(self) -> None:
        """启动子进程并完成 initialize（并发安全、幂等）。

        P1-2（第八轮）：若已观察到关停开始（`_closing` 或内部清理任务未结束），
        必须先在锁外等待关停完成，再竞争生命周期锁并启动，避免持锁等待或
        在关停任务尚未拿到锁时提前返回旧状态。
        """
        while True:
            await self._wait_for_close_completion()
            await self._lifecycle_lock.acquire()
            retry = False
            try:
                if self._closing:
                    retry = True
                elif self._started:
                    return
                else:
                    await self._start_locked()
                    return
            finally:
                self._lifecycle_lock.release()
            if retry:
                continue

    async def _wait_for_close_completion(self) -> None:
        """等待所有已开始的关停清理任务完成（不持生命周期锁）。"""
        while self._closing or any(
            not t.done() for t in list(self._close_tasks)
        ):
            tasks = [t for t in list(self._close_tasks) if not t.done()]
            if tasks:
                await asyncio.gather(
                    *[asyncio.shield(t) for t in tasks],
                    return_exceptions=True,
                )
                continue
            if self._closing and self._closing_count <= 0:
                self._closing = False
                break
            await asyncio.sleep(0)

    async def _start_locked(self) -> None:
        """在持有生命周期锁时执行实际启动/握手。"""
        require_sdk()
        # P2-3：启动环境与身份计算共用同一份有效配置解析
        env = resolve_launch_env(self.backend, self.config, self._preset)

        handler = build_client_handler(
            self._router,
            permission_handler(self.config),
            permission_timeout=permission_timeout(self.config),
        )
        spawned = None
        failure: BaseException | None = None
        timed_out = False
        try:
            spawned = await spawn_agent(
                handler,
                self._preset.command,
                self._preset.args,
                env,
                start_timeout=start_timeout(self.config),
                secrets=self._collect_secrets(env),
            )
            init_resp = await initialize_connection(
                spawned.conn, timeout=start_timeout(self.config),
            )
            # P1-8：解析真实 SDK InitializeResponse → 结构化协商能力
            self.initialize_response = init_resp
            self.negotiated_capabilities = parse_initialize_response(init_resp)
            method_id = auth_method_id(self.config)
            if method_id:
                await asyncio.wait_for(
                    spawned.conn.authenticate(method_id=method_id),
                    timeout=start_timeout(self.config),
                )
        except asyncio.TimeoutError as exc:
            failure = exc
            timed_out = True
        except Exception as exc:  # noqa: BLE001 - 分类后重抛脱敏错误
            failure = exc
        if failure is not None:
            if spawned is not None:
                await spawned.close(timeout=close_timeout(self.config))
            if timed_out:
                raise RuntimeError(
                    f"ACP 启动/握手超时（{start_timeout(self.config)}s）"
                ) from None
            exc = failure
            if isinstance(exc, (RuntimeError, ImportError, TimeoutError)):
                safe = self._redact_text(exc) or type(exc).__name__
                hint = self._adapter_hint()
                if hint and "启动失败" in safe:
                    raise RuntimeError(f"{safe}；{hint}") from None
                raise RuntimeError(safe) from None
            reason = classify_resume_error(exc)
            if reason == "auth":
                raise AcpResumeError(
                    "auth",
                    "ACP 启动认证失败（auth_methods="
                    f"{self.auth_methods}）: {type(exc).__name__}: "
                    f"{self._redact_text(exc)}",
                ) from None
            raise RuntimeError(
                f"ACP 启动失败: {type(exc).__name__}: "
                f"{self._redact_text(exc)}"
            ) from None
        self._spawned = spawned
        self._started = True
        # 新物理连接生命周期：远端关闭尝试记录/去重历史重新开始
        self._reset_close_history()
        if self.negotiated_capabilities.auth_methods and not method_id:
            self._log.info(
                "ACP Agent 声明了认证方式 %s（未配置 acp.auth_method_id，"
                "如需要请显式指定）",
                self.negotiated_capabilities.auth_methods,
            )
        self._log.info(
            "ACP runtime 已启动: backend=%s command=%s protocol=%s",
            self.backend, self._preset.command,
            self.negotiated_capabilities.protocol_version,
        )

    async def close(self) -> None:
        """关闭连接、子进程与全部会话资源（幂等、有界等待）。

        P1-1（第七轮）：关停第一时间置闸门并推进代际，期间拒绝一切新业务
        对象/新建会话；清理工作在独立任务中执行并抵抗调用方取消，避免半
        关停状态与泄漏，但取消仍会在清理完成后通知调用方。
        """
        self._closing_count += 1
        self._closing = True
        self._generation += 1
        cancelled = False
        task = asyncio.ensure_future(self._close_serialized())
        self._close_tasks.add(task)
        task.add_done_callback(self._close_tasks.discard)
        try:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
                    continue
            # 取回清理任务结果（异常传播；取消由下方单独判定）
            task.result()
        finally:
            if not task.done():
                task.cancel()
                with suppress(BaseException):
                    await task
            self._closing_count = max(0, self._closing_count - 1)
            if self._closing_count == 0:
                self._closing = False
        if cancelled:
            raise asyncio.CancelledError()

    async def _close_serialized(self) -> None:
        async with self._lifecycle_lock:
            await self._close_locked()

    async def _close_locked(self) -> None:
        had_unsafe = bool(self._unsafe_sessions) or self._unsafe_epoch > 0
        if not self._started and self._spawned is None:
            # 即便未启动也清理残留状态（幂等）
            self._sessions.clear()
            self._session_locks.clear()
            self._active_contexts.clear()
            self._active_turns.clear()
            self._closing_sids.clear()
            self._reset_close_history()
            self._unsafe_sessions.clear()
            self._unsafe_order.clear()
            self._safe_epochs.clear()
            if had_unsafe:
                self._unsafe_epoch += 1
            await self._router.clear()
            return
        timeout = close_timeout(self.config)
        # P2-4（第六轮）：由 Runtime 使用关停中的原连接执行必要远端清理。
        # 旧句柄仍受代际保护（_is_stale），这里不调用其 _detach/_release_wrapper。
        policy = str(
            self.session_close_policy
            or session_close_policy(self.config)
            or "auto"
        )
        groups: dict[str, list[AcpSession]] = {}
        for session in list(self._sessions.values()):
            sid = getattr(session, "_native_id", "") or ""
            if sid:
                groups.setdefault(sid, []).append(session)
        for table in (self._active_contexts, self._active_turns):
            for holders in list(table.values()):
                for session in list(holders):
                    sid = getattr(session, "_native_id", "") or ""
                    if sid and session not in groups.get(sid, []):
                        groups.setdefault(sid, []).append(session)
        for sid, group in groups.items():
            with suppress(Exception):
                safe = all(not s._unsafe_to_reuse for s in group)
                can_resume = bool(group[0]._can_resume())
                should_close = (
                    not safe
                    or policy == "close"
                    or not can_resume
                )
                if should_close:
                    # 尚未本地关闭过的活跃会话属于新关闭生命周期：即使历史
                    # 布隆发生碰撞也必须发送；已关闭过的会话走终态/布隆去重，
                    # 仅当仍有在途记录时由 close_session 等待共享任务。
                    needs_first = any(
                        not getattr(s, "_native_closed", False) for s in group
                    )
                    if needs_first:
                        self._force_close_ids.add(sid)
                    try:
                        await asyncio.wait_for(
                            self.close_session(sid), timeout=timeout,
                        )
                    finally:
                        self._force_close_ids.discard(sid)
        self._sessions.clear()
        self._session_locks.clear()
        self._active_contexts.clear()
        self._active_turns.clear()
        self._closing_sids.clear()
        self._reset_close_history()
        self._unsafe_sessions.clear()
        self._unsafe_order.clear()
        self._safe_epochs.clear()
        if had_unsafe:
            # 同一实例重启后旧代际会话仍保守不可恢复（不重新信任）
            self._unsafe_epoch += 1
        spawned, self._spawned = self._spawned, None
        self._started = False
        if spawned is not None:
            with suppress(Exception):
                await spawned.close(timeout=timeout)
        await self._router.clear()

    # ---- 会话 ----------------------------------------------------------

    def _validate_explicit_capabilities(
        self, *, sandbox: Any, model: Any, skills: Any,
    ) -> None:
        """P1-6：显式能力需求校验（fail-closed，绝不静默忽略或扩大权限）。"""
        backend = self.backend
        if sandbox is not None and str(sandbox).strip() != "":
            allowed = False
            try:
                from ...capabilities import SandboxLevel

                declared = self.declared_capabilities
                allowed = bool(declared.supports(SandboxLevel(str(sandbox))))
            except Exception:  # noqa: BLE001 - 非法档位 / 未声明一律拒绝
                allowed = False
            if not allowed:
                raise HarnessUnsupportedCapabilityError(
                    "sandbox",
                    f"ACP 后端 {backend!r} 不支持显式沙盒限制 {sandbox!r}："
                    "无法保证该限制在远端 Agent 生效（fail-closed）",
                    backend=backend,
                )
        if model is not None and str(model).strip() != "":
            raise HarnessUnsupportedCapabilityError(
                "model",
                f"ACP 后端 {backend!r} 不支持显式模型切换 {model!r}："
                "标准 ACP 未提供可验证的模型选择接口",
                backend=backend,
            )
        if skills:
            req = tuple(str(s) for s in (skills or ()))
            if req:
                raise HarnessUnsupportedCapabilityError(
                    "skills",
                    f"ACP 后端 {backend!r} 不支持 Skills 注入（显式请求 {len(req)} 个）",
                    backend=backend,
                )

    def _build_mcp_servers(self) -> list[Any]:
        """P1-6：按协商能力校验并转换显式 MCP 服务器配置（错误统一脱敏）。"""
        raw_list = self._raw_mcp_servers
        if not raw_list:
            return []
        backend = self.backend
        supported = set(self.negotiated_capabilities.mcp_transports or ())
        out: list[Any] = []
        for raw in raw_list:
            failure: BaseException | None = None
            try:
                if not isinstance(raw, dict):
                    raise HarnessUnsupportedCapabilityError(
                        "mcp", "MCP 服务器配置必须是 dict", backend=backend,
                    )
                name = str(raw.get("name") or "").strip()
                if not name:
                    raise HarnessUnsupportedCapabilityError(
                        "mcp", "MCP 服务器配置缺少 name", backend=backend,
                    )
                transport = str(
                    raw.get("transport") or raw.get("type") or ""
                ).strip().lower()
                if not transport:
                    transport = "stdio" if raw.get("command") else "http"
                if transport == "stdio":
                    if not raw.get("command"):
                        raise HarnessUnsupportedCapabilityError(
                            "mcp", f"MCP 服务器 {name!r} 为 stdio 但缺少 command",
                            backend=backend,
                        )
                elif transport in ("http", "sse", "acp"):
                    if transport not in supported:
                        raise HarnessUnsupportedCapabilityError(
                            "mcp",
                            f"Agent 未声明支持 MCP {transport} 传输（已协商: "
                            f"{sorted(supported) or '无'}）",
                            backend=backend,
                        )
                else:
                    raise HarnessUnsupportedCapabilityError(
                        "mcp", f"不支持的 MCP 传输类型 {transport!r}",
                        backend=backend,
                    )
                out.append(self._to_sdk_mcp_server(raw, transport))
            except HarnessUnsupportedCapabilityError:
                raise
            except Exception as exc:  # noqa: BLE001 - 配置非法明确报错且脱敏
                failure = exc
            if failure is not None:
                safe = self._redact_text(failure)
                raise HarnessUnsupportedCapabilityError(
                    "mcp",
                    f"MCP 服务器配置非法: {type(failure).__name__}: {safe}",
                    backend=backend,
                ) from None
        return out

    @staticmethod
    def _to_sdk_mcp_server(raw: dict[str, Any], transport: str) -> Any:
        from acp.schema import (
            AcpMcpServer,
            EnvVariable,
            HttpHeader,
            HttpMcpServer,
            McpServerStdio,
            SseMcpServer,
        )

        name = str(raw.get("name") or "")
        if transport == "stdio":
            env_raw = raw.get("env") or []
            if isinstance(env_raw, dict):
                env = [EnvVariable(name=str(k), value=str(v)) for k, v in env_raw.items()]
            else:
                env = [
                    EnvVariable(name=str(e.get("name") or ""), value=str(e.get("value") or ""))
                    for e in env_raw if isinstance(e, dict)
                ]
            return McpServerStdio(
                name=name,
                command=str(raw.get("command") or ""),
                args=[str(a) for a in (raw.get("args") or ())],
                env=env,
            )
        if transport == "acp":
            server_id = str(raw.get("server_id") or raw.get("serverId") or "")
            return AcpMcpServer(name=name, server_id=server_id)
        headers_raw = raw.get("headers") or []
        if isinstance(headers_raw, dict):
            headers = [
                HttpHeader(name=str(k), value=str(v))
                for k, v in headers_raw.items()
            ]
        else:
            headers = [
                HttpHeader(name=str(h.get("name") or ""), value=str(h.get("value") or ""))
                for h in headers_raw if isinstance(h, dict)
            ]
        cls = SseMcpServer if transport == "sse" else HttpMcpServer
        return cls(name=name, url=str(raw.get("url") or ""), headers=headers)

    @staticmethod
    def _norm_cwd(cwd: Any) -> str:
        text = str(cwd or "").strip()
        if not text:
            return ""
        try:
            return os.path.normcase(os.path.abspath(text))
        except Exception:  # noqa: BLE001
            return text

    def session(
        self,
        *,
        thread_id: str | None = None,
        cwd: str | None = None,
        skills: Any = None,
        sandbox: Any = None,
        model: str | None = None,
        **kwargs: Any,
    ) -> AcpSession:
        if not self._started or self._closing:
            raise RuntimeError("AcpRuntime 未启动或已关闭，请先 await start()")
        # P2-5：未知/显式能力关键字不得被 **kwargs 静默吞掉；上层正常默认
        # 参数（SessionManager 总会传 allow_user_input）放行。
        for key, value in kwargs.items():
            if key == "allow_user_input":
                continue
            if value is None:
                continue
            cap = {
                "mcp_servers": "mcp", "mcpServers": "mcp",
                "effort": "effort", "reasoning_effort": "effort",
                "approval_mode": "approval_mode",
                "approval_policy": "approval_mode",
                "permission_mode": "permission_mode",
                "permission_handler": "permission_handler",
                "tools": "tools",
            }.get(key)
            if cap:
                raise HarnessUnsupportedCapabilityError(
                    cap,
                    f"ACP 后端 {self.backend!r} 不支持显式 {key} 参数（fail-closed）",
                    backend=self.backend,
                )
            raise TypeError(f"session() got unexpected keyword argument {key!r}")
        # P1-6：显式能力需求在创建会话前校验（不支持的配置绝不静默忽略）
        self._validate_explicit_capabilities(
            sandbox=sandbox, model=model, skills=skills,
        )
        # MCP 配置也提前校验（协商不支持/配置非法 → 会话创建前失败）
        self._build_mcp_servers()
        tid = str(thread_id or "")
        if tid:
            key = tid
            existing = self._sessions.get(key)
            if existing is not None:
                # P1-2：不同 cwd 不得静默复用同一活动会话
                old_cwd = self._norm_cwd(getattr(existing, "_cwd", ""))
                new_cwd = self._norm_cwd(cwd)
                if old_cwd and new_cwd and old_cwd != new_cwd:
                    raise AcpSessionConflictError(
                        "同一 ACP 会话不能在不同 cwd 下复用（请使用新的 thread_id）"
                    )
                return existing
        else:
            # 无 thread_id：每次新建独立会话（对应「新会话」语义）
            self._session_seq += 1
            key = f"__new_{self._session_seq}__"
        # 容量保护：超过上限时淘汰最旧且未持锁/未进入的会话（防止长期运行无限增长）
        self._evict_if_needed()
        session = AcpSession(
            runtime=self,
            thread_id=tid,
            cwd=cwd,
            skills=skills,
            sandbox=sandbox,
            model=model,
        )
        session._temporary_key = key if not tid else ""
        self._sessions[key] = session
        return session

    def _evict_if_needed(self) -> None:
        if len(self._sessions) < self._max_sessions:
            return
        for key in list(self._sessions):
            sess = self._sessions.get(key)
            if sess is not None and getattr(sess, "_entered", False):
                continue  # 正在使用/已进入的包装对象绝不淘汰
            if self.session_has_active_holders(key):
                continue  # 其他活动对象/在途轮次仍持有该原生 ID
            lock = self._session_locks.get(key)
            if lock is not None and lock.locked():
                continue
            self._sessions.pop(key, None)
            if lock is not None:
                self._session_locks.pop(key, None)
            if len(self._sessions) < self._max_sessions:
                break

    def session_lock(self, session_id: str) -> asyncio.Lock:
        """按原生 sessionId 取互斥锁（同会话串行、不同会话并行）。"""
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def begin_session_close(self, session_id: str, owner: Any = None) -> Any:
        """登记同 ID 清理标记并返回归属令牌；仅令牌持有者可清除。"""
        sid = str(session_id or "")
        if not sid:
            return None
        token = owner if owner is not None else object()
        self._closing_sids[sid] = token
        return token

    def end_session_close(
        self, session_id: str, token: Any = _UNSET_CLOSE_TOKEN,
    ) -> None:
        sid = str(session_id or "")
        if not sid:
            return
        if token is _UNSET_CLOSE_TOKEN:
            # 兼容旧的单参数调用
            self._closing_sids.pop(sid, None)
            return
        if token is None:
            return
        if self._closing_sids.get(sid) is token:
            self._closing_sids.pop(sid, None)

    def is_session_closing(self, session_id: str) -> bool:
        """同 ID 是否处于清理/关闭中。

        P1（第九轮）：以共享关闭任务（inflight）作为关闭状态依据之一，覆盖
        整个远端 RPC 与队列清理阶段；等待者被取消导致 wrapper 提前撤销归属
        令牌时，只要共享任务尚未完成，同 ID 仍禁止恢复/接管。
        """
        sid = str(session_id or "")
        if not sid:
            return False
        if sid in self._closing_sids:
            return True
        rec = self._close_records.get(sid)
        if rec is None:
            return False
        task = rec.get("task")
        return bool(task is not None and not task.done())

    def _reset_close_history(self) -> None:
        """重置当前物理连接的关闭操作/终态去重信息（仅启停时调用）。"""
        self._recoveries.clear()
        self._close_records.clear()
        self._close_done.clear()
        self._fresh_close_ids.clear()
        self._force_close_ids.clear()
        self._closed_bloom = bytearray(len(self._closed_bloom))

    @staticmethod
    def _closed_bloom_positions(session_id: str, nbits: int) -> tuple[int, ...]:
        digest = hashlib.blake2b(
            str(session_id).encode("utf-8", "replace"), digest_size=16,
        ).digest()
        return tuple(
            int.from_bytes(digest[i * 4:(i + 1) * 4], "little") % nbits
            for i in range(4)
        )

    def _closed_mark(self, session_id: str) -> None:
        sid = str(session_id or "")
        if not sid:
            return
        nbits = len(self._closed_bloom) * 8
        for pos in self._closed_bloom_positions(sid, nbits):
            self._closed_bloom[pos >> 3] |= 1 << (pos & 7)

    def _closed_maybe(self, session_id: str) -> bool:
        sid = str(session_id or "")
        if not sid:
            return False
        nbits = len(self._closed_bloom) * 8
        return all(
            self._closed_bloom[pos >> 3] & (1 << (pos & 7))
            for pos in self._closed_bloom_positions(sid, nbits)
        )

    def _register_live_session(self, session_id: str) -> None:
        """新/加载/恢复成功的会话生命周期：清除旧终态去重并标记为需关闭。"""
        sid = str(session_id or "")
        if not sid:
            return
        self._close_done.pop(sid, None)
        self._fresh_close_ids.pop(sid, None)
        self._fresh_close_ids[sid] = None
        while len(self._fresh_close_ids) > self._fresh_close_max:
            self._fresh_close_ids.popitem(last=False)

    def _finalize_close_record(self, sid: str, op: dict[str, Any]) -> None:
        """把完成的关闭操作从 inflight 移入有界紧凑终态表并释放强引用。"""
        if self._close_records.get(sid) is not op:
            # 被关停/重启清理或非当前连接：旧任务只做有界收尾，绝不写新连接状态
            return
        self._close_records.pop(sid, None)
        task = op.get("task")
        if task is not None and task.done():
            with suppress(BaseException):
                if not task.cancelled():
                    task.exception()
        status = str(op.get("status") or "")
        error_type = str(op.get("error_type") or "")
        if not status or status == "inflight":
            status = "failed"
            error_type = error_type or "CancelledError"
        self._close_done[sid] = {
            "status": status, "error_type": error_type,
        }
        self._close_done.move_to_end(sid)
        while len(self._close_done) > self._close_done_max:
            self._close_done.popitem(last=False)
        self._closed_mark(sid)
        # 释放 Task/conn/spawned 等强引用（即使外部仍持有旧 op 字典）
        op.pop("task", None)
        op.pop("conn", None)
        op.pop("spawned", None)
        op.pop("token", None)

    def session_has_active_work(self, session_id: str) -> bool:
        """该原生 ID 是否有在途轮次或仍被持有的会话锁。"""
        sid = str(session_id or "")
        if self._active_turns.get(sid):
            return True
        lock = self._session_locks.get(sid)
        return bool(lock is not None and lock.locked())

    # ---- 连接代际归属（第八轮 P1-1）----------------------------------

    def connection_token(self) -> tuple[int, Any]:
        """当前连接代际令牌（Runtime 代际 + 物理连接对象身份）。"""
        return (self._generation, self._spawned)

    def is_current_connection(self, token: tuple[int, Any] | None) -> bool:
        if not isinstance(token, tuple) or len(token) != 2:
            return False
        gen, spawned = token
        return gen == self._generation and spawned is self._spawned

    @staticmethod
    def _stale_connection_error() -> RuntimeError:
        return RuntimeError(
            "ACP 会话句柄已失效（Runtime 已关闭或重启），请新建会话"
        )

    async def _drop_session_queue_token(
        self, session_id: str, token: tuple[int, Any] | None,
    ) -> None:
        """只在连接代际仍归属调用方时丢弃会话路由队列（跨 await 也复核）。"""
        sid = str(session_id or "")
        if not sid or not self.is_current_connection(token):
            return
        drop = getattr(self._router, "drop", None)
        if not callable(drop):
            return
        guard = lambda: self.is_current_connection(token)
        try:
            await drop(sid, guard=guard)
        except TypeError:
            # 兼容旧/自定义 router 无 guard 参数：调用前已确认归属
            if guard():
                await drop(sid)

    # ---- 按原生 sessionId 的活动引用（第六轮 P1-1）--------------------

    def register_session_context(self, session_id: str, session: AcpSession) -> None:
        sid = str(session_id or "")
        if sid:
            self._active_contexts.setdefault(sid, set()).add(session)

    def unregister_session_context(self, session_id: str, session: AcpSession) -> None:
        sid = str(session_id or "")
        holders = self._active_contexts.get(sid)
        if holders is not None:
            holders.discard(session)
            if not holders:
                self._active_contexts.pop(sid, None)

    def register_session_turn(self, session_id: str, session: AcpSession) -> None:
        sid = str(session_id or "")
        if sid:
            self._active_turns.setdefault(sid, set()).add(session)

    def unregister_session_turn(self, session_id: str, session: AcpSession) -> None:
        sid = str(session_id or "")
        holders = self._active_turns.get(sid)
        if holders is not None:
            holders.discard(session)
            if not holders:
                self._active_turns.pop(sid, None)

    def session_is_active_context(self, session_id: str, session: AcpSession) -> bool:
        return session in self._active_contexts.get(str(session_id or ""), set())

    def session_has_active_holders(self, session_id: str) -> bool:
        sid = str(session_id or "")
        return bool(self._active_contexts.get(sid)) or bool(
            self._active_turns.get(sid)
        )

    def session_has_other_active(self, session_id: str, session: AcpSession) -> bool:
        sid = str(session_id or "")
        contexts = self._active_contexts.get(sid)
        if contexts and any(s is not session for s in contexts):
            return True
        turns = self._active_turns.get(sid)
        if turns and any(s is not session for s in turns):
            return True
        return False

    def session_is_idle(self, session_id: str) -> bool:
        return not self.session_has_active_holders(session_id)

    def session_cache_owned_by_other(
        self, session_id: str, session: AcpSession,
    ) -> bool:
        current = self._sessions.get(str(session_id or ""))
        return current is not None and current is not session

    def _bloom_positions(self, session_id: str) -> tuple[int, ...]:
        digest = hashlib.blake2b(
            str(session_id).encode("utf-8", "replace"), digest_size=16,
        ).digest()
        bits = len(self._unsafe_bloom) * 8
        return tuple(
            int.from_bytes(digest[i * 4:(i + 1) * 4], "little") % bits
            for i in range(4)
        )

    def _bloom_add(self, session_id: str) -> None:
        if not session_id:
            return
        for pos in self._bloom_positions(session_id):
            self._unsafe_bloom[pos >> 3] |= 1 << (pos & 7)

    def _bloom_maybe(self, session_id: str) -> bool:
        if not session_id:
            return False
        return all(
            self._unsafe_bloom[pos >> 3] & (1 << (pos & 7))
            for pos in self._bloom_positions(session_id)
        )

    def mark_unsafe(self, session_id: str) -> None:
        if not session_id:
            return
        sid = str(session_id)
        self._safe_epochs.pop(sid, None)
        self._bloom_add(sid)
        if sid in self._unsafe_sessions:
            return
        if len(self._unsafe_sessions) >= self._unsafe_max:
            # P1-1：容量耗尽不能靠丢弃旧标记重新信任已隔离 ID。
            # 提升代际并清空本代记录：所有旧代/未知 ID 保守视为不可恢复，
            # 只有此后新建并记录的会话才安全。
            self._unsafe_epoch += 1
            self._unsafe_sessions.clear()
            self._unsafe_order.clear()
            self._safe_epochs.clear()
        self._unsafe_sessions.add(sid)
        self._unsafe_order.append(sid)
        while len(self._unsafe_sessions) > self._unsafe_max:
            old = self._unsafe_order.popleft()
            self._unsafe_sessions.discard(old)

    def is_unsafe(self, session_id: str) -> bool:
        sid = str(session_id or "")
        if not sid:
            return False
        if sid in self._unsafe_sessions:
            return True
        if self._unsafe_epoch > 0:
            # 发生过容量溢出/关闭后的保守策略：缺少当前代安全记录的旧 ID
            # 一律不可自动恢复（不能因有限内存丢失标记而重新信任）。
            return self._safe_epochs.get(sid) != self._unsafe_epoch
        return False

    def _record_safe_session(self, session_id: str) -> None:
        sid = str(session_id or "")
        if not sid or self._unsafe_epoch <= 0 or sid in self._unsafe_sessions:
            return
        self._safe_epochs[sid] = self._unsafe_epoch
        self._safe_epochs.move_to_end(sid)
        while len(self._safe_epochs) > self._safe_epochs_max:
            self._safe_epochs.popitem(last=False)

    def bind_session(self, old_key: str, native_id: str, session: AcpSession) -> None:
        """新建会话拿到真实 ID 后，把缓存键/锁从临时键换成原生 ID。"""
        existing = self._sessions.get(native_id)
        if existing is not None and existing is not session:
            # P1-2：远端重复返回已被其他活动会话占用的 ID；拒绝覆盖，
            # 且不得关闭/清理原对象，避免其缓存与队列被误删。
            raise AcpSessionConflictError(
                f"ACP Agent 返回了已被活动会话占用的 sessionId: {native_id!r}"
            )
        old_native = str(getattr(session, "_native_id", "") or "")
        old_was_native = bool(old_native) and old_key == old_native
        if old_key and old_key != native_id and self._sessions.get(old_key) is session:
            self._sessions.pop(old_key, None)
        self._sessions[native_id] = session
        if old_key and old_key != native_id:
            if old_was_native:
                # P1-2（第七轮）：真实 ID 之间的切换绝不迁移可能仍被旧轮次
                # 持有的锁；仅在旧锁空闲且无在途轮次时清理旧键残留。
                old_lock = self._session_locks.get(old_key)
                if (
                    old_lock is not None
                    and not old_lock.locked()
                    and not self._active_turns.get(old_key)
                ):
                    self._session_locks.pop(old_key, None)
            else:
                # 临时键 → 真实原生 ID：可继续沿用临时键上的串行锁
                lock = self._session_locks.pop(old_key, None)
                if lock is not None and native_id not in self._session_locks:
                    self._session_locks[native_id] = lock

    def release_session(
        self, native_id: str, session: AcpSession | None = None, *,
        final: bool = False,
    ) -> None:
        """会话关闭后释放包装对象缓存与空闲锁；安全状态按原生 ID 保留。

        有其它活动持有者/在途轮次时不清理共享锁与缓存；最后一个持有者
        执行最终清理时允许清理指向其它已退出包装的残留缓存，但不会删除
        已被新活动对象接管的缓存/锁。
        """
        sid = str(native_id or "")
        if not sid:
            return
        if self.session_has_active_holders(sid):
            return
        current = self._sessions.get(sid)
        if current is not None and getattr(current, "_entered", False):
            return
        if current is not None and not (
            final or session is None or current is session
        ):
            # 非最终清理不得删除不属于自己的缓存
            return
        if current is not None:
            self._sessions.pop(sid, None)
        lock = self._session_locks.get(sid)
        if lock is not None and not lock.locked():
            self._session_locks.pop(sid, None)

    # ---- 供 AcpSession 调用的内部接口 --------------------------------

    @property
    def conn(self) -> Any:
        if self._spawned is None or self._spawned.conn is None:
            raise RuntimeError("AcpRuntime 连接不可用")
        return self._spawned.conn

    @property
    def proc(self) -> Any:
        return self._spawned.proc if self._spawned is not None else None

    @property
    def router(self) -> UpdateRouter:
        return self._router

    def _ensure_alive(self) -> None:
        proc = self.proc
        if proc is not None:
            try:
                code = proc.returncode
            except Exception:  # noqa: BLE001
                code = None
            if code is not None:
                raise AcpResumeError(
                    "connection", f"ACP 子进程已退出（returncode={code}）"
                )

    @staticmethod
    def _url_secret_values(url: Any) -> tuple[str, ...]:
        raw_url = str(url or "")
        if not raw_url:
            return ()
        out: list[str] = []

        def _add(val: Any) -> None:
            if val is None:
                return
            text = str(val)
            if not text:
                return
            out.append(text)
            try:
                decoded = unquote(text)
                if decoded and decoded != text:
                    out.append(decoded)
            except Exception:  # noqa: BLE001
                pass

        try:
            parts = urlsplit(raw_url)
        except Exception:  # noqa: BLE001
            parts = None
        if parts is not None:
            _add(parts.username)
            _add(parts.password)
            if "@" in (parts.netloc or ""):
                userinfo = parts.netloc.rsplit("@", 1)[0]
                _add(userinfo)
                for piece in userinfo.split(":"):
                    _add(piece)
            if parts.query:
                try:
                    for _k, val in parse_qsl(parts.query, keep_blank_values=True):
                        _add(val)
                except Exception:  # noqa: BLE001
                    pass
                for pair in parts.query.split("&"):
                    if "=" in pair:
                        _add(pair.split("=", 1)[1])
        # 配置 URL 解析失败时也尽量抓取查询值
        if "?" in raw_url:
            for pair in raw_url.split("?", 1)[1].split("&"):
                if "=" in pair:
                    _add(pair.split("=", 1)[1])
        return tuple(out)

    def _collect_secrets(self, launch_env: dict[str, str] | None = None) -> tuple[str, ...]:
        """收集需要脱敏的凭据值（启动环境 / MCP URL 查询与 userinfo / 头 / 环境）。"""
        vals: list[str] = []
        try:
            from .transport import _secret_values

            if launch_env is not None:
                vals.extend(_secret_values(launch_env))
            else:
                try:
                    env = resolve_launch_env(
                        self.backend, self.config, self._preset,
                    )
                    vals.extend(_secret_values(env))
                except Exception:  # noqa: BLE001
                    pass
            spawned = self._spawned
            if spawned is not None:
                vals.extend(getattr(spawned, "_secrets", ()) or ())
            cfg = self.config if isinstance(self.config, dict) else {}
            section = cfg.get("acp") if isinstance(cfg.get("acp"), dict) else cfg
            raw_env = section.get("env") if isinstance(section, dict) else None
            if isinstance(raw_env, dict):
                vals.extend(str(v) for v in raw_env.values())
            for srv in self._raw_mcp_servers:
                if not isinstance(srv, dict):
                    continue
                vals.extend(self._url_secret_values(srv.get("url") or ""))
                headers = srv.get("headers") or []
                if isinstance(headers, dict):
                    hvals = list(headers.values())
                else:
                    hvals = [
                        h.get("value") for h in headers if isinstance(h, dict)
                    ]
                env = srv.get("env") or {}
                if isinstance(env, dict):
                    evals = list(env.values())
                else:
                    evals = [
                        e.get("value") for e in env if isinstance(e, dict)
                    ]
                vals.extend(str(v) for v in hvals + evals)
        except Exception:  # noqa: BLE001 - 收集失败时仍返回已收集部分
            pass
        deduped: list[str] = []
        seen: set[str] = set()
        for val in vals:
            if val is None:
                continue
            text = str(val)
            if len(text) < 4 or text in seen:
                continue
            seen.add(text)
            deduped.append(text)
        return tuple(deduped)

    def _redact_text(self, text: Any) -> str:
        """对错误诊断文本统一脱敏（凭据 / URL 查询与 userinfo / 编码变体）。

        脱敏失败时绝不回退到明文：直接返回固定占位符，避免凭据进入公开异常、
        日志、事件或持久化状态。
        """
        raw = str(text or "")
        try:
            from .transport import _redact

            secrets = self._collect_secrets()
            result = _redact(raw, secrets)
            if not isinstance(result, str):
                return "<redacted>"
            return result
        except Exception:  # noqa: BLE001
            return "<redacted>"

    async def new_session(self, cwd: str | None, mcp_servers: list[Any] | None = None) -> str:
        if getattr(self, "_closing", False):
            raise RuntimeError("AcpRuntime 正在关闭，禁止新建会话")
        self._ensure_alive()
        if mcp_servers is None:
            mcp_servers = self._build_mcp_servers()
        # P1-1（第八轮）：RPC 绑定发起时的连接与代际；返回后复核归属再写状态
        token = self.connection_token()
        conn = self.conn
        resp: Any = None
        failure: BaseException | None = None
        timed_out = False
        try:
            resp = await asyncio.wait_for(
                conn.new_session(cwd=cwd or ".", mcp_servers=mcp_servers or []),
                timeout=session_timeout(self.config),
            )
        except asyncio.TimeoutError:
            timed_out = True
        except Exception as exc:  # noqa: BLE001 - 分类后给出明确语义
            failure = exc
        if not self.is_current_connection(token):
            raise self._stale_connection_error()
        if timed_out:
            raise TimeoutError(
                f"ACP new_session 超时（{session_timeout(self.config)}s）"
            ) from None
        if failure is not None:
            exc = failure
            reason = classify_resume_error(exc)
            if reason == "auth":
                raise HarnessTurnFailedError(
                    "ACP 会话创建需要认证或认证失败: "
                    f"{type(exc).__name__}: {self._redact_text(exc)}",
                    error="acp_auth_required", error_type="acp_auth_required",
                ) from None
            data = getattr(exc, "data", None)
            detail = ""
            if isinstance(data, dict):
                raw_detail = data.get("details")
                if raw_detail is None and data:
                    raw_detail = data
                if raw_detail:
                    detail = f"（{self._redact_text(raw_detail)[:300]}）"
            elif data is not None:
                detail = f"（{self._redact_text(data)[:300]}）"
            elif self._spawned is not None:
                tail = self._spawned.stderr_tail(2)
                if tail:
                    detail = f"（stderr: {self._redact_text(' | '.join(tail))[:300]}）"
            safe_msg = self._redact_text(exc)
            raise HarnessTurnFailedError(
                f"ACP new_session 失败: {type(exc).__name__}: {safe_msg}{detail}",
                error=safe_msg or type(exc).__name__,
                error_type="acp_new_session",
            ) from None
        sid = str(
            getattr(resp, "session_id", None)
            or getattr(resp, "sessionId", None)
            or ""
        )
        if not sid:
            raise RuntimeError("ACP new_session 未返回 sessionId")
        # 再次确认归属：跨 await 期间可能关停/重启，绝不让旧响应写新代隔离记录
        if not self.is_current_connection(token):
            raise self._stale_connection_error()
        # P1-1：新建会话拿到真实 ID 后记录为当前代安全会话；但若远端返回
        # 与仍被显式隔离或历史隔离 ID 重复的 ID，绝不清除风险标记（保守拒绝）。
        if sid in self._unsafe_sessions or self._bloom_maybe(sid):
            self.mark_unsafe(sid)
            self._log.warning(
                "ACP new_session 返回已隔离的重复 sessionId，保留不可复用标记"
            )
        else:
            self._record_safe_session(sid)
        self._register_live_session(sid)
        return sid

    @contextmanager
    def _recovery_guard(self, session_id: str) -> Iterator[None]:
        """Reject late replies even when a concurrent close has already finished."""
        token = self.connection_token()
        ticket = object()
        pending = self._recoveries.setdefault(session_id, set())
        pending.add(ticket)
        try:
            yield
            if not self.is_current_connection(token):
                raise self._stale_connection_error()
            if ticket not in pending:
                raise AcpResumeError("closing", "ACP session closed during recovery")
        finally:
            pending.discard(ticket)
            if not pending and self._recoveries.get(session_id) is pending:
                self._recoveries.pop(session_id, None)

    async def load_session(self, cwd: str | None, session_id: str) -> str:
        """尝试原生恢复。

        返回：``"ok"`` | ``"unsupported"`` | ``"not_found"`` | ``"unsafe"``。
        认证失败 / 权限错误 / 连接故障 / 协议错误抛 :class:`AcpResumeError`，
        调用方不得把它们静默当作新建会话。注意 ``"ok"`` 只表示会话已加载，
        **不保证历史已经重放**（由调用方通过 ``history_replayed`` 区分）。
        """
        if getattr(self, "_closing", False):
            raise AcpResumeError("connection", "ACP 运行时正在关闭，禁止恢复会话")
        if self.is_session_closing(session_id):
            raise AcpResumeError("closing", "ACP 会话正在关闭，暂不可恢复")
        self._ensure_alive()
        if self.is_unsafe(session_id):
            return "unsafe"
        caps = self.negotiated_capabilities
        use_load = caps.load_session
        use_resume = (not use_load) and caps.resume_session
        if not (use_load or use_resume):
            return "unsupported"
        mcp = self._build_mcp_servers()
        conn = self.conn
        failure: BaseException | None = None
        timed_out = False
        result = ""
        with self._recovery_guard(session_id):
            try:
                if use_load:
                    await asyncio.wait_for(
                        conn.load_session(
                            cwd=cwd or ".", session_id=session_id,
                            mcp_servers=mcp or None,
                        ),
                        timeout=session_timeout(self.config),
                    )
                else:
                    await asyncio.wait_for(
                        conn.resume_session(
                            session_id=session_id, cwd=cwd or ".",
                            mcp_servers=mcp or None,
                        ),
                        timeout=session_timeout(self.config),
                    )
                result = "ok"
            except asyncio.TimeoutError:
                timed_out = True
            except Exception as exc:  # noqa: BLE001 - 按协议错误分类，不静默吞掉
                failure = exc
        if timed_out:
            raise AcpResumeError(
                "connection",
                f"ACP 会话恢复超时（{session_timeout(self.config)}s）",
            ) from None
        if failure is not None:
            exc = failure
            reason = classify_resume_error(exc)
            safe = self._redact_text(exc)
            if reason == "unsupported":
                self._log.info("ACP 不支持恢复该会话，走新建: %s", safe)
                return "unsupported"
            if reason == "not_found":
                self._log.info("ACP 会话不存在，走新建: %s", safe)
                return "not_found"
            raise AcpResumeError(
                reason,
                f"ACP 会话恢复失败（{reason}）: {type(exc).__name__}: {safe}",
            ) from None
        self._record_safe_session(session_id)
        self._register_live_session(session_id)
        return result

    async def resume_session(self, cwd: str | None, session_id: str) -> bool:
        """session/resume 显式能力（按协商结果判定，不支持时抛错）。"""
        if not self.negotiated_capabilities.resume_session:
            raise AcpResumeError("unsupported", "ACP session/resume 未声明支持")
        if getattr(self, "_closing", False):
            raise AcpResumeError("connection", "ACP 运行时正在关闭，禁止恢复会话")
        if self.is_session_closing(session_id):
            raise AcpResumeError("closing", "ACP 会话正在关闭，暂不可恢复")
        self._ensure_alive()
        if self.is_unsafe(session_id):
            raise AcpResumeError(
                "unsafe", "ACP 会话已被标记为不可安全复用，禁止恢复"
            )
        mcp = self._build_mcp_servers()
        conn = self.conn
        failure: BaseException | None = None
        with self._recovery_guard(session_id):
            try:
                await asyncio.wait_for(
                    conn.resume_session(
                        session_id=session_id, cwd=cwd or ".",
                        mcp_servers=mcp or None,
                    ),
                    timeout=session_timeout(self.config),
                )
            except Exception as exc:  # noqa: BLE001
                failure = exc
        if failure is not None:
            exc = failure
            raise AcpResumeError(
                classify_resume_error(exc),
                f"ACP session/resume 失败: {type(exc).__name__}: "
                f"{self._redact_text(exc)}",
            ) from None
        self._record_safe_session(session_id)
        self._register_live_session(session_id)
        return True

    async def list_sessions(self, cwd: str | None = None) -> Any:
        """session/list（按协商结果判定，不支持时抛错）。"""
        if not self.negotiated_capabilities.list_sessions:
            raise AcpResumeError("unsupported", "ACP session/list 未声明支持")
        if getattr(self, "_closing", False):
            raise AcpResumeError("connection", "ACP 运行时正在关闭，禁止列出会话")
        self._ensure_alive()
        token = self.connection_token()
        conn = self.conn
        failure: BaseException | None = None
        result: Any = None
        try:
            result = await asyncio.wait_for(
                conn.list_sessions(cwd=cwd),
                timeout=session_timeout(self.config),
            )
        except Exception as exc:  # noqa: BLE001
            failure = exc
        if not self.is_current_connection(token):
            raise self._stale_connection_error()
        if failure is not None:
            exc = failure
            raise AcpResumeError(
                classify_resume_error(exc),
                f"ACP session/list 失败: {type(exc).__name__}: "
                f"{self._redact_text(exc)}",
            ) from None
        return result

    async def _run_remote_close(
        self,
        session_id: str,
        conn: Any,
        spawned: Any,
        token: tuple[int, Any],
        rec: dict[str, Any],
    ) -> None:
        """执行一次远端 close_session 尝试并记录状态（同一连接生命周期单次）。"""
        status = "succeeded"
        error_type = ""
        try:
            # 发送 RPC 只要求仍是同一个物理连接（Runtime.close 代际推进后仍允许
            # 用它完成清理）；重启后的新连接绝不能收到旧连接的迟到请求。
            if spawned is None or self._spawned is not spawned or conn is None:
                status = "skipped_stale"
            else:
                await asyncio.wait_for(
                    conn.close_session(session_id=session_id),
                    timeout=close_timeout(self.config),
                )
        except asyncio.CancelledError:
            status = "failed"
            error_type = "CancelledError"
        except Exception as exc:  # noqa: BLE001 - 诊断脱敏，不向外抛
            status = "failed"
            error_type = type(exc).__name__
            self._log.debug(
                "ACP close_session 失败（忽略）: session=%s error=%s",
                session_id, error_type,
            )
        finally:
            rec["status"] = status
            rec["error_type"] = error_type
            with suppress(BaseException):
                await self._drop_session_queue_token(session_id, token)

    def _on_close_task_done(self, sid: str, op: dict[str, Any], task: Any) -> None:
        if task is not None and not task.cancelled():
            with suppress(BaseException):
                task.exception()
        self._finalize_close_record(sid, op)

    async def close_session(self, session_id: str) -> None:
        """关闭会话（远端 close RPC 与本地队列清理）。

        同一物理连接生命周期内同一 sessionId 只发起一次远端 close 尝试；
        并发调用共享在途尝试（取消等待方不取消共享 RPC）；已失败/已成功/
        跳过均记录终态，不自动重试；新物理连接（重启）才重置。

        第九轮：终态去重信息与在途操作分离；在途记录持有 Task/conn/spawned，
        完成即归档为紧凑有界终态（并释放强引用）。历史终态被淘汰的旧 ID
        再次关闭不会无条件重发（固定布隆识别），而新建/加载/恢复的新会话
        生命周期不受影响（显式标记强制发送）。
        """
        sid = str(session_id or "")
        if not sid:
            return
        # A close can finish entirely while a load/resume reply is in transit.
        pending = self._recoveries.pop(sid, None)
        if pending is not None:
            pending.clear()
        spawned = self._spawned
        token = self.connection_token()
        conn = getattr(spawned, "conn", None) if spawned is not None else None
        caps = self.negotiated_capabilities
        if not (caps.close_session and spawned is not None and conn is not None):
            await self._drop_session_queue_token(sid, token)
            return
        rec = self._close_records.get(sid)
        if rec is not None and rec.get("spawned") is not spawned:
            rec = None
        if rec is None:
            # 已终态：同连接生命周期内不重复发送（失败也不自动重试）
            term = self._close_done.get(sid)
            if term is not None:
                self._close_done.move_to_end(sid)
                if term.get("status") == "failed":
                    self._log.debug(
                        "ACP close_session 之前已失败，不重复发送: session=%s error=%s",
                        sid, term.get("error_type", ""),
                    )
                return
            force = (
                sid in self._force_close_ids
                or sid in self._closing_sids
            )
            if sid in self._fresh_close_ids:
                force = True
                self._fresh_close_ids.pop(sid, None)
            if not force and self._closed_maybe(sid):
                # 终态记录已被有界淘汰的历史已关闭 ID：不无条件重发旧 close
                self._log.debug(
                    "ACP 历史已关闭会话不重发 close: session=%s", sid,
                )
                return
            rec = {
                "spawned": spawned,
                "conn": conn,
                "status": "inflight",
                "error_type": "",
                "task": None,
                "token": token,
            }
            self._close_records[sid] = rec
            task = asyncio.ensure_future(
                self._run_remote_close(sid, conn, spawned, token, rec)
            )
            rec["task"] = task
            task.add_done_callback(
                lambda done_task, _sid=sid, _rec=rec: self._on_close_task_done(
                    _sid, _rec, done_task,
                )
            )
        task = rec.get("task")
        if task is not None and not task.done():
            # 共享在途关闭尝试；调用方取消只取消自身等待，不取消共享 RPC
            await asyncio.shield(task)
            # 等待期间任务可能刚完成而回调尚未执行：幂等归档以便释放引用
            self._finalize_close_record(sid, rec)
        else:
            # 已结算（succeeded/failed/skipped_stale）：消费结果便于诊断，不重发
            if task is not None:
                with suppress(BaseException):
                    task.result()
            self._finalize_close_record(sid, rec)
            if rec.get("status") == "failed":
                self._log.debug(
                    "ACP close_session 之前已失败，不重复发送: session=%s error=%s",
                    sid, rec.get("error_type", ""),
                )
