---
type: testing-guide
title: 测试体系：套件布局、故障矩阵、API 守卫与契约自验
description: tests/ 套件的任务地图——权威跑法（python -m unittest discover -s tests -t . -v）与两个易错点、按「改动子系统 → 跑哪些测试」组织的套件布局、四组故障矩阵、公共 API 兼容性承诺的可执行守卫，以及给新基座写契约测试的 BackendContract 用法与不变量。
tags: [testing, unittest, backend-contract, public-api, fault-matrix, test-suite, agent-harness]
verified:
  - by: openwiki/0.10.0
    at: 2026-12-16T16:17:32.625Z
sources:
  - id: openwiki-source-ca6cb4b1a14fd7969dfae3ec
    resource: repo://CHANGELOG.md
  - id: openwiki-source-23775c3de52f3ab95a13cb8b
    resource: repo://README.md
  - id: openwiki-source-d79fb00a32f972119eb9814f
    resource: repo://src/agent_harness/mcp.py
  - id: openwiki-source-578cccd7b0c7b66dd1c2a3c3
    resource: repo://src/agent_harness/testing.py
  - id: openwiki-source-6e74af83798eaa995f0676d2
    resource: repo://tests/__init__.py
  - id: openwiki-source-87973655882d25fd8f1a07a8
    resource: repo://tests/fixtures/events_golden.json
  - id: openwiki-source-631fedd033aa8e75060835bd
    resource: repo://tests/test_conversation.py
  - id: openwiki-source-b3bba3e8acb11971ebad6d0f
    resource: repo://tests/test_dsh_stream_bridge.py
  - id: openwiki-source-8ae01425a4ed7de397d0fabf
    resource: repo://tests/test_events.py
  - id: openwiki-source-844b0c61648534bfab5dfe60
    resource: repo://tests/test_fault_matrix.py
  - id: openwiki-source-f65ca95c20c9a2ee4b472617
    resource: repo://tests/test_lazy_import.py
  - id: openwiki-source-277d08e594ed162fa4069881
    resource: repo://tests/test_mcp_carrier.py
  - id: openwiki-source-04bd42d13652df0726ce38dc
    resource: repo://tests/test_pool.py
  - id: openwiki-source-e57c0cc30106f6c130e549d1
    resource: repo://tests/test_public_api.py
  - id: openwiki-source-b4f3e9b16b0500a539ce6e06
    resource: repo://tests/test_testing_contract.py
  - id: openwiki-source-04fe3fbc9f2ccd0be850c11a
    resource: repo://tests/test_text_accumulator.py
  - id: openwiki-source-604258050ac626a2f402fe05
    resource: repo://tests/test_user_input.py
generated: { by: "openwiki/0.10.0", at: "2026-12-16T16:17:32.625Z" }
---

# 测试体系：套件布局、故障矩阵、API 守卫与契约自验

本页是 `tests/` 套件的**任务地图**：怎么跑、每个文件守什么、公共 API 稳定性承诺
如何被可执行地守卫、以及给新基座写契约测试时 `BackendContract` 的用法。
本页承接[快速上手](../quickstart.md)中悬空的测试路由。

## 权威跑法与两个易错点

```bash
python -m unittest discover -s tests -t . -v
```

**易错点一：`-t .` 不可省。**
[`tests/__init__.py`](../../tests/__init__.py) 在 import 时把项目的 `src/` 插到
`sys.path` 最前，这样**无需先 `pip install -e .`** 也能直接跑测试。但它只有作为包的
一部分被导入时才会执行——只有把顶层目录指定为项目根（`-t .`），`tests/__init__.py`
才会被跑；否则 `import agent_harness` 可能命中环境里**已安装的其它副本**，测试看起来
全绿、实际测错了对象。

```mermaid
flowchart TD
    A["python -m unittest discover -s tests -t ."] --> B["tests 作为包被导入"]
    B --> C["tests/__init__.py 把 src 插到 sys.path 最前"]
    C --> D["import agent_harness 命中本仓库 src 下的副本"]
```

*图：`-t .` 保证 `tests/__init__.py` 被执行，从而测的是本仓库源码而非环境副本。*

[`tests/test_lazy_import.py`](../../tests/test_lazy_import.py) 的
`TestPackageIdentity.test_imported_package_comes_from_this_project` 专门断言
import 到的 `agent_harness` 必须位于本仓库 `src/agent_harness` 下，守住这个坑。

**易错点二：套件不依赖任何 SDK。**
测试本身只用 dict / SimpleNamespace / 假运行时模拟基座，可在干净环境跑通——
这本身就是「核心层零依赖」的回归验证（另见[架构总览](../architecture/overview.md)）。
`test_lazy_import.py` 用独立子进程（`PYTHONPATH=src`，并清掉 `DJANGO_SETTINGS_MODULE`）
验证：import 本包不得拉入 `openai_codex` / `deepseek_harness` / `django`，且注册表、
能力查询、`resolve_backend` 在无 SDK 环境下必须可用。

**全量规模以 CHANGELOG 最新条目为准**（不写死在本文档里）：当前最新为 1.3.0 条目
（其未记录全量测试数，以实际运行 `discover` 为准）；1.2.3 记录「全量 410 tests OK」、
1.2.2 记录「406 tests OK」仅作历史参考。新增用例后应同步核对最新条目的数字。

## 套件地图：改动子系统 → 跑哪些测试

`tests/` 下共 28 个测试文件（另有 `fixtures/` 夹具目录）。按「你改了什么」路由：

| 改动的子系统 | 先跑 | 关键夹具 / 文件 |
|---|---|---|
| 统一事件协议（映射、终态、usage、wire） | `test_events.py` | `fixtures/events_golden.json` 黄金样本 |
| 轮次编排、终态语义、done 顺序、checkpoint | `test_conversation.py` + `test_fault_matrix.py` | `ScriptedChat` / `ScriptedManager` |
| 终态策略本身（`TerminalPolicy` / `TerminalStream`） | `test_terminal.py` | 可控上游流 `_Scripted` |
| 原生 / 旧版流的兼容性矩阵 | `test_matrix.py` | `NativeChat` / `LegacyChat` / `RaisingNativeChat` |
| 池（容量、LRU、`config_fp` 重建、崩溃判 stale） | `test_pool.py` | `FakeManager` |
| 用户输入桥（提问 / 权限申请）与孤儿泵 | `test_user_input.py` | `UserInputBridge` / `UserInputRouter` |
| dsh 流式桥接对账（增量 / 重试 / 最终对账） | `test_dsh_stream_bridge.py` | `DshStreamReconciler`、`install_stream_bridge` |
| MCP 清单翻译与凭据承载（auth header/query/env、placement_supported） | `test_mcp_carrier.py` | — |
| 正文分段累计（`TextAccumulator`） | `test_text_accumulator.py` | — |
| 公共 API 兼容承诺 | `test_public_api.py` | README 稳定性表的可执行化 |
| 惰性 import / 零依赖 / 包身份 | `test_lazy_import.py` | 子进程隔离 |
| 跨基座行为契约 | `test_contract.py` + `test_contracts.py` | `FakeBackend` / `FakeRuntime` |
| 契约测试工具自测 | `test_testing_contract.py` | 合规 / 违规假后端 |
| journal 有界留存与 `after_seq` 回放 | `test_journal.py` | — |
| `StepRunner` 单步执行 | `test_steps.py` | — |
| 上下文交接（`append_turn` / `TaskContext`） | `test_handoff.py` | — |
| 会话恢复编排（`SessionManager`） | `test_session_manager.py` | — |
| 会话状态 / 存储 / home 打包 | `test_session_state.py` / `test_session_store.py` / `test_session_home.py` | — |
| 注册表、任务作用域、能力模型 | `test_registry.py` / `test_scope.py` / `test_capabilities.py` | — |
| 0.4.0 历史能力回归（`iter_session_events`、技能收敛、指纹） | `test_v040.py` | — |

下面逐个子系统说明各文件实际覆盖的不变量。

## 事件协议：黄金样本与形状坑（test_events.py）

[`tests/test_events.py`](../../tests/test_events.py) 是统一事件协议 v1 的主守卫，
零 SDK 依赖（用 dict / SimpleNamespace 模拟 codex 的 `StreamChunk` + RootModel
ThreadItem 与 dsh 的 dict 块）：

- **黄金样本**：`TestGoldenFixtures` 读取
  [`tests/fixtures/events_golden.json`](../../tests/fixtures/events_golden.json)
  （`protocol_version` 必须等于 `EVENT_PROTOCOL_VERSION`，至少 4 个用例），逐条断言
  事件序列、从 1 起的连续序号、`data` 字段子集匹配；并且 wire 必须可 JSON 序列化、
  `from_wire` 往返无损、wire 里不得带 `raw` 字段。
- **codex 形状坑**：`TestCodexShapes` 用 `_FakeRootModel` 模拟 pydantic RootModel、
  `_OldModelNoKwargs` 模拟老版 pydantic（`model_dump` 不认 `warnings` 关键字时应回落
  再调一次）、嵌套 usage 对象（`last` / `total` / `model_context_window`）。
- **异常 / 取消语义**：`TestFailureAndCancel` 覆盖——上游抛错先发 `turn.failed`
  再原样上抛；`asyncio.CancelledError` 发 `turn.cancelled` 后上抛；`done` 带
  `failed` / `cancelled` 状态分别映射到对应终态并抛异常；**未知终态状态不能默认成功**
  （严格模式抛 `HarnessTurnFailedError` 且 `error_type` 保留原始状态）；流结束没有
  终态 = 中断失败（补发 `turn.failed` 并抛 `HarnessIncompleteTurnError`）；
  `strict=False` 保留旧的可观测行为。

<!-- openwiki: broken internal link [../concepts/event-protocol.md] file "../concepts/event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
协议本身的口径见[统一事件协议](../concepts/event-protocol.md)。

## 轮次编排与终态（test_conversation.py / test_fault_matrix.py）

[`tests/test_conversation.py`](../../tests/test_conversation.py) 用
`ScriptedChat` / `ScriptedManager` 脚本化会话与 `SessionManager`，覆盖
`ConversationRunner`：结构化提示词（任务上下文 / 历史 / prompt 的注入顺序）、
上下文交接、终态与指标；所有对外事件统一使用请求 `turn_id` 与从 1 连续的序号，
且断言 `session.checkpointed` 在 `turn.completed` 之前（done 顺序硬约束）。
文件末尾另有 `TaskContextTests` 覆盖 `render()` / `to_dict()` 往返、`merge` 非空优先、
规范化去重与异常输入不抛。编排全貌见
<!-- openwiki: broken internal link [../workflows/conversation-turn.md] file "../workflows/conversation-turn.md" does not exist. Fix the href or restore the target, then delete this comment. -->
[ConversationRunner 轮次编排](../workflows/conversation-turn.md)与
<!-- openwiki: broken internal link [../architecture/conversation-orchestration.md] file "../architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
[会话编排层](../architecture/conversation-orchestration.md)。

[`tests/test_fault_matrix.py`](../../tests/test_fault_matrix.py) 是**自动化故障矩阵**，
与单元测试互补，按评审列出的故障场景集中回归，分四组：

1. **运行时**：异常退出后恢复、空闲回收与新请求竞争、容量等待超时、重建过程取消
   （用 `_SlowCloseManager` 在换 config 指纹时制造取消窗口）。
2. **聊天通信**：原生流中途抛错补终态、连续取消幂等、完成后再取消无效、提前关闭、
   终态后阻塞、双终态、迟到事件等（`_FlakyChat` 等十余种假会话）。
3. **数据一致性**：两个增量读者序号连续且不重叠、终态后迟到操作不降级、
   journal 并发读写、截断后要求重置。
4. **工作流**：步骤中途取消关闭上游、超时参数透传、中途切换基座、
   失败后用新线程 / 新会话重试。

终态规则本身由 `TerminalPolicy` 统一保证（`test_terminal.py` 直接测策略：首个终态
生效、一致异常、缺失终态、显式关闭）；`test_matrix.py` 则把「原生 `stream_events` /
旧版 `stream` 归一化 × 终态状态」的兼容性矩阵固化为新增后端 / SDK 升级最容易踩的
公共契约。

## 池（test_pool.py）

[`tests/test_pool.py`](../../tests/test_pool.py) 覆盖 `RuntimePool` 多会话并发池语义：
同会话串行、不同会话并行（用 Event 编排三个协程验证顺序）；`close_all` 后池关闭、
释放路径不崩、再取租约抛 `HarnessError`；**工厂失败不泄漏容量**（构建失败时已淘汰的
空闲槽位被关闭、`stats()` 归零）；`config_fp` 重建失败同样清理条目不留 busy 槽位。
另有模拟 codex 子进程断流（`TransportClosedError`）判 stale 的用例。
<!-- openwiki: broken internal link [../workflows/pool-scheduling.md] file "../workflows/pool-scheduling.md" does not exist. Fix the href or restore the target, then delete this comment. -->
池调度细节见[RuntimePool 池调度](../workflows/pool-scheduling.md)。

## 用户输入桥与孤儿泵（test_user_input.py）

[`tests/test_user_input.py`](../../tests/test_user_input.py) 是套件中最大的文件，
覆盖用户输入桥（1.1.0）全链路：

- **payload 归一化**：`codex_approval_payload` / `codex_decision` /
  `codex_question_payload` / `dsh_approval_payload` 等辅助函数的双向转换
  （`approved=True + answer=session` → `acceptForSession`，`None` → `cancel` 等）。
- **ConversationRunner 集成**：`user_input_handler` 触发 `USER_INPUT_REQUEST` 事件后
  流被阻塞，`answer_user_input` 归属校验（owner 不符 / 未知请求 → 拒绝）、
  `USER_INPUT_RESOLVED` 与决策下发、序号连续、轮次结束后再回答返回 False、
  等待中取消中止桥。
- **dsh 审批泵**：审批请求绑定**启动期**处理器（旧进程请求不落到新桥）、
  多轮审批、spawn 生命周期（`DshSpawnLifecycleTests`）。
- **会话输入语义**：`resume_detailed` 的 `user_input_handler` 三态——未指定 = 保持、
  显式 `None` = 关闭、Handler = 启用 / 更新。
- **孤儿泵收尾**：`PumpCloseTests` 验证 `_TurnEventPump.aclose()` 在流吞掉取消时
  仍然有界（`close_timeout`，不能拖住关闭），以及 `orphan_pump_stats()` 的计数 /
  明细 / 回收指标（`orphan_tasks_total` / `pump_close_timeouts` / `items` 等）。

## dsh 流式桥接对账（test_dsh_stream_bridge.py）

[`tests/test_dsh_stream_bridge.py`](../../tests/test_dsh_stream_bridge.py) 覆盖
dsh 实时文本增量桥接的 P1/P2/P3 回归：

- **对账语义**（`ReconcilerTests`）：重试换 `attemptId` 先发 `text_replace("")`
  清旧尝试正文；最终 `assistant/message` 与已流式文本不一致时按
  `reason="reconcile"` 整段修正；按 `(turn, step, attemptId, index)` 去重、
  丢弃迟到增量；不同 step 状态隔离不互踩；**无标识旧流兼容策略**——身份优先于内容
  判断（不同消息 ID 相同正文视为独立回复、输出 `AA`；相同身份内容变化按原
  `(turn, step)` 修正），无标识分段内部维护有序影子分段，任一变化发合并后的完整正文；
  **反向认领幂等**（1.2.3 新增回归）——无标识完整消息被唯一在流 step 反向认领后，
  同步记录已消费消息的身份与签名，迟到的重复消息按身份 + 签名去重丢弃（不再输出
  `AA`），同身份内容变化按原 `(turn, step)` 发 `text_replace` 修正，不同身份则作为
  独立回复追加。
- **桥安装**（`BridgeInstallTests`）：`install_stream_bridge` 写内容寻址不可变文件
  （文件名带 12 位内容哈希）、`GEN_DSH_STREAM_COALESCE_MS` 解析（数字 `0` 正确关闭
  合并窗口、非法值回落 30ms）、`normalize_stream_mode` 归一化。
- **运行时集成**（`RuntimeBridgeModeTests`）：`stream_mode="off"` 跳过桥安装且
  **不创建** patches 目录（断言 `_stream_bridge_patch_path()` 返回 None、
  `_stream_bridge_installed` 为 False、`patches/` 不存在）；spawn 时 patch 进入
  harness config。
- **事件映射**（`EventProtocolTests`）：`_events_for_chunk` 对 `delta` /
  `text_replace`（含 `reason` 透传）的映射，`merge_delta_chunks` 尊重 step 边界。

## MCP 清单翻译与凭据承载（test_mcp_carrier.py）

[`tests/test_mcp_carrier.py`](../../tests/test_mcp_carrier.py)（v1.3.0 新增，11 条
单测）直接测 `src/agent_harness/mcp.py` 的 MCP 清单翻译与凭据承载扩展：

- **`placement_supported` 矩阵**：codex 支持 header / env、不支持 query；dsh 三者皆
  支持，未知承载位置返回 False。
- **旧行为逐字不变**：不传 `auth` 时，codex 仍输出 `bearer_token_env_var`、dsh 仍
  输出 `Authorization: !!js process.env.DSH_MCP_AUTH_<NAME>`。
- **codex header 分流**：默认 `Authorization` + `Bearer ` 前缀走
  `bearer_token_env_var`；其他头名 / 空前缀走 `env_http_headers`（不再出现
  `bearer_token_env_var`）。codex 无 query 机制，`location="query"` 时整个服务被跳过
  （返回空）。
- **dsh query**：用 `!!js` 表达式在运行时拼 `?<name>=<encodeURIComponent(token)>`，
  **token 不进 patch 文件**。
- **stdio env**：codex 写 `env_vars`、dsh 写 `env` 段，按配置的变量名引用。
- **fail-closed**：显式 `auth` 不完整 / 不合法（如缺 `value_env`）、或承载位置与端点
  类型不匹配（远端配 env、stdio 配 header）时**跳过该服务**（codex 返回空元组、
  dsh 返回空串），绝不静默降级成无鉴权挂载。

承载语义的完整口径见[技能与 MCP](../integrations/skills-and-mcp.md)。

## 正文分段累计（test_text_accumulator.py）

[`tests/test_text_accumulator.py`](../../tests/test_text_accumulator.py) 覆盖公共
分段累计组件 `TextAccumulator`：按 `(turn, step)` 分段累计增量与替换；
`text_replace` 空串**移除分段**（重试清空 / 迁移释放后同键增量重新起段，且作用于
不存在分段是空操作）；`apply()` 同时接受 `AgentEvent`、wire dict 与 legacy dict
（`apply` 返回是否消费）；字数口径区分 `received_chars`（实际接收增量，含重试撤回）
与 `content_chars`（最终有效正文）。

## 公共 API 兼容承诺守卫（test_public_api.py）

[`tests/test_public_api.py`](../../tests/test_public_api.py) 把 README「公共 API
稳定性（1.0 起）」表格从文档变成**可执行断言**——破坏其中任何一条都会让测试变红：

- **Stable 导出**：14 个承诺导出（`AgentRuntime` / `AgentEvent` /
  `ConversationRunner` / `TurnJournal` / `RuntimePool` / `TerminalPolicy` 等）必须
  存在且列入 `__all__`。
- **异常层级与 kind**：8 个异常类的 `kind` 取值不得漂移，全部继承 `HarnessError`，
  基类继承 `RuntimeError`（历史兼容点）；`classify_error()` 返回值必须在承诺集合内。
- **事件协议**：`to_wire` / `from_wire` 往返无损、事件类型 wire 值逐个固定
  （改名即破坏性变更）、`EVENT_PROTOCOL_VERSION == 1`。
- **终态语义**：`ExecutionPhase` 枚举值固定、三个终态类型固定、`TerminalPolicy`
  首个终态生效、**失败终态永不解析为成功**。
- **journal 回放**：承诺字段集合固定，承诺之外只允许已文档化的内部字段
  （`owner` / `key`）；满快照不要求重置。
- **Runner 签名**：`ConversationRunner.stream()` 参数集合、公共方法可调用性、
  `StepOutcome` 字段存在性。

承诺范围（新增不算破坏、删除 / 改签名 / 改语义才算）详见
<!-- openwiki: broken internal link [../architecture/contracts-and-registry.md] file "../architecture/contracts-and-registry.md" does not exist. Fix the href or restore the target, then delete this comment. -->
[契约、注册表与任务作用域](../architecture/contracts-and-registry.md)。

## 惰性 import 守卫（test_lazy_import.py）

见上文「权威跑法」一节：`TestLazyImports` 三个子进程用例守零依赖与 SDK 惰性加载，
`TestPackageIdentity` 守「测试没有静默跑在别的副本上」。

## 契约测试：test_contract.py / test_contracts.py

- [`tests/test_contract.py`](../../tests/test_contract.py) 用 `FakeBackend` /
  `FakeRuntime` 固化**跨基座行为**（不调真实 SDK、不产生 Token 成本）：终态契约
  （仅 `turn.completed` 成功，`failed` / `cancelled` / 缺失终态必须抛异常）、
  换模型按真实默认能力（codex）触发新会话而非续接旧线程、跨基座切换保留业务上下文、
  checkpoint 保存调用方传入的技能根。
- [`tests/test_contracts.py`](../../tests/test_contracts.py) 守契约入口的解析行为：
  `AgentBackend.parse`（空值回落 codex、大小写 / 空白不敏感、未知值报错并列出支持项）、
  别名 `HarnessRuntime` / `HarnessSession` 与协议同一、`AgentRuntime` 协议
  runtime-checkable。

## BackendContract：给新基座写契约测试

[`src/agent_harness/testing.py`](../../src/agent_harness/testing.py) 提供
`BackendContract`（`unittest.IsolatedAsyncioTestCase` 子类）：把「接入自己的 Agent
SDK 要满足哪些行为」变成可执行断言。第三方基座作者只需继承并实现 `create_backend()`：

```python
from agent_harness.testing import BackendContract

class TestMyBackend(BackendContract):
    backend_name = "my-backend"

    def create_backend(self):
        return MyRuntime()

# python -m unittest test_my_backend.py
```

可覆盖的属性：`backend_name`（写入事件的 `backend` 字段）、`prompt`（要求后端能
正常完成一轮，契约只校验协议不校验模型输出）、`session_kwargs`、
`raw_stream_timeout`（**默认 30 秒**，分别限制启动 / 进入会话 / 流读取 / ask / 取消 /
清理各阶段——终态后阻塞的后端会让契约测试**快速失败**而不是挂死）、
`check_ask`（默认 False，会多一次真实调用）、`check_cancel`（默认 True）。

继承后自动校验的不变量：

- **运行时**：正常启动与关闭；会话是异步上下文管理器，`thread_id` 是 str。
- **事件协议**：每条事件是 `AgentEvent`、类型合法（`EventType`）、`sequence` 为正
  且**严格递增**、`data` 是 dict、事件流非空。
- **终态**：原始流**至多一个终态事件**；strict 契约下流结束要么产出终态、要么抛
  `HarnessError` 子类（不能静默无终态）；经 `TerminalStream` 消费时只交付首个终态
  及其之前的事件，首个终态之后不得再有事件。
- **资源**：消费方提前退出后，上游流必须被**显式**关闭（断言异步生成器
  `ag_frame` 为 None，不依赖 GC 时机）。
- **用量**：成功终态的 `usage` 必须能被 `normalize_usage` 解析成扁平正整数 dict；
  原始 usage 含已知 token 字段却解析不出任何字段即失败。
- **工具**：`tool.completed` / `tool.failed` 事件结构合法，`tool.failed` 的
  `data.ok` 必须是 False（无工具事件时自动 skip）。
- **取消**：`cancel()` 存在且调用不抛（取消后的续用语义各基座不同，不在此校验）。

```mermaid
sequenceDiagram
    participant CT as 契约用例
    participant BE as 被测基座
    CT->>BE: create_backend 后 start（受 raw_stream_timeout 限制）
    CT->>BE: session 进入异步上下文
    BE-->>CT: stream_events 产出 AgentEvent
    CT->>CT: 校验类型合法、序号递增、至多一个终态
    CT->>BE: 首个终态后停止消费并显式关闭上游
    CT->>BE: close 关闭基座（addAsyncCleanup 兜底）
```

*图：`BackendContract` 单个用例的生命周期——每个阶段都受 `raw_stream_timeout` 约束。*

契约工具自身的有效性由
[`tests/test_testing_contract.py`](../../tests/test_testing_contract.py) 自测：
合规假后端（`_CompliantSession` / `_CompliantRuntime`）应全绿；违规假后端
（多终态、序号倒退、usage 不可解析、缺 `cancel`、终态后阻塞 3600 秒）必须被对应用例
抓出，且终态后阻塞必须以超时原因**快速失败**（用例断言耗时 < 10 秒）。
注意该文件的约定：**契约子类一律在工厂函数里动态创建**
（`_make_contract`）——模块级的 `BackendContract` 子类会被 unittest 自动收集并直接跑
（此时 `create_backend` 未实现 → 全红）。第三方基座接入流程另见
<!-- openwiki: broken internal link [../integrations/third-party-backend.md] file "../integrations/third-party-backend.md" does not exist. Fix the href or restore the target, then delete this comment. -->
[第三方基座接入](../integrations/third-party-backend.md)。
