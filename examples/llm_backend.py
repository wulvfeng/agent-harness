"""通用 LLM 直连用法（1.7）。

pip install "agent-harness[llm]"   # httpx 异步流式
支持协议：openai-chat / openai-responses / anthropic。
首版纯文本：不执行工具 / Shell / 文件 / MCP / Skills；工具/长度/拒绝请求明确失败。
"""

from __future__ import annotations

import asyncio

from agent_harness import (
    EventType,
    HarnessCancelledError,
    HarnessTimeoutError,
    build_agent,
    create_extended_registry,
)


async def main() -> None:
    registry = create_extended_registry(llm=True)
    agent = build_agent("llm", registry=registry, config={
        "protocol": "openai-chat",        # 或 openai-responses / anthropic
        "base_url": "https://api.example.com/v1",
        "api_key": "sk-...",
        "model": "some-model",
        "timeout": 120.0,
        "max_tokens": 4096,
        "llm": {
            "max_history_turns": 50,
            "max_history_chars": 200_000,
        },
    })
    await agent.start()
    try:
        async with agent.session(cwd=".") as chat:
            # 1) 单轮非流式（默认走真实 httpx 异步请求）
            print(await chat.ask("用一句话介绍你自己"))

            # 2) 流式 + 单次超时（整体 deadline，心跳不会延长）
            try:
                async for ev in chat.stream("写一个快速排序", timeout=60.0):
                    if ev.type is EventType.TEXT_DELTA:
                        print(ev.data["text"], end="", flush=True)
                    elif ev.type is EventType.USAGE_UPDATED:
                        print("\n[用量]", ev.data.get("usage"))
            except HarnessTimeoutError as exc:
                print("超时:", exc)

            # 3) 取消阻塞中的请求（流式 / 非流式均支持）
            task = asyncio.create_task(chat.ask("长任务", timeout=120.0))
            await asyncio.sleep(0.2)
            await chat.cancel()
            try:
                await task
            except HarnessCancelledError:
                print("已取消（不写入历史，不污染下一轮）")

            # 4) 多轮：同一会话对象自动携带成功轮次历史
            print(await chat.ask("继续上一轮的话题"))
    finally:
        await agent.close()


if __name__ == "__main__":
    asyncio.run(main())
