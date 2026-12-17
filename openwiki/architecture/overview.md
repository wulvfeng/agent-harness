---
type: architecture-overview
title: 架构总览：分层 Harness 抽象与模块地图
description: agent-harness 包的分层结构（调用方 → 契约/注册表/生命周期核心层 → 编排层 → 基座适配层 → SDK 子进程）、零核心依赖与惰性 SDK 加载规则、stream()/stream_events() 双轨设计，以及源模块到职责的地图。
tags: [architecture, layering, lazy-import, dependencies, module-map]
sources:
  - id: openwiki-source-ca6cb4b1a14fd7969dfae3ec
    resource: repo://CHANGELOG.md
  - id: openwiki-source-05ccef8d4cf1698187f20464
    resource: repo://pyproject.toml
  - id: openwiki-source-23775c3de52f3ab95a13cb8b
    resource: repo://README.md
  - id: openwiki-source-a255bd6ba6812a1aa2440a24
    resource: repo://src/agent_harness/backends/codex.py
  - id: openwiki-source-c0fd7a7089969408a2aaedfd
    resource: repo://src/agent_harness/backends/dsh.py
  - id: openwiki-source-711db65cdcfcb9a8deac5371
    resource: repo://src/agent_harness/codex/__init__.py
  - id: openwiki-source-a6fffa38aeed357d72644704
    resource: repo://src/agent_harness/codex/service.py
  - id: openwiki-source-a2c9eda5adea7140a038c2f4
    resource: repo://src/agent_harness/contracts.py
  - id: openwiki-source-90fd63893ad1e1beda9b0fa4
    resource: repo://src/agent_harness/conversation.py
  - id: openwiki-source-a69111bcdc3a199f30bc3cef
    resource: repo://src/agent_harness/errors.py
  - id: openwiki-source-771bca798630166790e4078d
    resource: repo://src/agent_harness/events.py
  - id: openwiki-source-43c961228ae312ef1ef715de
    resource: repo://src/agent_harness/pool.py
  - id: openwiki-source-e9dd9dbbfe900147a9176dea
    resource: repo://src/agent_harness/registry.py
  - id: openwiki-source-0e5e621a1905aaed77a7fdc6
    resource: repo://src/agent_harness/scope.py
  - id: openwiki-source-713a3c1614256d77398f1f66
    resource: repo://src/agent_harness/session.py
  - id: openwiki-source-43631466fcf0a29673d5d805
    resource: repo://src/agent_harness/steps.py
  - id: openwiki-source-e905527871d40f0e8ebdd80a
    resource: repo://src/agent_harness/terminal.py
  - id: openwiki-source-578cccd7b0c7b66dd1c2a3c3
    resource: repo://src/agent_harness/testing.py
  - id: openwiki-source-f65ca95c20c9a2ee4b472617
    resource: repo://tests/test_lazy_import.py
  - id: openwiki-source-e57c0cc30106f6c130e549d1
    resource: repo://tests/test_public_api.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
---

# 架构总览：分层 Harness 抽象与模块地图

`agent-harness` 是一个可插拔的 coding-agent 能力抽象层：对外暴露一套稳定接口（契约、
注册表、生命周期、能力模型），底层 SDK（openai-codex / deepseek-harness / 第三方）可替换。
各家 SDK 的会话、流式、沙盒、中断、问答接口都不一样，本包把差异吃在适配器里，
业务代码只认一套契约。

## 兼容契约：公共名字逐字保留，默认值不动

包顶层 `__init__.py` 的 docstring 明说这是本包的第一约束：公共名字
`AgentBackend` / `AgentRuntime` / `AgentSession` / `build_agent` / `resolve_backend` /
`TaskAgentScope` 与平台既有 `core.agent` **逐字一致**，平台把 `core/agent` 切成
re-export 后业务代码零改动。默认值同样逐字保留（最大兼容）：

- codex：`Sandbox.full_access` + `sandbox_mode=danger-full-access`（`backends/codex.py`
  的 `CODEX_SANDBOX_OVERRIDE`）；
- dsh：`permission_mode=danger-full-access`（`backends/dsh.py` 的
  `DEFAULT_PERMISSION_MODE`）；
- effort 默认 `low`（`effort.py` 的 `DEFAULT_EFFORT`）；
- 基座关闭超时 `CLOSE_TIMEOUT=30.0`（`scope.py`）。

`AgentRuntime` / `AgentSession` 另提供新别名 `HarnessRuntime` / `HarnessSession`，
语义与旧名完全相同，供新代码使用；`AgentBackend.parse()` 对空值回落默认 codex
（兼容老部署 `.env` 没有该变量的场景）。

## 版本史即模块地图

`CHANGELOG.md` 的版本线解释了各子系统为什么存在，读源码前先看这条线：

| 版本 | 引入的子系统 | 动机（README/CHANGELOG 口径） |
| --- | --- | --- |
| 0.1.0 | contracts / registry / scope / capabilities / 两家适配器 | 从平台 `core/agent` 抽出独立库，行为逐字等价 |
| 0.2.0 | `session_state` / `session_store` / `session` | 会话状态抽象：统一会话身份，恢复编排收进包内 |
| 0.3.0 | `events`（统一事件协议 v1）+ 两家 `stream_events()` | 业务不再分辨 codex item / dsh tool / 两种 usage |
| 0.4.0 | `iter_session_events()` 会话级统一入口、`config_fingerprint`、`errors` 归一 | 业务链路整体迁到统一事件，SDK 差异收回包内 |
| 0.5.0 | `pool.RuntimePool` | 按 `(owner, session key)` 池化：同会话串行、不同会话并行，隔离进程级技能状态 |
| 0.6.0/0.7.0 | `handoff`（滚动摘要 + `TaskContext`）/ `conversation.ConversationRunner` | 跨基座/换模型/home 丢失后的上下文交接；对话轮次编排本地与容器共用一份实现 |
| 0.8.x | `journal.TurnJournal` / `steps.StepRunner` / 终态与指标修复 | 执行可靠性：事件回放、单步内核、终态唯一、异常分类、指标守恒 |

## 全局约束（改动前必读）

这些是仓库级的硬约束，任何改动都不得破坏：

- **核心层零依赖（仅 stdlib）**：`pyproject.toml` 的 `dependencies = []`，契约、注册表、
  生命周期、能力模型等核心模块只依赖标准库，不依赖 Django、不依赖任何 SDK。
- **加新基座只改两处**：写一个适配器 + `registry.register()` 一行，不改注册表工厂、
  不改任何业务代码（README「加新基座只改两处」）。第三方基座通过 `register()` 加入，
  同名重复注册报错（防止第三方包悄悄覆盖内置基座），确需覆盖要显式 `replace=True`。
- **SDK import 必须惰性且只出现在适配器内**：核心模块与 `__init__.py` 顶层不得出现
  任何 SDK import；SDK import 只允许发生在后端工厂函数/适配层内部（见下节），
  由 `tests/test_lazy_import.py` 守护。
- **SDK 经 extras 安装且硬钉 `==` 版本**：`codex` extra 钉住
  `openai-codex==0.172.0` / `openai-codex-cli-bin==0.172.0`，`dsh` extra 钉住
  `deepseek-harness-sdk==0.2.2rc2` / `deepseek-harness-runtime-bin==0.2.2rc2`。
  原因是适配器依赖 SDK 内部结构（如 `_sync._approval_handler` 私有路径），版本漂移会
  静默失效；dsh 侧运行时二进制必须与 SDK 同版本，显式列出便于排查装错版本。
- **Python 版本锁 `>=3.12,<3.13`**（`requires-python`）。
- **未安装任何 SDK 时 `import agent_harness` 不报错**（惰性加载），由
  [tests/test_lazy_import.py](../../tests/test_lazy_import.py) 用独立子进程守护：
  import 本包不得拉入 `openai_codex` / `deepseek_harness` / `django`，且注册表
  （`names() == ("codex", "dsh")`）、能力查询、`resolve_backend()` 在无 SDK 环境下
  必须全部可用。测试还会移除 `DJANGO_SETTINGS_MODULE` 避免宿主环境干扰，并断言
  import 到的是本仓库的副本（防测试静默跑在环境里另装的包上）。

## 分层与依赖方向

包内分四层，依赖方向严格单向（上层只 import 下层，核心层永不反向依赖业务或 SDK）：

```mermaid
flowchart TD
    BIZ["调用方（Django 工作流 / 容器执行器 / 业务代码）"]

    subgraph ORCH["编排层（仅 stdlib，组合核心层能力）"]
        RUNNER["conversation.py ConversationRunner"]
        STEP["steps.py StepRunner"]
        POOL["pool.py RuntimePool"]
        SESSION["session.py SessionManager"]
        JOURNAL["journal.py TurnJournal"]
    end

    subgraph CORE["核心层（仅 stdlib，零 SDK / 零 Django）"]
        SCOPE["scope.py TaskAgentScope"]
        REG["registry.py 基座注册表"]
        CONTRACTS["contracts.py AgentRuntime / AgentSession"]
        CAPS["capabilities.py 能力模型"]
        EVENTS["events.py 统一事件协议"]
    end

    subgraph ADAPT["适配层（唯一 import SDK 的位置）"]
        CODEX_AD["backends/codex.py"]
        DSH_AD["backends/dsh.py"]
    end

    ENGINE["codex/ 执行引擎包（CodexAgent / CodexSession）"]
    SDK1["openai-codex SDK 子进程"]
    SDK2["deepseek-harness SDK 子进程"]

    BIZ --> RUNNER
    BIZ --> STEP
    RUNNER --> POOL
    POOL --> SESSION
    SESSION --> SCOPE
    SESSION --> JOURNAL
    SCOPE --> REG
    SCOPE --> CONTRACTS
    REG --> CONTRACTS
    REG --> CAPS
    SCOPE --> EVENTS
    REG -- "build 时惰性 import 工厂闭包" --> CODEX_AD
    REG -- "build 时惰性 import 工厂闭包" --> DSH_AD
    CODEX_AD --> ENGINE
    ENGINE --> SDK1
    CODEX_AD --> SDK1
    DSH_AD --> SDK2
```

*图：分层与依赖方向——编排层（ConversationRunner/StepRunner 之上由 RuntimePool → SessionManager → TaskAgentScope 持有运行时）只依赖核心层；核心层只依赖 stdlib；只有适配层 import SDK；注册表经工厂闭包在 `build()` 真正构造某家基座时才惰性 import 适配器。*

### 核心层（仅 stdlib）

- [contracts.py](../../src/agent_harness/contracts.py)：对外稳定接口。`AgentRuntime` /
  `AgentSession` 两个 `runtime_checkable` Protocol（新别名 `HarnessRuntime` /
  `HarnessSession`），名字与语义和平台既有 `core.agent` 逐字一致，保证切换 re-export 时
  业务零改动；`AgentBackend` 枚举解析基座名，空值回落默认 codex。
<!-- openwiki: broken internal link [contracts-and-registry.md] file "contracts-and-registry.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  详见[契约与注册表](contracts-and-registry.md)。
- [registry.py](../../src/agent_harness/registry.py)：基座注册表，替代硬编码 if/else。
  默认注册 codex / dsh 两家并附带能力声明；重复注册同名报错（防第三方包覆盖内置基座）；
  第三方基座通过 `register()` 加入、不改工厂代码。`capabilities()` 对未声明者返回全 False
<!-- openwiki: broken internal link [contracts-and-registry.md] file "contracts-and-registry.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  的保守默认而非 None。详见[契约与注册表](contracts-and-registry.md)。
- [scope.py](../../src/agent_harness/scope.py)：任务级生命周期。`TaskAgentScope` 按基座缓存
  实例（一个任务 = 每基座一个激活实例），每基座一把 `asyncio.Lock` 保证并发首次调用只起
  一个子进程；收到不同的显式 config 指纹时关旧重建（0.4.0）；`close()` 带
  `CLOSE_TIMEOUT=30.0` 超时且失败不向上抛（收尾路径）；`build_agent()` 走注册表构造未启动
  实例。`resolve_backend()` 的取值优先级：显式注入的 settings → Django settings →
  环境变量 `GEN_AGENT_BACKEND` → 默认 codex。
<!-- openwiki: broken internal link [contracts-and-registry.md] file "contracts-and-registry.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  详见[契约与注册表](contracts-and-registry.md)。
- [capabilities.py](../../src/agent_harness/capabilities.py)：统一能力模型
  （`HarnessCapabilities` / `SandboxLevel` / `StreamChunkSpec` 等），布尔能力保守默认
<!-- openwiki: broken internal link [../concepts/capabilities.md] file "../concepts/capabilities.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  False，差异「声明 + 执行报告」显式化。详见[能力模型](../concepts/capabilities.md)。
- [events.py](../../src/agent_harness/events.py) / [errors.py](../../src/agent_harness/errors.py)：
  统一事件协议 v1（`iter_agent_events` / `iter_session_events`，严格终态契约）与
  `HarnessError` 异常族 + `classify_error`。事件协议与轮次编排的机制详见
  [轮次编排](conversation-orchestration.md)。

### 编排层（仍仅 stdlib，负责组合核心层能力）

- [session.py](../../src/agent_harness/session.py) /
  [session_state.py](../../src/agent_harness/session_state.py) /
  [session_store.py](../../src/agent_harness/session_store.py)：会话恢复编排
  （`SessionManager` 快/慢路径、指纹校验、home 丢失检测）、可序列化的会话身份
  （`SessionState`）与三档存储（内存 / 文件 / Null）。
- [pool.py](../../src/agent_harness/pool.py)：多会话并发池 `RuntimePool`，池化粒度
  `(owner, session key)`，每会话一个独立 `SessionManager` → 独立基座进程；同会话串行、
  不同会话并行；容量上限 / 空闲回收 / 配置重建 / 异常重建。
- [conversation.py](../../src/agent_harness/conversation.py)：`ConversationRunner` 对话
  轮次统一编排（池租约 → `resume_detailed` → 上下文注入 → 技能 → 统一事件 →
  checkpoint → `session.checkpointed` → `turn.completed`），本地 Django 与容器执行器
  共用一份实现。详见[轮次编排](conversation-orchestration.md)。
- [journal.py](../../src/agent_harness/journal.py)：`TurnJournal` 有界内存轮次日志，
  供断线重连与事后排查（`after_seq` 增量回放、序号缺口/游标超前检测）。
- [steps.py](../../src/agent_harness/steps.py)：`StepRunner` 单轮（工作流步骤）执行内核，
  事件消费统一走 `iter_session_events()`；`run()` 面向持有 `TaskAgentScope` 的调用方，
  `run_chat()` 面向已建会话的容器执行器。
- [handoff.py](../../src/agent_harness/handoff.py)：跨基座/换模型/home 丢失后的上下文交接
  （`TaskContext`、`append_turn()` 滚动摘要）。

### 适配层（唯一 import SDK 的位置）

- [backends/codex.py](../../src/agent_harness/backends/codex.py)：把 `codex/` 执行引擎接到
  核心契约上，负责接入点配置注入（`config_overrides` / `env`）、协议 → `wire_api` 映射
  （0.147 起只有 `"responses"` 合法）、沙盒/技能/MCP overrides。
- [backends/dsh.py](../../src/agent_harness/backends/dsh.py)：把同步阻塞的
  deepseek-harness SDK 桥接到 async 契约，按 `(cwd, model)` 维护运行时池，自行接管
  超时与线程回收（SDK 的等待循环无超时、`to_thread` 阻塞调用不可取消）。

### codex/ 执行引擎包

[codex/](../../src/agent_harness/codex/) 是平台调用 openai-codex SDK 的公共基础设施层
（`service.py` 的 `CodexAgent` / `CodexSession` 与 `consumer.py` 的 `CodexConversationHub`），
零 Django、零业务耦合，只依赖 stdlib + openai_codex。

## stream() 与 stream_events() 双轨设计

统一事件协议（0.3.0）没有替换旧流，而是**同源双轨**：

- `CodexSession.stream()` 产出 `StreamChunk`（delta / tool / item / done），旧调用方
  零改动；`CodexSession.stream_events()` 复用同一套内部迭代（`_stream_iter`），只是把
  块归一成可 `to_wire()` 的 `AgentEvent`。
- `dsh` 适配器同样提供 `stream_events()`；只实现旧 `stream()` 的第三方适配器仍可用——
  会话级唯一入口 `iter_session_events(chat, prompt, ...)` 优先走原生 `stream_events()`，
  检测到没有该方法时自动用 `iter_agent_events()` 从旧 `stream()` 归一化，业务代码零改动。
- 基座经 `HarnessCapabilities.event_stream` 声明是否原生支持事件通道，能力协商替代
  按厂商 if。
- 双轨共享严格终态契约（0.6.2 起默认 `strict=True`）：只有 `turn.completed` 算成功，
  `turn.failed` / `turn.cancelled` / 缺失终态都会补发事件并抛 `HarnessError` 子类。

## 惰性加载机制

「不装某家 SDK 也能 import 本包」靠的是把 SDK import 推迟到构造路径上：

1. `create_default_registry()` 不在模块顶层 import 适配器，而是把
   `from .backends.codex import build_codex_agent` / `from .backends.dsh import build_dsh_agent`
   包在工厂闭包 `_codex` / `_dsh` 里——只有 `registry.build()` 真正构造某家基座时才触发。
2. `backends/codex.py` 顶层 import `codex/` 引擎包，而 `codex/service.py` 顶层 import
   `openai_codex`；因此 SDK import 只沿「构造 codex 基座」这一条路径发生。适配器内部
   连 `openai_codex.Sandbox` 都放在函数里 import（`_full_access_sandbox()`）。
3. `tests/test_lazy_import.py` 在独立子进程中验证：import 本包后 `sys.modules` 里不得出现
   SDK 模块与 django，且注册表/能力查询/`resolve_backend()` 在无 SDK 环境全绿。

这也解释了为什么 `resolve_backend()` 在无 Django 时按环境变量回落而不是报错：核心层
永远不假设 Django 或任何 SDK 存在。

## 模块职责地图

`src/agent_harness` 下各模块的一句话职责（导航用，详细机制见对应主题页）：

| 模块 | 所属子系统 | 一句话职责 |
| --- | --- | --- |
| `__init__.py` | 公共入口 | 聚合全部对外 API，兼容名字逐字导出 |
| `contracts.py` | 契约 | `AgentRuntime` / `AgentSession` Protocol 与 `AgentBackend` 枚举 |
| `registry.py` | 注册表 | `HarnessRegistry` / `HarnessSpec` / 默认注册 codex、dsh |
| `scope.py` | 生命周期 | `TaskAgentScope` / `build_agent` / `resolve_backend` / `CLOSE_TIMEOUT` |
| `capabilities.py` | 能力模型 | `HarnessCapabilities`、`SandboxLevel`、流式块契约 |
| `config.py` | 配置 | 接入点配置指纹（「配置变了要重建基座」的统一判定口径） |
| `effort.py` | 配置 | 思考档位通用语义到 codex / dsh 原生值的映射，默认 `low` |
| `events.py` | 事件 | 统一事件协议 v1：`AgentEvent` / `EventType` / 归一化迭代器 |
| `terminal.py` | 事件 | `TerminalStream`：流终态判定与排空兜底 |
| `errors.py` | 事件 | 统一错误基类 `HarnessError` 族与 `classify_error` 分类 |
| `text.py` | 事件 | 跨基座共用的纯文本工具（路径压缩、单行化、截断） |
| `session.py` | 会话 | 会话恢复编排：`SessionManager` 快/慢路径与 checkpoint |
| `session_state.py` | 会话 | 可序列化会话身份：`SessionState` / `SessionEvent` |
| `session_store.py` | 会话 | 会话存储三档默认：内存 / 文件 / Null |
| `session_home.py` | 会话 | 基座 home 的打包/检测工具（适配器专用，防 zip slip） |
| `handoff.py` | 会话 | 上下文交接：`TaskContext` 与 `append_turn()` 滚动摘要 |
| `pool.py` | 并发池 | 多会话并发池：`RuntimePool` / `SessionLease` |
| `conversation.py` | 编排 | 对话轮次统一编排：`ConversationRunner` / `TurnRequest` |
| `journal.py` | 编排 | 有界内存轮次日志：`TurnJournal`，供断线重连/回放 |
| `steps.py` | 编排 | 单步执行内核：`StepRunner` / `StepRequest` / `StepOutcome` |
| `skills.py` | 适配辅助 | 技能选择收敛 `enforce_skill_selection`（跨基座公共逻辑） |
| `mcp.py` | 适配辅助 | 内置 MCP 清单 → codex `config_overrides` 的纯翻译层 |
| `backends/codex.py` | 适配层 | codex 基座适配：配置注入、协议映射、沙盒/技能/MCP 传递 |
| `backends/dsh.py` | 适配层 | dsh 基座适配：同步 SDK 异步桥接、运行时池、超时接管 |
| `codex/` | 执行引擎 | codex 执行引擎包：`CodexAgent` / `CodexSession` / `CodexConversationHub` |
