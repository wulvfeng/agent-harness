---
type: quickstart
title: 快速上手：认识 agent-harness 与阅读路线图
description: 面向新加入 coding agent 的本 wiki 入口：一段话认识 agent-harness（可插拔 coding-agent 能力抽象层，1.0.0 起公共 API 纳入兼容性承诺，当前版本 1.1.4），给出安装、跑测试与最小示例入口，并按层级路由到 architecture / concepts / workflows / integrations / testing 各主题页。
tags: [quickstart, onboarding, navigation, agent-harness, routing-map]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
sources:
  - id: openwiki-source-ca6cb4b1a14fd7969dfae3ec
    resource: repo://CHANGELOG.md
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
  - id: openwiki-source-90fd63893ad1e1beda9b0fa4
    resource: repo://src/agent_harness/conversation.py
  - id: openwiki-source-e905527871d40f0e8ebdd80a
    resource: repo://src/agent_harness/terminal.py
  - id: openwiki-source-578cccd7b0c7b66dd1c2a3c3
    resource: repo://src/agent_harness/testing.py
  - id: openwiki-source-6e74af83798eaa995f0676d2
    resource: repo://tests/__init__.py
  - id: openwiki-source-f65ca95c20c9a2ee4b472617
    resource: repo://tests/test_lazy_import.py
  - id: openwiki-source-e57c0cc30106f6c130e549d1
    resource: repo://tests/test_public_api.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
---

# 快速上手：认识 agent-harness 与阅读路线图

本页不是教程，而是**任务路由地图**：先一页认识这个仓库，再按「我想做 X → 先读哪页」
跳进对应主题页。每页末尾都回链到本地图；本页不重复各页细节。

## 这个仓库是什么

**agent-harness 是一个可插拔的 coding-agent 能力抽象层**：对外只暴露一套稳定接口
（`AgentRuntime` / `AgentSession` 契约、统一事件协议、轮次编排），底层 SDK
（openai-codex / deepseek-harness / 第三方）可以被替换，差异全部吃在适配器里，
业务代码不直接调 SDK。加一个新基座只需要「写一个适配器 + 注册一行」，调用侧代码不动。
自 **1.0.0** 起公共 API 纳入**兼容性承诺**（同一主版本内不破坏签名与已文档化语义），
当前版本 **1.1.4**（见 [CHANGELOG.md](../CHANGELOG.md) 与 [pyproject.toml](../pyproject.toml)）。

### 安装

```bash
pip install agent-harness                # 只有核心层（接口/注册表/能力模型）
pip install "agent-harness[codex]"       # 加 codex 基座
pip install "agent-harness[dsh]"         # 加 deepseek-harness 基座
pip install "agent-harness[all]"         # 两套都装
# 从源码：pip install -e .
```

要求 Python `>=3.12,<3.13`；SDK 版本在 extras 里以 `==` 硬钉（如 `openai-codex==0.172.0`、
`deepseek-harness-sdk==0.2.2rc2`），因为适配器依赖 SDK 内部结构，版本漂移会静默失效。

## 最小可运行入口

- [`examples/quickstart.py`](../examples/quickstart.py)——最小完整用法：组装接入点配置 dict
  → `TaskAgentScope` 里 `scope.get("codex", config=cfg)` 拿运行时 → `agent.session(...)`
  开会话并 `async for` 消费 `stream()` 的 `delta` / `tool` / `done` 块。
  换成 `scope.get("dsh", ...)` 时调用代码一行都不用改；前置是
  `pip install "agent-harness[codex]"` 并设置 `LLM_API_KEY` 环境变量，
  运行 `python examples/quickstart.py`。
- [`examples/custom_backend.py`](../examples/custom_backend.py)——接第三方基座的最小示例：
  不需要任何 SDK 即可运行，演示假基座要实现哪些成员、能力怎么保守声明
  （没声明 = 不支持）、注册一行后业务代码怎么用。
- [`examples/custom_backend_session.py`](../examples/custom_backend_session.py)——第三方基座
  接入会话恢复：适配器实现可选会话方法（或声明 `resume=False` 走新会话路径），
  注册一行即被同一套 `SessionManager` 编排消费，系统/前端代码零改动。

## 跑测试

```bash
python -m unittest discover -s tests -t . -v
```

**测试无需 `pip install -e .` 即可运行**：[`tests/__init__.py`](../tests/__init__.py) 会在
import 时把项目的 `src/` 插到 `sys.path` 最前面。但 **`-t .` 不可省**——只有把顶层目录
指定为项目根，`tests/__init__.py` 才会被执行；否则 `import agent_harness` 可能命中
环境里已安装的其它副本，测试看起来全绿、实际测错了对象。
[`tests/test_lazy_import.py`](../tests/test_lazy_import.py) 的
`test_imported_package_comes_from_this_project` 专门断言 import 到的包来自本仓库 `src/` 下。

测试套件本身不依赖任何 SDK，可在干净环境跑通——这本身就是「核心层零依赖」的回归验证。
给新基座写契约测试时，继承 `agent_harness.testing.BackendContract`（实现 `create_backend()`）
即可自动校验运行时启停、会话异步上下文管理器、事件协议（类型合法 / 序号递增）、至多一个
终态、首个终态后停止消费、提前退出后上游流被显式关闭、usage 可解析与 `cancel()` 可用等
<!-- openwiki: broken internal link [testing/strategy.md] file "testing/strategy.md" does not exist. Fix the href or restore the target, then delete this comment. -->
不变量（各阶段超时由 `raw_stream_timeout`，默认 30 秒控制）。详见[测试策略](testing/strategy.md)。

## 仓库级硬约束（改动前必读）

这些约束适用于任何改动，详细出处链接到对应页：

- **核心层零依赖，仅 stdlib**：契约、注册表、生命周期、能力模型等核心模块不依赖
  Django、不依赖任何 SDK；SDK 通过 extras 按需安装。
  [tests/test_lazy_import.py](../tests/test_lazy_import.py) 用独立子进程守护：
  import 本包不得拉入 `openai_codex` / `deepseek_harness` / `django`。
<!-- openwiki: broken internal link [architecture/overview.md] file "architecture/overview.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  详见[架构总览](architecture/overview.md)。
- **SDK import 只允许出现在适配器内部，且必须惰性**：核心模块与 `__init__.py` 顶层
  不得出现任何 SDK import；只有构造对应基座时才在 `backends/` 适配层内部加载。
<!-- openwiki: broken internal link [architecture/overview.md] file "architecture/overview.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  详见[架构总览](architecture/overview.md)。
- **公共 API 自 1.0 起纳入兼容性承诺**：`AgentRuntime` / `AgentSession` / `AgentEvent` /
  `EventType` / `ConversationRunner` / `TurnRequest` / `StepRunner` / `TurnJournal` /
  `RuntimePool` / `ExecutionPhase` / `TerminalPolicy` / `TerminalStream`、异常层级与
  `classify_error()` 返回值、事件序号规则、终态语义均为 Stable；同一主版本内不破坏
  签名与已文档化语义。**[`tests/test_public_api.py`](../tests/test_public_api.py) 是这条
  承诺的可执行守卫**——破坏其中任何一条都会让测试变红。改公共 API 前先读
<!-- openwiki: broken internal link [architecture/contracts-and-registry.md] file "architecture/contracts-and-registry.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  [契约、注册表与任务作用域](architecture/contracts-and-registry.md)中的 1.0 兼容性承诺一节，
<!-- openwiki: broken internal link [testing/strategy.md] file "testing/strategy.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  守卫本身见[测试策略](testing/strategy.md)。
- **done 顺序**：checkpoint 成功后才发 `session.checkpointed`，最后才发 `turn.completed`
<!-- openwiki: broken internal link [architecture/conversation-orchestration.md] file "architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  ——生成完成 ≠ 会话已保存。详见[会话编排层](architecture/conversation-orchestration.md)。
- **strict 终态契约（首个终态生效）**：`iter_session_events(strict=True)` 是默认口径，
  第一个终态事件即定案；失败 / 取消 / 缺失终态都会抛异常且不进入 checkpoint。
<!-- openwiki: broken internal link [concepts/event-protocol.md] file "concepts/event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  详见[统一事件协议](concepts/event-protocol.md)与
<!-- openwiki: broken internal link [architecture/conversation-orchestration.md] file "architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  [会话编排层](architecture/conversation-orchestration.md)。
- 环境约束：Python `>=3.12,<3.13`；SDK 版本在 extras 里以 `==` 硬钉。
<!-- openwiki: broken internal link [architecture/overview.md] file "architecture/overview.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  详见[架构总览](architecture/overview.md)。

## 任务路由表：想改什么，先读哪页

| 你的任务意图 | 先读 |
|---|---|
<!-- openwiki: broken internal link [architecture/overview.md] file "architecture/overview.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 理解整体分层、模块地图、为什么零核心依赖、惰性加载与版本史 | [架构总览](architecture/overview.md) |
<!-- openwiki: broken internal link [architecture/contracts-and-registry.md] file "architecture/contracts-and-registry.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 改**契约**（`AgentRuntime` / `AgentSession`）、**注册表**、`resolve_backend` 解析顺序、`TaskAgentScope` 生命周期；第三方接入四步 | [契约、注册表与任务作用域](architecture/contracts-and-registry.md) |
<!-- openwiki: broken internal link [architecture/contracts-and-registry.md] file "architecture/contracts-and-registry.md" does not exist. Fix the href or restore the target, then delete this comment. -->
<!-- openwiki: broken internal link [testing/strategy.md] file "testing/strategy.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| **改公共 API 之前**，先看 1.0 兼容性承诺范围与 Stable/Internal 分级 | [契约、注册表与任务作用域](architecture/contracts-and-registry.md)（守卫：[测试策略](testing/strategy.md)） |
<!-- openwiki: broken internal link [architecture/conversation-orchestration.md] file "architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 改**轮次编排 / 池 / 会话恢复**（`ConversationRunner` / `RuntimePool` / `TurnJournal` / `StepRunner` / `TerminalPolicy`） | [会话编排层](architecture/conversation-orchestration.md) |
| 追踪一轮对话的端到端生命周期（租约 → resume → 上下文注入 → 技能 → 事件流 → checkpoint → done 顺序） | [ConversationRunner 轮次编排](workflows/conversation-turn.md) |
| 排查池调度（容量 LRU、`config_fp` 重建、崩溃判 stale、空闲回收、`stats()` 口径） | [RuntimePool 多会话并发池](workflows/pool-scheduling.md) |
| 排查会话恢复 / checkpoint 交接（`resume_detailed` 判定、快慢路径、state_missing） | [会话恢复与 checkpoint](workflows/session-resume.md) |
| 改单步执行内核（`StepRunner` / `StepRequest` / `StepOutcome`，工作流与容器执行器共用） | [StepRunner 单步执行内核](workflows/step-execution.md) |
| 排查事件丢失 / 断线重连 / 回放（`after_seq` 游标、`reset_required`、容量截断） | [TurnJournal 事件留存与断线重放](workflows/turn-replay.md) |
| 改能力声明、沙盒档位、执行报告（`HarnessCapabilities` / `SandboxLevel`） | [能力模型](concepts/capabilities.md) |
| 改配置指纹、基座默认值、环境变量 | [配置体系](concepts/configuration.md) |
| 改上下文交接 / 滚动摘要（`append_turn` / `TaskContext` / `ResumeResult`） | [上下文交接](concepts/context-handoff.md) |
| 改会话状态 / 持久化（`SessionState` / `SessionStore` / home 交接） | [会话状态抽象](concepts/session-state.md) |
<!-- openwiki: broken internal link [concepts/event-protocol.md] file "concepts/event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 改事件协议（`AgentEvent`、`stream_events()`、序号与 wire 格式、错误分类） | [统一事件协议](concepts/event-protocol.md) |
| **接新基座**：codex 适配链路（接入点配置注入、协议映射、沙盒覆盖、MCP 与技能收敛） | [codex 基座集成](integrations/codex-backend.md) |
| **接新基座**：dsh 适配（同步 SDK 异步桥接、启动参数、共享 home 启动锁、session home 迁移） | [dsh 基座集成](integrations/dsh-backend.md) |
<!-- openwiki: broken internal link [integrations/skills-and-mcp.md] file "integrations/skills-and-mcp.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 技能收敛与 MCP 清单注入两条跨基座公共链路 | [技能与 MCP 注入](integrations/skills-and-mcp.md) |
<!-- openwiki: broken internal link [testing/strategy.md] file "testing/strategy.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| **跑测试**、看套件布局、故障矩阵、黄金事件比对、给新基座写契约测试 | [测试策略](testing/strategy.md) |

## 建议阅读顺序

1. 本页（定位与路由）
<!-- openwiki: broken internal link [architecture/overview.md] file "architecture/overview.md" does not exist. Fix the href or restore the target, then delete this comment. -->
2. [架构总览](architecture/overview.md)——分层结构与全局约束
<!-- openwiki: broken internal link [architecture/contracts-and-registry.md] file "architecture/contracts-and-registry.md" does not exist. Fix the href or restore the target, then delete this comment. -->
3. [契约、注册表与任务作用域](architecture/contracts-and-registry.md) +
<!-- openwiki: broken internal link [concepts/event-protocol.md] file "concepts/event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
   [统一事件协议](concepts/event-protocol.md)——对外稳定接口的两个支柱
<!-- openwiki: broken internal link [architecture/conversation-orchestration.md] file "architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
4. [会话编排层](architecture/conversation-orchestration.md) +
   [ConversationRunner 轮次编排](workflows/conversation-turn.md)——一轮对话的完整过程
5. 按任务进入上方路由表对应的 concepts / workflows / integrations / testing 页面
