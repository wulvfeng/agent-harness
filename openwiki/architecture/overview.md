---
type: architecture-overview
title: 架构总览：分层 Harness 抽象与模块地图
description: agent-harness 包的分层结构（调用方 → 契约/注册表/生命周期核心层 → 编排层 → 基座适配层 → SDK 子进程）、零核心依赖与惰性 SDK 加载规则、stream()/stream_events() 双轨设计，以及源模块到职责的地图。
tags: [architecture, layering, lazy-import, dependencies, module-map]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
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

当前包版本为 **1.0.1**（`pyproject.toml` 的 `version`）。`CHANGELOG.md` 的版本线
解释了各子系统为什么存在，读源码前先看这条线：

| 版本 | 引入的子系统 | 动机（README/CHANGELOG 口径） |
| --- | --- | --- |
| 0.1.0 | contracts / registry / scope / capabilities / 两家适配器 | 从平台 `core/agent` 抽出独立库，行为逐字等价 |
| 0.2.0 | `session_state` / `session_store` / `session` | 会话状态抽象：统一会话身份，恢复编排收进包内 |
| 0.3.0 | `events`（统一事件协议 v1）+ 两家 `stream_events()` | 业务不再分辨 codex item / dsh tool / 两种 usage |
| 0.4.0 | `iter_session_events()` 会话级统一入口、`config_fingerprint`、`errors` 归一 | 业务链路整体迁到统一事件，SDK 差异收回包内 |
| 0.5.0 | `pool.RuntimePool` | 按 `(owner, session key)` 池化：同会话串行、不同会话并行，隔离进程级技能状态 |
| 0.6.0/0.7.0 | `handoff`（滚动摘要 + `TaskContext`）/ `conversation.ConversationRunner` | 跨基座/换模型/home 丢失后的上下文交接；对话轮次编排本地与容器共用一份实现 |
| 0.8.x | `journal.TurnJournal` / `steps.StepRunner` / 终态与指标修复 | 执行可靠性：事件回放、单步内核、终态唯一、异常分类、指标守恒 |
| 0.9.0 | `terminal.TerminalPolicy` / `TerminalStream` | 终态策略唯一真相源（此前分散在 events/conversation/steps 三处）：首个终态生效、异常与终态一致、缺失终态、限时 drain、显式关闭；同时修复 StepRunner 把失败执行当成功返回的缺陷 |
| 0.9.1 | `agent_harness.testing.BackendContract` | 第三方后端契约测试工具（实现 `create_backend()` 即可自验事件协议/终态/资源关闭）+ README 公共 API 稳定性（Stable/Internal）分级声明；`TerminalStream` 对消费方主动提前退出改为只关闭、不判契约违反 |
| 1.0.0/1.0.1 | 公共 API 兼容性承诺 + `tests/test_public_api.py` 守卫 | 首个稳定版：同一主版本内不破坏签名与已文档化语义，Stable 导出、异常层级、序号规则、终态语义由 20 项测试钉死；1.0.1 修复终态关闭缺陷（外部取消时漏掉显式关闭、`GeneratorExit` 期间再抛新异常、契约测试遇阻塞后端挂死） |

**已知限制（1.0 范围外，改动/发布前须知）**：真实 Codex / DSH 双基座的长时间运行
与并发压测**尚未执行**，当前正确性建立在 300 项单测 / 故障矩阵 / 契约自测之上
（第三方后端可用 `agent_harness.testing.BackendContract` 自验）；平台侧尚未同步
1.0.0 wheel，执行器镜像需**手动重建**。

1.0 起公共 API 纳入兼容性承诺：同一主版本内不破坏签名与已文档化的行为语义，
确需变更走「新增 + 弃用期」，不直接删除（README「公共 API 稳定性（1.0 起）」）。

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
  `openai-codex==0.172.0` / `openai-codex-cli-bin==0.172.0`（另带
  `pydantic==2.13.5`），`dsh` extra 钉住 `deepseek-harness-sdk==0.2.2rc2` /
  `deepseek-harness-runtime-bin==0.2.2rc2`（同样带 `pydantic==2.13.5`）；
  `[all]` extra 把两家 SDK 与 pydantic 一并列出。README 明示钉版本的原因是
  「适配器与 SDK 版本强耦合」；README「已知限制」进一步点出适配器依赖 SDK 内部
  结构（如 `_sync._approval_handler`），版本漂移会静默失效。pyproject 注释说明
  dsh 的运行时二进制必须与 SDK 同版本（SDK 会自行钉住），这里显式列出便于排查
  装错版本。
- **Python 版本锁 `>=3.12,<3.13`**（`requires-python`）。
- **公共 API 兼容性承诺（1.0.0 起）**：`AgentRuntime` / `AgentSession` /
  `AgentEvent` / `EventType` / `ConversationRunner` / `TurnRequest` / `StepRunner` /
  `StepOutcome` / `TurnJournal` / `RuntimePool` / `ExecutionPhase` /
  `TerminalPolicy` / `TerminalStream` / `testing.BackendContract` / 异常层级与
  `classify_error()` 返回值 / 事件序号规则 / 终态语义均为 **Stable**；同一主版本内
  不破坏签名与已文档化语义，确需变更走「新增 + 弃用期」。`tests/test_public_api.py`
  （20 项）把承诺变成可执行守卫。`backends/` 与 `codex/` 下的 SDK 适配为
  **Internal**，不保证跨 SDK 版本稳定。详见 README「公共 API 稳定性（1.0 起）」章节。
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
        TERMINAL["terminal.py TerminalPolicy / TerminalStream"]
    end

    subgraph CORE["核心层（仅 stdlib，零 SDK / 零 Django）"]
        SCOPE["scope.py TaskAgentScope"]
        REG["registry.py 基座注册表"]
        CONTRACTS["contracts.py AgentRuntime / AgentSession"]
        CAPS["capabilities.py 能力模型"]
        EVENTS["events.py 统一事件协议"]
        CONFIG["config.py / effort.py 配置"]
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
    RUNNER --> TERMINAL
    RUNNER --> JOURNAL
    RUNNER --> EVENTS
    RUNNER --> CONFIG
    STEP --> TERMINAL
    POOL --> SESSION
    SESSION --> SCOPE
    SESSION --> EVENTS
    SCOPE --> REG
    SCOPE --> CONTRACTS
    REG --> CONTRACTS
    REG --> CAPS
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
  详见[契约与注册表](contracts-and-registry.md)。
- [registry.py](../../src/agent_harness/registry.py)：基座注册表，替代硬编码 if/else。
  默认注册 codex / dsh 两家并附带能力声明；重复注册同名报错（防第三方包覆盖内置基座）；
  第三方基座通过 `register()` 加入、不改工厂代码。`capabilities()` 对未声明者返回全 False
  的保守默认而非 None。详见[契约与注册表](contracts-and-registry.md)。
- [scope.py](../../src/agent_harness/scope.py)：任务级生命周期。`TaskAgentScope` 按基座缓存
  实例（一个任务 = 每基座一个激活实例），每基座一把 `asyncio.Lock` 保证并发首次调用只起
  一个子进程；收到不同的显式 config 指纹时关旧重建（0.4.0）；`close()` 带
  `CLOSE_TIMEOUT=30.0` 超时且失败不向上抛（收尾路径）；`build_agent()` 走注册表构造未启动
  实例。`resolve_backend()` 的取值优先级：显式注入的 settings → Django settings →
  环境变量 `GEN_AGENT_BACKEND` → 默认 codex。
  详见[契约与注册表](contracts-and-registry.md)。
- [capabilities.py](../../src/agent_harness/capabilities.py)：统一能力模型
  （`HarnessCapabilities` / `SandboxLevel` / `StreamChunkSpec` 等），布尔能力保守默认
  False，差异「声明 + 执行报告」显式化。详见[能力模型](../concepts/capability-model.md)。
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
  轮次统一编排。模块 `__all__` 导出 `ConversationMetrics` / `ConversationRunner` /
  `DuplicateTurnError` / `ExecutionPhase` / `TurnRequest` 与摘要包裹常量
  `SUMMARY_PREFIX` / `SUMMARY_SUFFIX`。模块 docstring 明确列出关键保证：**结构化输入**（`prompt` 是用户
  原文、`history` 独立传入，不靠中文标记猜有无回放）、**done 顺序**（checkpoint
  成功后才发 `session.checkpointed`，最后才发 `turn.completed`）、**终态严格**
  （失败/取消/缺失终态都抛异常、不进 checkpoint）、**技能收敛**（每轮无条件
  `apply_skills` + 逐轮 `enforce_skill_selection`，失败只告警）、**上下文交接**
  （新建会话按「结构化任务上下文 → 历史回放/滚动摘要」顺序注入）、**可观测性**
  （`stats()` 汇总池与对话指标）。本地 Django 与容器执行器共用一份实现。
  详见[轮次编排](conversation-orchestration.md)与
  [ConversationRunner 轮次工作流](../workflows/conversation-turn.md)。
- [terminal.py](../../src/agent_harness/terminal.py)：终态策略**唯一真相源**
  （0.9.0）——`TerminalPolicy`（首个终态生效、异常与终态一致、缺失终态、限时
  drain、显式关闭上游）与即用封装 `TerminalStream`；`ConversationRunner` 与
  `StepRunner` 共用同一套实现，终结 0.8.x 三处各维护一部分规则、改一处漏一处的
  分散状态。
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
- 0.9.0 起，终态之上的规则（首个终态生效、异常与终态一致、缺失终态、显式关闭
  上游）收进 `terminal.py`，由 `ConversationRunner` / `StepRunner` 共用，避免
  events / conversation / steps 三处各维护一部分。详见[轮次编排](conversation-orchestration.md)。

## 惰性加载机制

「不装某家 SDK 也能 import 本包」靠的是把 SDK import 推迟到构造路径上：

1. `create_default_registry()` 不在模块顶层 import 适配器，而是把
   `from .backends.codex import build_codex_agent` / `from .backends.dsh import build_dsh_agent`
   包在工厂闭包 `_codex` / `_dsh` 里——只有 `registry.build()` 真正构造某家基座时才触发。
2. `backends/codex.py` 顶层 import `codex/` 引擎包，而 `codex/service.py` 顶层 import
   `openai_codex`；因此 SDK import 只沿「构造 codex 基座」这一条路径发生。适配器内部
   连 `openai_codex.Sandbox` 都放在函数里 import（`_full_access_sandbox()`）。dsh 侧同理：
   `backends/dsh.py` 的模块顶层不 import `deepseek_harness`，相关 import 全部发生在
   构造/校验函数内部。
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
| `terminal.py` | 事件 | 终态策略唯一真相源：`TerminalPolicy` / `TerminalStream`（首个终态生效、异常与终态一致、显式关闭），两个 Runner 共用 |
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
| `testing.py` | 测试工具 | `BackendContract`：第三方后端契约测试基类（0.9.1），实现 `create_backend()` 即可自验事件协议与终态行为 |
| `mcp.py` | 适配辅助 | 内置 MCP 清单 → codex `config_overrides` 的纯翻译层 |
| `backends/codex.py` | 适配层 | codex 基座适配：配置注入、协议映射、沙盒/技能/MCP 传递 |
| `backends/dsh.py` | 适配层 | dsh 基座适配：同步 SDK 异步桥接、运行时池、超时接管 |
| `codex/` | 执行引擎 | codex 执行引擎包：`CodexAgent` / `CodexSession` / `CodexConversationHub` |

## 已知限制（1.0 范围外，读源码与排障前先知道）

CHANGELOG 1.0.0 明确记录了两条尚未完成的事，理解当前保证的边界很重要：

- **真实双基座并发压测未执行**：真实 Codex / DSH 双基座的长时间运行与并发压测
  尚未做，1.0 的正确性建立在单测、故障矩阵与契约自测之上。第三方后端可用
  `agent_harness.testing.BackendContract` 自验；测试策略详见[测试策略](../testing/strategy.md)。
- **平台侧镜像需手动重建**：平台（`mydjangovue`）尚未同步 1.0.0 wheel，
  执行器镜像需手动重建后才能用上本版包。

此外，README 的「已知限制」还提示 Python 版本锁在 3.12 不是改一行配置就能放宽的
（需要实测各 SDK 兼容性）。