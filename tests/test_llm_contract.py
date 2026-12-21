"""LLM 后端跑 BackendContract（三种协议各一份，阶段 E + 第三轮扩展）。

用假 transport 提供合规事件流，不连真实模型。开启 1.4 opt-in：
- require_native_event_stream=True（LLM 暴露 stream_events）
- expected_capabilities（能力声明与 placement_supported 一致）

⚠️ BackendContract 不在模块顶层 import（避免 unittest 收集基类本身）。
"""

from __future__ import annotations

import json
from typing import Any


def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj)


def _transport(protocol: str):
    def _fn(req: dict[str, Any], *, cancel_event=None, timeout=None):
        body = json.loads(req["body"])
        stream = bool(body.get("stream"))
        if protocol == "openai-chat":
            if stream:
                lines = [
                    _sse({"choices": [{"delta": {"content": "pong"}, "finish_reason": None}]}),
                    "",
                    _sse({
                        "choices": [{"delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
                    }),
                    "",
                ]
            else:
                lines = [json.dumps({
                    "choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}],
                    "usage": {"total_tokens": 3},
                })]
        elif protocol == "openai-responses":
            if stream:
                lines = [
                    _sse({"type": "response.output_text.delta", "delta": "pong"}),
                    "",
                    _sse({
                        "type": "response.completed",
                        "response": {
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
                        },
                    }),
                    "",
                ]
            else:
                lines = [json.dumps({
                    "status": "completed",
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": "pong"}]}],
                    "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
                })]
        else:  # anthropic
            if stream:
                lines = [
                    _sse({"type": "message_start", "message": {"usage": {"input_tokens": 1}}}),
                    "",
                    _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "pong"}}),
                    "",
                    _sse({
                        "type": "message_delta", "delta": {"stop_reason": "end_turn"},
                        "usage": {"output_tokens": 2},
                    }),
                    "",
                    _sse({"type": "message_stop"}),
                    "",
                ]
            else:
                lines = [json.dumps({
                    "type": "message",
                    "content": [{"type": "text", "text": "pong"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 2},
                })]
        return iter(lines)

    return _fn


def _cfg(protocol: str):
    return {
        "protocol": protocol, "base_url": "https://fake.local/v1",
        "model": "m", "api_key": "FAKE",
    }


def _make_test_class(protocol: str, class_name: str):
    from agent_harness import HarnessCapabilities
    from agent_harness.backends.llm import build_llm_agent
    from agent_harness.testing import BackendContract

    transport = _transport(protocol)

    class _LlmContract(BackendContract):
        backend_name = "llm"
        prompt = "Reply with pong"
        require_native_event_stream = True
        expected_capabilities = HarnessCapabilities(
            event_stream=True, stream_items=False, interrupt=False,
            user_input=False, apply_skills=False, mcp_carrier_locations=(),
        )

        def create_backend(self):
            return build_llm_agent(config=_cfg(protocol), transport=transport)

    _LlmContract.__name__ = class_name
    _LlmContract.__qualname__ = class_name
    return _LlmContract


LlmChatContract = _make_test_class("openai-chat", "LlmChatContract")
LlmResponsesContract = _make_test_class("openai-responses", "LlmResponsesContract")
LlmAnthropicContract = _make_test_class("anthropic", "LlmAnthropicContract")
