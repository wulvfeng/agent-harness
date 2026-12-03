# 变更记录

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本遵循语义化版本。

## [0.1.0] - 2026-12-03

首个独立发布版本。此前该包内嵌在 CodeForge 平台的 `django-master/core/agent` 下，
本版抽出为独立库，行为与抽取前逐字等价。

### 新增

- `contracts`：`AgentRuntime` / `AgentSession` 两个 Protocol（别名 `HarnessRuntime` / `HarnessSession`）
- `registry`：`HarnessRegistry` / `HarnessSpec`，替代硬编码 if/else；重复注册同名报错
- `scope`：`TaskAgentScope` 任务级 agent 池、`build_agent()`、`resolve_backend()`
- `capabilities`：`SandboxLevel` / `HarnessCapabilities` / `StreamChunkSpec` / `UsageRecord`
  / `SkillReport` / `UserInputRequest` / `UserInputAnswer` / `ExecutionReport`
- `backends.codex`：接入点配置翻译、MCP 注入、思考档位归一、沙盒档位映射、问答回调注入
- `backends.dsh`：运行时槽位池、路由 patch、技能注入、事件映射、沙盒映射、问答回调注入
- `codex.service` / `codex.consumer`：codex 单次调用与多轮会话封装
- `effort` / `mcp` / `text`：两个基座共用的公共工具

### 约束

- 零核心依赖（仅 stdlib）；SDK 通过 extras 按需安装，且惰性 import
- Python `>=3.12,<3.13`
- `openai-codex==0.172.0`、`deepseek-harness-sdk==0.2.2rc2` 硬钉

### 已知限制

- dsh 的 `cancel()` 是降级实现（wire 未暴露 per-turn cancel），`capabilities.interrupt=False`
- dsh 的沙盒是 session 级（进程级参数），换档会换子进程
