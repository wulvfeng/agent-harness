"""dsh 实时文本增量桥接测试（流式 delta / 去重 / 启动期插件注入）。"""

from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from agent_harness.backends import dsh as dsh_mod
from agent_harness.backends.dsh import (
    STREAM_BRIDGE_EVENT_TYPE,
    STREAM_BRIDGE_PLUGIN_FILE,
    STREAM_BRIDGE_PLUGIN_NAME,
    DshRuntime,
    DshSession,
    _map_events,
    _render_stream_bridge_patch,
    _render_stream_bridge_plugin,
    _Slot,
)


class MapEventsBridgeTests(unittest.TestCase):
    def test_stream_chunk_maps_to_delta(self):
        state = {"streamed_text": False}
        chunks = _map_events(
            {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "你"}}, state
        )
        self.assertEqual(chunks, [{"type": "delta", "text": "你"}])
        self.assertTrue(state["streamed_text"])

    def test_message_text_skipped_after_stream_but_tools_kept(self):
        state = {"streamed_text": False}
        self.assertEqual(
            _map_events(
                {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "你"}}, state
            ),
            [{"type": "delta", "text": "你"}],
        )
        message = {
            "type": "assistant/message",
            "data": {
                "message": {
                    "content": [
                        {"type": "text", "text": "你好"},
                        {
                            "type": "tool-call",
                            "name": "read",
                            "arguments": {"path": "a.txt"},
                        },
                    ]
                }
            },
        }
        chunks = _map_events(message, state)
        self.assertEqual(chunks, [{"type": "tool", "text": "read · a.txt"}])
        # 标志按 step 重置：下一条 step 若没有流式帧，完整消息仍应回退输出文本
        self.assertFalse(state["streamed_text"])
        fallback = _map_events(
            {
                "type": "assistant/message",
                "data": {"message": {"content": [{"type": "text", "text": "下一段"}]}},
            },
            state,
        )
        self.assertEqual(fallback, [{"type": "delta", "text": "下一段"}])

    def test_message_without_bridge_falls_back_to_text_delta(self):
        state = {"streamed_text": False}
        chunks = _map_events(
            {
                "type": "assistant/message",
                "data": {"message": {"content": [{"type": "text", "text": "整段"}]}},
            },
            state,
        )
        self.assertEqual(chunks, [{"type": "delta", "text": "整段"}])

    def test_empty_stream_text_is_ignored(self):
        state = {"streamed_text": False}
        self.assertEqual(
            _map_events({"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": ""}}, state),
            [],
        )
        self.assertFalse(state["streamed_text"])


class DshStreamIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_yields_incremental_deltas_once(self):
        session = DshSession(runtime=None, thread_id="dsh-1", cwd="/tmp")  # type: ignore[arg-type]
        events = [
            {"type": "agent/inbox/spliced", "data": {}},
            {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "你"}},
            {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "好"}},
            {
                "type": "assistant/message",
                "data": {
                    "message": {
                        "content": [
                            {"type": "text", "text": "你好"},
                            {
                                "type": "tool-call",
                                "name": "read",
                                "arguments": {"path": "a.txt"},
                            },
                        ]
                    }
                },
            },
            {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "世界"}},
            {
                "type": "assistant/message",
                "data": {"message": {"content": [{"type": "text", "text": "世界"}]}},
            },
        ]

        async def fake_ask(prompt, *, timeout=None, skills=None, _on_event=None):
            for event in events:
                if _on_event is not None:
                    _on_event(event)
            return "你好世界"

        session.ask = fake_ask  # type: ignore[method-assign]
        chunks = [c async for c in session.stream("hi")]
        deltas = [c["text"] for c in chunks if c.get("type") == "delta"]
        self.assertEqual(deltas, ["你", "好", "世界"])
        tools = [c for c in chunks if c.get("type") == "tool"]
        self.assertEqual(tools, [{"type": "tool", "text": "read · a.txt"}])
        self.assertEqual(chunks[-1], {"type": "done", "text": "你好世界"})


class StreamBridgePatchTests(unittest.TestCase):
    def test_patch_and_plugin_written_to_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = DshRuntime({"dsh_home": tmp}, logger_=mock.MagicMock())
            patch_path = runtime._stream_bridge_patch_path()
            self.assertIsNotNone(patch_path)
            patch_file = Path(patch_path)
            self.assertTrue(patch_file.exists())
            plugin_file = patch_file.parent / STREAM_BRIDGE_PLUGIN_FILE
            self.assertTrue(plugin_file.exists())
            self.assertIn(f"id: {STREAM_BRIDGE_PLUGIN_NAME}", patch_file.read_text("utf-8"))
            self.assertIn(f"./{STREAM_BRIDGE_PLUGIN_FILE}", patch_file.read_text("utf-8"))
            plugin_text = plugin_file.read_text("utf-8")
            self.assertIn("agent/assistant-stream", plugin_text)
            self.assertIn("text-delta", plugin_text)
            self.assertIn(STREAM_BRIDGE_EVENT_TYPE, plugin_text)
            self.assertIn("process.stdout.write", plugin_text)
            self.assertNotIn("import ", plugin_text)

    def test_render_helpers_are_stable(self):
        self.assertIn("codeforge/assistant-chunk", _render_stream_bridge_plugin())
        self.assertIn("./" + STREAM_BRIDGE_PLUGIN_FILE, _render_stream_bridge_patch())

    def test_spawn_blocking_includes_stream_patch(self):
        captured: dict = {}

        class FakeConfig:
            def __init__(self, **kwargs):
                captured["config"] = kwargs

        class FakeHarness:
            def __init__(self, config):
                captured["harness_config"] = config

            def start(self):
                captured["started"] = True

        fake_module = types.SimpleNamespace(
            DeepSeekHarness=FakeHarness,
            DeepSeekHarnessConfig=FakeConfig,
        )
        with tempfile.TemporaryDirectory() as tmp:
            runtime = DshRuntime(
                {
                    "provider": dsh_mod.BUILTIN_PROVIDER,
                    "model": "deepseek-v4-flash",
                    "dsh_home": tmp,
                    "profile": "sdk",
                    "initialize_timeout": 5,
                    "shutdown_timeout": 1,
                },
                logger_=mock.MagicMock(),
            )
            slot = _Slot(cwd=tmp)
            with mock.patch.dict(sys.modules, {"deepseek_harness": fake_module}):
                runtime._spawn_blocking(slot)
            self.assertTrue(captured.get("started"))
            patches = captured["config"]["patches"]
            stream_patch = str(Path(tmp) / "patches" / "stream-bridge.yml")
            self.assertIn(stream_patch, patches)
            self.assertTrue(Path(stream_patch).exists())


if __name__ == "__main__":
    unittest.main()
