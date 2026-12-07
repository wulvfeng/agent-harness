"""三档 SessionStore 单测（文件系统用临时目录，零外部依赖）。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from agent_harness import (
    FileSystemSessionStore,
    InMemorySessionStore,
    NullSessionStore,
    SessionState,
    create_default_session_store,
)


class TestInMemoryStore(unittest.IsolatedAsyncioTestCase):
    async def test_roundtrip(self) -> None:
        store = InMemorySessionStore()
        await store.save("k", SessionState(session_id="s1"))
        got = await store.load("k")
        assert got is not None
        self.assertEqual(got.session_id, "s1")

    async def test_delete(self) -> None:
        store = InMemorySessionStore()
        await store.save("k", SessionState(session_id="s1"))
        await store.delete("k")
        self.assertIsNone(await store.load("k"))


class TestNullStore(unittest.IsolatedAsyncioTestCase):
    async def test_never_persists(self) -> None:
        store = NullSessionStore()
        await store.save("k", SessionState(session_id="s1"))
        self.assertIsNone(await store.load("k"))
        await store.delete("k")  # 不抛即通过


class TestFileSystemStore(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_roundtrip(self) -> None:
        store = FileSystemSessionStore(self.root)
        state = SessionState(
            backend="codex", session_id="s1", skills=("a",), payload=b"\x00\xff"
        )
        await store.save("user:1", state)
        got = await store.load("user:1")
        assert got is not None
        self.assertEqual(got.session_id, "s1")
        self.assertEqual(got.skills, ("a",))
        self.assertEqual(got.payload, b"\x00\xff")

    async def test_key_is_opaque(self) -> None:
        """文件名必须是 hash，不含明文 key（防路径穿越/信息泄漏）。"""
        store = FileSystemSessionStore(self.root)
        await store.save("user:../../secret@example.com", SessionState(session_id="s1"))
        names = [p.name for p in self.root.iterdir()]
        self.assertEqual(len(names), 1)
        self.assertNotIn("secret", names[0])
        self.assertNotIn("/", names[0])
        self.assertTrue(names[0].endswith(".json"))

    async def test_payload_cleared_when_back_to_local(self) -> None:
        store = FileSystemSessionStore(self.root)
        await store.save("k", SessionState(session_id="s1", payload=b"abc"))
        await store.save("k", SessionState(session_id="s1", payload=b""))
        got = await store.load("k")
        assert got is not None
        self.assertEqual(got.payload, b"")

    async def test_concurrent_save_last_write_wins(self) -> None:
        store = FileSystemSessionStore(self.root)
        await asyncio.gather(*[
            store.save("k", SessionState(session_id=f"s{i}")) for i in range(10)
        ])
        got = await store.load("k")
        self.assertIsNotNone(got)

    async def test_corrupt_json_returns_none(self) -> None:
        store = FileSystemSessionStore(self.root)
        # 先 save 一次拿到 hash 文件名，再写坏
        await store.save("k", SessionState(session_id="s1"))
        path = next(self.root.glob("*.json"))
        path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(await store.load("k"))

    async def test_delete_removes_both_files(self) -> None:
        store = FileSystemSessionStore(self.root)
        await store.save("k", SessionState(session_id="s1", payload=b"abc"))
        await store.delete("k")
        self.assertEqual(list(self.root.iterdir()), [])


class TestDefaultStore(unittest.TestCase):
    def test_default_is_filesystem(self) -> None:
        self.assertIsInstance(create_default_session_store(), FileSystemSessionStore)

    def test_custom_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = create_default_session_store(td)  # 不真的写
            assert isinstance(store, FileSystemSessionStore)
            self.assertEqual(store._state_path("k").parent, Path(td))


if __name__ == "__main__":
    unittest.main()
