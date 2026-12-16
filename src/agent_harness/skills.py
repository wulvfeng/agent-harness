"""技能选择执行 —— 把「勾选 = 可用」落实到基座的技能开关（跨基座公共逻辑）。

抽取自平台 ``executor_server/chat_service.py::_enforce_skill_selection``（0.4.0）。
业务侧不再直接钻 ``chat._agent._client()._client._call_sync`` 这类 SDK 私有路径；
SDK 的 RPC 接入留在 :class:`agent_harness.codex.service.CodexSession` 内部。

背景（为什么只做 ``apply_skills`` 不够）
-------------------------------------------------------------------
Codex 的 ``skills/extraRoots/set`` 只能**追加**根，排不掉默认发现：它会把自带
系统技能 seed 到 ``CODEX_HOME/skills/.system``，在任何会话里都可见 —— 不勾也
照样「全部能用」。``skills/config/write(enabled=False)`` 才能让模型真的看不到
它。所以逐轮收敛：**本轮注入根之内的 = enabled，其余 = disabled**。
``keep_system_skills=True`` 时跳过对系统技能的收敛。

dsh 的技能根是进程启动参数（``customSkillDirs``），由会话创建时决定，不走逐轮
开关 —— 其 ``enforce_skill_selection`` 恒返回 ``supported=False``。
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

logger = logging.getLogger("agent_harness.skills")

__all__ = ["enforce_skill_selection"]


async def enforce_skill_selection(
    *,
    list_skills: Callable[[list[str]], Awaitable[Any]],
    write_skill: Callable[[str, bool], Awaitable[Any]],
    roots: Any,
    cwd: str,
    keep_system_skills: bool = False,
) -> dict[str, Any]:
    """按 ``roots`` 收敛技能开关。

    Args:
        list_skills: ``async (cwds: list[str]) -> Any``，返回 ``skills/list`` 的原始结果。
        write_skill: ``async (path, enabled) -> Any``，切换单个技能开关。
        roots: 本轮要注入的技能根目录（目录清单，缺少尾斜杠也认）。
        cwd: 让基座按工作目录归属技能。
        keep_system_skills: True = 保留基座自带系统技能（不关）。

    Returns:
        ``{supported, enabled, changed, reason}``；``enabled`` 是**本轮真正可用**
        的技能名（比 SDK 的 ``visible`` 更准 —— 后者把 disabled 的也算进去）。
        技能是增强项，任何失败都降级为 ``supported=False``，不抛异常。
    """
    keep = tuple(
        str(r).rstrip("/") + "/" for r in (roots or ()) if str(r).strip()
    )
    try:
        listed = await list_skills([cwd] if cwd else [])
    except Exception as exc:  # noqa: BLE001 - 技能是增强项，失败不拖垮整轮
        return {
            "supported": False, "enabled": [], "changed": 0,
            "reason": f"skills/list 失败: {exc}",
        }

    entries = listed.get("data") if isinstance(listed, dict) else None
    if not isinstance(entries, list):
        # 形状对不上（SDK 升级 / 字段改名）时按「没读到」降级：不能让「技能是
        # 增强项」的承诺在这里破口。
        return {
            "supported": False, "enabled": [], "changed": 0,
            "reason": "skills/list 返回结构异常（data 不是数组）",
        }

    enabled: list[str] = []
    seen: set[str] = set()
    changed = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        items = entry.get("skills")
        # skills 必须是数组：可能是 None / 字符串 / 数字，直接迭代会 TypeError
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            path = str(item.get("path") or "")
            if not name or not path:
                continue
            want = any(path.startswith(prefix) for prefix in keep)
            if str(item.get("scope") or "") == "system" and keep_system_skills:
                want = True
            # ⚠️ enabled 缺失（None）必须按**开启**处理：``bool(None) == False``
            #    会把「没写该字段」误判成「已经关了」而跳过 → 严格模式漏关。
            is_on = item.get("enabled") is not False
            if is_on == want:
                if want and name not in seen:
                    seen.add(name)
                    enabled.append(name)
                continue
            try:
                await write_skill(path, want)
                changed += 1
                if want and name not in seen:
                    seen.add(name)
                    enabled.append(name)
            except Exception as exc:  # noqa: BLE001
                # 切换失败按「当前状态」处理：want=True 时仍报可见（SDK 默认开）
                logger.warning(
                    "技能开关切换失败 name=%s: %s: %s",
                    name, type(exc).__name__, exc,
                )
                if want and name not in seen:
                    seen.add(name)
                    enabled.append(name)
    return {"supported": True, "enabled": enabled, "changed": changed, "reason": ""}
