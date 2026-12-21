"""通用 ACP 后端用法与实测能力矩阵（1.7）。

pip install "agent-harness[acp]"

三种接入：
- codex-acp：@agentclientprotocol/codex-acp（需单独安装适配器与 Codex CLI）
- dsh-acp：dsh --profile acp（需显式 DSH_HOME；Windows 可用 dsh_command 指定路径）
- acp：自定义 ACP agent（命令由可信宿主配置，默认关闭）

与原生 SDK 后端走完全相同的 runtime/session/事件契约，上层代码零改动。
运行时身份由包自动计算（resolve_runtime_identity），无需手工传指纹。

能力矩阵（实测，2026-12-21；✅ 已验证 / ⚠️ 部分或受限 / ❌ 未支持）
---------------------------------------------------------------------------
能力                       fake-acp   codex-acp (2.16.1)        dsh-acp (0.2.1/0.2.2/0.3)
spawn + initialize 握手    ✅         ✅                          ✅
session/new 创建           ✅         ✅                          ❌ 上游 koffi.node 缺失
流式正文                   ✅         ✅                          ⚠️ 仅握手/协商
工具生命周期               ✅         ✅ exec_command（隔离临时目录）⚠️ 未测
取消 session/cancel        ✅         ✅ (turn.cancelled)         ⚠️ 未测
权限审批（双向）           ✅ 允许/拒绝 ✅ 允许执行/拒绝取消轮次    ⚠️ 未测
能力协商                   ✅         ✅                          ✅
原生恢复 load_session      ✅         ✅ (resumed=True)           ⚠️ 会话级受阻
上下文窗口 usage_update    ✅ 映射    ✅ 已收到 usage.updated      ⚠️ 未触发
显式 sandbox/model/skills  ✅ fail-closed ✅ fail-closed            ✅ fail-closed
MCP 传输校验与传递         ✅ 按协商  ⚠️ 未测                      ⚠️ 未测
真实模型调用/计费          ❌ 未做    ⚠️ 本地 Mock 未计费         ⚠️ 本地 Mock 未计费

实测环境：Python 3.12.10 / agent-client-protocol 1.1.0 / Windows。
- codex-acp：@agentclientprotocol/codex-acp 2.16.1 + Codex CLI 0.178.0，
  本地 Responses Mock 网关跑通握手、new_session、两轮对话（历史携带）、
  load_session 恢复、取消、真实工具调用（临时目录创建文件）与权限允许/拒绝、
  进程异常退出与清理。
- dsh-acp：dsh 0.2.1rc2 / 0.2.2rc2 / 0.3.0rc2 跑通进程启动、initialize 握手与
  能力协商；new_session 均因运行时自身缺少打包的 koffi.node（指向构建机
  E:\\snapshot\\...）失败，会话级联调按未验证记录（不是本包问题，不标为通过）。
- 显式能力：标准 ACP 不保证 sandbox / model / skills，显式要求一律
  HarnessUnsupportedCapabilityError（fail-closed）；MCP 仅在协商声明对应传输时
  才传给 new/load/resume_session。
- 不伪造零费用：usage_update 是上下文窗口占用快照，不当作本轮 token 计费。
"""

from __future__ import annotations

import asyncio

from agent_harness import (
    EventType,
    build_agent,
    create_extended_registry,
    resolve_target,
)


async def codex_acp_example() -> None:
    registry = create_extended_registry(acp=True)
    target = resolve_target("codex", transport="acp", registry=registry)
    assert target == "codex-acp"

    agent = build_agent(
        target,
        registry=registry,
        config={"acp": {
            "codex_acp_command": "codex-acp",   # 或 node 路径
            "codex_acp_args": [],                # 用 node 启动时传适配器入口脚本
            "env": {"CODEX_HOME": "/tmp/codex-home"},
            "timeout": 120.0,
            "start_timeout": 30.0,
        }},
    )
    await agent.start()
    try:
        print("协商能力:", agent.effective_capabilities)
        async with agent.session(cwd=".") as chat:
            async for ev in chat.stream("写一个 hello world"):
                if ev.type is EventType.TEXT_DELTA:
                    print(ev.data["text"], end="", flush=True)
                elif ev.type is EventType.TOOL_COMPLETED:
                    print("\n[工具]", ev.data.get("title"))
                elif ev.type is EventType.TURN_COMPLETED:
                    print("\n用量:", ev.data.get("usage"))
    finally:
        await agent.close()


async def dsh_acp_example() -> None:
    registry = create_extended_registry(acp=True)
    agent = build_agent(
        "dsh-acp",
        registry=registry,
        config={"acp": {
            "dsh_command": "dsh",               # Windows 可给 dsh.exe 完整路径
            "dsh_home": "/tmp/dsh-home",        # 必须显式提供（临时目录即可）
            "env": {"DEEPSEEK_API_KEY": "sk-..."},
            "timeout": 120.0,
        }},
    )
    await agent.start()
    try:
        async with agent.session(cwd=".") as chat:
            print(await chat.ask("你好"))
    finally:
        await agent.close()


def permission_handler(session_id: str, tool_call, options) -> str | None:
    """权限回调：返回 options 中的 option_id 才放行，返回 None 默认拒绝。"""
    for opt in options:
        option_id = getattr(opt, "option_id", None) or (
            opt.get("optionId") if isinstance(opt, dict) else None
        )
        if option_id and str(getattr(opt, "kind", "") or "").startswith("allow"):
            return str(option_id)
    return None


async def custom_acp_example() -> None:
    registry = create_extended_registry(acp=True)
    agent = build_agent(
        "acp",
        registry=registry,
        config={"acp": {
            "command": "/trusted/agent-binary",  # 必须来自可信宿主配置
            "args": ["--stdio"],
            "env_allowlist": ["PATH", "HOME"],
            "permission_handler": permission_handler,
            "permission_timeout": 30.0,
            "timeout": 120.0,
        }},
    )
    await agent.start()
    try:
        async with agent.session(cwd=".") as chat:
            reply = await chat.ask("你好")
            print(reply)
    finally:
        await agent.close()


if __name__ == "__main__":
    # 默认不跑真实 agent（需安装适配器/凭据）；仅演示注册与解析。
    registry = create_extended_registry(acp=True)
    print("默认注册表:", create_extended_registry().names())
    print("扩展注册表:", registry.names())
    print("解析 codex+acp:", resolve_target("codex", transport="acp", registry=registry))
