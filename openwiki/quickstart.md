---
type: quickstart
title: Quickstart：认识 agent-harness 与阅读路线图
description: 面向新加入的 coding agent：一段话认识本仓库（可插拔 coding-agent 能力抽象层），给出安装、跑测试与最小示例入口，并按任务类型路由到各主题页。
tags: [quickstart, onboarding, navigation, agent-harness]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
sources:
  - id: openwiki-source-52579cfe6a3fa332b3b0de61
    resource: repo://examples/custom_backend_session.py
  - id: openwiki-source-a4db6af2144efd926fc8be33
    resource: repo://examples/custom_backend.py
  - id: openwiki-source-7f336222d3fa9eadc155aebe
    resource: repo://examples/quickstart.py
  - id: openwiki-source-05ccef8d4cf1698187f20464
    resource: repo://pyproject.toml
  - id: openwiki-source-23775c3de52f3ab95a13cb8b
    resource: repo://README.md
  - id: openwiki-source-730afcb9bc96c9407cbf00aa
    resource: repo://src/agent_harness/__init__.py
  - id: openwiki-source-578cccd7b0c7b66dd1c2a3c3
    resource: repo://src/agent_harness/testing.py
  - id: openwiki-source-6e74af83798eaa995f0676d2
    resource: repo://tests/__init__.py
  - id: openwiki-source-f65ca95c20c9a2ee4b472617
    resource: repo://tests/test_lazy_import.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
---

# Quickstart：认识 agent-harness 与阅读路线图

## 这个仓库是什么

**agent-harness 是一个可插拔的 coding-agent 能力抽象层**：对外只暴露一套稳定接口（`AgentRuntime` / `AgentSession` 契约、统一事件协议、轮次编排），底层 SDK（codex / deepseek-harness / 第三方）可以被替换，差异全部吃在适配器里，业务代码不直接调 SDK。加一个新基座只需要「写一个适配器 + 注册一行」，调用侧代码不动。

改代码前记住一条硬约束：**核心层零依赖**。契约、注册表、生命周期、能力模型、事件、会话这些核心模块只依赖 stdlib——不依赖 Django，也不依赖任何 SDK；SDK 通过 extras 按需安装，只有在构造对应基座时才惰性 import。任何向核心层引入 SDK / Django 依赖的改动都是越界，`tests/test_lazy_import.py` 会守住这条线。

## 安装与版本约束

```bash
pip install -e .                        # 从源码安装（核心层零依赖）
pip install "agent-harness[codex]"      # 或 [dsh] / [all]，按需加基座
```

要求 Python `>=3.12,<3.13`；SDK 版本在 extras 里以 `==` 硬钉（如 `openai-codex==0.172.0`、`deepseek-harness-sdk==0.2.2rc2`）——适配器依赖 SDK 内部结构，版本漂移会静默失效，所以不放宽。

## 可直接运行的参考示例

`examples/` 下有三个脚本，覆盖了「用内置基座」和「接第三方基座」两条路径：

| 脚本 | 演示什么 | 前置 |
|---|---|---|
| `examples/quickstart.py` | 最小完整用法：组装接入点配置 dict → `TaskAgentScope` 里 `scope.get("codex", config=cfg)` 拿运行时 → `agent.session(...)` 开会话并 `async for` 消费 `stream()` 的 `delta` / `tool` / `done` 块。换成 `scope.get("dsh", ...)` 时调用代码一行都不用改 | `pip install "agent-harness[codex]"`；启动前检查 `LLM_API_KEY` 环境变量 |
| `examples/custom_backend.py` | 接第三方基座的最小示例：**约 120 行、不需要任何 SDK** 即可运行。演示假基座要实现哪些成员、能力怎么保守声明（没声明 = 不支持）、注册后业务代码怎么用 | `pip install -e .` 即可 |
| `examples/custom_backend_session.py` | 第三方基座接入会话恢复：适配器实现可选会话方法（或声明 `resume=False` 走新会话路径），注册一行即被同一套 `SessionManager` 编排消费 | 脚本自行把 `src/` 插入 `sys.path`，源码树内可直接跑 |

## 跑测试

```bash
python -m unittest discover -s tests -t . -v
```

**`-t .` 不可省。** `tests/__init__.py` 会在 import 时把项目的 `src/` 插到 `sys.path` 最前面，使测试无需先 `pip install -e .` 就能跑；但只有把顶层目录指定为项目根（`-t .`），`tests/__init__.py` 才会被执行。否则 `import agent_harness` 可能命中环境里已安装的其它副本——测试看起来全绿，实际测错了对象。`tests/test_lazy_import.py` 里有一道断言（`test_imported_package_comes_from_this_project`）专门校验 import 到的包确实来自本仓库 `src/` 下。

测试本身不依赖任何 SDK，可在干净环境跑通，这本身就是「核心层零依赖」的回归验证。给新基座写契约测试时，继承 `agent_harness.testing.BackendContract`（实现 `create_backend()`）即可自动校验启停、会话上下文管理器、事件协议、至多一个终态、终态后停止消费等不变量。

## 任务路由表：想改什么，去读哪页

| 你想做的事 | 先读这些页 |
|---|---|
| 理解整体分层、模块地图、为什么零核心依赖 | [架构总览](architecture/overview.md) |
<!-- openwiki: broken internal link [architecture/contracts-and-registry.md] file "architecture/contracts-and-registry.md" does not exist. Fix the href or restore the target, then delete this comment. -->
<!-- openwiki: broken internal link [concepts/capability-model.md] file "concepts/capability-model.md" does not exist. Fix the href or restore the target, then delete this comment. -->
<!-- openwiki: broken internal link [integrations/mcp-and-skills.md] file "integrations/mcp-and-skills.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 加 / 换基座（实现 Protocol + 注册）、改契约（`AgentRuntime` / `AgentSession` / `AgentBackend`）、注册表与生命周期、能力声明 | [契约与注册表](architecture/contracts-and-registry.md) · [能力模型](concepts/capability-model.md) · [codex 集成](integrations/codex-backend.md) · [dsh 集成](integrations/dsh-backend.md) · [MCP 与技能注入](integrations/mcp-and-skills.md) |
<!-- openwiki: broken internal link [concepts/unified-event-protocol.md] file "concepts/unified-event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
<!-- openwiki: broken internal link [workflows/turn-lifecycle.md] file "workflows/turn-lifecycle.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 改流式 / 事件协议（`AgentEvent`、`stream_events()`、事件序号与 wire 格式） | [统一事件协议 v1](concepts/unified-event-protocol.md) · [轮次生命周期](workflows/turn-lifecycle.md) |
<!-- openwiki: broken internal link [concepts/session-state-and-store.md] file "concepts/session-state-and-store.md" does not exist. Fix the href or restore the target, then delete this comment. -->
<!-- openwiki: broken internal link [workflows/session-resume-and-handoff.md] file "workflows/session-resume-and-handoff.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 改会话恢复 / 持久化（`SessionState`、`SessionStore`、resume 快慢路径、跨基座交接） | [会话状态与存储](concepts/session-state-and-store.md) · [会话恢复与交接](workflows/session-resume-and-handoff.md) |
<!-- openwiki: broken internal link [concepts/error-taxonomy.md] file "concepts/error-taxonomy.md" does not exist. Fix the href or restore the target, then delete this comment. -->
<!-- openwiki: broken internal link [workflows/turn-lifecycle.md] file "workflows/turn-lifecycle.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 排查轮次失败、错误分类、重试 / 降级 / 告警分支 | [错误分类与终态策略](concepts/error-taxonomy.md) · [轮次生命周期](workflows/turn-lifecycle.md) |
<!-- openwiki: broken internal link [architecture/conversation-orchestration.md] file "architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 改并发池 / 编排（`RuntimePool`、`ConversationRunner`、`TurnJournal`、`StepRunner`） | [对话编排：池、Runner、Journal、Steps](architecture/conversation-orchestration.md) |
| 改配置指纹、基座默认值、环境变量 | [配置指纹与基座默认值](concepts/configuration-and-fingerprints.md) |
<!-- openwiki: broken internal link [testing/test-strategy.md] file "testing/test-strategy.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 加测试、跑测试、排查「测到别的副本」 | [测试策略](testing/test-strategy.md) |

## 建议阅读顺序

1. 本页（定位与路由）
2. [架构总览](architecture/overview.md)——分层结构与模块地图
<!-- openwiki: broken internal link [architecture/contracts-and-registry.md] file "architecture/contracts-and-registry.md" does not exist. Fix the href or restore the target, then delete this comment. -->
<!-- openwiki: broken internal link [concepts/unified-event-protocol.md] file "concepts/unified-event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
3. [契约与注册表](architecture/contracts-and-registry.md) + [统一事件协议 v1](concepts/unified-event-protocol.md)——对外稳定接口的两个支柱
<!-- openwiki: broken internal link [workflows/turn-lifecycle.md] file "workflows/turn-lifecycle.md" does not exist. Fix the href or restore the target, then delete this comment. -->
4. [轮次生命周期](workflows/turn-lifecycle.md)——一轮对话的端到端过程
5. 按需进入能力模型 / 池与编排 / 会话恢复 / 基座集成各页
