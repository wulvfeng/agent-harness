"""通用 LLM 直连后端（阶段 D）。

对外暴露 build_llm_agent，签名与注册表延迟工厂一致（config / logger / **kwargs）。
零强制依赖：基础包不依赖 httpx；HTTP 传输用 httpx.AsyncClient（llm extra），
未安装时仅在真正发起请求时给出安装提示；首版不执行工具/Shell/文件/MCP/Skills。
"""

from __future__ import annotations

from typing import Any

from .runtime import LlmRuntime

__all__ = ["LlmRuntime", "build_llm_agent"]


def build_llm_agent(*, config=None, logger=None, **kwargs) -> LlmRuntime:
    from ...model_source import consume_framework_kwargs

    effective_config, rest_kwargs = consume_framework_kwargs("llm", config, kwargs)
    return LlmRuntime(config=effective_config, logger_=logger, **rest_kwargs)
