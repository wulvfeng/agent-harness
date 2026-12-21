"""可选的真实 Harness 联调测试（默认跳过，需显式环境变量启用）。

启用 Codex ACP（使用已安装的 @agentclientprotocol/codex-acp + 本地 Responses
Mock 网关，不消耗付费额度）：
    AH_REAL_CODEX_ACP_ENTRY=<.../node_modules/@agentclientprotocol/codex-acp/dist/index.js>
    AH_REAL_NODE=<node.exe 路径>

启用 DSH ACP 握手验证：
    AH_REAL_DSH_EXE=<dsh.exe 路径>

说明：DSH 0.2.1rc2 / 0.3.0rc2 在 Windows 上的 new_session 因运行时缺少打包的
koffi.node（快照路径 E:\\snapshot\\...）失败，属于上游二进制缺陷；本文件只做
握手/协商能力验证，不把该缺陷标记为通过。
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import acp  # noqa: F401

    _HAS_ACP = True
except ImportError:  # pragma: no cover
    _HAS_ACP = False

from agent_harness import EventType, HarnessCancelledError, HarnessError, HarnessTurnFailedError

_CODEX_ENTRY = os.environ.get("AH_REAL_CODEX_ACP_ENTRY", "")
_NODE = os.environ.get("AH_REAL_NODE", "")
_DSH_EXE = os.environ.get("AH_REAL_DSH_EXE", "")


class _ResponsesMock:
    """最小 OpenAI Responses 流式 Mock（codex CLI 可用；支持文本/工具调用/慢流）。"""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.requests: list[dict] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send_sse(self, ev, obj):
                self.wfile.write(
                    f"event: {ev}\ndata: {json.dumps(obj)}\n\n".encode()
                )
                self.wfile.flush()

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw or b"{}")
                except Exception:  # noqa: BLE001
                    body = {}
                outer.requests.append(body)
                if not self.path.endswith("/responses"):
                    out = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                text = json.dumps(body, ensure_ascii=False)
                has_tool_result = "function_call_output" in text
                want_tool = ("run-tool" in text or "deny-tool" in text) and not has_tool_result
                deny = "deny-tool" in text
                cmd = (
                    "Set-Content -Path deny_tool.txt -Value hello -Encoding ascii"
                    if deny else
                    "Set-Content -Path tool_test.txt -Value hello -Encoding ascii"
                )
                slow = "slow" in text
                reply = "pong"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                now = int(time.time())
                self._send_sse("response.created", {"type": "response.created", "response": {
                    "id": "r1", "object": "response", "created_at": now,
                    "status": "in_progress", "model": "mock-model", "output": [], "usage": None,
                }})
                if want_tool:
                    args = json.dumps({
                        "cmd": cmd,
                        "sandbox_permissions": "require_escalated",
                        "justification": "需要执行隔离临时目录中的无害命令",
                    })
                    fc = {
                        "id": "fc1", "type": "function_call", "call_id": "call_1",
                        "name": "exec_command", "arguments": "", "status": "in_progress",
                    }
                    self._send_sse("response.output_item.added", {
                        "type": "response.output_item.added", "output_index": 0, "item": fc,
                    })
                    self._send_sse("response.function_call_arguments.delta", {
                        "type": "response.function_call_arguments.delta",
                        "item_id": "fc1", "output_index": 0, "delta": args,
                    })
                    self._send_sse("response.function_call_arguments.done", {
                        "type": "response.function_call_arguments.done",
                        "item_id": "fc1", "output_index": 0, "arguments": args,
                    })
                    done_fc = dict(fc, arguments=args, status="completed")
                    self._send_sse("response.output_item.done", {
                        "type": "response.output_item.done", "output_index": 0, "item": done_fc,
                    })
                    self._send_sse("response.completed", {"type": "response.completed", "response": {
                        "id": "r1", "object": "response", "created_at": now,
                        "status": "completed", "model": "mock-model", "output": [done_fc],
                        "usage": {
                            "input_tokens": 5, "output_tokens": 2, "total_tokens": 7,
                            "input_tokens_details": {"cached_tokens": 0},
                            "output_tokens_details": {"reasoning_tokens": 0},
                        },
                    }})
                    self.close_connection = True
                    return
                item = {"id": "m1", "type": "message", "role": "assistant",
                        "status": "in_progress", "content": []}
                self._send_sse("response.output_item.added", {
                    "type": "response.output_item.added", "output_index": 0, "item": item,
                })
                self._send_sse("response.output_text.delta", {
                    "type": "response.output_text.delta", "item_id": "m1",
                    "output_index": 0, "content_index": 0, "delta": reply[:2],
                })
                if slow:
                    outer.release.wait(8)
                self._send_sse("response.output_text.delta", {
                    "type": "response.output_text.delta", "item_id": "m1",
                    "output_index": 0, "content_index": 0, "delta": reply[2:],
                })
                done_item = {"id": "m1", "type": "message", "role": "assistant",
                             "status": "completed",
                             "content": [{"type": "output_text", "text": reply, "annotations": []}]}
                self._send_sse("response.output_item.done", {
                    "type": "response.output_item.done", "output_index": 0, "item": done_item,
                })
                self._send_sse("response.completed", {"type": "response.completed", "response": {
                    "id": "r1", "object": "response", "created_at": now,
                    "status": "completed", "model": "mock-model", "output": [done_item],
                    "usage": {
                        "input_tokens": 5, "output_tokens": 2, "total_tokens": 7,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens_details": {"reasoning_tokens": 0},
                    },
                }})
                self.close_connection = True

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def close(self) -> None:
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def _codex_config(mock: _ResponsesMock, *, handler=None) -> tuple[dict, str]:
    codex_home = tempfile.mkdtemp(prefix="ah_real_codex_home_")
    cwd = tempfile.mkdtemp(prefix="ah_real_codex_cwd_")
    pathlib.Path(codex_home, "config.toml").write_text(
        f'''model = "mock-model"
model_provider = "mock"
approval_policy = "on-request"
sandbox_mode = "read-only"
[model_providers.mock]
name = "Mock"
base_url = "{mock.base_url}"
env_key = "MOCK_API_KEY"
wire_api = "responses"
''',
        encoding="utf-8",
    )
    acp_cfg = {
        "command": _NODE,
        "args": [_CODEX_ENTRY],
        "timeout": 30.0,
        "start_timeout": 30.0,
        "stop_grace": 1.0,
        "permission_timeout": 15.0,
        "env": {
            "CODEX_HOME": codex_home,
            "MOCK_API_KEY": "sk-local-dummy",
            "PATH": os.environ.get("PATH", ""),
        },
    }
    if handler is not None:
        acp_cfg["permission_handler"] = handler
    return {"acp": acp_cfg}, cwd


@unittest.skipUnless(_HAS_ACP and _CODEX_ENTRY and _NODE, "未启用真实 Codex ACP 联调")
class RealCodexAcpTests(unittest.IsolatedAsyncioTestCase):
    async def test_codex_acp_real_turns_resume_cancel(self) -> None:
        from agent_harness.backends.acp import build_acp_agent

        mock = _ResponsesMock()
        self.addCleanup(mock.close)
        cfg, cwd = _codex_config(mock)
        rt = build_acp_agent(config=cfg)
        await rt.start()
        try:
            caps = rt.negotiated_capabilities
            self.assertTrue(caps.load_session)
            self.assertTrue(caps.resume_session)
            self.assertTrue(caps.list_sessions)
            self.assertTrue(caps.close_session)
            self.assertEqual(caps.agent_info.get("name"), "@agentclientprotocol/codex-acp")
            async with rt.session(thread_id="", cwd=cwd) as chat:
                sid = chat.thread_id
                r1 = await chat.ask("first turn", timeout=25)
                self.assertIn("pong", r1)
                r2 = await chat.ask("second turn", timeout=25)
                self.assertIn("pong", r2)
                self.assertIn("first turn", json.dumps(mock.requests[-1], ensure_ascii=False))
            # 恢复（同一 CODEX_HOME，新 Runtime）
            await rt.close()
            rt2 = build_acp_agent(config=cfg)
            await rt2.start()
            try:
                async with rt2.session(thread_id=sid, cwd=cwd) as chat2:
                    self.assertTrue(chat2.resumed)
                    self.assertFalse(chat2.history_replayed)
                    r3 = await chat2.ask("third turn", timeout=25)
                    self.assertIn("pong", r3)
                # 取消阻塞中的流
                async with rt2.session(thread_id="", cwd=cwd) as chat3:
                    seen: list = []

                    async def consume():
                        async for ev in chat3.stream("slow request", timeout=25):
                            seen.append(ev.type)

                    task = asyncio.create_task(consume())
                    await asyncio.sleep(1.0)
                    await chat3.cancel()
                    with self.assertRaises(HarnessCancelledError):
                        await asyncio.wait_for(task, timeout=5.0)
                    self.assertNotIn(EventType.TURN_COMPLETED, seen)
                    self.assertTrue(chat3._unsafe_to_reuse)
            finally:
                await rt2.close()
        finally:
            await rt.close()

    async def test_codex_acp_real_tool_permission_allow_and_deny(self) -> None:
        from agent_harness.backends.acp import build_acp_agent

        mock = _ResponsesMock()
        self.addCleanup(mock.close)
        calls: list[list[str]] = []

        def handler(sid, tool, options):
            ids = [getattr(o, "option_id", None) for o in options]
            calls.append(ids)
            for o in options:
                if str(getattr(o, "kind", "")).startswith("allow"):
                    return getattr(o, "option_id")
            return None

        cfg, cwd = _codex_config(mock, handler=handler)
        rt = build_acp_agent(config=cfg)
        await rt.start()
        try:
            async with rt.session(thread_id="", cwd=cwd) as chat:
                events = [ev async for ev in chat.stream("run-tool in temp cwd", timeout=30)]
                self.assertEqual(events[-1].type, EventType.TURN_COMPLETED)
                tool_types = [
                    e.type for e in events
                    if e.type in (
                        EventType.TOOL_STARTED, EventType.TOOL_COMPLETED,
                        EventType.TOOL_FAILED,
                    )
                ]
                self.assertIn(EventType.TOOL_COMPLETED, tool_types)
                self.assertTrue(calls, "真实权限审批回调未被调用")
                out_file = pathlib.Path(cwd, "tool_test.txt")
                self.assertTrue(out_file.exists(), "真实工具调用未创建隔离临时文件")
                self.assertIn("hello", out_file.read_text(encoding="ascii", errors="ignore"))
        finally:
            await rt.close()

        # 拒绝路径：handler 返回 None → 权限被拒、不执行命令（Codex 将轮次置为 cancelled）
        mock2 = _ResponsesMock()
        self.addCleanup(mock2.close)
        deny_calls: list[list[str]] = []

        def deny_handler(sid, tool, options):
            deny_calls.append([getattr(o, "option_id", None) for o in options])
            return None

        cfg2, cwd2 = _codex_config(mock2, handler=deny_handler)
        rt2 = build_acp_agent(config=cfg2)
        await rt2.start()
        try:
            async with rt2.session(thread_id="", cwd=cwd2) as chat:
                with self.assertRaises((HarnessCancelledError, HarnessTurnFailedError)):
                    [ev async for ev in chat.stream("deny-tool in temp cwd", timeout=30)]
                self.assertTrue(deny_calls, "拒绝路径未触发权限回调")
                self.assertFalse(pathlib.Path(cwd2, "deny_tool.txt").exists())
        finally:
            await rt2.close()

    async def test_codex_acp_real_process_exit_and_cleanup(self) -> None:
        from agent_harness.backends.acp import build_acp_agent

        mock = _ResponsesMock()
        self.addCleanup(mock.close)
        cfg, cwd = _codex_config(mock)
        rt = build_acp_agent(config=cfg)
        await rt.start()
        proc = rt.proc
        self.assertIsNotNone(proc)
        pid = proc.pid
        proc.kill()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except Exception:  # noqa: BLE001
            pass
        # 进程已退出：后续会话/请求必须明确失败，不得挂死或伪造成功
        with self.assertRaises(HarnessError):
            async with rt.session(thread_id="", cwd=cwd) as chat:
                await chat.ask("after crash", timeout=10)
        await asyncio.wait_for(rt.close(), timeout=10.0)
        await rt.close()  # 幂等
        self.assertIsNotNone(proc.returncode)
        self.assertGreater(pid, 0)


@unittest.skipUnless(_HAS_ACP and _DSH_EXE, "未启用真实 DSH ACP 握手联调")
class RealDshAcpHandshakeTests(unittest.IsolatedAsyncioTestCase):
    async def test_dsh_acp_initialize_handshake(self) -> None:
        from agent_harness.backends.acp import build_dsh_acp_agent

        dsh_home = tempfile.mkdtemp(prefix="ah_real_dsh_home_")
        rt = build_dsh_acp_agent(config={"acp": {
            "dsh_command": _DSH_EXE,
            "dsh_home": dsh_home,
            "start_timeout": 45.0,
            "timeout": 30.0,
            "env": {"DEEPSEEK_BASE_URL": "http://127.0.0.1:9/v1",
                    "DEEPSEEK_API_KEY": "sk-local-dummy"},
        }})
        await rt.start()
        try:
            caps = rt.negotiated_capabilities
            self.assertEqual(caps.agent_info.get("name"), "deepseek-harness-acp")
            self.assertTrue(caps.list_sessions)
            self.assertEqual(caps.mcp_transports, ("http",))
        finally:
            await rt.close()


if __name__ == "__main__":
    unittest.main()
