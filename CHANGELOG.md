# Changelog

## 0.2.1 (2026-12-16)

- codex：`_config_overrides` 支持从配置顶层键透传 `model_context_window` /
  `model_max_output_tokens`（映射为 codex config.toml 的同名键）——修复平台
  模型目录里填的上下文窗口对 codex 基座不生效的问题（SDK 按内置元数据自报）。
- dsh：`_merge_endpoint_config` 支持顶层键透传；`_render_route_patch` 在模型
  目录缺失（远端容器模式）时回落顶层键填写 `contextWindow` / `maxTokens`。

# 变更记录

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本遵循语义化版本。

## [0.2.0] - 2026-12-07

### 新增（P0 · 会话状态抽象层）

- `session_state`：`SessionState`（跨基座可序列化的会话身份）、`SessionEvent` 统一事件
- `session_store`：`SessionStore` Protocol + 三档默认（InMemory / FileSystem / Null），
  `create_default_session_store()`；文件系统版原子写 + per-key 锁 + opaque key
- `session`：`SessionManager`，包内编排恢复快慢路径、指纹校验、home 丢失检测
- `session_home`：适配器专用 home 打包/检测工具（zip slip 防线）
- `capabilities`：新增 `resume` / `resume_scope` / `resume_requires` / `portable_export`
  四个能力字段（默认保守 False，不改现有行为）
- 两家适配器新增 `session_home_exists` / `export_session` / `import_session`

### 约束

- 新增字段/方法全部带默认值；现有 `build_agent` / `TaskAgentScope` / `services.py` 零改动
- 45 → 81 单测全过（新增 36 项，零 SDK / 零 Django 依赖）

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
