"""接入第三方 harness 的最小示例 —— 不需要任何 SDK，直接可运行。

运行：
    python examples/custom_backend.py

演示三件事：
1. 一个"假基座"要满足哪些成员才能被注册表接受
2. 能力怎么声明（保守默认：没声明 = 不支持）
3. 注册之后业务代码怎么用（写法和内置基座完全一致）
"""

from __future__ import annotations

import asyncio

from agent_harness import (
    HarnessCapabilities,
    HarnessRegistry,
    HarnessSpec,
    SandboxLevel,
    StreamChunkSpec,
    TaskAgentScope,
)


# ---- 1) 会话：实现 AgentSession 的成员 ----

class EchoSession:
    """把输入原样回显的假会话。"""

    def __init__(self, *, cwd: str | None = None, sandbox=None) -> None:
        self.thread_id = "echo-0001"
        self.last_record = None
        self._cwd = cwd
        self._sandbox = sandbox

    async def __aenter__(self) -> "EchoSession":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def ask(self, prompt: str, *, timeout: float | None = None, skills=None) -> str:
        return f"[echo] {prompt}"

    async def stream(self, prompt: str, *, timeout: float | None = None,
                     skills=None, yield_items: bool = False):
        # 契约只要求四种块：delta / tool / item / done
        text = f"[echo] {prompt}"
        for i in range(0, len(text), 4):
            yield StreamChunkSpec(type="delta", text=text[i : i + 4])
        yield StreamChunkSpec(type="done", text=text)

    async def cancel(self, reason: str = "user") -> None:
        return None


# ---- 2) 运行时：实现 AgentRuntime 的成员 ----

class EchoRuntime:
    def __init__(self, config: dict | None = None) -> None:
        self._config = config or {}
        self.started = False

    async def start(self) -> None:
        self.started = True
        print(f"  [EchoRuntime] 已启动，config={self._config}")

    async def close(self) -> None:
        self.started = False
        print("  [EchoRuntime] 已关闭")

    def session(self, *, thread_id=None, cwd=None, skills=None, sandbox=None, **kwargs):
        return EchoSession(cwd=cwd, sandbox=sandbox)


def echo_factory(*, config=None, logger=None, **_kwargs) -> EchoRuntime:
    return EchoRuntime(config)


# ---- 3) 注册并使用 ----

async def main() -> None:
    registry = HarnessRegistry()
    registry.register(
        HarnessSpec(
            name="echo",
            factory=echo_factory,
            capabilities=HarnessCapabilities(
                # 保守声明：只报真实具备的能力
                sandbox_levels=(SandboxLevel.READ_ONLY, SandboxLevel.WORKSPACE_WRITE),
                sandbox_scope="per_session",
                interrupt=True,
                user_input=False,
                apply_skills=False,
                stream_items=False,
            ),
        )
    )

    print("已注册基座:", registry.names())
    cap = registry.capabilities("echo")
    print("能力:", "档位=", [lv.value for lv in cap.sandbox_levels],
          "作用域=", cap.sandbox_scope, "中断=", cap.interrupt)

    async with TaskAgentScope(registry=registry) as scope:
        agent = await scope.get("echo", config={"model": "anything"})
        async with agent.session(cwd=".", sandbox=SandboxLevel.READ_ONLY) as chat:
            print("\n流式输出：")
            async for chunk in chat.stream("你好，世界"):
                if chunk.type == "delta":
                    print(chunk.text, end="", flush=True)
                elif chunk.type == "done":
                    print(f"\n最终全文：{chunk.text}")

            # ask 是**会话级**方法（契约在 AgentSession 上），不是运行时上的
            print("\n一次性调用：", await chat.ask("单轮问题"))


if __name__ == "__main__":
    asyncio.run(main())
