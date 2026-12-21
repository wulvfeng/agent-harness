"""LLM 真实本地 HTTP Mock Server 测试矩阵（P1-1/2/3/7 + P2 传输/会话）。

不使用注入式生成器替代生产默认 Transport：所有请求走真实
``httpx_transport`` → 本地 ThreadingHTTPServer。三个协议分别覆盖：
非流式 ask / 流式 stream / 多轮历史 / HTTP 错误 / 超时 / 取消 / 断流 /
SSE 分帧 / usage / 工具与长度限制 / 空响应 / 并发不阻塞 / 无泄漏。
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent_harness import (
    EventType,
    HarnessCancelledError,
    HarnessIncompleteTurnError,
    HarnessTimeoutError,
    HarnessTurnFailedError,
)
from agent_harness.backends.llm import build_llm_agent

try:
    import httpx  # noqa: F401

    _HAS_HTTPX = True
except ImportError:  # pragma: no cover
    _HAS_HTTPX = False

PROTOCOLS = ("openai-chat", "openai-responses", "anthropic")


def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj) + "\n\n"


class MockLLMServer:
    """可切换行为模式的本地 HTTP 服务（三协议路径自动分派）。"""

    def __init__(self) -> None:
        self.mode = "ok"
        self.status_code = 500
        self.requests: list[dict] = []
        self.release = threading.Event()
        self.request_event = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # noqa: D401 - 静默日志
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw or b"{}")
                except Exception:  # noqa: BLE001
                    body = {}
                outer.requests.append({
                    "path": self.path,
                    "body": body,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                })
                outer.request_event.set()
                try:
                    outer._handle(self, body)
                except (BrokenPipeError, ConnectionError, OSError):
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def close(self) -> None:
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()

    def reset(self, mode: str = "ok", *, status_code: int = 500) -> None:
        self.mode = mode
        self.status_code = status_code
        self.requests.clear()
        self.request_event.clear()

    # ---- 响应构造 ------------------------------------------------------

    def _handle(self, h: BaseHTTPRequestHandler, body: dict) -> None:
        mode = self.mode
        if mode == "hang_before_headers":
            self.release.wait(5.0)
            return
        if mode == "status":
            out = b'{"error":{"message":"sensitive-body-should-not-leak"}}'
            h.send_response(self.status_code)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(out)))
            h.end_headers()
            h.wfile.write(out)
            h.wfile.flush()
            return
        if mode == "invalid_body":
            out = b"this is not json"
            h.send_response(200)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(out)))
            h.end_headers()
            h.wfile.write(out)
            h.wfile.flush()
            return
        if mode == "redirect":
            h.send_response(302)
            h.send_header("Location", "http://127.0.0.1:1/elsewhere")
            h.send_header("Content-Length", "0")
            h.end_headers()
            return

        path = h.path
        protocol = (
            "openai-chat" if path.endswith("/chat/completions")
            else "openai-responses" if path.endswith("/responses")
            else "anthropic"
        )
        if bool(body.get("stream")):
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Connection", "close")
            h.end_headers()
            self._stream_body(h, protocol, mode)
            h.close_connection = True
            return
        payload = self._nonstream_payload(protocol, mode)
        out = json.dumps(payload).encode("utf-8")
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(out)))
        h.end_headers()
        h.wfile.write(out)
        h.wfile.flush()

    def _write(self, h: BaseHTTPRequestHandler, text: str) -> None:
        h.wfile.write(text.encode("utf-8"))
        h.wfile.flush()

    def _stream_body(self, h: BaseHTTPRequestHandler, protocol: str, mode: str) -> None:
        if mode == "hang_after_headers":
            if protocol == "openai-chat":
                self._write(h, _sse({"choices": [{"delta": {"content": "part"}, "finish_reason": None}]}))
            elif protocol == "openai-responses":
                self._write(h, _sse({"type": "response.output_text.delta", "delta": "part"}))
            else:
                self._write(h, _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "part"}}))
            self.release.wait(5.0)
            return
        if mode == "heartbeat":
            if protocol == "openai-chat":
                self._write(h, _sse({"choices": [{"delta": {"content": "x"}, "finish_reason": None}]}))
            while not self.release.is_set():
                self._write(h, ": ping\n\n")
                if self.release.wait(0.03):
                    break
            return

        if mode == "done_only":
            self._write(h, "data: [DONE]\n\n")
            return
        if mode == "partial_done":
            if protocol == "openai-chat":
                self._write(h, _sse({"choices": [{"delta": {"content": "partial"}, "finish_reason": None}]}))
            elif protocol == "openai-responses":
                self._write(h, _sse({"type": "response.output_text.delta", "delta": "partial"}))
            else:
                self._write(h, _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "partial"}}))
            self._write(h, "data: [DONE]\n\n")
            return

        if protocol == "openai-chat":
            self._stream_chat(h, mode)
        elif protocol == "openai-responses":
            self._stream_responses(h, mode)
        else:
            self._stream_anthropic(h, mode)

    def _stream_chat(self, h: BaseHTTPRequestHandler, mode: str) -> None:
        if mode == "invalid_json":
            self._write(h, "data: not-json\n\n")
            return
        if mode == "truncate":
            self._write(h, _sse({"choices": [{"delta": {"content": "partial"}, "finish_reason": None}]}))
            return
        if mode == "empty_stream":
            self._write(h, _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}))
            self._write(h, "data: [DONE]\n\n")
            return
        if mode == "whitespace_stream":
            self._write(h, _sse({"choices": [{"delta": {"content": "   \n "}, "finish_reason": None}]}))
            self._write(h, _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}))
            self._write(h, "data: [DONE]\n\n")
            return
        if mode == "late_text":
            self._write(h, _sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]}))
            self._write(h, _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}))
            self._write(h, _sse({"choices": [{"delta": {"content": "LATE"}, "finish_reason": None}]}))
            self._write(h, "data: [DONE]\n\n")
            return
        if mode == "double_terminal":
            self._write(h, _sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]}))
            self._write(h, _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}))
            self._write(h, _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}))
            self._write(h, "data: [DONE]\n\n")
            return
        if mode == "error_then_completed":
            self._write(h, _sse({"choices": [{"delta": {"content": "x"}, "finish_reason": None}]}))
            self._write(h, _sse({"error": {"message": "boom"}}))
            self._write(h, _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}))
            self._write(h, "data: [DONE]\n\n")
            return
        if mode == "tool":
            self._write(h, _sse({"choices": [{"delta": {"tool_calls": [{"id": "c1"}]}, "finish_reason": None}]}))
            self._write(h, _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}))
            self._write(h, "data: [DONE]\n\n")
            return
        if mode == "length":
            self._write(h, _sse({"choices": [{"delta": {"content": "x"}, "finish_reason": None}]}))
            self._write(h, _sse({"choices": [{"delta": {}, "finish_reason": "length"}]}))
            self._write(h, "data: [DONE]\n\n")
            return
        if mode == "content_filter":
            self._write(h, _sse({"choices": [{"delta": {}, "finish_reason": "content_filter"}]}))
            self._write(h, "data: [DONE]\n\n")
            return
        if mode == "multiline":
            # 多行 data 拼接 + 注释心跳 + 跨行 event
            self._write(h, ": heartbeat\n\n")
            self._write(h, "event: message\n")
            self._write(h, 'data: {"choices":[{"delta":\ndata: {"content":"pong"},"finish_reason":null}]}\n\n')
            self._write(h, _sse({
                "choices": [{"delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }))
            return
        if mode == "usage_final_chunk":
            self._write(h, _sse({"choices": [{"delta": {"content": "po"}, "finish_reason": None}]}))
            self._write(h, _sse({"choices": [{"delta": {"content": "ng"}, "finish_reason": None}]}))
            self._write(h, _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}))
            self._write(h, _sse({"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}}))
            self._write(h, "data: [DONE]\n\n")
            return
        if mode == "usage_missing":
            self._write(h, _sse({"choices": [{"delta": {"content": "pong"}, "finish_reason": None}]}))
            self._write(h, _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}))
            self._write(h, "data: [DONE]\n\n")
            return
        # ok
        self._write(h, _sse({"choices": [{"delta": {"content": "po"}, "finish_reason": None}]}))
        self._write(h, _sse({"choices": [{"delta": {"content": "ng"}, "finish_reason": None}]}))
        self._write(h, _sse({
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        }))
        self._write(h, "data: [DONE]\n\n")

    def _stream_responses(self, h: BaseHTTPRequestHandler, mode: str) -> None:
        if mode == "status_in_progress":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "partial"}))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"status": "in_progress", "output": []},
            }))
            return
        if mode == "status_queued":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "partial"}))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"status": "queued", "output": []},
            }))
            return
        if mode == "status_unknown":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "partial"}))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"status": "mystery", "output": []},
            }))
            return
        if mode == "status_missing":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "partial"}))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"output": []},
            }))
            return
        if mode == "contradictory":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "partial"}))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [],
                },
            }))
            return
        if mode == "incomplete_missing_status":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "partial"}))
            self._write(h, _sse({
                "type": "response.incomplete",
                "response": {
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [],
                },
            }))
            return
        if mode == "cancelled_event":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "partial"}))
            self._write(h, _sse({
                "type": "response.cancelled",
                "response": {"status": "cancelled", "output": []},
            }))
            return
        if mode == "failed_missing_status":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "partial"}))
            self._write(h, _sse({
                "type": "response.failed",
                "response": {"output": []},
            }))
            return
        if mode == "partial_done_in_progress":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "partial"}))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"status": "in_progress", "output": []},
            }))
            self._write(h, "data: [DONE]\n\n")
            return
        if mode == "truncate":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "partial"}))
            return
        if mode == "empty_stream":
            self._write(h, _sse({
                "type": "response.completed",
                "response": {
                    "status": "completed", "output": [],
                    "usage": {"input_tokens": 1, "output_tokens": 0, "total_tokens": 1},
                },
            }))
            return
        if mode == "whitespace_stream":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "  \n "}))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"status": "completed", "output": []},
            }))
            return
        if mode == "late_text":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "ok"}))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"status": "completed", "output": []},
            }))
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "LATE"}))
            return
        if mode == "double_terminal":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "ok"}))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"status": "completed", "output": []},
            }))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
            }))
            return
        if mode == "error_then_completed":
            self._write(h, _sse({"type": "response.failed", "response": {"status": "failed"}}))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"status": "completed", "output": []},
            }))
            return
        if mode == "incomplete":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "partial"}))
            self._write(h, _sse({
                "type": "response.incomplete",
                "response": {
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                },
            }))
            return
        if mode == "function_call":
            self._write(h, _sse({
                "type": "response.output_item.added",
                "item": {"type": "function_call", "name": "f", "call_id": "c1"},
            }))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"status": "completed", "output": [{"type": "function_call"}]},
            }))
            return
        if mode == "failed":
            self._write(h, _sse({"type": "response.failed", "response": {"status": "failed"}}))
            return
        if mode == "refusal":
            self._write(h, _sse({"type": "response.refusal.delta", "delta": "no"}))
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"status": "completed", "output": []},
            }))
            return
        if mode == "usage_missing":
            self._write(h, _sse({"type": "response.output_text.delta", "delta": "pong"}))
            self._write(h, _sse({"type": "response.completed", "response": {"status": "completed"}}))
            return
        if mode == "multiline":
            self._write(h, "event: response.output_text.delta\n")
            self._write(h, 'data: {"type":"response.output_text.delta",\ndata: "delta":"pong"}\n\n')
            self._write(h, _sse({
                "type": "response.completed",
                "response": {"status": "completed", "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}},
            }))
            return
        # ok
        self._write(h, _sse({"type": "response.output_text.delta", "delta": "po"}))
        self._write(h, _sse({"type": "response.output_text.delta", "delta": "ng"}))
        self._write(h, _sse({
            "type": "response.completed",
            "response": {
                "status": "completed",
                "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
            },
        }))

    def _stream_anthropic(self, h: BaseHTTPRequestHandler, mode: str) -> None:
        if mode == "truncate":
            self._write(h, _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "partial"}}))
            return
        if mode == "empty_stream":
            self._write(h, _sse({"type": "message_start", "message": {"usage": {"input_tokens": 3}}}))
            self._write(h, _sse({
                "type": "message_delta", "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 0},
            }))
            self._write(h, _sse({"type": "message_stop"}))
            return
        if mode == "whitespace_stream":
            self._write(h, _sse({"type": "message_start", "message": {"usage": {"input_tokens": 3}}}))
            self._write(h, _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "  \n "}}))
            self._write(h, _sse({
                "type": "message_delta", "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 1},
            }))
            self._write(h, _sse({"type": "message_stop"}))
            return
        if mode == "late_text":
            self._write(h, _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "ok"}}))
            self._write(h, _sse({
                "type": "message_delta", "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 1},
            }))
            self._write(h, _sse({"type": "message_stop"}))
            self._write(h, _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "LATE"}}))
            return
        if mode == "double_terminal":
            self._write(h, _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "ok"}}))
            self._write(h, _sse({
                "type": "message_delta", "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 1},
            }))
            self._write(h, _sse({"type": "message_stop"}))
            self._write(h, _sse({
                "type": "message_delta", "delta": {"stop_reason": "max_tokens"},
            }))
            self._write(h, _sse({"type": "message_stop"}))
            return
        if mode == "error_then_completed":
            self._write(h, _sse({"type": "error", "error": {"message": "boom"}}))
            self._write(h, _sse({
                "type": "message_delta", "delta": {"stop_reason": "end_turn"},
            }))
            self._write(h, _sse({"type": "message_stop"}))
            return
        if mode == "tool":
            self._write(h, _sse({
                "type": "content_block_start",
                "content_block": {"type": "tool_use", "id": "t1", "name": "f"},
            }))
            self._write(h, _sse({
                "type": "message_delta", "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 2},
            }))
            self._write(h, _sse({"type": "message_stop"}))
            return
        if mode == "length":
            self._write(h, _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "x"}}))
            self._write(h, _sse({
                "type": "message_delta", "delta": {"stop_reason": "max_tokens"},
                "usage": {"output_tokens": 2},
            }))
            self._write(h, _sse({"type": "message_stop"}))
            return
        if mode == "usage_missing":
            self._write(h, _sse({"type": "message_start", "message": {}}))
            self._write(h, _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "pong"}}))
            self._write(h, _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}))
            self._write(h, _sse({"type": "message_stop"}))
            return
        if mode == "multiline":
            self._write(h, _sse({"type": "message_start", "message": {"usage": {"input_tokens": 4}}}))
            self._write(h, 'data: {"type":"content_block_delta",\ndata: "delta":{"type":"text_delta","text":"pong"}}\n\n')
            self._write(h, _sse({
                "type": "message_delta", "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 2},
            }))
            self._write(h, _sse({"type": "message_stop"}))
            return
        # ok
        self._write(h, _sse({"type": "message_start", "message": {"usage": {"input_tokens": 7}}}))
        self._write(h, _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "po"}}))
        self._write(h, _sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "ng"}}))
        self._write(h, _sse({
            "type": "message_delta", "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 3},
        }))
        self._write(h, _sse({"type": "message_stop"}))

    def _nonstream_payload(self, protocol: str, mode: str) -> dict:
        if mode == "no_choices":
            return {}
        if protocol == "openai-chat":
            if mode == "tool":
                return {"choices": [{"message": {"content": None, "tool_calls": [{"id": "c1"}]}, "finish_reason": "tool_calls"}]}
            if mode == "length":
                return {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}]}
            if mode == "content_filter":
                return {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]}
            if mode == "empty":
                return {"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]}
            if mode == "whitespace":
                return {"choices": [{"message": {"content": "  \n "}, "finish_reason": "stop"}]}
            if mode == "no_choices":
                return {"choices": []}
            if mode == "usage_missing":
                return {"choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}]}
            return {
                "choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
            }
        if protocol == "openai-responses":
            if mode in ("tool", "function_call"):
                return {"status": "completed", "output": [{"type": "function_call", "name": "f"}]}
            if mode in (
                "status_queued", "status_in_progress", "status_unknown",
                "status_missing", "partial_done_in_progress",
            ):
                status = {
                    "status_queued": "queued",
                    "status_in_progress": "in_progress",
                    "status_unknown": "mystery",
                    "partial_done_in_progress": "in_progress",
                }.get(mode)
                out = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "partial"}]}]}
                if status is not None:
                    out["status"] = status
                return out
            if mode == "contradictory":
                return {
                    "status": "completed",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": "partial"}]}],
                }
            if mode == "incomplete_missing_status":
                return {
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": "partial"}]}],
                }
            if mode == "cancelled_event":
                return {
                    "status": "cancelled",
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": "partial"}]}],
                }
            if mode == "failed_missing_status":
                return {
                    "error": {"message": "boom"},
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": "partial"}]}],
                }
            if mode == "incomplete":
                return {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": []}
            if mode == "failed":
                return {"status": "failed", "error": {"message": "boom"}, "output": []}
            if mode == "refusal":
                return {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}]}
            if mode == "empty":
                return {"status": "completed", "output": []}
            if mode == "whitespace":
                return {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "  \n "}]}]}
            if mode == "usage_missing":
                return {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "pong"}]}]}
            return {
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "pong"}]}],
                "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
            }
        # anthropic
        if mode == "tool":
            return {"type": "message", "content": [{"type": "tool_use", "id": "t1", "name": "f"}], "stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 1}}
        if mode == "length":
            return {"type": "message", "content": [{"type": "text", "text": "x"}], "stop_reason": "max_tokens", "usage": {"input_tokens": 1, "output_tokens": 1}}
        if mode == "empty":
            return {"type": "message", "content": [], "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 0}}
        if mode == "whitespace":
            return {"type": "message", "content": [{"type": "text", "text": "  \n "}], "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1}}
        if mode == "no_stop_reason":
            return {"type": "message", "content": [{"type": "text", "text": "pong"}]}
        if mode == "usage_missing":
            return {"type": "message", "content": [{"type": "text", "text": "pong"}], "stop_reason": "end_turn"}
        return {
            "type": "message",
            "content": [{"type": "text", "text": "pong"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 7, "output_tokens": 3},
        }


@unittest.skipUnless(_HAS_HTTPX, "httpx 未安装（agent-harness[llm]）")
class LlmHttpRealTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = MockLLMServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.close()

    def setUp(self) -> None:
        self.server.reset("ok")

    async def _runtime(self, protocol: str = "openai-chat", **extra):
        cfg = {
            "protocol": protocol,
            "base_url": self.server.base_url,
            "model": "m",
            "api_key": "KEY",
            **extra,
        }
        rt = build_llm_agent(config=cfg)
        await rt.start()
        self.addAsyncCleanup(rt.close)
        return rt

    async def _session(self, protocol: str = "openai-chat", **extra):
        rt = await self._runtime(protocol, **extra)
        chat = rt.session()
        await chat.__aenter__()
        self.addAsyncCleanup(chat.__aexit__, None, None, None)
        return chat

    # ---- P1-1：默认非流式 ask（三协议）--------------------------------

    async def test_ask_nonstream_all_protocols(self) -> None:
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.server.reset("ok")
                chat = await self._session(protocol)
                self.assertEqual(await chat.ask("hi"), "pong")
                self.assertEqual(len(self.server.requests), 1)
                body = self.server.requests[0]["body"]
                self.assertFalse(body["stream"])
                # 认证头只发往配置的 URL
                hdrs = self.server.requests[0]["headers"]
                if protocol == "anthropic":
                    self.assertEqual(hdrs.get("x-api-key"), "KEY")
                else:
                    self.assertEqual(hdrs.get("authorization"), "Bearer KEY")

    async def test_ask_http_error_classification(self) -> None:
        cases = {
            401: "http_auth",
            403: "http_permission",
            429: "http_rate_limit",
            500: "http_server",
        }
        for protocol in PROTOCOLS:
            for code, err_type in cases.items():
                with self.subTest(protocol=protocol, code=code):
                    self.server.reset("status", status_code=code)
                    chat = await self._session(protocol)
                    with self.assertRaises(HarnessTurnFailedError) as ctx:
                        await chat.ask("hi")
                    self.assertEqual(ctx.exception.error_type, err_type)
                    # 不泄漏响应体（敏感信息）
                    self.assertNotIn("sensitive-body", str(ctx.exception))
                    # 失败不重复请求
                    self.assertEqual(len(self.server.requests), 1)
                    # 失败不污染历史
                    self.assertEqual(len(chat._history), 0)

    async def test_ask_connection_failure(self) -> None:
        # 绑定后立刻关闭端口，得到确定性的连接拒绝
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        rt = build_llm_agent(config={
            "protocol": "openai-chat",
            "base_url": f"http://127.0.0.1:{port}/v1",
            "model": "m", "api_key": "k",
        })
        await rt.start()
        self.addAsyncCleanup(rt.close)
        async with rt.session() as chat:
            with self.assertRaises(HarnessTurnFailedError) as ctx:
                # Windows 上连接被拒可能有 ~2s 的 TCP 重试，给足超时避免误判
                await chat.ask("hi", timeout=10.0)
            self.assertEqual(ctx.exception.error_type, "http_connection")

    async def test_ask_invalid_and_empty_responses(self) -> None:
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol, kind="invalid"):
                self.server.reset("invalid_body")
                chat = await self._session(protocol)
                with self.assertRaises(HarnessTurnFailedError) as ctx:
                    await chat.ask("hi")
                self.assertEqual(ctx.exception.error_type, "llm_invalid_json")
            for mode in ("empty", "no_choices"):
                with self.subTest(protocol=protocol, kind=mode):
                    self.server.reset(mode)
                    chat = await self._session(protocol)
                    with self.assertRaises(HarnessIncompleteTurnError):
                        await chat.ask("hi")
                    self.assertEqual(len(chat._history), 0)

    async def test_ask_timeout_and_cancel_blocking_headers(self) -> None:
        self.server.reset("hang_before_headers")
        chat = await self._session("openai-chat")
        t0 = time.monotonic()
        with self.assertRaises(HarnessTimeoutError):
            await chat.ask("hi", timeout=0.15)
        self.assertLess(time.monotonic() - t0, 1.5)
        # 取消非流式阻塞请求
        self.server.reset("hang_before_headers")
        task = asyncio.create_task(chat.ask("hi2", timeout=10))
        await asyncio.sleep(0.15)
        t1 = time.monotonic()
        await chat.cancel()
        with self.assertRaises(HarnessCancelledError):
            await asyncio.wait_for(task, timeout=1.5)
        self.assertLess(time.monotonic() - t1, 1.0)
        self.assertEqual(len(chat._history), 0)

    # ---- 流式（三协议）-----------------------------------------------

    async def test_stream_success_all_protocols(self) -> None:
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.server.reset("ok")
                chat = await self._session(protocol)
                events = [ev async for ev in chat.stream("hi")]
                types = [e.type for e in events]
                self.assertIn(EventType.TEXT_DELTA, types)
                self.assertEqual(types[-1], EventType.TURN_COMPLETED)
                self.assertEqual(events[-1].data["text"], "pong")
                usage = events[-1].data.get("usage")
                self.assertIsNotNone(usage)
                if protocol == "anthropic":
                    self.assertEqual(usage["input_tokens"], 7)
                    self.assertEqual(usage["output_tokens"], 3)
                    self.assertEqual(usage["total_tokens"], 10)
                else:
                    self.assertEqual(usage["total_tokens"], 3)
                self.assertEqual(len(chat._history), 1)

    async def test_stream_usage_missing_not_fabricated(self) -> None:
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.server.reset("usage_missing")
                chat = await self._session(protocol)
                events = [ev async for ev in chat.stream("hi")]
                self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
                self.assertNotIn("usage", events[-1].data)
                self.assertNotIn(EventType.USAGE_UPDATED, [e.type for e in events])

    async def test_stream_final_usage_chunk_and_multiline_sse(self) -> None:
        chat = await self._session("openai-chat")
        self.server.reset("usage_final_chunk")
        events = [ev async for ev in chat.stream("hi")]
        self.assertEqual(events[-1].data["usage"]["total_tokens"], 5)
        self.assertEqual(events[-1].data["text"], "pong")
        # 多行 data / 注释心跳 / 跨行 event
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.server.reset("multiline")
                chat2 = await self._session(protocol)
                events = [ev async for ev in chat2.stream("hi")]
                self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(events[-1].data["text"], "pong")

    async def test_stream_truncated_must_not_succeed(self) -> None:
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.server.reset("truncate")
                chat = await self._session(protocol)
                with self.assertRaises(HarnessIncompleteTurnError):
                    [ev async for ev in chat.stream("hi")]
                self.assertEqual(len(chat._history), 0)

    async def test_stream_invalid_json_sse(self) -> None:
        self.server.reset("invalid_json")
        chat = await self._session("openai-chat")
        with self.assertRaises(HarnessTurnFailedError) as ctx:
            [ev async for ev in chat.stream("hi")]
        self.assertEqual(ctx.exception.error_type, "llm_invalid_json")

    async def test_ask_nonstream_missing_usage_and_no_redirect(self) -> None:
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.server.reset("usage_missing")
                chat = await self._session(protocol)
                self.assertEqual(await chat.ask("hi"), "pong")
                self.assertIsNone(chat._last_record.get("usage"))
        # 不跟随重定向：只发一次请求，不把认证头带到其它地址
        self.server.reset("redirect")
        chat = await self._session("openai-chat")
        with self.assertRaises(HarnessTurnFailedError):
            await chat.ask("hi")
        self.assertEqual(len(self.server.requests), 1)

    async def test_stream_tool_and_length_failures_all_protocols(self) -> None:
        cases = {
            "openai-chat": ("tool", "length", "content_filter"),
            "openai-responses": ("incomplete", "function_call", "failed", "refusal"),
            "anthropic": ("tool", "length"),
        }
        for protocol, modes in cases.items():
            for mode in modes:
                with self.subTest(protocol=protocol, mode=mode):
                    self.server.reset(mode)
                    chat = await self._session(protocol)
                    with self.assertRaises(HarnessTurnFailedError):
                        [ev async for ev in chat.stream("hi")]
                    self.assertEqual(len(chat._history), 0)
                    # 非流式同样判定
                    self.server.reset(mode)
                    with self.assertRaises(HarnessTurnFailedError):
                        await chat.ask("hi")
                    self.assertEqual(len(chat._history), 0)

    # ---- P1-2：流式单次 timeout（整体 deadline）------------------------

    async def test_stream_timeout_overrides_config_and_handles_heartbeats(self) -> None:
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.server.reset("hang_after_headers")
                chat = await self._session(protocol, timeout=30.0)
                t0 = time.monotonic()
                with self.assertRaises(HarnessTimeoutError):
                    [ev async for ev in chat.stream("hi", timeout=0.15)]
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 1.5, f"timeout 未生效: {elapsed:.2f}s")
                self.assertEqual(len(chat._history), 0)
        # 心跳不能无限延长整体超时
        self.server.reset("heartbeat")
        chat = await self._session("openai-chat")
        t0 = time.monotonic()
        with self.assertRaises(HarnessTimeoutError):
            [ev async for ev in chat.stream("hi", timeout=0.2)]
        self.assertLess(time.monotonic() - t0, 1.5)

    # ---- P1-3：取消（流式 / 提前关闭 / 并发隔离 / 下一轮不污染）---------

    async def test_stream_cancel_interrupts_blocked_read(self) -> None:
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                self.server.reset("hang_after_headers")
                chat = await self._session(protocol)
                seen: list = []

                async def consume():
                    async for ev in chat.stream("hi", timeout=10):
                        seen.append(ev.type)

                task = asyncio.create_task(consume())
                await asyncio.sleep(0.15)
                t0 = time.monotonic()
                await chat.cancel()
                with self.assertRaises(HarnessCancelledError):
                    await asyncio.wait_for(task, timeout=1.5)
                self.assertLess(time.monotonic() - t0, 1.0)
                self.assertNotIn(EventType.TURN_COMPLETED, seen)
                self.assertEqual(len(chat._history), 0)
                # 同一会话下一轮正常（上一轮取消不污染下一轮）
                self.server.reset("ok")
                events = [ev async for ev in chat.stream("next", timeout=5)]
                self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
                self.assertEqual(events[-1].data["text"], "pong")
                self.assertEqual(len(chat._history), 1)

    async def test_stream_early_close_sends_cleanup_and_next_turn_ok(self) -> None:
        self.server.reset("hang_after_headers")
        chat = await self._session("openai-chat")
        gen = chat.stream("hi", timeout=10)
        got = []
        async for ev in gen:
            got.append(ev.type)
            break
        await gen.aclose()
        self.assertEqual(len(chat._history), 0)
        # 关闭后会话可继续下一轮（generator finally 释放了锁）
        self.server.reset("ok")
        events = [ev async for ev in chat.stream("next", timeout=5)]
        self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)

    async def test_stream_cancel_does_not_affect_other_session(self) -> None:
        rt = await self._runtime("openai-chat")
        s1 = rt.session()
        s2 = rt.session()
        await s1.__aenter__()
        await s2.__aenter__()
        self.server.reset("hang_after_headers")
        t1 = asyncio.create_task(self._consume(s1, "hang"))
        await asyncio.sleep(0.2)
        self.server.reset("ok")
        t2 = asyncio.create_task(self._consume(s2, "ok"))
        await asyncio.sleep(0.05)
        await s1.cancel()
        with self.assertRaises(HarnessCancelledError):
            await asyncio.wait_for(t1, 1.5)
        events = await asyncio.wait_for(t2, 3.0)
        self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
        self.assertEqual(events[-1].data["text"], "pong")

    async def _consume(self, chat, prompt):
        return [ev async for ev in chat.stream(prompt, timeout=5)]

    # ---- 多轮历史 / 失败不污染 / 并发不阻塞 ----------------------------

    async def test_multiturn_history_and_failure_isolation(self) -> None:
        chat = await self._session("openai-chat")
        await chat.ask("第一轮")
        await chat.ask("第二轮")
        msgs = self.server.requests[-1]["body"]["messages"]
        contents = [m["content"] for m in msgs]
        self.assertIn("第一轮", contents)
        self.assertIn("pong", contents)
        self.assertEqual(contents[-1], "第二轮")
        # 失败请求不写入历史
        self.server.reset("truncate")
        with self.assertRaises(HarnessIncompleteTurnError):
            [ev async for ev in chat.stream("失败轮")]
        self.assertEqual(len(chat._history), 2)
        self.server.reset("ok")
        await chat.ask("第三轮")
        contents = [m["content"] for m in self.server.requests[-1]["body"]["messages"]]
        self.assertNotIn("失败轮", contents)
        self.assertEqual(contents[-1], "第三轮")

    async def test_five_concurrent_streams_do_not_block_event_loop(self) -> None:
        rt = await self._runtime("openai-chat")
        self.server.reset("ok")
        ticks = 0
        stop = False

        async def ticker():
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.005)

        async def one(i: int):
            chat = rt.session()
            await chat.__aenter__()
            try:
                return [ev async for ev in chat.stream(f"q{i}", timeout=5)]
            finally:
                await chat.__aexit__(None, None, None)

        tick_task = asyncio.create_task(ticker())
        results = await asyncio.gather(*(one(i) for i in range(5)))
        stop = True
        await tick_task
        self.assertGreater(ticks, 5, "事件循环被阻塞（ticker 没有推进）")
        for events in results:
            self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
            self.assertEqual(events[-1].data["text"], "pong")

    async def test_no_task_or_connection_leak_after_many_turns(self) -> None:
        chat = await self._session("openai-chat")
        baseline = len(asyncio.all_tasks())
        for i in range(5):
            events = [ev async for ev in chat.stream(f"q{i}", timeout=5)]
            self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
        await asyncio.sleep(0.05)
        self.assertLessEqual(len(asyncio.all_tasks()), baseline + 1)

    async def test_sync_custom_transport_runs_off_loop(self) -> None:
        seen = []

        def transport(req, *, timeout=None):
            seen.append(json.loads(req["body"])["stream"])
            if json.loads(req["body"])["stream"]:
                return iter([
                    'data: {"choices":[{"delta":{"content":"pong"},"finish_reason":null}]}',
                    "",
                    'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"total_tokens":1}}',
                    "",
                ])
            return json.dumps({
                "choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 1},
            })

        rt = build_llm_agent(config={
            "protocol": "openai-chat", "base_url": "http://unused", "model": "m", "api_key": "k",
        }, transport=transport)
        await rt.start()
        try:
            async with rt.session() as chat:
                self.assertEqual(await chat.ask("hi"), "pong")
                events = [ev async for ev in chat.stream("hi")]
                self.assertEqual(events[-1].data["text"], "pong")
            self.assertEqual(seen, [False, True])
        finally:
            await rt.close()

    async def test_transport_typeerror_not_retried(self) -> None:
        calls = []

        def bad_transport(req, *, cancel_event=None, timeout=None):
            calls.append(1)
            raise TypeError("transport internal bug")

        rt = build_llm_agent(config={
            "protocol": "openai-chat", "base_url": "http://unused", "model": "m", "api_key": "k",
        }, transport=bad_transport)
        await rt.start()
        try:
            async with rt.session() as chat:
                with self.assertRaises(TypeError):
                    await chat.ask("hi")
            self.assertEqual(len(calls), 1, "Transport 内部 TypeError 不得触发重复请求")
        finally:
            await rt.close()


if __name__ == "__main__":
    unittest.main()
