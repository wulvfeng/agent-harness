"""跨层共用的纯文本工具（无框架依赖：core 下任意模块都可 import）。

为什么单独成模块：dsh 与 codex 两个基座的**工具摘要**都需要同一套规则
（把长路径压短、把多行压成一行、超长截断）。各写一份的话迟早漂移 —— 事实也是
如此：dsh 侧先做了路径压缩，codex 侧只截断，界面上两个基座的摘要风格立刻不一致。
这些函数与基座、与 Django 都无关，放在 core 顶层不会引入任何耦合。
"""

from __future__ import annotations

import re
from typing import Any

# Windows 盘符路径：**反斜杠与正斜杠都要认**。
# ⚠️ 2026-10-15 实测踩过：只写 `\\` 时 `E:/Desktop/...` 形式一条都压不掉，
#    实机摘要里照样是整条长路径（模型与技能脚本两种写法都常见）。
# ⚠️ 2026-10-16 又踩一次：裸的 `[A-Za-z]:[\\/]` 会把 **URL 的 scheme** 当成
#    「盘符+斜杠」—— `https://api.example.com/v1/chat` 里的 `s:/` 命中，摘要被
#    压成 `httpchat/completions`（curl / git clone / wget 全中招）。
#    加负向后顾即可区分：URL 的 scheme 字符前面必然是字母（`https` 的 `s` 前是
#    `p`），而真实盘符前面一定是分隔符（引号 / 空格 / `=` / `(` / `;` …）。
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"';|&]+")


def short_path(raw: Any) -> str:
    """路径只留「末两段」：`E:\\a\\b\\file.py` → `b/file.py`。

    为什么不留全路径：绝对路径动辄上百字符，界面上（工作台一行）根本放不下，
    而使用者真正关心的是「在动哪个文件」，不是它在哪个盘符下。
    """
    flat = str(raw or "").strip().replace("\\", "/").rstrip("/")
    parts = [p for p in flat.split("/") if p]
    if not parts:
        return str(raw or "").strip()
    return "/".join(parts[-2:]) if len(parts) > 1 else parts[0]


def shorten_paths(text: Any) -> str:
    """把文本里出现的绝对路径压成文件名。

    例：`$py="E:\\a\\b\\Scripts\\python.exe"` → `$py="python.exe"`。

    ⚠️ **只用于展示摘要** —— 绝不作用于真正要执行的命令/参数。
    """
    return _WIN_PATH_RE.sub(lambda match: short_path(match.group()), str(text or ""))


def truncate_line(text: Any, limit: int) -> str:
    """压平换行并截断 —— 摘要必须是单行，且不能长到挤爆界面。"""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"
