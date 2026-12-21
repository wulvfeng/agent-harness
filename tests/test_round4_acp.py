"""第四轮 ACP 回归测试（P1-1/P1-4/P2-5/P2-8 + 同连接多轮/keep 边界）。

每项先写失败用例，再修复实现；全部使用假 ACP 子进程与本地临时文件，
不发起真实网络请求。
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import pathlib
import shutil
import sys
import tempfile
import time
import traceback
import unittest

try:
    import acp  # noqa: F401

    _HAS_ACP = True
except ImportError:  # pragma: no cover
    _HAS_ACP = False

from agent_harness import (
    ConversationRunner,
    EventType,
    HarnessCancelledError,
    HarnessIncompleteTurnError,
    HarnessTurnFailedError,
    HarnessUnsupportedCapabilityError,
    HarnessRegistry,
    HarnessSpec,
    RuntimePool,
    SessionManager,
    TurnRequest,
)

_FAKE_AGENT = str(pathlib.Path(__file__).with_name("_fake_acp_agent.py").resolve())


def _read_log(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


def _terminals(events: list) -> list:
    return [
        e.type for e in events
        if e.type in (EventType.TURN_COMPLETED, EventType.TURN_FAILED, EventType.TURN_CANCELLED)
    ]


@contextlib.contextmanager
def _capture_agent_logs():
    """临时捕获 agent_harness.* 日志（不要求必须有日志输出）。"""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.DEBUG)
    logger = logging.getLogger("agent_harness")
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        yield stream
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


def _acp_registry() -> HarnessRegistry:
    from agent_harness.backends.acp import build_acp_agent
    from agent_harness.backends.acp.capabilities import default_acp_capabilities

    reg = HarnessRegistry()
    reg.register(HarnessSpec(
        "acp",
        lambda *, config=None, logger=None, **kw: build_acp_agent(
            config=config, logger=logger, **kw,
        ),
        capabilities=default_acp_capabilities(),
    ))
    return reg


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpRound4Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ah_r4_acp_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _cfg(self, log: str, *, extra: dict | None = None,
             env: dict | None = None, timeout: float = 5.0) -> dict:
        acp_cfg = {
            "command": sys.executable,
            "args": [_FAKE_AGENT],
            "timeout": timeout,
            "env": {"FAKE_ACP_LOG": log, **(env or {})},
        }
        if extra:
            acp_cfg.update(extra)
        return {"acp": acp_cfg}

    async def _runtime(self, log: str, *, extra: dict | None = None,
                       env: dict | None = None, timeout: float = 5.0):
        from agent_harness.backends.acp import build_acp_agent

        rt = build_acp_agent(config=self._cfg(log, extra=extra, env=env, timeout=timeout))
        await rt.start()
        self.addAsyncCleanup(rt.close)
        return rt, log

    async def _wait_log(self, path: str, pred, timeout: float = 2.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            evs = _read_log(path)
            if pred(evs):
                return evs
            await asyncio.sleep(0.02)
        return _read_log(path)

    @staticmethod
    async def _consume(chat, prompt: str, **kwargs):
        return [ev async for ev in chat.stream(prompt, **kwargs)]


# ---- P1-1：不安全会话容量溢出后不得重新信任 ----------------------------

@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpUnsafeGenerationRound4Tests(AcpRound4Base):
    async def test_bounded_overflow_still_blocks_old_unsafe_id_resume(self) -> None:
        log = os.path.join(self.tmp, "unsafe.log")
        rt, _ = await self._runtime(
            log, extra={"max_unsafe_sessions": 16},
        )
        chat = rt.session(thread_id="", cwd=".")
        await chat.__aenter__()
        sid = chat.thread_id
        self.assertEqual(await chat.ask("ok"), "echo:ok")
        await chat.__aexit__(None, None, None)
        self.assertFalse(rt.is_unsafe(sid))
        rt.mark_unsafe(sid)
        for i in range(16):
            rt.mark_unsafe(f"burn-{i}")
        self.assertLessEqual(len(rt._unsafe_sessions), 16)
        self.assertTrue(rt.is_unsafe(sid), "容量淘汰后旧不安全 ID 被重新信任")

        chat2 = rt.session(thread_id=sid, cwd=".")
        await chat2.__aenter__()
        try:
            self.assertFalse(chat2.resumed)
            self.assertNotEqual(chat2.thread_id, sid)
            self.assertEqual(await chat2.ask("ok2"), "echo:ok2")
        finally:
            await chat2.__aexit__(None, None, None)
        logs = _read_log(log)
        self.assertFalse(
            any(e["event"] in ("load", "resume") and e["detail"] == sid for e in logs),
            f"不应向远端的旧 ID 发送 load/resume: {logs}",
        )
        # 溢出后的新会话属于当前安全代际，仍可按原生能力恢复
        new_sid = chat2.thread_id
        chat3 = rt.session(thread_id=new_sid, cwd=".")
        await chat3.__aenter__()
        try:
            self.assertTrue(chat3.resumed, chat3.resume_reason)
            self.assertEqual(chat3.thread_id, new_sid)
        finally:
            await chat3.__aexit__(None, None, None)

    async def test_real_cancel_unconfirmed_plus_overflow_still_blocks_old_id(self) -> None:
        log = os.path.join(self.tmp, "cancel_unsafe.log")
        rt, _ = await self._runtime(
            log, extra={"max_unsafe_sessions": 16, "stop_grace": 0.2},
        )
        async with rt.session(thread_id="", cwd=".") as chat:
            sid = chat.thread_id
            seen: list = []

            async def consume() -> None:
                async for ev in chat.stream("stubborn"):
                    seen.append(ev)

            task = asyncio.create_task(consume())
            await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
            await chat.cancel()
            with self.assertRaises(HarnessCancelledError):
                await asyncio.wait_for(task, timeout=2.0)
            self.assertTrue(rt.is_unsafe(sid))
        for i in range(16):
            rt.mark_unsafe(f"burn2-{i}")
        self.assertTrue(rt.is_unsafe(sid), "真实取消标记在容量淘汰后不应丢失")
        chat2 = rt.session(thread_id=sid, cwd=".")
        await chat2.__aenter__()
        try:
            self.assertFalse(chat2.resumed)
            self.assertNotEqual(chat2.thread_id, sid)
        finally:
            await chat2.__aexit__(None, None, None)
        logs = _read_log(log)
        self.assertFalse(
            any(e["event"] in ("load", "resume") and e["detail"] == sid for e in logs)
        )

    async def test_new_session_duplicate_id_does_not_clear_unsafe_marker(self) -> None:
        log = os.path.join(self.tmp, "dup.log")
        rt, _ = await self._runtime(
            log, env={"FAKE_ACP_NEW_ID": "dup-id"},
        )
        sid = await rt.new_session(".")
        self.assertEqual(sid, "dup-id")
        rt.mark_unsafe(sid)
        sid2 = await rt.new_session(".")
        self.assertEqual(sid2, "dup-id")
        self.assertTrue(rt.is_unsafe(sid2), "new_session 返回重复 ID 时清除了不安全标记")
        # 即使容量溢出淘汰了显式集合，历史隔离 ID 的重复返回也不能重新信任
        for i in range(16):
            rt.mark_unsafe(f"dup-burn-{i}")
        sid3 = await rt.new_session(".")
        self.assertEqual(sid3, "dup-id")
        self.assertTrue(rt.is_unsafe(sid3), "跨代重复 ID 绕过了隔离标记")

    async def test_session_manager_invalidated_state_persists_across_restart(self) -> None:
        root = os.path.join(self.tmp, "store_sm")
        log = os.path.join(self.tmp, "sm.log")
        cfg = self._cfg(log, env={"FAKE_ACP_STRICT": "1"})
        reg = _acp_registry()
        mgr1 = SessionManager(root=root, registry=reg)
        try:
            r1 = await mgr1.resume_detailed("k", backend="acp", config=cfg, cwd=".")
            chat = r1.chat
            sid = chat.thread_id
            await chat.ask("ok")
            chat.runtime.mark_unsafe(sid)
            state = await mgr1.checkpoint("k", chat)
            self.assertTrue(state.resume_invalidated)
            await chat.__aexit__(None, None, None)
        finally:
            await mgr1.close_all()

        mgr2 = SessionManager(root=root, registry=reg)
        try:
            r2 = await mgr2.resume_detailed("k", backend="acp", config=cfg, cwd=".")
            try:
                self.assertFalse(r2.resumed)
                self.assertEqual(r2.reason, "session_invalidated")
                self.assertNotEqual(r2.chat.thread_id, sid)
                self.assertEqual(await r2.chat.ask("after"), "echo:after")
            finally:
                await r2.chat.__aexit__(None, None, None)
        finally:
            await mgr2.close_all()
        logs = _read_log(log)
        self.assertFalse(
            any(e["event"] in ("load", "resume") and e["detail"] == sid for e in logs),
            f"失效会话在重启后仍发送了 load/resume: {logs}",
        )

    async def test_runner_skips_invalidated_native_session_after_restart(self) -> None:
        root = os.path.join(self.tmp, "store_runner")
        log = os.path.join(self.tmp, "runner.log")
        cfg = self._cfg(log, env={"FAKE_ACP_STRICT": "1"})
        reg = _acp_registry()
        mgr = SessionManager(root=root, registry=reg)
        try:
            r = await mgr.resume_detailed("k", backend="acp", config=cfg, cwd=".")
            chat = r.chat
            sid = chat.thread_id
            await chat.ask("ok")
            chat.runtime.mark_unsafe(sid)
            await mgr.checkpoint("k", chat)
            await chat.__aexit__(None, None, None)
        finally:
            await mgr.close_all()

        pool = RuntimePool(lambda o, k: SessionManager(root=root, registry=reg))
        runner = ConversationRunner(pool, sweep_idle=False)
        try:
            events = [ev async for ev in runner.stream(
                owner="u", key="k", backend="acp", config=cfg, cwd=".",
                request=TurnRequest(prompt="after"),
            )]
            self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
            self.assertIn("echo:after", events[-1].data["text"])
        finally:
            await pool.close_all()
        logs = _read_log(log)
        self.assertFalse(
            any(e["event"] in ("load", "resume") and e["detail"] == sid for e in logs),
            f"Runner 恢复路径仍加载了失效旧 ID: {logs}",
        )


# ---- P1-4：MCP URL/查询/头/环境凭据不得进入公开异常与日志 -----------------

@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpRedactionRound4Tests(AcpRound4Base):
    URL_SECRET = "FAKE_REVIEW_VALUE"
    HEADER_SECRET = "FAKE_HEADER_VALUE"
    ENV_SECRET = "FAKE_ENV_VALUE"
    USER_SECRET = "FAKE_PASS_VALUE"
    ENCODED_SECRET = "FAKE%2FENCODED%2BVALUE"

    def _secret_env(self) -> dict:
        detail = (
            f"upstream failed url=https://example.invalid/mcp?api_key={self.URL_SECRET}"
            f"&x={self.ENCODED_SECRET}&p={self.USER_SECRET}"
            f" userinfo=https://user:{self.USER_SECRET}@example.invalid/mcp"
            f" header={self.HEADER_SECRET} env={self.ENV_SECRET}"
            f" enc=https%3A%2F%2Fexample.invalid%2Fmcp%3Fapi_key%3D{self.URL_SECRET}"
        )
        return {"FAKE_ACP_FAIL_DETAIL": detail}

    def _mcp(self) -> list:
        return [
            {
                "name": "web",
                "transport": "http",
                "url": (
                    f"https://user:{self.USER_SECRET}@example.invalid/mcp"
                    f"?api_key={self.URL_SECRET}&x={self.ENCODED_SECRET}"
                ),
                "headers": {"X-Api-Key": self.HEADER_SECRET},
            },
            {
                "name": "local",
                "command": sys.executable,
                "args": ["-c", "pass"],
                "env": {"LOCAL_TOKEN": self.ENV_SECRET},
            },
        ]

    def _assert_clean(self, exc: BaseException, where: str = "") -> None:
        parts = [where, str(exc), repr(exc)]
        parts.extend(str(a) for a in getattr(exc, "args", ()))
        parts.append(str(getattr(exc, "error", "") or ""))
        try:
            parts.extend(
                traceback.format_exception(type(exc), exc, exc.__traceback__)
            )
        except Exception:  # noqa: BLE001
            pass
        blob = "\n".join(parts)
        for marker in (
            self.URL_SECRET, self.HEADER_SECRET, self.ENV_SECRET,
            self.USER_SECRET, self.ENCODED_SECRET, "FAKE%2FENCODED%2BVALUE",
        ):
            self.assertNotIn(marker, blob, f"{where} 泄漏凭据 {marker}: {blob}")

    async def test_new_session_error_redacts_mcp_url_query_and_nested_detail(self) -> None:
        log = os.path.join(self.tmp, "redact_new.log")
        env = self._secret_env()
        env["FAKE_ACP_NEW_FAIL"] = "1"
        env["FAKE_ACP_PRINT_STDERR_DETAIL"] = "1"
        rt, _ = await self._runtime(
            log, extra={"mcp_servers": self._mcp()}, env=env,
        )
        chat = rt.session(thread_id="", cwd=".")
        with _capture_agent_logs() as captured:
            with self.assertRaises(HarnessTurnFailedError) as ctx:
                await chat.__aenter__()
        self._assert_clean(ctx.exception, "new_session")
        joined = captured.getvalue()
        for marker in (self.URL_SECRET, self.HEADER_SECRET, self.ENV_SECRET, self.USER_SECRET):
            self.assertNotIn(marker, joined, f"new_session 日志泄漏 {marker}: {joined}")
        # stderr pump 也使用统一脱敏集合
        await asyncio.sleep(0.1)
        tail = "\n".join(rt._spawned.stderr_tail(20)) if rt._spawned else ""
        self._assert_clean(RuntimeError(tail), "stderr")
        await rt.close()

    async def test_load_resume_list_error_redacted(self) -> None:
        from agent_harness.backends.acp import AcpResumeError

        log = os.path.join(self.tmp, "redact_load.log")
        env = self._secret_env()
        env["FAKE_ACP_LIST_FAIL"] = "1"
        rt, _ = await self._runtime(
            log, extra={"mcp_servers": self._mcp()}, env=env,
        )
        with _capture_agent_logs() as captured:
            chat = rt.session(thread_id="auth-1", cwd=".")
            with self.assertRaises(AcpResumeError) as ctx:
                await chat.__aenter__()
            self._assert_clean(ctx.exception, "load_session")
            self.assertNotIn("auth-1", rt._sessions)

            with self.assertRaises(AcpResumeError) as ctx2:
                await rt.resume_session(".", "missing-resume")
            self._assert_clean(ctx2.exception, "resume_session")

            with self.assertRaises(AcpResumeError) as ctx3:
                await rt.list_sessions(".")
            self._assert_clean(ctx3.exception, "list_sessions")
        joined = captured.getvalue()
        for marker in (self.URL_SECRET, self.HEADER_SECRET, self.ENV_SECRET, self.USER_SECRET):
            self.assertNotIn(marker, joined, f"恢复/列表日志泄漏 {marker}: {joined}")
        await rt.close()

    async def test_start_auth_failure_and_mcp_validation_redacted(self) -> None:
        from agent_harness.backends.acp import AcpResumeError, build_acp_agent

        log = os.path.join(self.tmp, "redact_auth.log")
        env = self._secret_env()
        env.update({"FAKE_ACP_AUTH": "1"})
        cfg = self._cfg(
            log, extra={
                "auth_method_id": "bad", "mcp_servers": self._mcp(),
            }, env=env,
        )
        rt = build_acp_agent(config=cfg)
        with _capture_agent_logs() as captured:
            with self.assertRaises(AcpResumeError) as ctx:
                await rt.start()
        self._assert_clean(ctx.exception, "start_auth")
        joined = captured.getvalue()
        for marker in (self.URL_SECRET, self.HEADER_SECRET, self.ENV_SECRET, self.USER_SECRET):
            self.assertNotIn(marker, joined, f"启动认证日志泄漏 {marker}: {joined}")
        await rt.close()

        # MCP 参数校验异常也不得带出 URL 凭据
        class _Evil:
            def __str__(self) -> str:
                raise ValueError(f"bad name for https://example.invalid/mcp?api_key={self.URL_SECRET}")

        rt2 = build_acp_agent(config=self._cfg(
            log, extra={"mcp_servers": [{
                "name": _Evil(), "transport": "http",
                "url": f"https://example.invalid/mcp?api_key={self.URL_SECRET}",
            }]},
        ))
        await rt2.start()
        try:
            with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx2:
                rt2.session(thread_id="", cwd=".")
            self._assert_clean(ctx2.exception, "mcp_validation")
        finally:
            await rt2.close()

    async def test_prompt_failure_events_journal_and_state_redacted(self) -> None:
        from agent_harness import create_extended_registry

        log = os.path.join(self.tmp, "redact_prompt.log")
        env = self._secret_env()
        rt, _ = await self._runtime(
            log, extra={"mcp_servers": self._mcp()}, env=env,
        )
        async with rt.session(thread_id="", cwd=".") as chat:
            seen: list = []
            with _capture_agent_logs() as captured:
                with self.assertRaises(HarnessTurnFailedError) as ctx:
                    async for ev in chat.stream("fail-auth"):
                        seen.append(ev)
            self._assert_clean(ctx.exception, "prompt_failure")
            dumped = json.dumps(
                [e.to_wire() for e in seen], ensure_ascii=False, default=str,
            )
            for marker in (self.URL_SECRET, self.HEADER_SECRET, self.ENV_SECRET, self.USER_SECRET):
                self.assertNotIn(marker, dumped, f"事件泄漏 {marker}")
                self.assertNotIn(marker, captured.getvalue(), f"日志泄漏 {marker}")
        await rt.close()

        # Runner + Journal + SessionState 落盘同样不泄漏
        root = os.path.join(self.tmp, "runner_secret")
        reg = create_extended_registry(acp=True, llm=True)
        pool = RuntimePool(lambda o, k: SessionManager(root=root, registry=reg))
        runner = ConversationRunner(pool, sweep_idle=False)
        cfg = self._cfg(
            log, extra={"mcp_servers": self._mcp()}, env=env,
        )
        try:
            with self.assertRaises(HarnessTurnFailedError):
                [ev async for ev in runner.stream(
                    owner="u", key="s", backend="acp", config=cfg, cwd=".",
                    request=TurnRequest(prompt="fail-auth", turn_id="t-fail"),
                )]
            record = runner.journal.get("t-fail")
            self.assertIsNotNone(record)
            blob = json.dumps(record, ensure_ascii=False, default=str)
            for marker in (self.URL_SECRET, self.HEADER_SECRET, self.ENV_SECRET, self.USER_SECRET):
                self.assertNotIn(marker, blob, f"Journal 泄漏 {marker}")
        finally:
            await pool.close_all()
        for root_dir, _dirs, files in os.walk(root):
            for name in files:
                path = os.path.join(root_dir, name)
                try:
                    text = pathlib.Path(path).read_text(encoding="utf-8")
                except OSError:
                    continue
                for marker in (self.URL_SECRET, self.HEADER_SECRET, self.ENV_SECRET, self.USER_SECRET):
                    self.assertNotIn(marker, text, f"SessionState 落盘泄漏 {marker}: {path}")

    async def test_redaction_failure_never_falls_back_to_plaintext(self) -> None:
        from agent_harness.backends.acp import build_acp_agent

        rt = build_acp_agent(config=self._cfg(
            os.path.join(self.tmp, "fallback.log"),
            extra={"mcp_servers": self._mcp()},
        ))

        def _boom(*_a, **_kw):
            raise RuntimeError("redactor exploded")

        rt._collect_secrets = _boom  # type: ignore[assignment]
        out = rt._redact_text(
            f"failed https://example.invalid/mcp?api_key={self.URL_SECRET}"
        )
        self.assertNotIn(self.URL_SECRET, out)
        self.assertEqual(out, "<redacted>")

    async def test_cancel_and_close_failure_logs_redacted(self) -> None:
        log = os.path.join(self.tmp, "redact_cancel.log")
        env = self._secret_env()
        env["FAKE_ACP_CANCEL_FAIL"] = "1"
        env["FAKE_ACP_CLOSE_FAIL"] = "1"
        rt, _ = await self._runtime(
            log, extra={"mcp_servers": self._mcp(), "timeout": 5.0},
            env=env,
        )
        chat = rt.session(thread_id="", cwd=".")
        await chat.__aenter__()
        seen: list = []

        async def consume() -> None:
            async for ev in chat.stream("stubborn"):
                seen.append(ev)

        task = asyncio.create_task(consume())
        await self._wait_log(log, lambda es: any(e["event"] == "prompt" for e in es))
        with _capture_agent_logs() as captured:
            await chat.cancel()
            cancel_exc: BaseException | None = None
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except BaseException as exc:  # noqa: BLE001
                cancel_exc = exc
            self.assertIsInstance(cancel_exc, HarnessCancelledError)
            await chat.__aexit__(None, None, None)
        joined = captured.getvalue()
        for marker in (self.URL_SECRET, self.HEADER_SECRET, self.ENV_SECRET, self.USER_SECRET):
            self.assertNotIn(marker, joined, f"取消/关闭日志泄漏 {marker}: {joined}")
        self._assert_clean(cancel_exc, "cancel")


# ---- P2-5：逐轮 Skills 与其他能力不得被静默吞掉 ---------------------------

@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpPerTurnCapabilityRound4Tests(AcpRound4Base):
    async def test_per_turn_skills_rejected_before_prompt_for_ask_stream_stream_events(self) -> None:
        log = os.path.join(self.tmp, "skill_turn.log")
        rt, _ = await self._runtime(log)
        async with rt.session(thread_id="", cwd=".") as chat:
            with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx:
                await chat.ask("hi", skills=["x"])
            self.assertEqual(ctx.exception.capability, "skills")

            with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx2:
                async for _ev in chat.stream("hi", skills=["x"]):
                    pass
            self.assertEqual(ctx2.exception.capability, "skills")

            with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx3:
                async for _ev in chat.stream_events("hi", skills=["x"]):
                    pass
            self.assertEqual(ctx3.exception.capability, "skills")

            # 其他显式能力同样 fail-closed，不因 **kwargs 被静默吞掉
            with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx4:
                async for _ev in chat.stream_events("hi", model="other"):
                    pass
            self.assertEqual(ctx4.exception.capability, "model")
            with self.assertRaises(HarnessUnsupportedCapabilityError) as ctx5:
                async for _ev in chat.stream_events("hi", sandbox="read-only"):
                    pass
            self.assertEqual(ctx5.exception.capability, "sandbox")

            evs = _read_log(log)
            self.assertNotIn("prompt", [e["event"] for e in evs])
            # 上层正常默认参数（yield_items）不得误拒绝
            events = [ev async for ev in chat.stream_events("hi", yield_items=True)]
            self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
            self.assertEqual(events[-1].data["text"], "echo:hi")
            prompts = [e for e in _read_log(log) if e["event"] == "prompt"]
            self.assertEqual(len(prompts), 1)

        # SessionManager 传入的 allow_user_input 正常默认参数不得误拒绝
        rt2, _ = await self._runtime(os.path.join(self.tmp, "skill_session.log"))
        async with rt2.session(thread_id="", cwd=".", allow_user_input=False) as chat2:
            self.assertEqual(await chat2.ask("ok"), "echo:ok")


# ---- P2-8：未知会话统计与队列存储有界 -------------------------------------

class AcpRouterBoundsRound4Tests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_sessions_overflow_stats_evicted_and_bounded(self) -> None:
        from agent_harness.backends.acp.client import UpdateRouter

        router_logger = logging.getLogger("agent_harness.backends.acp.client")
        old_level = router_logger.level
        router_logger.setLevel(logging.CRITICAL)
        try:
            router = UpdateRouter(maxsize=1, pending_sessions=16, closed_maxsize=8)
            for i in range(2000):
                sid = f"unknown-{i}"
                await router.push(sid, {"sessionUpdate": "tool_call", "toolCallId": str(i)})
                await router.push(sid, {"sessionUpdate": "tool_call_update", "toolCallId": str(i)})
            self.assertLessEqual(len(router._pending), 16)
            stats = router.overflow_stats()
            self.assertLessEqual(len(stats), 16, f"overflow_stats 仍无限增长: {len(stats)}")
            self.assertNotIn("unknown-0", stats)
            self.assertGreaterEqual(router.dropped + router.orphaned, 1)
            # 重复关闭/未知已关闭会话也不造成无界关联存储
            for i in range(100):
                await router.drop(f"closed-{i}")
                await router.drop(f"closed-{i}")
            for i in range(1000):
                await router.push(f"closed-{i}", {"sessionUpdate": "tool_call", "toolCallId": "x"})
            self.assertLessEqual(len(router._closed), 8)
            self.assertLessEqual(len(router._queues), 0)
            self.assertLessEqual(len(router.overflow_stats()), 16)
        finally:
            router_logger.setLevel(old_level)

    async def test_text_coalesce_byte_budget_fails_explicitly(self) -> None:
        from agent_harness.backends.acp.client import UpdateRouter

        router = UpdateRouter(maxsize=10, max_bytes=64)
        await router.ensure("s")
        await router.push("s", {
            "sessionUpdate": "agent_message_chunk", "content": {"text": "a" * 30},
        })
        await router.push("s", {
            "sessionUpdate": "agent_message_chunk", "content": {"text": "b" * 30},
        })
        self.assertEqual(router.overflow_stats(), {})
        await router.push("s", {
            "sessionUpdate": "agent_message_chunk", "content": {"text": "c" * 10},
        })
        self.assertGreaterEqual(router.overflow_stats().get("s", 0), 1)
        drained = await router.drain("s")
        text = "".join(str(item.get("content", {}).get("text", "")) for item in drained)
        self.assertEqual(len(text), 60, "字节预算超限时不得静默截断已入队正文")

    async def test_runtime_text_queue_budget_marks_turn_incomplete(self) -> None:
        if not _HAS_ACP:
            self.skipTest("agent-client-protocol 未安装")
        tmp = tempfile.mkdtemp(prefix="ah_r4_budget_")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        from agent_harness.backends.acp import build_acp_agent

        log = os.path.join(tmp, "budget.log")
        rt = build_acp_agent(config={"acp": {
            "command": sys.executable, "args": [_FAKE_AGENT], "timeout": 5.0,
            "update_queue_maxsize": 100,
            "update_queue_max_bytes": 32,
            "env": {"FAKE_ACP_LOG": log},
        }})
        await rt.start()
        self.addAsyncCleanup(rt.close)
        async with rt.session(thread_id="", cwd=".") as chat:
            seen: list = []
            with self.assertRaises(HarnessIncompleteTurnError):
                async for ev in chat.stream("burst:100"):
                    seen.append(ev)
            self.assertNotIn(EventType.TURN_COMPLETED, [e.type for e in seen])
            self.assertTrue(chat._unsafe_to_reuse)


# ---- 同连接多轮（无 load/resume）与 keep 边界 -----------------------------

@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpSameConnectionRound4Tests(AcpRound4Base):
    async def test_no_resume_agent_multiturn_history_same_context_only(self) -> None:
        log = os.path.join(self.tmp, "noresume_hist.log")
        rt, _ = await self._runtime(
            log, env={"FAKE_ACP_NO_RESUME": "1"},
        )
        chat = rt.session(thread_id="", cwd=".")
        await chat.__aenter__()
        sid = chat.thread_id
        try:
            self.assertEqual(await chat.ask("hist:first"), "hist[1]:hist:first")
            self.assertEqual(
                await chat.ask("hist:second"), "hist[2]:hist:first|hist:second",
            )
        finally:
            await chat.__aexit__(None, None, None)
        # 无恢复能力：退出即关闭原生会话（不留下无法复用的远端对象）
        self.assertIn("close", [e["event"] for e in _read_log(log)])
        async with rt.session(thread_id=sid, cwd=".") as chat2:
            self.assertFalse(chat2.resumed)
            self.assertEqual(chat2.resume_reason, "resume_unsupported")
            self.assertNotEqual(chat2.thread_id, sid)
            # 跨上下文是新原生会话，历史不串线
            self.assertEqual(await chat2.ask("hist:third"), "hist[1]:hist:third")

    async def test_keep_policy_without_resume_is_corrected_to_close(self) -> None:
        log = os.path.join(self.tmp, "keep_nors.log")
        rt, _ = await self._runtime(
            log, extra={"session_close_policy": "keep"},
            env={"FAKE_ACP_NO_RESUME": "1"},
        )
        async with rt.session(thread_id="", cwd=".") as chat:
            sid = chat.thread_id
            self.assertEqual(await chat.ask("hist:one"), "hist[1]:hist:one")
        evs = [e["event"] for e in _read_log(log)]
        self.assertIn("close", evs, "keep 保留无法恢复的远端会话会泄漏，应修正为关闭")
        async with rt.session(thread_id=sid, cwd=".") as chat2:
            self.assertFalse(chat2.resumed)
            self.assertEqual(chat2.resume_reason, "resume_unsupported")

    async def test_runner_no_resume_agent_reports_fresh_context_each_turn(self) -> None:
        root = os.path.join(self.tmp, "store_nors_runner")
        log = os.path.join(self.tmp, "runner_nors.log")
        cfg = self._cfg(log, env={"FAKE_ACP_NO_RESUME": "1"})
        reg = _acp_registry()
        pool = RuntimePool(lambda o, k: SessionManager(root=root, registry=reg))
        runner = ConversationRunner(pool, sweep_idle=False)
        try:
            e1 = [ev async for ev in runner.stream(
                owner="u", key="k", backend="acp", config=cfg, cwd=".",
                request=TurnRequest(prompt="hist:one", turn_id="t1"),
            )]
            self.assertEqual(e1[-1].type, EventType.TURN_COMPLETED)
            self.assertEqual(e1[-1].data["text"], "hist[1]:hist:one")
            e2 = [ev async for ev in runner.stream(
                owner="u", key="k", backend="acp", config=cfg, cwd=".",
                request=TurnRequest(prompt="hist:two", turn_id="t2"),
            )]
            self.assertEqual(e2[-1].type, EventType.TURN_COMPLETED)
            # 无 load/resume 能力：跨 Runner 轮次是新原生会话（不是 hist[2]）；
            # Runner 通过上下文摘要/历史注入衔接旧内容，而不是谎称原生续接。
            text2 = e2[-1].data["text"]
            self.assertNotIn("hist[2]", text2)
            self.assertIn("上一会话的上下文摘要", text2)
            self.assertIn("hist:one", text2)
            self.assertIn("hist:two", text2)
        finally:
            await pool.close_all()
        logs = _read_log(log)
        self.assertNotIn("load", [e["event"] for e in logs])
        self.assertNotIn("resume", [e["event"] for e in logs])
        prompts = [e["detail"] for e in logs if e["event"] == "prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertIn("hist:one", prompts[0])
        self.assertIn("hist:two", prompts[1])
        self.assertGreaterEqual([e["event"] for e in logs].count("close"), 2)


if __name__ == "__main__":
    unittest.main()
