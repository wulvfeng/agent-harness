"""版本一致性守卫：pyproject / __version__ / CHANGELOG / README。"""

from __future__ import annotations

import pathlib
import re
import unittest

import agent_harness


class VersionConsistencyTests(unittest.TestCase):
    def test_versions_match(self) -> None:
        root = pathlib.Path(__file__).resolve().parents[1]
        try:
            import tomllib
        except ImportError:  # pragma: no cover
            self.skipTest("tomllib 不可用")
        with (root / "pyproject.toml").open("rb") as fh:
            data = tomllib.load(fh)
        version = data["project"]["version"]
        self.assertEqual(agent_harness.__version__, version)
        changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
        first = re.search(r"^## (\d+\.\d+\.\d+)", changelog, re.M)
        self.assertIsNotNone(first)
        self.assertEqual(first.group(1), version)
        self.assertIn("未发布", changelog[: changelog.find("## ") + 80])

    def test_base_has_zero_required_dependencies(self) -> None:
        root = pathlib.Path(__file__).resolve().parents[1]
        import tomllib

        with (root / "pyproject.toml").open("rb") as fh:
            data = tomllib.load(fh)
        self.assertEqual(data["project"]["dependencies"], [])
        extras = data["project"]["optional-dependencies"]
        self.assertIn("agent-client-protocol", " ".join(extras["acp"]))
        self.assertIn("httpx", " ".join(extras["llm"]))


if __name__ == "__main__":
    unittest.main()
