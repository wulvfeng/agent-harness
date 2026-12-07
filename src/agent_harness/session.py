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
from .registry import HarnessRegistry
from .scope import TaskAgentScope
from .session_state import SessionEvent, SessionEventKind, SessionState
from .session_store import SessionStore, create_default_session_store

logger = logging.getLogger(__name__)

EventSink = Callable[[SessionEvent], None]


@dataclass
class _LiveContext:
    """一次 resume 的上下文，checkpoint 时回退用（chat 不一定暴露这些属性）。"""

    backend: str = ""
    model: str = ""
    cwd: str = ""
    skills: tuple[str, ...] = ()
    sandbox: str = ""
    runtime: Any = None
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
            # 空值不参与比对：与平台「thread_model 为空不丢弃」的存量兼容一致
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
    ) -> Any:
        """恢复（或新建）一个会话，返回**已 __aenter__ 的** chat。

        调用方用法：:

            chat = await manager.resume(key, backend="codex", config=cfg, cwd=work)
            try:
                async for chunk in chat.stream(prompt): ...
                await manager.checkpoint(key, chat)
            finally:
                await chat.__aexit__(None, None, None)
        """
        skill_tuple = tuple(str(s) for s in (skills or ()))
        state = await self._store.load(key)
        cap = self._capabilities(backend)

        # 能力声明不支持恢复 / 无状态 → 新会话
        if not cap.resume or state is None or not state.session_id:
            reason = "no_state" if state is None else "resume_unsupported"
            return await self._new_session(
                key, backend=backend, config=config, cwd=cwd, model=model,
                skills=skill_tuple, sandbox=sandbox, reason=reason,
            )

        # 指纹校验（换基座 / 换模型等 → 新会话）
        if state.backend and state.backend != backend:
            return await self._new_session(
                key, backend=backend, config=config, cwd=cwd, model=model,
                skills=skill_tuple, sandbox=sandbox,
                reason=f"backend: {state.backend!r} != {backend!r}",
            )
        mismatch = self._fingerprint_mismatch(
            state, cap, backend=backend, model=model, cwd=cwd,
            skills=skill_tuple, sandbox=sandbox,
        )
        if mismatch:
            return await self._new_session(
                key, backend=backend, config=config, cwd=cwd, model=model,
                skills=skill_tuple, sandbox=sandbox, reason=mismatch,
            )

        runtime = await self._scope.get(backend, config=config)
        self._live[key] = _LiveContext(
            backend=backend, model=model, cwd=cwd, skills=skill_tuple,
            sandbox=sandbox, runtime=runtime,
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
                        return await self._new_session(
                            key, backend=backend, config=config, cwd=cwd, model=model,
                            skills=skill_tuple, sandbox=sandbox,
                            reason=f"import failed: {exc}",
                        )
                else:
                    self._emit("fallback", key, "import_session not implemented")
                    return await self._new_session(
                        key, backend=backend, config=config, cwd=cwd, model=model,
                        skills=skill_tuple, sandbox=sandbox, reason="import unsupported",
                    )
            else:
                self._emit("state_missing", key, f"home missing: {state.session_id}")
                return await self._new_session(
                    key, backend=backend, config=config, cwd=cwd, model=model,
                    skills=skill_tuple, sandbox=sandbox, reason="state_missing",
                )

        # 快路径：直接带 thread_id 恢复
        chat = runtime.session(
            thread_id=state.session_id,
            cwd=cwd or state.cwd or None,
            model=model or state.model or None,
            skills=skill_tuple or state.skills or None,
            sandbox=sandbox or state.sandbox or None,
        )
        await chat.__aenter__()
        self._emit("resumed", key, f"session_id={state.session_id}")
        return chat

    async def _new_session(
        self, key: str, *, backend: str, config: dict[str, Any] | None,
        cwd: str, model: str, skills: tuple[str, ...], sandbox: str,
        reason: str = "",
    ) -> Any:
        runtime = await self._scope.get(backend, config=config)
        self._live[key] = _LiveContext(
            backend=backend, model=model, cwd=cwd, skills=skills,
            sandbox=sandbox, runtime=runtime,
        )
        chat = runtime.session(
            thread_id=None, cwd=cwd or None, model=model or None,
            skills=skills or None, sandbox=sandbox or None,
        )
        await chat.__aenter__()
        self._emit("new", key, reason)
        return chat

    # ---- checkpoint ---------------------------------------------------

    async def checkpoint(
        self, key: str, chat: Any, *, portable: bool = False,
    ) -> SessionState:
        """把当前会话落成 ``SessionState`` 并写 store。"""
        live = self._live.get(key) or _LiveContext()
        runtime = live.runtime
        session_id = str(getattr(chat, "thread_id", "") or "")
        model = str(getattr(chat, "_model", "") or live.model)
        cwd = str(getattr(chat, "_cwd", "") or live.cwd)
        raw_skills = getattr(chat, "_skill_roots", None) or live.skills
        skills = tuple(str(s) for s in (raw_skills or ()))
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
