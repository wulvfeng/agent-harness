"""假 ACP agent（stdio server）—— 仅供联调/故障注入测试拉起。

支持按 prompt 文本前缀触发不同行为：
- 默认：推送 agent_message_chunk + tool_call 开始/完成，返回 end_turn；
- ``no-update``：立即返回 end_turn，不推送任何 update；
- ``partial``：先推文本，延迟 0.15s 再 end_turn（验证最后 update 早于完成）；
- ``slow``：推一条文本后等待 cancel，收到 cancel 返回 cancelled；
- ``hang``：不推 update，等待 cancel；
- ``stubborn``：忽略 cancel 5 秒后返回 end_turn（无法确认停止）；
- ``ignore-cancel-end``：忽略 cancel，很快返回 end_turn（取消后绝不成功）；
- ``delayed-cancel``：收到 cancel 后延迟 0.08s 返回 cancelled；
- ``late-text``：收到 cancel 后仍推文本再返回 cancelled（迟到正文）；
- ``burst:N``：快速推送 N 条正文增量（N 默认 50）后 end_turn；
- ``text-tool``：正文与工具事件交替推送后 end_turn；
- ``max-tokens``：返回 stop_reason=max_tokens；
- ``max-turn``：返回 stop_reason=max_turn_requests；
- ``no-stop``：返回缺失 stop_reason 的响应；
- ``crash``：直接退出进程（模拟运行中子进程突然退出）；
- ``refusal``：返回 stop_reason=refusal；
- ``perm``：通过真实双向请求 session/request_permission 申请权限，把结果写进文本；
- ``perm-cancel``：权限请求等待期间响应 cancel（返回 cancelled）；
- ``fail-auth``：prompt 直接抛认证错误 RequestError。

环境变量：
- ``FAKE_ACP_LOG``：日志文件（事件 JSON 行，含 cancel/new/load/close/perm/prompt/mcp）；
- ``FAKE_ACP_STRICT=1``：严格会话语义：load/resume 只接受已知 session id，close 后
  旧 id 失效（配合 ``FAKE_ACP_STATE`` 文件可跨进程持久化已知 id）；
- ``FAKE_ACP_NO_RESUME=1``：initialize 声明不支持恢复；
- ``FAKE_ACP_AUTH=1``：声明认证方式 env-token；
- ``FAKE_ACP_SPAWN_CHILD=1``：启动一个子进程验证进程树清理。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

from acp import (
    PROTOCOL_VERSION,
    Agent,
    InitializeResponse,
    NewSessionResponse,
    PromptResponse,
    run_agent,
)
from acp.exceptions import RequestError
from acp.interfaces import Client
from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    LoadSessionResponse,
    McpCapabilities,
    PermissionOption,
    PromptRequest,
    SessionCapabilities,
    SessionCloseCapabilities,
    SessionListCapabilities,
    SessionResumeCapabilities,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
)

_LOG = os.environ.get("FAKE_ACP_LOG", "")
_STRICT = os.environ.get("FAKE_ACP_STRICT", "") == "1"
_STATE = os.environ.get("FAKE_ACP_STATE", "")
_CHILD: Any = None


def _fail_detail() -> str:
    return os.environ.get("FAKE_ACP_FAIL_DETAIL", "")


def _maybe_detail() -> str:
    detail = _fail_detail()
    return f": {detail}" if detail else ""


def _request_error(code: int, message: str) -> RequestError:
    detail = _fail_detail()
    if detail:
        return RequestError(code, f"{message}{_maybe_detail()}", data={"details": detail})
    return RequestError(code, message)


def _log(event: str, detail: str = "") -> None:
    if not _LOG:
        return
    try:
        with open(_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": event, "detail": detail}) + "\n")
    except OSError:
        pass


def _load_state() -> set[str]:
    if not _STRICT or not _STATE or not os.path.exists(_STATE):
        return set()
    try:
        with open(_STATE, encoding="utf-8") as fh:
            data = json.load(fh)
        return {str(x) for x in data.get("ids", [])}
    except Exception:  # noqa: BLE001
        return set()


def _save_state(ids: set[str]) -> None:
    if not _STRICT or not _STATE:
        return
    try:
        with open(_STATE, "w", encoding="utf-8") as fh:
            json.dump({"ids": sorted(ids)}, fh)
    except OSError:
        pass


def _mcp_summary(mcp_servers: Any) -> str:
    if not mcp_servers:
        return ""
    parts = []
    for srv in mcp_servers:
        if isinstance(srv, dict):
            name = srv.get("name", "")
            typ = srv.get("type") or srv.get("transport") or (
                "stdio" if srv.get("command") else "http"
            )
        else:
            name = getattr(srv, "name", "")
            typ = getattr(srv, "type", "") or (
                "stdio" if hasattr(srv, "command") else "http"
            )
        parts.append(f"{name}:{typ}")
    return ",".join(parts)


class FakeAgent(Agent):
    def __init__(self) -> None:
        self._conn: Client | None = None
        self._ids: set[str] = _load_state()
        self._seq = 0
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._history: dict[str, list[str]] = {}

    def on_connect(self, conn: Client) -> None:
        self._conn = conn

    async def authenticate(self, method_id: str, **kwargs: Any) -> None:
        _log("authenticate", str(method_id))
        if method_id == "bad":
            raise _request_error(-32000, "authentication failed: invalid token")
        return None

    async def initialize(self, protocol_version: int, **kwargs: Any) -> InitializeResponse:
        _log("initialize", str(protocol_version))
        if os.environ.get("FAKE_ACP_PRINT_STDERR_DETAIL", "") == "1":
            detail = _fail_detail()
            if detail:
                print(detail, file=sys.stderr, flush=True)
        global _CHILD
        if os.environ.get("FAKE_ACP_SPAWN_CHILD", "") == "1":
            import subprocess

            _CHILD = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
            )
            _log("child", str(_CHILD.pid))
        no_resume = os.environ.get("FAKE_ACP_NO_RESUME", "") == "1"
        caps = AgentCapabilities(
            load_session=not no_resume,
            mcp_capabilities=McpCapabilities(http=True, sse=False, acp=False),
            session_capabilities=SessionCapabilities(
                resume=None if no_resume else SessionResumeCapabilities(),
                list=SessionListCapabilities(),
                close=SessionCloseCapabilities(),
            ),
        )
        auth_methods: list[Any] = []
        if os.environ.get("FAKE_ACP_AUTH", "") == "1":
            from acp.schema import AuthMethodAgent

            auth_methods = [AuthMethodAgent(id="env-token", name="Env Token")]
        return InitializeResponse(
            protocol_version=PROTOCOL_VERSION,
            agent_capabilities=caps,
            auth_methods=auth_methods,
        )

    async def new_session(self, cwd: str, **kwargs: Any) -> NewSessionResponse:
        if os.environ.get("FAKE_ACP_NEW_FAIL", "") == "1":
            detail = _fail_detail()
            data = {"details": detail} if detail else {
                "details": "ACP session persistence flush failed: koffi.node missing",
            }
            raise RequestError(-32603, "Internal error", data=data)
        fixed = os.environ.get("FAKE_ACP_NEW_ID", "")
        if fixed:
            sid = fixed
        else:
            self._seq += 1
            sid = f"fake-session-{os.getpid()}-{self._seq}"
        self._ids.add(sid)
        self._cancel_events[sid] = asyncio.Event()
        _log("new", sid)
        mcp = _mcp_summary(kwargs.get("mcp_servers"))
        if mcp:
            _log("mcp", mcp)
        _save_state(self._ids)
        return NewSessionResponse(session_id=sid)

    async def load_session(self, cwd: str, session_id: str, **kwargs: Any) -> LoadSessionResponse:
        _log("load", session_id)
        if session_id.startswith("auth"):
            raise _request_error(-32000, "authentication required: missing token")
        if session_id.startswith("permfail"):
            raise _request_error(-32000, "permission denied for session")
        if session_id.startswith("missing") or session_id.startswith("unsupported-x"):
            raise _request_error(-32000, "session not found")
        if session_id.startswith("method"):
            raise _request_error(-32601, "method not found")
        if session_id.startswith("connfail"):
            raise _request_error(-32000, "connection closed by peer")
        if session_id.startswith("proto"):
            raise _request_error(-32602, "invalid params: malformed session payload")
        if _STRICT and session_id not in self._ids:
            raise _request_error(-32000, "session not found")
        self._ids.add(session_id)
        self._cancel_events.setdefault(session_id, asyncio.Event())
        _log("mcp", _mcp_summary(kwargs.get("mcp_servers")) or "none")
        _save_state(self._ids)
        return LoadSessionResponse()

    async def resume_session(self, session_id: str, cwd: str, **kwargs: Any) -> Any:
        _log("resume", session_id)
        if session_id.startswith("missing") or (
            _STRICT and session_id not in self._ids
        ):
            raise _request_error(-32000, "session not found")
        from acp.schema import ResumeSessionResponse

        return ResumeSessionResponse()

    async def list_sessions(self, cwd: str | None = None, **kwargs: Any) -> Any:
        _log("list", str(cwd))
        if os.environ.get("FAKE_ACP_LIST_FAIL", "") == "1":
            raise _request_error(-32603, "session list failed")
        from acp.schema import ListSessionsResponse, SessionInfo

        return ListSessionsResponse(
            sessions=[SessionInfo(session_id=s, cwd=cwd or ".") for s in sorted(self._ids)]
        )

    async def close_session(self, session_id: str, **kwargs: Any) -> Any:
        _log("close", session_id)
        if os.environ.get("FAKE_ACP_CLOSE_FAIL", "") == "1":
            raise _request_error(-32603, "session close failed")
        self._ids.discard(session_id)
        self._cancel_events.pop(session_id, None)
        _save_state(self._ids)
        return None

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        _log("cancel", session_id)
        print("FAKE_CANCELLED", session_id, file=sys.stderr, flush=True)
        if os.environ.get("FAKE_ACP_CANCEL_FAIL", "") == "1":
            raise _request_error(-32603, "session cancel failed")
        ev = self._cancel_events.get(session_id)
        if ev is not None:
            ev.set()

    async def _send_text(self, session_id: str, text: str) -> None:
        assert self._conn is not None
        await self._conn.session_update(
            session_id=session_id,
            update=AgentMessageChunk(content=TextContentBlock(text=text)),
        )

    async def prompt(self, session_id: str, prompt: list[Any], **kwargs: Any) -> PromptResponse:
        assert self._conn is not None
        text = "".join(getattr(block, "text", "") or "" for block in prompt)
        _log("prompt", text)
        cancel_event = self._cancel_events.setdefault(session_id, asyncio.Event())

        if text.startswith("hist:"):
            hist = self._history.setdefault(session_id, [])
            hist.append(text)
            reply = f"hist[{len(hist)}]:" + "|".join(hist)
            await self._send_text(session_id, reply)
            return PromptResponse(stop_reason="end_turn")

        if text == "crash":
            os._exit(3)
        if text == "fail-auth":
            raise _request_error(-32000, "authentication required")

        if text == "no-update":
            return PromptResponse(stop_reason="end_turn")

        if text == "no-stop":
            return PromptResponse.model_construct(stop_reason=None, usage=None)

        if text == "max-tokens":
            await self._send_text(session_id, "partial")
            return PromptResponse(stop_reason="max_tokens")

        if text == "max-turn":
            return PromptResponse(stop_reason="max_turn_requests")

        if text == "refusal":
            return PromptResponse(stop_reason="refusal")

        if text == "stubborn":
            # 忽略 cancel，长时间不返回（验证无法确认远端停止 → 标记不可复用）
            await asyncio.sleep(5.0)
            return PromptResponse(stop_reason="end_turn")

        if text == "ignore-cancel-end":
            # 忽略取消，很快返回 end_turn（本地取消后绝不能变成成功终态）
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=0.3)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(0.05)
            await self._send_text(session_id, "ignored-cancel")
            return PromptResponse(stop_reason="end_turn")

        if text == "delayed-cancel":
            await self._send_text(session_id, "before-cancel")
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(0.08)
            return PromptResponse(
                stop_reason="cancelled" if cancel_event.is_set() else "end_turn"
            )

        if text == "late-text":
            await self._send_text(session_id, "first")
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
            # 取消后仍发送迟到正文
            await self._send_text(session_id, "late")
            return PromptResponse(
                stop_reason="cancelled" if cancel_event.is_set() else "end_turn"
            )

        if text == "cancel-crash":
            await self._send_text(session_id, "before-crash")
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(0.02)
            os._exit(4)

        if text.startswith("burst"):
            parts = text.split(":")
            count = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 50
            for i in range(count):
                await self._send_text(session_id, f"x{i},")
            return PromptResponse(stop_reason="end_turn")

        if text == "text-tool":
            for i in range(5):
                await self._send_text(session_id, f"t{i}")
                await self._conn.session_update(
                    session_id=session_id,
                    update=ToolCallStart(
                        tool_call_id=f"tc-{i}", title=f"tool{i}", status="in_progress",
                    ),
                )
                await self._conn.session_update(
                    session_id=session_id,
                    update=ToolCallProgress(
                        tool_call_id=f"tc-{i}", title=f"tool{i}", status="completed",
                    ),
                )
            return PromptResponse(stop_reason="end_turn")

        if text == "hang":
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
            return PromptResponse(
                stop_reason="cancelled" if cancel_event.is_set() else "end_turn"
            )

        if text == "slow":
            await self._send_text(session_id, "partial")
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
            return PromptResponse(
                stop_reason="cancelled" if cancel_event.is_set() else "end_turn"
            )

        if text == "perm-cancel":
            tool_call = ToolCallUpdate(
                tool_call_id="perm-cancel-1", title="权限取消测试", kind="execute",
                status="pending",
            )
            options = [
                PermissionOption(option_id="allow", name="允许", kind="allow_once"),
                PermissionOption(option_id="deny", name="拒绝", kind="reject_once"),
            ]
            perm_task = asyncio.ensure_future(
                self._conn.request_permission(
                    session_id=session_id, tool_call=tool_call, options=options,
                )
            )
            cancel_wait = asyncio.ensure_future(cancel_event.wait())
            try:
                done, _ = await asyncio.wait(
                    {perm_task, cancel_wait}, timeout=5.0,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if not cancel_wait.done():
                    cancel_wait.cancel()
            if cancel_wait in done or cancel_event.is_set():
                return PromptResponse(stop_reason="cancelled")
            if perm_task in done and not perm_task.cancelled():
                try:
                    resp = perm_task.result()
                except Exception:  # noqa: BLE001
                    resp = None
                outcome = getattr(resp, "outcome", None)
                if getattr(outcome, "outcome", "") == "selected":
                    reply = f"perm:allowed:{getattr(outcome, 'option_id', '')}"
                else:
                    reply = "perm:denied"
                _log("perm", reply)
                await self._send_text(session_id, reply)
                return PromptResponse(stop_reason="end_turn")
            return PromptResponse(stop_reason="cancelled")

        if text.startswith("perm"):
            tool_call = ToolCallUpdate(
                tool_call_id="perm-call-1", title="权限测试", kind="execute",
                status="pending",
            )
            options = [
                PermissionOption(option_id="allow", name="允许", kind="allow_once"),
                PermissionOption(option_id="deny", name="拒绝", kind="reject_once"),
            ]
            resp = await self._conn.request_permission(
                session_id=session_id, tool_call=tool_call, options=options,
            )
            outcome = getattr(resp, "outcome", None)
            if getattr(outcome, "outcome", "") == "selected":
                tool_opt = getattr(outcome, "option_id", "")
                reply = f"perm:allowed:{tool_opt}"
            else:
                reply = "perm:denied"
            _log("perm", reply)
            await self._send_text(session_id, reply)
            return PromptResponse(stop_reason="end_turn")

        # 默认：echo + 工具开始/完成 + end_turn
        await self._send_text(session_id, f"echo:{text}")
        await self._conn.session_update(
            session_id=session_id,
            update=ToolCallStart(tool_call_id="call-1", title="假工具", status="in_progress"),
        )
        await self._conn.session_update(
            session_id=session_id,
            update=ToolCallProgress(tool_call_id="call-1", title="假工具", status="completed"),
        )
        if text.startswith("partial"):
            await asyncio.sleep(0.15)
        return PromptResponse(stop_reason="end_turn")


if __name__ == "__main__":
    asyncio.run(run_agent(FakeAgent()))
