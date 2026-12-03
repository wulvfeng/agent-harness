"""验证核心层零依赖：import 本包不应拉进任何 SDK，也不应要求 Django。

用子进程跑，避免同一进程里其它测试已经 import 过 SDK 造成误判。
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import textwrap
import unittest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"


def _run(code: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_SRC)
    # 避免宿主环境里的 Django 配置影响「是否需要 Django」的判断
    env.pop("DJANGO_SETTINGS_MODULE", None)
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=str(_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )


class TestLazyImports(unittest.TestCase):
    def test_import_does_not_pull_sdks(self) -> None:
        proc = _run(
            """
            import sys
            import agent_harness
            heavy = [m for m in ("openai_codex", "deepseek_harness") if m in sys.modules]
            assert not heavy, f"import agent_harness 意外拉入了 SDK: {heavy}"
            print("OK")
            """
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("OK", proc.stdout)

    def test_import_does_not_require_django(self) -> None:
        proc = _run(
            """
            import sys
            import agent_harness
            assert "django" not in sys.modules, "import agent_harness 意外拉入了 django"
            print("OK")
            """
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("OK", proc.stdout)

    def test_registry_works_without_sdks(self) -> None:
        """注册表 / 能力查询 / resolve_backend 在无 SDK 环境下都必须可用。"""
        proc = _run(
            """
            from agent_harness import create_default_registry, resolve_backend, SandboxLevel
            reg = create_default_registry()
            assert reg.names() == ("codex", "dsh"), reg.names()
            cap = reg.capabilities("codex")
            assert cap.supports(SandboxLevel.FULL_ACCESS)
            assert resolve_backend().value == "codex"
            print("OK")
            """
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("OK", proc.stdout)


class TestPackageIdentity(unittest.TestCase):
    """防止测试静默跑在**别的副本**上（例如环境里另装的 editable 包）。"""

    def test_imported_package_comes_from_this_project(self) -> None:
        import agent_harness

        actual = pathlib.Path(agent_harness.__file__).resolve()
        expected_root = (_ROOT / "src" / "agent_harness").resolve()
        self.assertTrue(
            actual.is_relative_to(expected_root),
            msg=f"import 到了别处的 agent_harness: {actual}（期望在 {expected_root} 下）",
        )


if __name__ == "__main__":
    unittest.main()
