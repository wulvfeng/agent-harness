"""阶段 D 验收：纯 LLM 后端跑通两类 Runner（注入假 transport，不连真实模型）。"""

from __future__ import annotations

import json
import unittest

from agent_harness import (
    EventType,
    RuntimePool,
    SessionManager,
    StepRequest,
    StepRunner,
    TaskAgentScope,
    TurnRequest,
    create_default_registry,
)
from agent_harness.backends.llm import build_llm_agent
from agent_harness.backends.llm.runtime import LlmRuntime
from agent_harness.conversation import ConversationRunner


def _fake_transport(req, *, cancel_event=None, timeout=None):
    """假 HTTP 传输：模拟 httpx.aiter_lines()（每行独立 + 空行分帧）。"""
    body = json.loads(req["body"])
    if body.get("stream"):
        lines = [
            "data: " + json.dumps({"choices": [{"delta": {"content": "回"}, "finish_reason": None}]}),
            "",
            "data: " + json.dumps({"choices": [{"delta": {"content": "答"}, "finish_reason": None}]}),
            "",
            "data: " + json.dumps({
                "choices": [{"delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
            }),
            "",
        ]
    else:
        lines = [json.dumps({
            "choices": [{"message": {"content": "答复"}}],
            "usage": {"total_tokens": 3},
        })]
    return iter(lines)


def _llm_config():
    return {
        "protocol": "openai-chat", "base_url": "https://fake.local/v1",
        "model": "m", "api_key": "FAKE",
    }


class LlmRunnerIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_conversation_runner_with_llm(self) -> None:
        from agent_harness import HarnessRegistry, HarnessSpec

        reg = HarnessRegistry()
        reg.register(HarnessSpec("llm", lambda *, config=None, logger=None, **kw: build_llm_agent(
            config=config, logger=logger, transport=_fake_transport, **kw,
        )))
        pool = RuntimePool(lambda o, k: SessionManager(root=None, registry=reg))
        runner = ConversationRunner(pool, sweep_idle=False)
        try:
            events = [
                ev async for ev in runner.stream(
                    owner="u", key="s", backend="llm", config=_llm_config(),
                    cwd="/tmp", request=TurnRequest(prompt="hi"),
                )
            ]
            types = [e.type for e in events]
            self.assertEqual(types[-1], EventType.TURN_COMPLETED)
            self.assertIn(EventType.TEXT_DELTA, types)
            # 纯文本：无工具事件
            self.assertNotIn(EventType.TOOL_COMPLETED, types)
            self.assertNotIn(EventType.TOOL_FAILED, types)
        finally:
            await pool.close_all()

    async def test_step_runner_with_llm(self) -> None:
        from agent_harness import HarnessRegistry, HarnessSpec

        reg = HarnessRegistry()
        reg.register(HarnessSpec("llm", lambda *, config=None, logger=None, **kw: build_llm_agent(
            config=config, logger=logger, transport=_fake_transport, **kw,
        )))
        scope = TaskAgentScope(registry=reg)
        try:
            runner = StepRunner(scope)
            outcome = await runner.run(StepRequest(
                prompt="hi", backend="llm", cwd="/tmp",
            ), config=_llm_config())
            self.assertEqual(outcome.status, "completed")
            self.assertEqual(outcome.reply, "回答")
            self.assertEqual(outcome.tool_events, [])
        finally:
            await scope.close()

    async def test_llm_no_shell_or_file_capability(self) -> None:
        """LLM 后端能力声明：无工具/无技能，未声明即不支持。"""
        reg = create_default_registry()  # llm 不在默认表
        self.assertNotIn("llm", reg.names())
        rt = build_llm_agent(config=_llm_config(), transport=_fake_transport)
        # LlmRuntime 不满足「执行工具」：没有 run_tool / exec 方法
        self.assertFalse(hasattr(rt, "run_tool"))
        self.assertFalse(hasattr(rt, "exec"))
        await rt.close()


if __name__ == "__main__":
    unittest.main()
