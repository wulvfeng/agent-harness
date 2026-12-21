"""阶段 C 第二部分：假 ACP server 真实验证（spawn/握手/流/终态/取消/清理）。

用官方 SDK 的 run_agent 起假 agent 子进程，走 AcpRuntime 的完整链路。
若本机未装 agent-client-protocol，整个测试类跳过（不阻塞核心层零依赖测试）。
"""

from __future__ import annotations

import pathlib
import sys
import unittest

from agent_harness import EventType

try:
    import acp  # noqa: F401

    _HAS_ACP = True
except ImportError:  # pragma: no cover
    _HAS_ACP = False

_FAKE_AGENT = str(pathlib.Path(__file__).with_name("_fake_acp_agent.py"))


@unittest.skipUnless(_HAS_ACP, "agent-client-protocol 未安装")
class AcpIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _config(self):
        return {
            "acp": {
                "command": sys.executable,
                "args": [_FAKE_AGENT],
                "timeout": 15.0,
            }
        }

    async def _runtime(self):
        from agent_harness.backends.acp import build_acp_agent

        rt = build_acp_agent(config=self._config())
        await rt.start()
        return rt

    async def test_full_stream_with_text_tool_and_terminal(self) -> None:
        rt = await self._runtime()
        try:
            async with rt.session(thread_id="", cwd="/tmp") as chat:
                events = [ev async for ev in chat.stream("你好")]
                types = [e.type for e in events]
                self.assertIn(EventType.TEXT_DELTA, types)
                self.assertIn(EventType.TOOL_STARTED, types)
                self.assertIn(EventType.TOOL_COMPLETED, types)
                self.assertEqual(types[-1], EventType.TURN_COMPLETED)
                # 正文 echo
                texts = [e.data["text"] for e in events if e.type is EventType.TEXT_DELTA]
                self.assertEqual("".join(texts), "echo:你好")
                # 终态唯一
                self.assertEqual(
                    sum(1 for t in types if t in (
                        EventType.TURN_COMPLETED, EventType.TURN_FAILED, EventType.TURN_CANCELLED,
                    )),
                    1,
                )
        finally:
            await rt.close()

    async def test_ask_convenience(self) -> None:
        rt = await self._runtime()
        try:
            async with rt.session(thread_id="", cwd="/tmp") as chat:
                reply = await chat.ask("hi")
                self.assertEqual(reply, "echo:hi")
        finally:
            await rt.close()

    async def test_two_sessions_isolated(self) -> None:
        rt = await self._runtime()
        try:
            s1 = rt.session(thread_id="", cwd="/tmp")
            s2 = rt.session(thread_id="", cwd="/tmp")
            self.assertIsNot(s1, s2)  # 两个默认会话独立实例
            async with s1 as c1, s2 as c2:
                e1 = [ev async for ev in c1.stream("A")]
                e2 = [ev async for ev in c2.stream("B")]
                self.assertEqual(
                    "".join(e.data["text"] for e in e1 if e.type is EventType.TEXT_DELTA),
                    "echo:A",
                )
                self.assertEqual(
                    "".join(e.data["text"] for e in e2 if e.type is EventType.TEXT_DELTA),
                    "echo:B",
                )
        finally:
            await rt.close()

    async def test_cancel_marks_session_unsafe_to_reuse(self) -> None:
        """P1-5：cancel() 通知远端，且标记会话不可安全复用（拒绝迟到事件污染下一轮）。"""
        rt = await self._runtime()
        try:
            async with rt.session(thread_id="", cwd="/tmp") as chat:
                await chat.cancel("user")
                self.assertTrue(chat.cancelled)
                self.assertTrue(chat._unsafe_to_reuse)
                # 取消后的会话拒绝续用，调用方必须新建会话
                with self.assertRaises(RuntimeError):
                    [ev async for ev in chat.stream("继续")]
            # 新会话仍可正常工作（进程未被杀）
            async with rt.session(thread_id="", cwd="/tmp") as chat2:
                events = [ev async for ev in chat2.stream("继续")]
                self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
        finally:
            await rt.close()

    async def test_conversation_runner_with_acp(self) -> None:
        """阶段 C 验收：ACP 后端经 stream_events 接 ConversationRunner。"""
        from agent_harness import ConversationRunner, HarnessRegistry, HarnessSpec, RuntimePool, SessionManager, TurnRequest
        from agent_harness.backends.acp import build_acp_agent

        reg = HarnessRegistry()
        reg.register(HarnessSpec("acp", lambda *, config=None, logger=None, **kw: build_acp_agent(
            config=config, logger=logger, **kw,
        )))
        pool = RuntimePool(lambda o, k: SessionManager(root=None, registry=reg))
        runner = ConversationRunner(pool, sweep_idle=False)
        try:
            events = [
                ev async for ev in runner.stream(
                    owner="u", key="s", backend="acp", config=self._config(),
                    cwd="/tmp", request=TurnRequest(prompt="你好"),
                )
            ]
            types = [e.type for e in events]
            self.assertEqual(types[-1], EventType.TURN_COMPLETED)
            self.assertIn(EventType.TEXT_DELTA, types)
            self.assertEqual(
                sum(1 for t in types if t in (
                    EventType.TURN_COMPLETED, EventType.TURN_FAILED, EventType.TURN_CANCELLED,
                )),
                1,
            )
        finally:
            await pool.close_all()

    async def test_permission_default_denied(self) -> None:
        # 无 permission_handler 时，权限回调应返回 RequestPermissionResponse(
        # outcome=DeniedOutcome())（官方 SDK 真实结构），不抛、不自动放行
        from acp.schema import AllowedOutcome, DeniedOutcome, RequestPermissionResponse

        from agent_harness.backends.acp.client import build_client_handler

        handler = build_client_handler(None, None)
        resp = await handler.request_permission("s", None, [])
        self.assertIsInstance(resp, RequestPermissionResponse)
        self.assertIsInstance(resp.outcome, DeniedOutcome)
        self.assertNotIsInstance(resp.outcome, AllowedOutcome)


if __name__ == "__main__":
    unittest.main()
