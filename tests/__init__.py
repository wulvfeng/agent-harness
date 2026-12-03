"""测试包。

把 ``src/`` 放到 sys.path 前面，这样无需先 ``pip install -e .`` 也能直接跑测试
（便于在干净环境里验证「核心层零依赖」）。
"""

from __future__ import annotations

import pathlib
import sys

_SRC = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
