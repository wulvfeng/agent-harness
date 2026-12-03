"""完整用法示例：跑一轮流式生成。

前置：
    pip install "agent-harness[codex]"

运行：
    python examples/quickstart.py

把 cfg 换成你自己的接入点即可。所有基座共用同一套调用写法 ——
换成 ``scope.get("dsh", ...)`` 时，下面的代码一行都不用改。
"""

from __future__ import annotations

import asyncio
import os

from agent_harness import SandboxLevel, TaskAgentScope


def build_config() -> dict:
    return {
        "provider_id": "my-gw",
        "protocol": "openai-responses",   # codex 走 responses；dsh 用 openai-chat
        "base_url": os.environ.get("LLM_BASE_URL", "https://api.example.com/v1"),
        "api_key": os.environ.get("LLM_API_KEY", ""),
        "model": os.environ.get("LLM_MODEL", "some-model"),
    }


async def main() -> None:
    cfg = build_config()
    if not cfg["api_key"]:
        raise SystemExit("请先设置 LLM_API_KEY 环境变量")

    async with TaskAgentScope() as scope:
        # 换后端只改这一行的名字；调用方式完全一致
        agent = await scope.get("codex", config=cfg)

        # sandbox=None → 沿用该基座默认档位
        async with agent.session(
            cwd=os.getcwd(),
            sandbox=SandboxLevel.WORKSPACE_WRITE,
        ) as chat:
            print(f"thread_id = {chat.thread_id or '(新建)'}")
            print("-" * 40)

            async for chunk in chat.stream("用三句话说明这个项目是做什么的", timeout=180):
                if chunk.type == "delta":
                    # 文本增量：直接输出，形成打字机效果
                    print(chunk.text, end="", flush=True)
                elif chunk.type == "tool":
                    # 工具调用的一行摘要（例如执行了某条命令）
                    print(f"\n[工具] {chunk.text}")
                elif chunk.type == "done":
                    print("\n" + "-" * 40)
                    print("最终全文：")
                    print(chunk.text)

            # last_record 里有本轮用量（不同基座字段可能缺失，缺失即 None）
            record = chat.last_record
            if record is not None:
                print(
                    "用量：",
                    getattr(record, "input_tokens", None),
                    "/",
                    getattr(record, "output_tokens", None),
                )


if __name__ == "__main__":
    asyncio.run(main())
