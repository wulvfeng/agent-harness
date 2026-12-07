"""会话状态数据结构单测（零 SDK / 零 Django 依赖）。"""

from __future__ import annotations

import unittest

from agent_harness import SessionEvent, SessionState


class TestSessionState(unittest.TestCase):
    def test_defaults_are_empty(self) -> None:
        s = SessionState()
        self.assertEqual(s.version, 1)
        self.assertEqual(s.session_id, "")
        self.assertEqual(s.skills, ())
        self.assertEqual(s.payload, b"")

    def test_frozen(self) -> None:
        s = SessionState(session_id="abc")
        with self.assertRaises(Exception):
            s.session_id = "def"  # type: ignore[misc]

    def test_json_roundtrip(self) -> None:
        s = SessionState(
            backend="codex", session_id="th-1", model="m", cwd="/w",
            skills=("a", "b"), sandbox="full-access",
            created_at=1.0, last_active_at=2.0, payload=b"\x00\x01bin",
        )
        restored = SessionState.from_dict(s.to_dict())
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored.backend, "codex")
        self.assertEqual(restored.session_id, "th-1")
        self.assertEqual(restored.skills, ("a", "b"))
        self.assertEqual(restored.payload, b"\x00\x01bin")

    def test_from_dict_missing_fields_fallback(self) -> None:
        s = SessionState.from_dict({"session_id": "x"})
        assert s is not None
        self.assertEqual(s.session_id, "x")
        self.assertEqual(s.backend, "")
        self.assertEqual(s.version, 1)

    def test_from_dict_empty_returns_none(self) -> None:
        self.assertIsNone(SessionState.from_dict(None))
        self.assertIsNone(SessionState.from_dict({}))

    def test_bad_payload_does_not_break_load(self) -> None:
        s = SessionState.from_dict({"session_id": "x", "payload_b64": "!!!"})
        assert s is not None
        self.assertEqual(s.payload, b"")

    def test_event_kinds(self) -> None:
        for kind in ("new", "resumed", "fallback", "state_missing", "created"):
            e = SessionEvent(kind=kind, key="k", reason="r")  # type: ignore[arg-type]
            self.assertEqual(e.kind, kind)
            self.assertEqual(e.key, "k")


if __name__ == "__main__":
    unittest.main()
