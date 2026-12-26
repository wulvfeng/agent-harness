"""SessionManager（P0，2026-12-07）—— 会话恢复的包内编排。

系统侧只做「对接」：给一个 key、给一份入口配置和回调，不接触任何基座
的文件布局。快慢路径、指纹校验、home 丢失检测、事件发射全部在这里完成。

resume 流程（系统不可见）
-------------------------------------------------------------------
1. ``store.load(key)`` → 无状态 = 新会话
2. 指纹校验：按 ``capabilities.resume_requires`` 比对 backend/model/cwd/
   skills/sandbox；不符 = 新会话（对应平台 ``_reusable_thread_id`` 的规则）
3. ``scope.get(backend, config=...)`` 取运行时 → ``session_home_exists``
4. home 在 → 快路径：``session(thread_id=...)``，零搬运
   home 不在但 payload 有 → 慢路径：``import_session(state)`` 后 resume
   home 不在且 payload 空 → ``state_missing`` 事件 + 新会话（不静默降级）
5. 发 ``resumed`` / ``new`` 事件，返回**已打开**的 chat（调用方负责退出）

checkpoint 流程
-------------------------------------------------------------------
1. 从 chat（或 resume 时记录的上下文）取 session_id / model / cwd / skills / sandbox
2. ``runtime.export_session(session_id, portable=...)`` → payload（默认空）
3. 构造 ``SessionState`` → ``store.save(key, state)`` → ``created`` 事件

零 SDK 依赖：所有基座交互都是 duck typing（``getattr`` + 能力声明），第三方
适配器不实现可选方法时按能力声明降级，不会 AttributeError。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .capabilities import HarnessCapabilities
from .errors import HarnessUnsupportedCapabilityError
from .handoff import TaskContext
from .identity import (
    NATIVE_BACKENDS,
    ResolvedIdentity,
    make_resolved_identity,
    resolve_runtime_identity,
)
from .model_source import ModelSource, model_source_from_config, validate_model_source
from .registry import HarnessRegistry

#: 内置扩展后端：显式能力需求必须严格校验（第三方后端保持旧兼容行为）
_KNOWN_EXTENDED_BACKENDS = frozenset({"acp", "codex-acp", "dsh-acp", "llm"})
from .scope import TaskAgentScope
from .session_state import SessionEvent, SessionEventKind, SessionState
from .session_store import SessionStore, create_default_session_store

logger = logging.getLogger(__name__)

#: 区分「未指定 user_input_handler」（保持运行时现有配置）与「显式 None」（关闭）。
_UNSET: Any = object()

EventSink = Callable[[SessionEvent], None]


@dataclass
class ResumeResult:
    """``resume_detailed()`` 的结果：chat + 恢复判定 + 上次留下的上下文摘要。"""

    chat: Any
    # True = 续接原生会话（快/慢路径）；False = 新建会话（原因见 reason）
    resumed: bool = False
    reason: str = ""
    previous_backend: str = ""
    previous_session_id: str = ""
    # 上次 checkpoint 保存的业务上下文摘要（SessionState.context）：
    # 新建会话时可作为首轮提示词的前置上下文（跨基座 / 上下文丢失后继续）。
    context: str = ""
    # 上次 checkpoint 保存的结构化任务上下文（SessionState.task_context，0.7.0）。
    task_context: dict[str, Any] = field(default_factory=dict)


@dataclass
class _LiveContext:
    """一次 resume 的上下文，checkpoint 时回退用（chat 不一定暴露这些属性）。"""

    backend: str = ""
    model: str = ""
    cwd: str = ""
    skills: tuple[str, ...] = ()
    sandbox: str = ""
    runtime: Any = None
    # B2：扩展后端的可比较目标身份 / LLM provider（默认空 = 老后端，不参与比对）
    runtime_identity: str = ""
    provider: str = ""
    model_source: str = "custom"
    last_seen: float = field(default_factory=time.time)


class SessionManager:
    """会话恢复编排器；``store=None`` 自动落 ``FileSystemSessionStore``。"""

    def __init__(
        self,
        store: SessionStore | None = None,
        *,
        root: Path | str | None = None,
        registry: HarnessRegistry | None = None,
        scope: TaskAgentScope | None = None,
        on_event: EventSink | None = None,
    ) -> None:
        self._store = store if store is not None else create_default_session_store(root)
        self._registry = registry
        self._scope = scope or TaskAgentScope(registry=registry)
        self._owns_scope = scope is None
        self._on_event = on_event
        self._live: dict[str, _LiveContext] = {}
        # 稳定用户输入路由（1.1.2）：生命周期与本 SessionManager（RuntimePool
        # 槽位）一致 —— 同一个运行时跨轮次复用同一个 Router，dsh 启动期绑定的
        # 回调引用不会因轮次结束而失效；槽位被池淘汰时随管理器一起释放。
        self._ui_router: Any = None

    def user_input_router(self) -> Any:
        """取本会话管理器的稳定用户输入路由（惰性创建，跨轮次复用）。"""
        if self._ui_router is None:
            from .user_input import UserInputRouter

            self._ui_router = UserInputRouter()
        return self._ui_router

    # ---- 事件 ---------------------------------------------------------

    def _emit(self, kind: SessionEventKind, key: str, reason: str = "") -> None:
        event = SessionEvent(kind=kind, key=key, reason=reason)
        if self._on_event is not None:
            try:
                self._on_event(event)
            except Exception:  # noqa: BLE001 - 回调失败不该让会话恢复失败
                logger.exception("会话事件回调失败: %s", event)

    # ---- 能力查询 -----------------------------------------------------

    def _capabilities(self, backend: str) -> HarnessCapabilities:
        reg = self._registry
        if reg is None:
            # B1：仅注入 scope 时从 scope 的注册表取能力，保证「构建后端」与
            # 「查询能力」用同一份表（扩展后端只注入 scope 时不会被误判成默认表）。
            scope_reg = getattr(self._scope, "registry", None)
            if scope_reg is not None:
                reg = scope_reg
        if reg is None:
            from .registry import create_default_registry

            reg = create_default_registry()
        try:
            return reg.capabilities(backend)
        except ValueError:
            # 第三方未注册能力 → 保守默认（不支持恢复）
            return HarnessCapabilities()

    @staticmethod
    def _runtime_method(runtime: Any, name: str) -> Callable[..., Any] | None:
        fn = getattr(runtime, name, None)
        return fn if callable(fn) else None

    @staticmethod
    def _effective_identity(
        backend: str, config: dict[str, Any] | None,
        runtime_identity: Any = "", provider: str = "",
    ) -> tuple[ResolvedIdentity, str]:
        """计算本次调用实际生效的结构化运行时身份与 provider。

        扩展后端（非 codex/dsh）由包自动计算安全身份，调用方传入的身份只能
        追加不能覆盖；原生后端 custom 保持旧行为（调用方身份原样，空串 =
        不参与比对）。结构化对象在调用链内传递，不重复拼接。
        """
        key = str(backend or "").strip().lower()
        prov = str(provider or "")
        identity = make_resolved_identity(key, config, runtime_identity=runtime_identity)
        if not prov and key == "llm" and isinstance(config, dict):
            prov = str(config.get("protocol") or "")
        return identity, prov

    def _fingerprint_mismatch(
        self, state: SessionState, cap: HarnessCapabilities,
        *, backend: str, model: str, cwd: str,
        skills: tuple[str, ...], sandbox: str,
    ) -> str:
        """返回不匹配原因（空串 = 一致）。规则来自 capabilities.resume_requires。"""
        supplied = {
            "backend": backend,
            "model": model,
            "cwd": cwd,
            "skills": skills,
            "sandbox": sandbox,
            "session_id": state.session_id,
        }
        stored = {
            "backend": state.backend,
            "model": state.model,
            "cwd": state.cwd,
            "skills": state.skills,
            "sandbox": state.sandbox,
            "session_id": state.session_id,
        }
        for field_name in cap.resume_requires:
            want = supplied.get(field_name)
            have = stored.get(field_name)
            # skills 的空元组是**有意义的值**（「本轮不选任何技能」），不能按
            # 「空值不参与比对」跳过 —— 否则 dsh 取消全部技能后仍会命中旧会话
            # （旧会话启动时带 customSkillDirs，技能关不掉）。
            if field_name == "skills":
                want_skills = tuple(str(s) for s in (want or ()))
                have_skills = tuple(str(s) for s in (have or ()))
                if want_skills != have_skills:
                    return f"skills: stored={have_skills!r} supplied={want_skills!r}"
                continue
            # 其余字段空值不参与比对：与平台「thread_model 为空不丢弃」的存量兼容一致
            if not want or not have:
                continue
            if str(want) != str(have):
                return f"{field_name}: stored={have!r} supplied={want!r}"
        return ""

    # ---- resume -------------------------------------------------------

    async def resume(
        self,
        key: str,
        *,
        backend: str,
        config: dict[str, Any] | None,
        cwd: str,
        model: str = "",
        skills: Any = (),
        sandbox: str = "",
        runtime_identity: str = "",
        provider: str = "",
    ) -> Any:
        """恢复（或新建）一个会话，返回**已 __aenter__ 的** chat（简版入口）。

        调用方用法：:

            chat = await manager.resume(key, backend="codex", config=cfg, cwd=work)
            try:
                async for chunk in chat.stream(prompt): ...
                await manager.checkpoint(key, chat)
            finally:
                await chat.__aexit__(None, None, None)

        需要知道「本次是续接还是新建、为什么、上次上下文摘要是什么」时用
        :meth:`resume_detailed`。
        """
        result = await self.resume_detailed(
            key, backend=backend, config=config, cwd=cwd,
            model=model, skills=skills, sandbox=sandbox,
            runtime_identity=runtime_identity, provider=provider,
        )
        return result.chat

    async def _get_runtime(
        self,
        backend: str,
        config: dict[str, Any] | None,
        user_input_handler: Any = _UNSET,
        *,
        runtime_identity: Any = "",
    ) -> Any:
        """取（必要时构建）基座 runtime，并把用户输入处理器挂上去。

        ``user_input_handler``（1.1.0，可选）是运行时级稳定路由（见
        ``user_input.UserInputRouter``）：首次构建时随工厂 kwargs 下发，
        已构建的 runtime 则通过可选的 ``set_user_input_handler`` 动态同步。

        1.1.2 三种语义：
        - 未指定（默认哨兵 ``_UNSET``）：不触碰运行时现有配置（兼容旧调用）；
        - 显式 ``None``：关闭处理器（交互模式开 → 关切换时必须下发）；
        - Handler 对象：启用 / 更新处理器。
        """
        kwargs: dict[str, Any] = {}
        if user_input_handler is not _UNSET and user_input_handler is not None:
            kwargs["user_input_handler"] = user_input_handler
        # 1.8.0 审核修复：显式身份必须进入 Scope 的复用判断（native 与扩展
        # 后端）。custom codex/dsh 保持旧语义：Scope 只看 config_fingerprint。
        key = str(backend or "").strip().lower()
        if runtime_identity and not (
            key in NATIVE_BACKENDS
            and model_source_from_config(config) is not ModelSource.NATIVE
        ):
            kwargs["runtime_identity"] = runtime_identity
        runtime = await self._scope.get(backend, config=config, **kwargs)
        if user_input_handler is not _UNSET:
            setter = getattr(runtime, "set_user_input_handler", None)
            if callable(setter):
                try:
                    result = setter(user_input_handler)
                    if hasattr(result, "__await__"):
                        await result
                except Exception:  # noqa: BLE001 - 处理器同步失败不阻断会话打开
                    logger.warning("同步用户输入处理器失败", exc_info=True)
        return runtime

    async def resume_detailed(
        self,
        key: str,
        *,
        backend: str,
        config: dict[str, Any] | None,
        cwd: str,
        model: str = "",
        skills: Any = (),
        sandbox: str = "",
        user_input_handler: Any = _UNSET,
        runtime_identity: Any = "",
        provider: str = "",
    ) -> ResumeResult:
        """恢复（或新建）会话并返回 :class:`ResumeResult`。

        ``ResumeResult.context`` 是上次 checkpoint 保存的业务上下文摘要
        （``SessionState.context``）：新建会话（换基座 / 换模型 / home 丢失）
        时调用方可用它作为首轮提示词的前置上下文（跨基座 / 上下文丢失后继续）；
        续接时也原样返回，便于调用方滚动累加摘要。

        ``user_input_handler``（1.1.2）：未指定 = 保持运行时现有配置；
        显式 ``None`` = 关闭交互处理器；对象 = 启用/更新。

        注意区分两个层次（1.1.4 文档澄清）：

        - **运行时级** ``user_input_handler``：决定 runtime / 子进程是否保留
          交互处理能力（如 dsh 的 ``on_user_question`` / ``approvalRequests``
          启动握手参数）。未指定时沿用运行时现有配置。
        - **本会话级** ``allow_user_input``：由 ``resume_detailed`` 传给
          ``runtime.session(...)``，表示**本轮/本会话是否允许触发交互**。
          未指定 ``user_input_handler`` 时它按 ``False`` 处理（不继承上一轮的
          开启状态），与历史默认行为兼容；需要开启请显式传入 handler 对象。
        """
        skill_tuple = tuple(str(s) for s in (skills or ()))
        allow_input = (
            user_input_handler is not _UNSET and user_input_handler is not None
        )
        cap = self._capabilities(backend)
        # 1.8.0：模型来源在读取存档 / 构建运行时之前校验（非法 / 不支持 / 冲突）。
        source = validate_model_source(backend, config, cap)
        if (
            source is ModelSource.NATIVE
            and str(model or "").strip()
            and not bool(getattr(cap, "native_model_override", False))
        ):
            raise HarnessUnsupportedCapabilityError(
                "model",
                f"后端 {backend!r} 的 native 模式不支持显式模型选择 {model!r}："
                "该后端无法保证模型选择不会切换认证来源",
                backend=str(backend),
            )
        # P1-1：直接调用 SessionManager 时也自动计算扩展后端安全身份（不依赖
        # 宿主手填 runtime_identity）；原生后端保持旧语义。
        eff_identity, eff_provider = self._effective_identity(
            backend, config, runtime_identity, provider,
        )
        backend_key = str(backend or "").strip().lower()
        extended = backend_key not in NATIVE_BACKENDS
        # P1-6：内置扩展后端显式 Skills 需求在不支持时提前失败（不静默忽略）；
        # 第三方后端保持旧行为（不破坏已有第三方调用）。
        if (
            backend_key in _KNOWN_EXTENDED_BACKENDS
            and skill_tuple
            and not (cap.apply_skills or cap.skills_at_session_start)
        ):
            raise HarnessUnsupportedCapabilityError(
                "skills",
                f"后端 {backend!r} 不支持 Skills 注入（显式请求 {len(skill_tuple)} 个）",
                backend=str(backend),
            )
        state = await self._store.load(key)
        prev_backend = state.backend if state is not None else ""
        prev_session_id = state.session_id if state is not None else ""
        prev_context = state.context if state is not None else ""
        prev_task_context = dict(state.task_context) if state is not None else {}

        async def _fresh(reason: str) -> ResumeResult:
            chat = await self._new_session(
                key, backend=backend, config=config, cwd=cwd, model=model,
                skills=skill_tuple, sandbox=sandbox, reason=reason,
                user_input_handler=user_input_handler,
                runtime_identity=eff_identity, provider=eff_provider,
            )
            return ResumeResult(
                chat=chat, resumed=False, reason=reason,
                previous_backend=prev_backend,
                previous_session_id=prev_session_id,
                context=prev_context,
                task_context=dict(prev_task_context),
            )

        # 能力声明不支持恢复 / 无状态 → 新会话
        if not cap.resume or state is None or not state.session_id:
            reason = "no_state" if state is None else "resume_unsupported"
            return await _fresh(reason)

        # P1-1：持久化的失效会话（取消未确认 / 原生关闭）禁止自动恢复，
        # 在触碰 runtime / 发送 load/resume 之前直接新建。
        if state.resume_invalidated:
            return await _fresh("session_invalidated")
        # 1.8.0：custom 与 native 的会话不能互相续接（旧存档缺字段 = custom）。
        if str(state.model_source or "custom") != source.value:
            return await _fresh(
                f"model_source: {state.model_source!r} != {source.value!r}"
            )

        # 指纹校验（换基座 / 换模型等 → 新会话）
        if state.backend and state.backend != backend:
            return await _fresh(f"backend: {state.backend!r} != {backend!r}")
        # P1-1：扩展后端身份校验 —— 换程序/账号/参数/权限/回调时禁止复用旧
        # 原生 session_id。扩展后端必须两边都有可靠身份：旧存档缺少身份时
        # 采用保守策略（新建），绝不凭空身份加载旧原生会话。
        eff_text = eff_identity.as_text()
        if extended:
            if not eff_text:
                return await _fresh("runtime_identity_unavailable")
            if not state.runtime_identity:
                return await _fresh("runtime_identity_missing")
            if state.runtime_identity != eff_text:
                return await _fresh(
                    f"runtime_identity: {state.runtime_identity!r} != {eff_text!r}"
                )
        elif source is ModelSource.NATIVE:
            # native codex/dsh：自动身份必须存在且一致；旧 custom 存档（即使
            # 调用方曾经手填 runtime_identity）也不能在 native 下复用。
            if not eff_text:
                return await _fresh("runtime_identity_unavailable")
            if not state.runtime_identity:
                return await _fresh("runtime_identity_missing")
            if state.runtime_identity != eff_text:
                return await _fresh(
                    f"runtime_identity: {state.runtime_identity!r} != {eff_text!r}"
                )
        elif state.runtime_identity and state.runtime_identity != eff_text:
            # 原生后端旧兼容：仅在存档带身份时比对（空串 = 老存档，跳过）
            return await _fresh(
                f"runtime_identity: {state.runtime_identity!r} != {eff_text!r}"
            )
        if state.provider and state.provider != eff_provider:
            return await _fresh(f"provider: {state.provider!r} != {eff_provider!r}")
        mismatch = self._fingerprint_mismatch(
            state, cap, backend=backend, model=model, cwd=cwd,
            skills=skill_tuple, sandbox=sandbox,
        )
        if mismatch:
            return await _fresh(mismatch)

        runtime = await self._get_runtime(
            backend, config, user_input_handler, runtime_identity=eff_identity,
        )
        # P1-8：能力协商结果真正参与恢复判定（例如 ACP 握手声明
        # loadSession=false 时不得再尝试恢复，直接走可解释的新建）。
        eff = getattr(runtime, "effective_capabilities", None)
        if eff is not None and not bool(getattr(eff, "resume", True)):
            return await _fresh("resume_unsupported")
        self._live[key] = _LiveContext(
            backend=backend, model=model, cwd=cwd, skills=skill_tuple,
            sandbox=sandbox, runtime=runtime,
            runtime_identity=eff_text, provider=eff_provider,
            model_source=source.value,
        )

        # home 检测：适配器可选方法；未实现 = 按「在」处理（fail-open，
        # 避免第三方基座因为没实现可选方法就被误判成 state_missing）。
        exists_fn = self._runtime_method(runtime, "session_home_exists")
        exists = True
        if exists_fn is not None:
            try:
                result = exists_fn(state.session_id)
                if hasattr(result, "__await__"):
                    result = await result
                exists = bool(result)
            except Exception as exc:  # noqa: BLE001
                logger.warning("会话 home 检测失败，按丢失处理: %s %s", key, exc)
                exists = False

        if not exists:
            if state.payload and cap.portable_export:
                import_fn = self._runtime_method(runtime, "import_session")
                if import_fn is not None:
                    try:
                        result = import_fn(state)
                        if hasattr(result, "__await__"):
                            await result
                    except Exception as exc:  # noqa: BLE001
                        self._emit("fallback", key, f"import_session: {type(exc).__name__}: {exc}")
                        return await _fresh(f"import failed: {exc}")
                else:
                    self._emit("fallback", key, "import_session not implemented")
                    return await _fresh("import unsupported")
            else:
                self._emit("state_missing", key, f"home missing: {state.session_id}")
                return await _fresh("state_missing")

        # 快路径：直接带 thread_id 恢复
        chat = runtime.session(
            thread_id=state.session_id,
            cwd=cwd or state.cwd or None,
            model=model or state.model or None,
            # 技能只在「启动期就需要」的基座（dsh）随会话创建传入；codex 走
            # 会话内逐轮 apply_skills（传进去反而让不同技能组合互相冲突）。
            skills=(skill_tuple or state.skills or None) if cap.skills_at_session_start else None,
            sandbox=sandbox or state.sandbox or None,
            allow_user_input=allow_input,
        )
        await chat.__aenter__()
        # P1-9：恢复失败（不支持/会话不存在/不可复用）时 AcpSession 会新建并
        # 置 resumed=False；这里必须如实上报 fallback，而不是谎称 resumed。
        if not bool(getattr(chat, "resumed", True)):
            reason = str(getattr(chat, "resume_reason", "") or "resume_failed")
            self._emit("fallback", key, reason)
            return ResumeResult(
                chat=chat, resumed=False, reason=reason,
                previous_backend=state.backend,
                previous_session_id=state.session_id,
                context=state.context,
                task_context=dict(state.task_context),
            )
        self._emit("resumed", key, f"session_id={state.session_id}")
        return ResumeResult(
            chat=chat, resumed=True, reason="",
            previous_backend=state.backend,
            previous_session_id=state.session_id,
            context=state.context,
            task_context=dict(state.task_context),
        )

    async def _new_session(
        self, key: str, *, backend: str, config: dict[str, Any] | None,
        cwd: str, model: str, skills: tuple[str, ...], sandbox: str,
        reason: str = "", user_input_handler: Any = _UNSET,
        runtime_identity: Any = "", provider: str = "",
    ) -> Any:
        eff_identity, eff_provider = self._effective_identity(
            backend, config, runtime_identity, provider,
        )
        cap = self._capabilities(backend)
        source = validate_model_source(backend, config, cap)
        if (
            source is ModelSource.NATIVE
            and str(model or "").strip()
            and not bool(getattr(cap, "native_model_override", False))
        ):
            raise HarnessUnsupportedCapabilityError(
                "model",
                f"后端 {backend!r} 的 native 模式不支持显式模型选择 {model!r}："
                "该后端无法保证模型选择不会切换认证来源",
                backend=str(backend),
            )
        runtime = await self._get_runtime(
            backend, config, user_input_handler, runtime_identity=eff_identity,
        )
        allow_input = (
            user_input_handler is not _UNSET and user_input_handler is not None
        )
        self._live[key] = _LiveContext(
            backend=backend, model=model, cwd=cwd, skills=skills,
            sandbox=sandbox, runtime=runtime,
            runtime_identity=eff_identity.as_text(), provider=eff_provider,
            model_source=source.value,
        )
        chat = runtime.session(
            thread_id=None, cwd=cwd or None, model=model or None,
            skills=(skills or None) if cap.skills_at_session_start else None,
            sandbox=sandbox or None,
            allow_user_input=allow_input,
        )
        await chat.__aenter__()
        self._emit("new", key, reason)
        return chat

    # ---- checkpoint ---------------------------------------------------

    async def checkpoint(
        self, key: str, chat: Any, *, portable: bool = False,
        context: str | None = None,
        task_context: TaskContext | dict[str, Any] | None = None,
    ) -> SessionState:
        """把当前会话落成 ``SessionState`` 并写 store。

        ``context`` 是业务上下文摘要（0.6.0）：传字符串 = 覆盖保存；
        传 None / 不传 = **保留**上一次已保存的 context（旧调用方零改动，
        不会把摘要清空）。它随 ``resume_detailed().context`` 返回，用于跨基座
        或原生上下文丢失后的继续对话。

        ``task_context`` 是结构化任务上下文（0.7.0）：传 TaskContext/dict =
        覆盖保存（空 dict 可显式清空）；传 None / 不传 = 保留旧值。
        """
        live = self._live.get(key) or _LiveContext()
        runtime = live.runtime
        session_id = str(getattr(chat, "thread_id", "") or "")
        model = str(getattr(chat, "_model", "") or live.model)
        cwd = str(getattr(chat, "_cwd", "") or live.cwd)
        # ⚠️ 记调用方**传入**的技能根（而非 chat._skill_roots）：后者是适配器
        # 归一化后的形式（如 dsh 会 resolve / 取父目录），下一轮指纹比对拿它和
        # 原始入参比会不一致 → 同会话每轮都被判成换技能而新建会话。
        skills = tuple(str(s) for s in (live.skills or ()))
        sandbox = str(getattr(chat, "_permission_mode", "") or live.sandbox)
        backend = live.backend

        payload = b""
        if portable and runtime is not None:
            export_fn = self._runtime_method(runtime, "export_session")
            if export_fn is not None:
                try:
                    result = export_fn(session_id, portable=True)
                    if hasattr(result, "__await__"):
                        result = await result
                    if isinstance(result, (bytes, bytearray)):
                        payload = bytes(result)
                    elif isinstance(result, SessionState):
                        payload = result.payload
                except Exception as exc:  # noqa: BLE001
                    logger.warning("portable 导出失败，退回就地引用: %s %s", key, exc)

        now = time.time()
        old = await self._store.load(key)
        context_text = (
            context if context is not None
            else (old.context if old is not None else "")
        )
        if task_context is None:
            task_dict = dict(old.task_context) if old is not None else {}
        else:
            task_dict = TaskContext.coerce(task_context).to_dict()
            # 空 TaskContext 表示「没有任务上下文」：存空 dict，避免持久化一堆空字段
            if TaskContext.from_dict(task_dict).is_empty():
                task_dict = {}
        invalidated = False
        try:
            prop = getattr(chat, "resume_invalidated", None)
            if isinstance(prop, bool):
                invalidated = prop
            else:
                invalidated = bool(
                    getattr(chat, "_native_closed", False)
                    or getattr(chat, "_unsafe_local", False)
                )
            checker = getattr(runtime, "is_unsafe", None)
            if callable(checker) and session_id:
                invalidated = invalidated or bool(checker(session_id))
        except Exception:  # noqa: BLE001 - 无法判定时保守按失效保存
            invalidated = True
        state = SessionState(
            version=1,
            backend=backend,
            session_id=session_id,
            model=model,
            cwd=cwd,
            skills=skills,
            sandbox=sandbox,
            created_at=old.created_at if old is not None and old.created_at else now,
            last_active_at=now,
            context=str(context_text or ""),
            task_context=task_dict,
            runtime_identity=live.runtime_identity,
            provider=live.provider,
            model_source=str(live.model_source or "custom"),
            resume_invalidated=invalidated,
            payload=payload,
        )
        await self._store.save(key, state)
        if old is None:
            self._emit("created", key, f"session_id={session_id}")
        return state

    # ---- 生命周期 -----------------------------------------------------

    def touch(self, key: str) -> None:
        """标记活跃（供系统 idle 计时用；实际时间戳在 checkpoint 写盘时更新）。"""
        live = self._live.get(key)
        if live is not None:
            live.last_seen = time.time()

    async def detach(self, key: str) -> None:
        """关会话、留 runtime（供短期离开的快恢复）。"""
        self._live.pop(key, None)

    async def close_all(self) -> None:
        """真关 runtime（长期离开）。"""
        self._live.clear()
        if self._owns_scope:
            await self._scope.close()

    async def __aenter__(self) -> "SessionManager":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close_all()
