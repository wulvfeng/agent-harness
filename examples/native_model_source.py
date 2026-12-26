"""Native 原生模型配置模式示例（agent-harness 1.8.0，可直接运行）。

只演示公共 API：默认 custom、显式 custom、Codex / DSH / ACP native、混用、
能力查询、认证状态查询、账号切换后的显式身份重建。

用法（PowerShell / bash 均可）：
    python examples/native_model_source.py capabilities
    python examples/native_model_source.py auth dsh
    python examples/native_model_source.py auth codex
    python examples/native_model_source.py identity
    python examples/native_model_source.py native codex --prompt "hello"
    python examples/native_model_source.py custom llm --prompt "hello"

说明：native 需要你已按官方 Agent 的方式完成登录/配置。`auth` / `capabilities`
不会发送模型请求；只有带 `--prompt` 的运行命令会真正调用模型。示例不会登录、
退出或修改任何官方配置，也不会把 API Key 写进文件。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from agent_harness import (
    AuthStatus,
    ModelSource,
    build_agent,
    check_auth,
    create_extended_registry,
    effective_runtime_identity,
)


def _registry():
    return create_extended_registry(acp=True, llm=True)


def show_capabilities() -> None:
    reg = _registry()
    for name in reg.names():
        cap = reg.capabilities(name)
        print(
            f"{name:10s} model_sources={cap.supported_model_sources!r} "
            f"native_model_override={cap.native_model_override} "
            f"auth_status_check={cap.auth_status_check}"
        )
    print("第三方适配器默认 supported_model_sources=('custom',)，不改代码仍兼容。")


def native_config(backend: str) -> dict:
    """返回各后端 native 示例配置（纯 dict，可直接传给 build_agent）。"""
    if backend == "codex":
        # 可选：codex_home 用于多用户/多运行时隔离；不写则尊重 CODEX_HOME / ~/.codex。
        return {"model_source": ModelSource.NATIVE.value}
    if backend == "dsh":
        # 可选：dsh_home 用于隔离；不写则尊重 DSH_HOME / ~/.dsh。
        return {"model_source": "native"}
    if backend == "acp":
        # 通用 ACP 命令必须由可信宿主提供；这里用环境变量举例（不要从模型回复构造）。
        command = os.environ.get("AGENT_HARNESS_ACP_COMMAND", "gemini")
        args = os.environ.get("AGENT_HARNESS_ACP_ARGS", "--experimental-acp").split()
        return {"model_source": "native", "acp": {"command": command, "args": args}}
    raise SystemExit(f"{backend} 不支持 native（llm 只能 custom）")


async def show_auth(backend: str) -> None:
    agent = build_agent(backend, registry=_registry(), config=native_config(backend))
    try:
        result = await check_auth(agent, timeout=20)
        print(result.to_dict())
        if result.status is AuthStatus.UNSUPPORTED:
            print("该后端没有可靠的官方认证状态查询；这不是失败，正常调用不需要先检测。")
    finally:
        await agent.close()


def show_identity() -> None:
    cfg = {"model_source": "native", "codex_home": "C:/isolated/codex-a"}
    a = effective_runtime_identity("codex", cfg)
    b = effective_runtime_identity("codex", cfg, "account-b")
    c = effective_runtime_identity("codex", dict(cfg, native_identity="account-b"))
    print("native auto identity      :", a)
    print("explicit runtime_identity :", b)
    print("config native_identity    :", c)
    print("三者不同 → SessionManager / Pool / Scope 会新建会话或重建运行时。")


async def run_once(backend: str, source: str, prompt: str) -> None:
    reg = _registry()
    if source == "native":
        config = native_config(backend)
    elif source == "custom":
        # custom 示例：LLM 直连需要你自行提供真实配置；这里只展示形状，占位值不会工作。
        if backend == "llm":
            config = {
                "model_source": "custom",
                "protocol": "openai-chat",
                "base_url": os.environ.get("AGENT_HARNESS_LLM_BASE_URL", "https://api.example.com/v1"),
                "api_key": os.environ.get("AGENT_HARNESS_LLM_API_KEY", "replace-me"),
                "model": os.environ.get("AGENT_HARNESS_LLM_MODEL", "some-model"),
            }
        elif backend == "codex":
            config = {
                "model_source": "custom",
                "provider_id": os.environ.get("AGENT_HARNESS_PROVIDER_ID", "my-gw"),
                "protocol": os.environ.get("AGENT_HARNESS_PROTOCOL", "openai-responses"),
                "base_url": os.environ.get("AGENT_HARNESS_BASE_URL", "https://api.example.com/v1"),
                "api_key": os.environ.get("AGENT_HARNESS_API_KEY", "replace-me"),
                "model": os.environ.get("AGENT_HARNESS_MODEL", "some-model"),
            }
        else:
            raise SystemExit("该示例的 custom 仅演示 llm / codex；其余后端沿用 1.7.0 旧配置即可")
    else:
        raise SystemExit("--source 只能是 custom 或 native")

    agent = build_agent(backend, registry=reg, config=config)
    await agent.start()
    try:
        async with agent.session(cwd=os.getcwd()) as chat:
            print(await chat.ask(prompt))
    finally:
        await agent.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("capabilities", help="打印各后端模型来源 / 认证检测能力")
    auth = sub.add_parser("auth", help="查询认证状态（不发送模型请求）")
    auth.add_argument("backend", choices=["codex", "dsh", "acp", "codex-acp", "dsh-acp"])
    sub.add_parser("identity", help="演示 native 身份与账号切换失效")
    for name in ("native", "custom"):
        p = sub.add_parser(name, help=f"用 {name} 模式真实运行一轮（会调用模型）")
        p.add_argument("backend", choices=["codex", "dsh", "acp", "llm"])
        p.add_argument("--prompt", default="请只回复：ok")
    args = parser.parse_args()

    if args.cmd == "capabilities":
        show_capabilities()
    elif args.cmd == "auth":
        asyncio.run(show_auth(args.backend))
    elif args.cmd == "identity":
        show_identity()
    else:
        asyncio.run(run_once(args.backend, args.cmd, args.prompt))


if __name__ == "__main__":
    main()
