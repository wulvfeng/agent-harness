---
type: architecture-overview
title: 架构总览：分层 Harness 抽象与模块地图
description: agent-harness 包的分层结构（调用方 → 契约/注册表/能力模型核心层 → 编排层 → 基座适配层 → SDK 子进程）、零核心依赖与惰性 SDK 加载规则、stream()/stream_events() 双轨设计、版本线（1.3.0 口径）与源模块到职责的地图；契约、注册表、TaskAgentScope 生命周期与公共 API 兼容承诺由本页承接。
tags: [architecture, layering, lazy-import, dependencies, module-map]
sources:
  - id: openwiki-source-ca6cb4b1a14fd7969dfae3ec
    resource: repo://CHANGELOG.md
  - id: openwiki-source-05ccef8d4cf1698187f20464
    resource: repo://pyproject.toml
  - id: openwiki-source-23775c3de52f3ab95a13cb8b
    resource: repo://README.md
  - id: openwiki-source-730afcb9bc96c9407cbf00aa
    resource: repo://src/agent_harness/__init__.py
  - id: openwiki-source-a255bd6ba6812a1aa2440a24
    resource: repo://src/agent_harness/backends/codex.py
  - id: openwiki-source-ce4e26e4187bc69f58f2a290
    resource: repo://src/agent_harness/backends/dsh_stream_bridge.py
  - id: openwiki-source-2904bfc9c70da9bde8dd1b71
    resource: repo://src/agent_harness/backends/dsh_stream_state.py
  - id: openwiki-source-c0fd7a7089969408a2aaedfd
    resource: repo://src/agent_harness/backends/dsh.py
  - id: openwiki-source-cca242b8aba9140350a32e38
    resource: repo://src/agent_harness/backends/resources/dsh_stream_bridge.js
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
  - id: openwiki-source-d79fb00a32f972119eb9814f
    resource: repo://src/agent_harness/mcp.py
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
  - id: openwiki-source-9ba30a503c477985ae7351a4
    resource: repo://src/agent_harness/text_accumulator.py
  - id: openwiki-source-f65ca95c20c9a2ee4b472617
    resource: repo://tests/test_lazy_import.py
  - id: openwiki-source-277d08e594ed162fa4069881
    resource: repo://tests/test_mcp_carrier.py
  - id: openwiki-source-e57c0cc30106f6c130e549d1
    resource: repo://tests/test_public_api.py
generated: { by: "openwiki/0.10.0", at: "2026-12-16T16:17:32.625Z" }
verified:
  - by: openwiki/0.10.0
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

当前包版本为 **1.3.0**（`pyproject.toml` 的 `version`）。`CHANGELOG.md` 的版本线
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
| 1.1.0–1.1.4 | `user_input` 桥（`UserInputBridge` / `UserInputRouter` 与 `user.input.request` / `user.input.resolved` 事件）、孤儿事件泵可观测（`orphan_pump_stats()`） | 权限申请 / 提问统一走事件协议（`TurnRequest.allow_user_input` 默认 False，无人值守行为不变）；1.1.1–1.1.3 修复排队抢占审批、取消审批竞态，`UserInputRouter` 收编为 `SessionManager` 持有；1.1.4 把关闭超时的孤儿事件泵任务纳入 `orphan_pump_stats()` 与 `ConversationRunner.stats()["orphan_pump"]` 观测 |
| 1.1.5–1.1.7 | dsh 启动/关闭/取消竞态修复 | `Runtime.close()` 补齐退役槽位；启动改为受追踪的 `_spawn_harness` 任务持有 DSH_HOME 启动锁，等待者取消经 `abandoned` 事件不再拉子进程，启动完成后在池锁内复查 `_closed`/stale 并回收迟到实例，`close()` 以 `spawn_close_wait`（默认 1.0s）限时等待启动任务落地 |
| 1.1.8 | DSH 真流式桥接 + 基座 SDK 升级 | dsh 运行时瞬态帧 `agent/assistant-stream` 经 `--patch` 注入的桥接插件转成 `session.event` 通知，Python 侧映射为 `delta`（真 token 级流式），写盘失败降级整段输出；Codex SDK/CLI 升至 0.179.0、dsh SDK/运行时升至 0.3.0rc2 |
| 1.2.0 | DSH 流式桥接加固（P1–P3）+ 事件协议新增 `text.replace` | 插件/patch 改内容寻址不可变文件 + 按 `dsh_home` 进程内锁 + 原子替换重试（修 Windows 并发初始化静默降级）；同 step 重试先发 `text.replace(text="")` 清空旧尝试（不再 `HelHello` 重复）；`assistant/message` 作最终对账真相、按 `(turn, step, attemptId, index)` 去重；适配器拆分为 `dsh_stream_bridge.py` / `dsh_stream_state.py` / `resources/dsh_stream_bridge.js`，新增 `GEN_DSH_STREAM_MODE`（`auto`/`bridge`/`off`）与 `GEN_DSH_STREAM_COALESCE_MS`（默认 30ms） |
| 1.2.1 | 流式审查剩余项修复（P1–P3）+ `text_accumulator.TextAccumulator` | `DshStreamReconciler` 按 `(turn, step)` 维护独立状态（多 step 交错不互踩）、失效 attempt 迟到事件直接忽略；`GEN_DSH_STREAM_COALESCE_MS` 数字 0 正确关闭合并窗口（不再经 `_blank_to_none` 回落 30ms）；新增共享组件 `TextAccumulator`（按 `(turn, step)` 分段累计正文，`ConversationRunner` / `StepRunner` / Django 聊天视图三处共用），明确 `received_chars`（含重试撤回）与 `content_chars`（最终有效正文）字数口径 |
| 1.2.2 | DSH 流式收尾项（无标识流兼容策略 + 分段顺序） | 无 `turn/step` 的旧事件只作单段旧流兜底，兼容边界写清；无标识分段内部维护有序影子分段（已认领 step / 无标识完整消息），任一影子分段变化时向外发合并后的完整正文 `text_replace`，多个无标识 step 不再互相覆盖（`无标识 A/step1、无标识 B/step2(BC)` 得到 `ABC` 而非 `BC`）；反向孤立收尾——无标识完整消息到达时若恰好只有一个在流 step，视为该 step 收尾、不再多出无标识副本（防 `AA`）；连续无标识完整消息按消息身份判定：身份不同视为独立回复追加、身份相同视为同段修正、缺身份时按内容兼容判断；`TextAccumulator.replace("")` 与前后台聊天气泡同步改为移除空分段（后续同 key 增量重新起段）。新增 7 项回归用例，全量 406 tests OK |
| 1.2.3 | DSH 流式末轮审查收尾（消息身份优先级 + 反向认领幂等） | 无标识完整消息的判断改为**身份优先于内容**：双方都有身份且不同 → 独立回复追加（`msg-1 A` + `msg-2 A` 得到 `AA`），身份相同且内容相同 → 重复丢弃，身份相同内容不同 → 同段修正，缺少身份时才按内容做兼容判断；反向认领后重复完整消息不再重复正文——无标识完整消息被唯一在流 step 反向认领时同步记录消息身份与签名，迟到/重复的同一条消息按去重丢弃（不再出现 `AA`），同身份内容变化按原 `(turn, step)` 发 `text_replace` 修正、不同身份则作为独立回复追加；另记录一项 P3 已知兼容性限制（带标识与无标识分段交替时消费端可能得到 `ACB`，属旧流单键语义固有边界，正常 DSH 事件都带 `turn/step` 不受影响）。新增 4 项回归用例，全量 410 tests OK |
| 1.3.0 | MCP 凭据承载扩展（header / query / env） | `mcp_overrides` / `render_dsh_mcp_patch` 支持服务项可选 `auth={location,name,prefix,env_var,value_env}` 字典：`header` 承载下 codex 默认 `Authorization + Bearer ` 仍走 `bearer_token_env_var`、其他头名/前缀走 `env_http_headers`，DSH 写 `headers.<name>: !!js process.env.<value_env>`（不传 `auth` 时与旧版逐字一致）；`query` 承载下 DSH 用 `!!js` 表达式在运行时拼 `?<name>=<encodeURIComponent(token)>`（token 不进 patch 文件），codex 无此机制、跳过并告警；`env`（stdio）承载下 codex `env_vars` / DSH `env` 按配置的变量名引用。显式 `auth` 不合法、或承载位置与端点类型不匹配（远端配 env、stdio 配 header/query）时跳过该服务并告警，**绝不静默降级成无鉴权挂载**；新增 `placement_supported(backend, location)`（codex 支持 header/env、不支持 query；DSH 三者皆支持）与 `tests/test_mcp_carrier.py` 11 条单测 |

**已知限制（1.0 范围外，改动/发布前须知）**：真实 Codex / DSH 双基座的长时间运行
与并发压测**尚未执行**，当前正确性建立在单测 / 故障矩阵 / 契约自测之上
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
  `openai-codex==0.179.0` / `openai-codex-cli-bin==0.179.0`（另带
  `pydantic==2.13.5`），`dsh` extra 钉住 `deepseek-harness-sdk==0.3.0rc2` /
  `deepseek-harness-runtime-bin==0.3.0rc2`（同样带 `pydantic==2.13.5`）；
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
        DSH_BRIDGE["backends/dsh_stream_bridge.py 插件安装"]
        DSH_STATE["backends/dsh_stream_state.py 增量对账"]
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
    DSH_AD --> DSH_BRIDGE
    DSH_AD --> DSH_STATE
```

*图：分层与依赖方向——编排层（ConversationRunner/StepRunner 之上由 RuntimePool → SessionManager → TaskAgentScope 持有运行时，正文累计共用 `text_accumulator.TextAccumulator`）只依赖核心层；核心层只依赖 stdlib；只有适配层 import SDK；注册表经工厂闭包在 `build()` 真正构造某家基座时才惰性 import 适配器。`backends/dsh.py` 的流式实现拆出 `dsh_stream_bridge.py`（桥接插件安装/降级）与 `dsh_stream_state.py`（增量对账状态机）。*

### 核心层（仅 stdlib）

- [contracts.py](../../src/agent_harness/contracts.py)：对外稳定接口。`AgentRuntime` /
  `AgentSession` 两个 `runtime_checkable` Protocol（新别名 `HarnessRuntime` /
  `HarnessSession`），名字与语义和平台既有 `core.agent` 逐字一致，保证切换 re-export 时
  业务零改动；`AgentBackend` 枚举解析基座名，空值回落默认 codex。契约与注册表
  是本页承接的入口级内容，没有独立页面，机制细节在本页与
<!-- openwiki: broken internal link [conversation-orchestration.md] file "conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  [会话编排层](conversation-orchestration.md)、[快速上手](../quickstart.md) 中展开。
- [registry.py](../../src/agent_harness/registry.py)：基座注册表，替代硬编码 if/else。
  默认注册 codex / dsh 两家并附带能力声明；重复注册同名报错（防第三方包覆盖内置基座）；
  第三方基座通过 `register()` 加入、不改工厂代码。`capabilities()` 对未声明者返回全 False
  的保守默认而非 None。
- [scope.py](../../src/agent_harness/scope.py)：任务级生命周期。`TaskAgentScope` 按基座缓存
  实例（一个任务 = 每基座一个激活实例），每基座一把 `asyncio.Lock` 保证并发首次调用只起
  一个子进程；收到不同的显式 config 指纹时关旧重建（0.4.0）；`close()` 带
  `CLOSE_TIMEOUT=30.0` 超时且失败不向上抛（收尾路径）；`build_agent()` 走注册表构造未启动
  实例。`resolve_backend()` 的取值优先级：显式注入的 settings → Django settings →
  环境变量 `GEN_AGENT_BACKEND` → 默认 codex。
- [capabilities.py](../../src/agent_harness/capabilities.py)：统一能力模型
  （`HarnessCapabilities` / `SandboxLevel` / `StreamChunkSpec` 等），布尔能力保守默认
  False，差异「声明 + 执行报告」显式化；各基座的能力声明与沙盒口径见
  [Codex 基座](../integrations/codex-backend.md) 与 [DSH 基座](../integrations/dsh-backend.md)。
- [events.py](../../src/agent_harness/events.py) / [errors.py](../../src/agent_harness/errors.py)：
  统一事件协议 v1（`iter_agent_events` / `iter_session_events`，严格终态契约）与
  `HarnessError` 异常族 + `classify_error`。事件协议与轮次编排的机制详见
<!-- openwiki: broken internal link [conversation-orchestration.md] file "conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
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
<!-- openwiki: broken internal link [conversation-orchestration.md] file "conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  详见[轮次编排](conversation-orchestration.md)与
<!-- openwiki: broken internal link [../workflows/conversation-turn.md] file "../workflows/conversation-turn.md" does not exist. Fix the href or restore the target, then delete this comment. -->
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
  （0.147 起只有 `"responses"` 合法）、沙盒/技能/MCP overrides（MCP 部分经
  `mcp.py` 的 `mcp_overrides()` 翻译成 `-c` 覆盖项，1.3.0 起支持可选 `auth` 凭据承载）。
- [mcp.py](../../src/agent_harness/mcp.py)：内置 MCP 清单 → 基座配置的纯翻译层
  （零 Django 依赖，主机与容器执行器共用）。codex 侧 `mcp_overrides()` 生成
  `-c` 覆盖项，DSH 侧 `render_dsh_mcp_patch()` 渲染 `--patch` 的 `- insert:` YAML。
  1.3.0 起服务项支持可选 `auth` 字典（header / query / env 三种承载）：`_normalize_auth`
  校验并规范化（非法即返回 None，调用方跳过该服务并告警、绝不静默按无鉴权挂载），
  `_js_scalar` 把 JS 表达式写成 DSH patch 的 `!!js` 标量（单引号转义），
  `placement_supported(backend, location)` 声明各基座支持的承载位置
  （codex 支持 header/env、不支持 query；DSH 三者皆支持）。凭据边界不变：
  配置里只出现环境变量**名**，真实值由调用方经 `CodexConfig(env=...)` /
  `DeepSeekHarnessConfig(env=...)` 注入子进程，不落配置文件、不进 job 包、不进日志。
- [backends/dsh.py](../../src/agent_harness/backends/dsh.py)：把同步阻塞的
  deepseek-harness SDK 桥接到 async 契约，按 `(cwd, model, 技能根, 权限档)` 维护
  运行时池，自行接管超时与线程回收（SDK 的等待循环无超时、`to_thread` 阻塞调用
  不可取消）。1.1.6/1.1.7 起启动改为受追踪的 `_spawn_harness` 任务持有 DSH_HOME
  启动锁：等待者取消时经 `abandoned` 事件让排队中的启动不再拉子进程，启动完成
  后在池锁内复查 `_closed`/stale 并回收迟到实例；`close()` 以 `spawn_close_wait`
  （默认 1.0s）限时等待启动任务落地。
- [backends/dsh_stream_bridge.py](../../src/agent_harness/backends/dsh_stream_bridge.py)：
  DSH 流式桥接插件的安装与降级管理（1.2.0 从 `dsh.py` 拆分）——把
  `resources/dsh_stream_bridge.js` 经 `--patch` 注入 dsh 运行时，把瞬态
  `agent/assistant-stream` 帧转成 `session.event` 通知；写盘走内容寻址不可变
  文件 + 按 `dsh_home` 进程内锁 + 原子替换重试，失败一律降级为非流式。
- [backends/dsh_stream_state.py](../../src/agent_harness/backends/dsh_stream_state.py)：
  DSH 流式增量状态机（1.2.0 从 `dsh.py` 拆分）——`DshStreamReconciler` 按
  `(turn, step)` 维护独立状态，把桥接增量与 step 结束的 `assistant/message`
  对账成 `delta` / `text_replace` / `tool` 块（去重、重试清空、最终对账修正、
  失效 attempt 过滤）。
- [backends/resources/](../../src/agent_harness/backends/resources/)：随包分发的
  运行时资源——`dsh_stream_bridge.js` 是注入 dsh 的纯 ESM 桥接插件源码（无第三方
  依赖），由 `dsh_stream_bridge.py` 读取渲染进 `--patch`。
- [text_accumulator.py](../../src/agent_harness/text_accumulator.py)：按
  `(turn, step)` 分段累计正文的公共组件 `TextAccumulator`（1.2.1 新增，从包根
  导出）——`ConversationRunner` / `StepRunner` / Django 聊天视图三处共用，
  `text.delta` 追加、`text.replace` 整段替换，区分 `received_chars`（含重试
  撤回）与 `content_chars`（最终有效正文）字数口径。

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
- 1.2.0 起事件协议新增 `text.replace` 块类型（legacy `text_replace`，wire 类型
  `text.replace`，携带 `turn` / `step` / `reason`）：dsh 流式桥接用它表达「重试
  清空」与「与完整消息对账后的整段修正」，消费端（`TextAccumulator` / 工作流
  面板 / 聊天页）按 `(turn, step)` 分段替换而不影响其它 step 的正文。1.2.2 起
  `TextAccumulator.replace("")` 与前后台聊天气泡同步改为**移除空分段**（后续同 key
  增量重新起段），保证无标识分段被迁移/清空后拼接顺序仍正确；无标识旧流的兼容
  策略（影子分段合并、反向孤立收尾、消息身份优先判定）由
  `backends/dsh_stream_state.py` 的模块文档明确边界，详见
<!-- openwiki: broken internal link [../concepts/event-protocol.md] file "../concepts/event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  [事件协议](../concepts/event-protocol.md)。
- 基座经 `HarnessCapabilities.event_stream` 声明是否原生支持事件通道，能力协商替代
  按厂商 if。
- 双轨共享严格终态契约（0.6.2 起默认 `strict=True`）：只有 `turn.completed` 算成功，
  `turn.failed` / `turn.cancelled` / 缺失终态都会补发事件并抛 `HarnessError` 子类。
- 0.9.0 起，终态之上的规则（首个终态生效、异常与终态一致、缺失终态、显式关闭
  上游）收进 `terminal.py`，由 `ConversationRunner` / `StepRunner` 共用，避免
<!-- openwiki: broken internal link [conversation-orchestration.md] file "conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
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
| `text_accumulator.py` | 事件 | 按 `(turn, step)` 分段累计正文的公共组件 `TextAccumulator`（1.2.1），ConversationRunner / StepRunner / Django 聊天视图三处共用 |
| `user_input.py` | 事件 | 用户输入桥（1.1.0）：`UserInputBridge` / `UserInputRouter` 与 codex / dsh 审批问答负载归一化 |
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
| `mcp.py` | 适配辅助 | 内置 MCP 清单 → codex `config_overrides` / dsh `--patch` 的纯翻译层；1.3.0 起支持可选 `auth` 凭据承载（`_normalize_auth` 归一校验、`placement_supported` 承载位置矩阵、`_js_scalar` 生成 DSH `!!js` 标量），不合法即跳过并告警、绝不静默无鉴权挂载 |
| `backends/codex.py` | 适配层 | codex 基座适配：配置注入、协议映射、沙盒/技能/MCP 传递 |
| `backends/dsh.py` | 适配层 | dsh 基座适配：同步 SDK 异步桥接、按 `(cwd, model, 技能根, 权限档)` 池化运行时、超时接管、启动竞态处理 |
| `backends/dsh_stream_bridge.py` | 适配层 | DSH 流式桥接插件的安装与降级（1.2.0 拆分）：内容寻址不可变文件 + `--patch` 注入 + 失败降级非流式 |
| `backends/dsh_stream_state.py` | 适配层 | DSH 流式增量状态机（1.2.0 拆分）：`DshStreamReconciler` 按 `(turn, step)` 对账增量与完整消息为 `delta` / `text_replace` / `tool` 块 |
| `backends/resources/` | 适配层 | 随包分发的运行时资源：`dsh_stream_bridge.js` 桥接插件源码（纯 ESM，注入 dsh 运行时） |
| `codex/` | 执行引擎 | codex 执行引擎包：`CodexAgent` / `CodexSession` / `CodexConversationHub` |

## 已知限制（1.0 范围外，读源码与排障前先知道）

CHANGELOG 1.0.0 明确记录了两条尚未完成的事，理解当前保证的边界很重要：

- **真实双基座并发压测未执行**：真实 Codex / DSH 双基座的长时间运行与并发压测
  尚未做，1.0 的正确性建立在单测、故障矩阵与契约自测之上。第三方后端可用
  `agent_harness.testing.BackendContract` 自验（实现 `create_backend()` 即可）。
- **平台侧镜像需手动重建**：平台（`mydjangovue`）尚未同步 1.0.0 wheel，
  执行器镜像需手动重建后才能用上本版包。

此外，README 的「已知限制」还提示 Python 版本锁在 3.12 不是改一行配置就能放宽的
（需要实测各 SDK 兼容性）。
