"""思考档位（reasoning effort）的通用语义与基座映射。

为什么需要这一层
-------------------------------------------------------------------
平台在「我的 Agent 配置」里只给用户一个**通用档位**下拉（关闭/低/中/高/极高），
但两个基座接受的取值完全不同：

    codex(Responses)：none / minimal / low / medium / high / xhigh
    dsh(DeepSeek Harness)：off / low / high / max

如果让前端按基座分别显示各自的原生值，同一条供应商勾了多个基座时就得存多套值，
用户还得知道两套术语的区别。所以在配置层统一成一套语义，到基座构建时再映射 —— 
用户只选一次，平台负责翻译成该基座听得懂的值。

存量兼容
-------------------------------------------------------------------
本字段此前只以「裸 JSON」形式存在，部分用户可能已经手敲过原生值
（codex 的 medium / dsh 的 high 等）。normalize_effort 同时识别：
    ① 通用值：off / low / medium / high / xhigh
    ② codex 原生：none / minimal / low / medium / high / xhigh
    ③ dsh 原生：off / low / high / max
能识别就映射到目标基座；认不出来（拼错、多余空格、数字）一律回退默认值 low，
不让一处配置拼错拖垮整批任务。

⚠️ 本模块刻意零依赖（不 import SDK、不 import Django），core.agent 是零耦合公共层。
"""

from __future__ import annotations

from typing import Any

# 通用档位（配置层存储与前端下拉用这套）
# 键 = 通用语义，值 = 中文显示名。⚠️ 前端 AgentEndpointFormDialog.vue 的 EFFORT_OPTIONS
# 有一份对应副本（Python/TS 无法共享代码）—— 改档位时两处必须同步。
EFFORT_CHOICES: dict[str, str] = {
    "off": "关闭（最快，不推理）",
    "low": "低（推荐，默认）",
    "medium": "中",
    "high": "高",
    "xhigh": "极高（最慢，推理最充分）",
}

DEFAULT_EFFORT = "low"

# 通用档位 → 各基座原生值。
# codex 的 minimal 在通用层没有对应档位（low 已是推荐最低），dsh 的 max 对应 xhigh。
_TO_CODEX: dict[str, str] = {
    "off": "none",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
}
_TO_DSH: dict[str, str] = {
    "off": "off",
    "low": "low",
    "medium": "low",     # dsh 无 medium：折中取 low，避免高开销
    "high": "high",
    "xhigh": "max",
}

# 存量原生值 → 通用档位的反向识别（只收各基座实际存在的值）。
# codex.minimal 归到 low（通用层没有更低但非关闭的档），dsh.max 归到 xhigh。
_ALIAS_TO_COMMON: dict[str, str] = {
    # 通用名（identity）
    "off": "off", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh",
    # codex 原生
    "none": "off", "minimal": "low",
    # dsh 原生
    "max": "xhigh",
}

_MAP_BY_BACKEND: dict[str, dict[str, str]] = {
    "codex": _TO_CODEX,
    "dsh": _TO_DSH,
}


def normalize_common(raw: Any, *, default: str = DEFAULT_EFFORT) -> str:
    """把任意来源的配置值归一成通用档位名。

    Args:
        raw: 配置值（通用名 / codex 原生名 / dsh 原生名 / 其它）。
        default: 无法识别时的回退档位。

    Returns:
        str: EFFORT_CHOICES 里的通用档位名之一。
    """
    # default 也走一次 alias 归一：公共 API 的调用方可能拿原生值当回退
    # （如 default="max" 想表达极高），不归一会让 "max" 落到后面映射的
    # 兜底 low，与调用方意图相悖。非法 default 再兜到 DEFAULT_EFFORT。
    fallback = _ALIAS_TO_COMMON.get(str(default).strip().lower(), DEFAULT_EFFORT)
    if raw is None:
        return fallback
    return _ALIAS_TO_COMMON.get(str(raw).strip().lower(), fallback)


def normalize_effort(raw: Any, backend: str, *, default: str = DEFAULT_EFFORT) -> str:
    """把配置值翻译成指定基座能接受的原生 effort 值。

    Args:
        raw: 配置值（通用名 / 任一基座原生名 / 其它）。
        backend: 目标基座，codex 或 dsh（大小写不敏感）。
        default: 无法识别时先归一到该通用档，再映射到目标基座。

    Returns:
        str: 目标基座的原生 effort 值。
    """
    common = normalize_common(raw, default=default)
    mapping = _MAP_BY_BACKEND.get(str(backend).strip().lower())
    if mapping is None:
        # 未知基座：显式报错而不是静默返回通用名 —— 通用名未必是那个基座的合法值，
        # 静默透传会让新增基座时踩坑（当前两个调用点固定传 codex/dsh，正常不会走到）。
        raise ValueError(f"未知的 agent 基座：{backend!r}，无法映射思考档位")
    return mapping.get(common, mapping[DEFAULT_EFFORT])
