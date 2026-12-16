"""0.4.0 新增能力测试：iter_session_events / 技能收敛 / 配置指纹 / 错误分类 / 技能生效时机."""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
import unittest

from agent_harness import (
    AgentEvent,
    EventType,
    HarnessCapabilities,
    HarnessError,
    HarnessNotStartedError,
    HarnessRegistry,
    HarnessSpec,
    SessionManager,
    TaskAgentScope,
    classify_error,
    config_fingerprint,
    iter_session_events,
)
from agent_harness.skills import enforce_skill_selection


class TestIterSessionEvents(unittest.IsolatedAsyncioTestCase):
    async def test_native_stream_events_preferred(self) -> None:
        seen: dict = {}

        class Chat:
            thread_id = "t-native"

            async def stream_events(self, prompt, **kwargs):
                seen["prompt"] = prompt
                seen["kwargs"] = kwargs
                yield AgentEvent(
                    type=EventType.TEXT_DELTA, session_id="t-native",
                    backend="x", data={"text": prompt},
                )
                yield AgentEvent(
                    type=EventType.TURN_COMPLETED, session_id="t-native",
                    backend="x", data={"text": prompt},
                )

            async def stream(self, *_a, **_k):
                raise AssertionError("不应回落到旧 stream")
                yield  # pragma: no cover

        events = [
            ev async for ev in iter_session_events(Chat(), "hi", timeout=5, skills=("s",))
        ]
        self.assertEqual(
            [e.type for e in events],
            [EventType.TEXT_DELTA, EventType.TURN_COMPLETED],
        )
        self.assertEqual(seen, {"prompt": "hi", "kwargs": {"timeout": 5, "skills": ("s",)}})

    async def test_legacy_stream_fallback(self) -> None:
        class LegacyChat:
            thread_id = "t-legacy"

            def __init__(self) -> None:
                self.calls: list[tuple] = []

            async def stream(self, prompt, **kwargs):
                self.calls.append((prompt, kwargs))
                yield {"type": "delta", "text": "hi"}
                yield {"type": "done", "text": "hi", "status": "completed"}

        chat = LegacyChat()
        events = [
            ev async for ev in iter_session_events(chat, "p", backend="myagent", timeout=3)
        ]
        self.assertEqual(
            [e.type for e in events],
            [EventType.TURN_STARTED, EventType.TEXT_DELTA, EventType.TURN_COMPLETED],
        )
        self.assertTrue(all(e.backend == "myagent" for e in events))
        self.assertTrue(all(e.session_id == "t-legacy" for e in events))
        self.assertEqual(chat.calls[0][0], "p")
        self.assertEqual(chat.calls[0][1], {"timeout": 3, "yield_items": True})


class TestSkillSelection(unittest.IsolatedAsyncioTestCase):
    async def test_enforce_disables_unselected_and_system_skills(self) -> None:
        toggles: list[tuple[str, bool]] = []
        list_args: list[list[str]] = []

        async def list_skills(cwds):
            list_args.append(list(cwds))
            return {
                "data": [
                    {
                        "skills": [
                            {"name": "mine", "path": "/roots/a/mine", "enabled": True, "scope": "user"},
                            {"name": "sys", "path": "/codex/skills/.system/img", "enabled": True, "scope": "system"},
                            {"name": "other", "path": "/roots/other", "scope": "user"},
                        ]
                    }
                ]
            }

        async def write_skill(path, enabled):
            toggles.append((path, enabled))

        result = await enforce_skill_selection(
            list_skills=list_skills, write_skill=write_skill,
            roots=["/roots/a/"], cwd="/work",
        )
        self.assertEqual(list_args, [["/work"]])
        self.assertEqual(result, {"supported": True, "enabled": ["mine"], "changed": 2, "reason": ""})
        self.assertEqual(
            toggles,
            [("/codex/skills/.system/img", False), ("/roots/other", False)],
        )

    async def test_keep_system_skills_leaves_them_enabled(self) -> None:
        toggles: list[tuple[str, bool]] = []

        async def list_skills(_cwds):
            return {"data": [{"skills": [
                {"name": "sys", "path": "/codex/skills/.system/img", "enabled": True, "scope": "system"},
            ]}]}

        async def write_skill(path, enabled):
            toggles.append((path, enabled))

        result = await enforce_skill_selection(
            list_skills=list_skills, write_skill=write_skill,
            roots=[], cwd="/work", keep_system_skills=True,
        )
        self.assertEqual(result["enabled"], ["sys"])
        self.assertEqual(result["changed"], 0)
        self.assertEqual(toggles, [])

    async def test_missing_enabled_field_counts_as_on(self) -> None:
        toggles: list[tuple[str, bool]] = []

        async def list_skills(_cwds):
            return {"data": [{"skills": [
                {"name": "unselected", "path": "/elsewhere/x", "scope": "user"},
            ]}]}

        async def write_skill(path, enabled):
            toggles.append((path, enabled))

        result = await enforce_skill_selection(
            list_skills=list_skills, write_skill=write_skill, roots=[], cwd="/w",
        )
        self.assertEqual(result["enabled"], [])
        self.assertEqual(toggles, [("/elsewhere/x", False)])

    async def test_errors_degrade_to_unsupported(self) -> None:
        async def list_raises(_cwds):
            raise RuntimeError("rpc down")

        async def list_bad_shape(_cwds):
            return {"data": "not-a-list"}

        async def write_noop(_path, _enabled):
            return None

        r1 = await enforce_skill_selection(
            list_skills=list_raises, write_skill=write_noop, roots=[], cwd="/w",
        )
        self.assertFalse(r1["supported"])
        self.assertIn("skills/list 失败", r1["reason"])

        r2 = await enforce_skill_selection(
            list_skills=list_bad_shape, write_skill=write_noop, roots=[], cwd="/w",
        )
        self.assertFalse(r2["supported"])
        self.assertIn("结构异常", r2["reason"])

    async def test_toggle_failure_still_reports_wanted_as_enabled(self) -> None:
        async def list_skills(_cwds):
            return {"data": [{"skills": [
                {"name": "mine", "path": "/roots/a/mine", "enabled": False, "scope": "user"},
            ]}]}

        async def write_fails(_path, _enabled):
            raise RuntimeError("write failed")

        result = await enforce_skill_selection(
            list_skills=list_skills, write_skill=write_fails,
            roots=["/roots/a"], cwd="/w",
        )
        self.assertTrue(result["supported"])
        self.assertEqual(result["enabled"], ["mine"])
        self.assertEqual(result["changed"], 0)

    async def test_dsh_session_reports_unsupported(self) -> None:
        from agent_harness.backends.dsh import DshSession

        session = DshSession(runtime=None, thread_id="s", cwd="/tmp")  # type: ignore[arg-type]
        result = await session.enforce_skill_selection(["/skills/a"])
        self.assertFalse(result["supported"])
        self.assertEqual(result["enabled"], [])
        self.assertIn("启动期", result["reason"])


class TestConfigFingerprint(unittest.TestCase):
    def test_matches_legacy_formula_and_sensitive_to_effort(self) -> None:
        cfg = {
            "provider_id": "p", "protocol": "openai-chat", "base_url": "http://x",
            "api_key": "k", "model": "m", "extra": {"reasoning_effort": "low"},
        }
        expected = hashlib.sha256(
            "p|openai-chat|http://x|k|m|||effort:low".encode("utf-8")
        ).hexdigest()[:16]
        self.assertEqual(config_fingerprint(cfg), expected)
        self.assertEqual(len(config_fingerprint(cfg)), 16)
        self.assertNotEqual(config_fingerprint(cfg), config_fingerprint({**cfg, "model": "m2"}))
        self.assertNotEqual(
            config_fingerprint(cfg),
            config_fingerprint({**cfg, "extra": {"reasoning_effort": "high"}}),
        )

    def test_non_dict_returns_empty(self) -> None:
        self.assertEqual(config_fingerprint(None), "")
        self.assertEqual(config_fingerprint("cfg"), "")
        self.assertEqual(config_fingerprint([]), "")


class TestErrors(unittest.TestCase):
    def test_classify_error(self) -> None:
        self.assertEqual(classify_error(asyncio.CancelledError()), "cancelled")
        self.assertEqual(classify_error(TimeoutError()), "timeout")
        self.assertEqual(classify_error(HarnessNotStartedError("x")), "not_started")
        self.assertEqual(classify_error(HarnessError("x")), "harness")
        self.assertEqual(classify_error(ValueError("x")), "fatal")

    def test_not_started_is_harness_error(self) -> None:
        self.assertIsInstance(HarnessNotStartedError("x"), HarnessError)
        self.assertIsInstance(HarnessNotStartedError("x"), RuntimeError)


class _RT:
    def __init__(self, config=None) -> None:
        self.config = config
        self.started = 0
        self.closed = 0

    async def start(self) -> None:
        self.started += 1

    async def close(self) -> None:
        self.closed += 1


def _rt_factory(*, config=None, logger=None, **_kw):
    return _RT(config)


class TestScopeConfigRebuild(unittest.IsolatedAsyncioTestCase):
    async def test_different_explicit_config_rebuilds_none_reuses(self) -> None:
        reg = HarnessRegistry()
        reg.register(HarnessSpec("cfg", _rt_factory))
        async with TaskAgentScope(registry=reg) as scope:
            first = await scope.get("cfg", config={"model": "a"})
            same = await scope.get("cfg", config={"model": "a"})
            reused = await scope.get("cfg")
            self.assertIs(first, same)
            self.assertIs(first, reused)

            second = await scope.get("cfg", config={"model": "b"})
            self.assertIsNot(first, second)
            self.assertEqual(first.closed, 1)
            self.assertEqual(second.config, {"model": "b"})
            self.assertEqual(second.started, 1)


class _FakeChat:
    def __init__(self, **kwargs) -> None:
        self.thread_id = "th_1"
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


class _RecordingRuntime:
    def __init__(self) -> None:
        self.session_calls: list[dict] = []

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def session(self, **kwargs):
        self.session_calls.append(kwargs)
        return _FakeChat(**kwargs)


class TestSessionSkillsTiming(unittest.IsolatedAsyncioTestCase):
    async def test_skills_passed_at_creation_only_when_capability_says_so(self) -> None:
        runtimes: dict[str, _RecordingRuntime] = {}

        def factory(name: str):
            def _make(*, config=None, logger=None, **_kw):
                rt = _RecordingRuntime()
                runtimes[name] = rt
                return rt
            return _make

        reg = HarnessRegistry()
        reg.register(HarnessSpec(
            "creation", factory("creation"),
            capabilities=HarnessCapabilities(resume=False, skills_at_session_start=True),
        ))
        reg.register(HarnessSpec(
            "inline", factory("inline"),
            capabilities=HarnessCapabilities(resume=False, skills_at_session_start=False),
        ))
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SessionManager(root=tmp, registry=reg)
            chat1 = await mgr.resume(
                "k1", backend="creation", config={}, cwd="/w", skills=("/skills/a",),
            )
            chat2 = await mgr.resume(
                "k2", backend="inline", config={}, cwd="/w", skills=("/skills/a",),
            )
            self.assertEqual(chat1.kwargs.get("skills"), ("/skills/a",))
            self.assertIsNone(chat2.kwargs.get("skills"))
            self.assertIn("skills", runtimes["creation"].session_calls[0])
            await mgr.close_all()


class TestCapabilitiesV040(unittest.TestCase):
    def test_builtin_capabilities_declare_event_and_skills_timing(self) -> None:
        from agent_harness import create_default_registry

        reg = create_default_registry()
        codex = reg.capabilities("codex")
        dsh = reg.capabilities("dsh")
        self.assertTrue(codex.event_stream)
        self.assertFalse(codex.skills_at_session_start)
        self.assertTrue(dsh.event_stream)
        self.assertTrue(dsh.skills_at_session_start)
        self.assertFalse(HarnessCapabilities().event_stream)
        self.assertFalse(HarnessCapabilities().skills_at_session_start)


if __name__ == "__main__":
    unittest.main()
