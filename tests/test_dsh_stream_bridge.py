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
        step1 = {"turn": 1, "step": 1, "attemptId": "s:1"}
        self.assertEqual(
            _map_events(
                {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "你", **step1}}, state
            ),
            [{"type": "delta", "text": "你"}],
        )
        self.assertEqual(
            _map_events(
                {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "好", **step1}}, state
            ),
            [{"type": "delta", "text": "好"}],
        )
        message = {
            "type": "assistant/message",
            "data": {
                "turn": 1,
                "step": 1,
                "message": {
                    "content": [
                        {"type": "text", "text": "你好"},
                        {
                            "type": "tool-call",
                            "name": "read",
                            "arguments": {"path": "a.txt"},
                        },
                    ]
                },
            },
        }
        chunks = _map_events(message, state)
        self.assertEqual(chunks, [{"type": "tool", "text": "read · a.txt"}])
        # 标志按 step 重置：下一条 step 若没有流式帧，完整消息仍应回退输出文本
        self.assertFalse(state["streamed_text"])
        fallback = _map_events(
            {
                "type": "assistant/message",
                "data": {
                    "turn": 1,
                    "step": 2,
                    "message": {"content": [{"type": "text", "text": "下一段"}]},
                },
            },
            state,
        )
        self.assertEqual(fallback, [{"type": "delta", "text": "下一段"}])

    def test_missing_tail_chunk_is_reconciled_from_message(self):
        # 某个增量片丢失（只流出「你」）：完整消息到达时只补缺失的尾巴，正文不缺字
        state = {"streamed_text": False}
        meta = {"turn": 1, "step": 1, "attemptId": "s:1"}
        _map_events(
            {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "你", **meta}}, state
        )
        chunks = _map_events(
            {
                "type": "assistant/message",
                "data": {
                    "turn": 1,
                    "step": 1,
                    "message": {"content": [{"type": "text", "text": "你好"}]},
                },
            },
            state,
        )
        self.assertEqual(chunks, [{"type": "delta", "text": "好"}])
        self.assertFalse(state["streamed_text"])

    def test_late_chunk_after_message_is_dropped(self):
        state = {"streamed_text": False}
        meta = {"turn": 1, "step": 1, "attemptId": "s:1"}
        _map_events(
            {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "你好", **meta}}, state
        )
        _map_events(
            {
                "type": "assistant/message",
                "data": {
                    "turn": 1,
                    "step": 1,
                    "message": {"content": [{"type": "text", "text": "你好"}]},
                },
            },
            state,
        )
        # 同一 step 已结算：迟到增量丢弃，避免正文重复
        late = _map_events(
            {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "你好", **meta}},
            state,
        )
        self.assertEqual(late, [])
        # 下一个 step 的增量不受影响
        next_step = {"turn": 1, "step": 2, "attemptId": "s:2"}
        chunks = _map_events(
            {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "再见", **next_step}},
            state,
        )
        self.assertEqual(chunks, [{"type": "delta", "text": "再见"}])

    def test_unfinished_step_does_not_suppress_next_step_message(self):
        # 上一步只流式输出、最终没产生 assistant/message（如失败/取消）：
        # 残留的累计不能把下一步非流式的完整消息正文误吞掉
        state = {"streamed_text": False}
        meta = {"turn": 1, "step": 1, "attemptId": "s:1"}
        _map_events(
            {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "半截", **meta}}, state
        )
        self.assertEqual(
            _map_events({"type": "assistant/attempt", "data": {"turn": 1, "step": 1}}, state),
            [],
        )
        chunks = _map_events(
            {
                "type": "assistant/message",
                "data": {
                    "turn": 1,
                    "step": 2,
                    "message": {"content": [{"type": "text", "text": "完整回复"}]},
                },
            },
            state,
        )
        self.assertEqual(chunks, [{"type": "delta", "text": "完整回复"}])

    def test_retry_attempt_resets_accumulated_text(self):
        # 同一 step 内上游重试（attemptId 变化）：累计从头开始，最终消息不再补错尾巴
        state = {"streamed_text": False}
        first = {"turn": 1, "step": 1, "attemptId": "s:1"}
        second = {"turn": 1, "step": 1, "attemptId": "s:2"}
        _map_events(
            {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "Hel", **first}}, state
        )
        _map_events(
            {"type": STREAM_BRIDGE_EVENT_TYPE, "data": {"text": "Hello", **second}}, state
        )
        chunks = _map_events(
            {
                "type": "assistant/message",
                "data": {
                    "turn": 1,
                    "step": 1,
                    "message": {"content": [{"type": "text", "text": "Hello"}]},
                },
            },
            state,
        )
        self.assertEqual(chunks, [])

    def test_stateless_mapping_keeps_old_text_behavior(self):
        chunks = _map_events(
            {
                "type": "assistant/message",
                "data": {"message": {"content": [{"type": "text", "text": "整段"}]}},
            }
        )
        self.assertEqual(chunks, [{"type": "delta", "text": "整段"}])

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

    def test_corrupt_plugin_file_is_rewritten(self):
        # 旧插件文件损坏（非 UTF-8）不应抛出 UnicodeDecodeError 打断启动，必须重写
        with tempfile.TemporaryDirectory() as tmp:
            runtime = DshRuntime({"dsh_home": tmp}, logger_=mock.MagicMock())
            patch_dir = Path(tmp) / "patches"
            patch_dir.mkdir(parents=True)
            (patch_dir / STREAM_BRIDGE_PLUGIN_FILE).write_bytes(b"\xff\xfe\x00bad")
            patch_path = runtime._stream_bridge_patch_path()
            self.assertIsNotNone(patch_path)
            plugin_text = (patch_dir / STREAM_BRIDGE_PLUGIN_FILE).read_text("utf-8")
            self.assertIn("agent/assistant-stream", plugin_text)
            self.assertEqual(list(patch_dir.glob("*.tmp")), [])

    def test_concurrent_writes_do_not_leave_temp_files(self):
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as tmp:
            runtime = DshRuntime({"dsh_home": tmp}, logger_=mock.MagicMock())
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda _: runtime._stream_bridge_patch_path(), range(16)))
            self.assertTrue(all(r is not None for r in results))
            self.assertEqual(list((Path(tmp) / "patches").glob("*.tmp")), [])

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
