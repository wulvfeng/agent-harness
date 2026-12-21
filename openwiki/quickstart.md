---
type: quickstart
title: 快速上手与任务路由地图
description: 面向新加入 coding agent 的本 wiki 入口：一段话认识 agent-harness（可插拔 coding-agent 能力抽象层，1.0.0 起公共 API 纳入兼容性承诺，当前版本 1.3.0），给出安装（pip extras）、最小 TaskAgentScope 示例与全局硬约束，并按「改什么 → 读哪页」把读者路由到架构 / 概念 / 工作流 / 集成 / 测试各分组。
tags: [quickstart, onboarding, navigation, agent-harness, routing-map]
verified:
  - by: openwiki/0.10.0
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
  - id: openwiki-source-d79fb00a32f972119eb9814f
    resource: repo://src/agent_harness/mcp.py
  - id: openwiki-source-e9dd9dbbfe900147a9176dea
    resource: repo://src/agent_harness/registry.py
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
generated: { by: "openwiki/0.10.0", at: "2026-12-16T16:17:32.625Z" }
---

# 快速上手与任务路由地图

本页不是教程，而是**任务路由地图**：先一页认识这个仓库，再按「我想改 X → 先读哪页」
跳进对应主题页。各页末尾都回链到本地图；本页不重复各页细节。

## 这个仓库是什么

**agent-harness 是一个可插拔的 coding-agent 能力抽象层**：对外只暴露一套稳定接口
（`AgentRuntime` / `AgentSession` 契约、统一事件协议、轮次编排），底层 SDK
（openai-codex / deepseek-harness / 第三方）可以被替换，差异全部吃在适配器里，
业务代码不直接调 SDK。**加一个新基座只需要改两处：写一个适配器 + `registry.register()`
注册一行**，调用侧代码不动（README 特性一节原文「加新基座只改两处」）。
自 **1.0.0** 起公共 API 纳入**兼容性承诺**（同一主版本内不破坏签名与已文档化语义，
确需变更走「新增 + 弃用期」），当前版本 **1.3.0**（见 [pyproject.toml](../pyproject.toml)
的 `version` 字段与 [CHANGELOG.md](../CHANGELOG.md) 最新条目）。1.2.x 版本线围绕
DSH 真流式输出逐版加固：1.1.8 引入 `--patch` 注入 stream bridge 插件把 `text-delta`
帧桥接成事件流；1.2.0 起加固并发安装与最终对账并在事件协议新增 `text.replace`；
1.2.1 新增共享正文累计组件 `TextAccumulator`；1.2.2 明确无标识旧流的兼容策略与
分段顺序；1.2.3 收尾消息身份优先级与反向认领幂等。**1.3.0（最新）是 MCP 凭据
承载扩展**：`mcp_overrides` / `render_dsh_mcp_patch` 支持服务项可选
`auth={location,name,prefix,env_var,value_env}` 字典，`header` / `query` / `env`
三种承载位置，codex 不支持 query 会跳过并告警（绝不静默降级成无鉴权挂载），
并新增 `placement_supported(backend, location)` 支持矩阵——详见
[技能收敛与 MCP 清单注入](integrations/skills-and-mcp.md)。

### 安装

```bash
pip install agent-harness                # 只有核心层（接口/注册表/能力模型）
pip install "agent-harness[codex]"       # 加 codex 基座
pip install "agent-harness[dsh]"         # 加 deepseek-harness 基座
pip install "agent-harness[all]"         # 两套都装
# 从源码：pip install -e .
```

要求 Python `>=3.12,<3.13`；SDK 版本在 extras 里以 `==` 硬钉
（`openai-codex==0.179.0`、`deepseek-harness-sdk==0.3.0rc2`，另钉
`openai-codex-cli-bin` / `deepseek-harness-runtime-bin` 与 `pydantic==2.13.5`），
因为适配器依赖 SDK 内部结构（如 `_sync._approval_handler`），版本漂移会静默失效。

### 惰性加载：不装 SDK 也能用

核心层（契约 / 注册表 / 能力模型 / 编排）**零依赖，只依赖 stdlib**（`pyproject.toml`
的 `dependencies = []`）。不装某家 SDK 也能 `import agent_harness`，注册表、能力查询、
`resolve_backend` 都可用；只有真正构造对应基座时才在 `backends/` 适配层内部**惰性**
加载 SDK。[examples/custom_backend.py](../examples/custom_backend.py) 与
[examples/custom_backend_session.py](../examples/custom_backend_session.py)
因此**不需要任何 SDK 即可直接运行**，这也是验证零依赖与惰性约束的最短路径。

## 最小可运行入口

- [`examples/quickstart.py`](../examples/quickstart.py)——最小完整用法（README「快速开始」
  一节的完整版）：组装接入点配置 dict（`provider_id` / `protocol` / `base_url` /
  `api_key` / `model`）→ `async with TaskAgentScope() as scope:` 里
  `await scope.get("codex", config=cfg)` 拿运行时 → `agent.session(cwd=..., sandbox=...)`
  开会话并 `async for` 消费 `stream()` 的 `delta` / `tool` / `done` 块。换成
  `scope.get("dsh", ...)` 时调用代码一行都不用改；前置是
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

全量规模以 [CHANGELOG.md](../CHANGELOG.md) 最新条目（1.3.0）为准，不要沿用旧版本的
测试数、也不要写死在别处。

测试套件本身不依赖任何 SDK，可在干净环境跑通——这本身就是「核心层零依赖」的回归验证。
给新基座写契约测试时，继承 `agent_harness.testing.BackendContract`（实现 `create_backend()`）
即可自动校验运行时启停、会话异步上下文管理器、事件协议（类型合法 / 序号递增）、至多一个
终态、缺失终态被 strict 契约拒绝、首个终态后停止消费、提前退出后上游流被显式关闭、
usage 可解析与 `cancel()` 可用等不变量（各阶段超时由 `raw_stream_timeout`，默认 30 秒控制；
可按需覆盖 `prompt` / `session_kwargs` / `check_ask` / `check_cancel`）。详见
[测试体系](testing/test-suite.md)。

## 仓库级硬约束（改动前必读）

这些约束适用于任何改动，详细出处链接到对应页：

- **核心层零依赖，仅 stdlib**：契约、注册表、生命周期、能力模型等核心模块不依赖
  Django、不依赖任何 SDK（`pyproject.toml` 的 `dependencies = []`）；SDK 通过 extras
  按需安装。[tests/test_lazy_import.py](../tests/test_lazy_import.py) 用独立子进程守护：
  import 本包不得拉入 `openai_codex` / `deepseek_harness` / `django`，且注册表 /
  能力查询 / `resolve_backend` 在无 SDK 环境下必须可用。
  详见[架构总览](architecture/overview.md)。
- **SDK import 只允许出现在适配器内部，且必须惰性**：核心模块与 `__init__.py` 顶层
  不得出现任何 SDK import；只有构造对应基座时才在 `backends/` 适配层内部加载。
  详见[架构总览](architecture/overview.md)。
- **SDK 版本硬钉**：适配器依赖 SDK 内部结构，extras 里一律 `==` 锁定
  （`openai-codex==0.179.0` / `deepseek-harness-sdk==0.3.0rc2` 等），Python 锁在
  `>=3.12,<3.13`；放宽不是改一行配置的事。
- **加新基座只改两处**：写一个适配器 + `registry.register()` 一行，核心层与业务代码
  都不动；同名重复注册默认报错，确需覆盖要显式 `replace=True`。
  注册表与适配入口详见[架构总览](architecture/overview.md)，契约自验见
  [测试体系](testing/test-suite.md) 的 `BackendContract` 一节，示例见
  [examples/custom_backend.py](../examples/custom_backend.py)。
- **公共 API 名字逐字保留，自 1.0 起纳入兼容性承诺**：`AgentRuntime` / `AgentSession` /
  `AgentEvent` / `EventType` / `ConversationRunner` / `TurnRequest` / `StepRunner` /
  `TurnJournal` / `RuntimePool` / `ExecutionPhase` / `TerminalPolicy` / `TerminalStream`、
  异常层级与 `classify_error()` 返回值、事件序号规则、终态语义均为 Stable；同一主版本内
  不破坏签名与已文档化语义，确需变更时走「新增 + 弃用期」。**
  [`tests/test_public_api.py`](../tests/test_public_api.py) 是这条承诺的可执行守卫**——
  破坏其中任何一条都会让测试变红。承诺范围表与 Stable/Internal 分级见
  [架构总览](architecture/overview.md)的兼容性承诺一节，守卫本身见
  [测试体系](testing/test-suite.md)。
- **done 顺序**：checkpoint 成功后才发 `session.checkpointed`，最后才发 `turn.completed`
<!-- openwiki: broken internal link [architecture/conversation-orchestration.md] file "architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  ——生成完成 ≠ 会话已保存。详见[会话编排层](architecture/conversation-orchestration.md)。
- **strict 终态契约（首个终态生效）**：`iter_session_events(strict=True)` 是默认口径，
  第一个终态事件即定案；失败 / 取消 / 缺失终态都会抛异常且不进入 checkpoint。
<!-- openwiki: broken internal link [concepts/event-protocol.md] file "concepts/event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  详见[统一事件协议](concepts/event-protocol.md)与
<!-- openwiki: broken internal link [architecture/conversation-orchestration.md] file "architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  [会话编排层](architecture/conversation-orchestration.md)。

## 任务路由表：想改什么，先读哪页

| 你的任务意图 | 先读 |
|---|---|
| 理解整体分层、模块地图、为什么零核心依赖、惰性加载、注册表与版本史 | [架构总览](architecture/overview.md) |
| **改公共 API 之前**，先看 1.0 兼容性承诺范围与 Stable/Internal 分级 | [架构总览](architecture/overview.md)（守卫：[测试体系](testing/test-suite.md)） |
| 改**契约**（`AgentRuntime` / `AgentSession`）、`resolve_backend` 解析顺序、`TaskAgentScope` 生命周期 | [架构总览](architecture/overview.md) |
<!-- openwiki: broken internal link [workflows/conversation-turn.md] file "workflows/conversation-turn.md" does not exist. Fix the href or restore the target, then delete this comment. -->
<!-- openwiki: broken internal link [architecture/conversation-orchestration.md] file "architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 改**对话轮次行为**（事件流、checkpoint、done 顺序、终态记账） | [ConversationRunner 轮次编排](workflows/conversation-turn.md) + [会话编排层](architecture/conversation-orchestration.md) |
<!-- openwiki: broken internal link [architecture/conversation-orchestration.md] file "architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 改**池调度 / 重建**（容量 LRU、`config_fp` 重建、崩溃判 stale、空闲回收、`stats()` 口径）或 **`TurnJournal`**（回放、序号缺口、`reset_required`） | [会话编排层](architecture/conversation-orchestration.md) |
<!-- openwiki: broken internal link [architecture/conversation-orchestration.md] file "architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 改**单步执行内核**（`StepRunner` / `StepRequest` / `StepOutcome`） | [会话编排层](architecture/conversation-orchestration.md) |
<!-- openwiki: broken internal link [concepts/context-handoff.md] file "concepts/context-handoff.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 排查**会话恢复 / checkpoint 交接**（`resume_detailed` 判定、快慢路径、state_missing、home 交接、`append_turn` / `TaskContext` / `ResumeResult`） | [上下文交接](concepts/context-handoff.md) |
| 改**配置 / 指纹 / effort 映射 / 环境变量** | [架构总览](architecture/overview.md) 的模块职责地图（`config.py` 指纹口径、`effort.py` 档位映射） |
| 改**MCP 凭据承载**（服务项 `auth` 字典、header/query/env 承载、`placement_supported` 支持矩阵、跳过并告警的失败语义） | [技能收敛与 MCP 清单注入](integrations/skills-and-mcp.md) |
<!-- openwiki: broken internal link [concepts/event-protocol.md] file "concepts/event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| 排查**事件 / 终态 / 错误分类**（`AgentEvent`、序号与 wire 格式、`text.replace`、`classify_error`） | [统一事件协议](concepts/event-protocol.md) |
| **接第三方基座**：从零写一个适配器（成员清单、注册、契约自验） | [架构总览](architecture/overview.md) 的注册表章节 + [测试体系](testing/test-suite.md) 的 `BackendContract`；示例：[examples/custom_backend.py](../examples/custom_backend.py)、[examples/custom_backend_session.py](../examples/custom_backend_session.py) |
| 改 codex 适配链路（接入点配置注入、协议映射、沙盒覆盖、MCP 与技能收敛） | [codex 基座集成](integrations/codex-backend.md) |
| 改 dsh 适配（同步 SDK 异步桥接、运行时池与启动锁、cancel 降级、问答能力） | [dsh 基座集成](integrations/dsh-backend.md) |
<!-- openwiki: broken internal link [workflows/dsh-stream-bridge.md] file "workflows/dsh-stream-bridge.md" does not exist. Fix the href or restore the target, then delete this comment. -->
| **dsh 真流式输出（stream bridge）**——`text-delta` 帧桥接、正文去重/最终对账、降级回退、`GEN_DSH_STREAM_*` 开关 | [DSH 流式桥接](workflows/dsh-stream-bridge.md) + [dsh 基座集成](integrations/dsh-backend.md) |
| **跑测试**、看套件布局、故障矩阵、API 稳定性守卫、给新基座写契约测试 | [测试体系](testing/test-suite.md) |

## 建议阅读顺序

1. 本页（定位与路由）
2. [架构总览](architecture/overview.md)——分层结构、全局约束、注册表与兼容性承诺
<!-- openwiki: broken internal link [concepts/event-protocol.md] file "concepts/event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
3. [统一事件协议](concepts/event-protocol.md)——对外稳定接口的核心支柱
<!-- openwiki: broken internal link [architecture/conversation-orchestration.md] file "architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
4. [会话编排层](architecture/conversation-orchestration.md) +
<!-- openwiki: broken internal link [workflows/conversation-turn.md] file "workflows/conversation-turn.md" does not exist. Fix the href or restore the target, then delete this comment. -->
   [ConversationRunner 轮次编排](workflows/conversation-turn.md)——一轮对话的完整过程
5. 按任务进入上方路由表对应的 concepts / workflows / integrations / testing 页面

## 分组索引

- [Wiki 首页](index.md)
- [架构分组](architecture/index.md)
- [概念分组](concepts/index.md)
- [集成分组](integrations/index.md)
- [测试分组](testing/index.md)
- [工作流分组](workflows/index.md)
