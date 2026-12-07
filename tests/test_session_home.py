"""home 打包/检测工具单测（zip slip 防线 + 内容扫描回落）。"""

from __future__ import annotations

import tempfile
import unittest
import zipfile
from io import BytesIO
from pathlib import Path

from agent_harness.session_home import home_has_session, pack_home, unpack_home


class TestSessionHome(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_home_has_session_by_filename(self) -> None:
        d = self.home / "sessions" / "2026" / "12"
        d.mkdir(parents=True)
        (d / "2026-12-07-th-abc.jsonl").write_text("{}", encoding="utf-8")
        self.assertTrue(home_has_session(self.home, "th-abc", ("sessions",)))
        self.assertFalse(home_has_session(self.home, "th-xyz", ("sessions",)))

    def test_home_has_session_by_content(self) -> None:
        d = self.home / "archived_sessions"
        d.mkdir(parents=True)
        (d / "random-name.jsonl").write_text('{"id":"th-hidden"}', encoding="utf-8")
        self.assertTrue(home_has_session(self.home, "th-hidden", ("archived_sessions",)))

    def test_empty_id_returns_false(self) -> None:
        self.assertFalse(home_has_session(self.home, "", ("sessions",)))

    def test_pack_unpack_roundtrip(self) -> None:
        d = self.home / "sessions"
        d.mkdir(parents=True)
        (d / "a.jsonl").write_bytes(b"hello\x00world")
        payload = pack_home(self.home, ("sessions",))
        self.assertTrue(payload)
        with tempfile.TemporaryDirectory() as td:
            target = Path(td)
            n = unpack_home(payload, target)
            self.assertEqual(n, 1)
            self.assertEqual((target / "sessions" / "a.jsonl").read_bytes(), b"hello\x00world")

    def test_unpack_rejects_zip_slip(self) -> None:
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../escape.txt", "bad")
            zf.writestr("/abs.txt", "bad")
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                unpack_home(buf.getvalue(), Path(td))
            self.assertFalse((Path(td).parent / "escape.txt").exists())

    def test_non_portable_export_skips_config(self) -> None:
        # pack_home 只打指定子目录：config.toml 不应被打包
        (self.home / "sessions").mkdir()
        (self.home / "sessions" / "a.jsonl").write_text("{}", encoding="utf-8")
        (self.home / "config.toml").write_text("secret", encoding="utf-8")
        payload = pack_home(self.home, ("sessions",))
        with zipfile.ZipFile(BytesIO(payload)) as zf:
            names = zf.namelist()
        self.assertIn("sessions/a.jsonl", names)
        self.assertNotIn("config.toml", names)


if __name__ == "__main__":
    unittest.main()
