---
type: concept
title: 统一事件协议 v1：AgentEvent、EventType 与错误分类
description: agent-harness 跨基座归一化事件协议 v1 的完整口径——AgentEvent 数据模型与 wire 序列化、iter_agent_events/iter_session_events 双入口、usage 规则、HarnessError 异常族与 classify_error；并说明 events 层「最后一个终态为准」与 Runner 侧 TerminalPolicy「首个终态生效」的分工，以及 1.0 起的事件协议稳定性承诺。
tags: [event-protocol, agent-event, event-type, wire-format, harness-error, classify-error, terminal-policy, usage, sequence, compatibility]
sources:
  - id: openwiki-source-23775c3de52f3ab95a13cb8b
    resource: repo://README.md
  - id: openwiki-source-730afcb9bc96c9407cbf00aa
    resource: repo://src/agent_harness/__init__.py
  - id: openwiki-source-c0fd7a7089969408a2aaedfd
    resource: repo://src/agent_harness/backends/dsh.py
  - id: openwiki-source-a6fffa38aeed357d72644704
    resource: repo://src/agent_harness/codex/service.py
  - id: openwiki-source-90fd63893ad1e1beda9b0fa4
    resource: repo://src/agent_harness/conversation.py
  - id: openwiki-source-a69111bcdc3a199f30bc3cef
    resource: repo://src/agent_harness/errors.py
  - id: openwiki-source-771bca798630166790e4078d
    resource: repo://src/agent_harness/events.py
  - id: openwiki-source-43631466fcf0a29673d5d805
    resource: repo://src/agent_harness/steps.py
  - id: openwiki-source-e905527871d40f0e8ebdd80a
    resource: repo://src/agent_harness/terminal.py
  - id: openwiki-source-8ae01425a4ed7de397d0fabf
    resource: repo://tests/test_events.py
  - id: openwiki-source-e57c0cc30106f6c130e549d1
    resource: repo://tests/test_public_api.py
  - id: openwiki-source-8f460e1eedbebdd045e3801b
    resource: repo://tests/test_terminal.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
---

# 统一事件协议 v1：AgentEvent、EventType 与错误分类

## 定位与设计要点

`src/agent_harness/events.py` 定义了 agent-harness 的**统一事件协议 v1**：codex 与
dsh 两套基座的流式执行块（`StreamChunk` / dict 块）被归一成同一套 `AgentEvent`
流，业务层只面对一种事件口径。协议模块是刻意的「纯 stdlib」实现——零 SDK、零
Django 依赖，`import agent_harness` 不会拉入任何重依赖。三条贯穿性设计原则：

- **新增不改旧**：既有 `stream()`（delta / tool / item / done 块）逐字保留，
  `stream_events()` 是并行的新通道；业务迁移可按消费者逐个切换、双轨运行。
- **可序列化、可回放**：`to_wire()` → dict 可直接推 SSE / 落库回放，`from_wire()`
  反向还原；每条事件自带 `protocol_version`，协议升级时消费方可分支。
- **`raw` 是逃生口**：保留归一化前的原始块，仅供进程内调试；`to_wire()` 默认不
  携带 `raw`，业务层不得依赖它，迁移完成后应整体删除对 raw 的读取。

## AgentEvent 数据模型与 wire 口径

`AgentEvent` 是冻结 dataclass，除 `raw` 外字段全部可 JSON 序列化：

| 字段 | 语义 |
|---|---|
| `type` | `EventType` 枚举，wire 上的 `type` 即其字符串值 |
| `session_id` / `turn_id` | 会话与轮次标识，写入每条事件 |
| `sequence` | 每轮从 1 递增，供 SSE 断线重连按序号续传 / 历史回放 |
| `timestamp` | 事件产生时刻（`time.time()`） |
| `backend` | 基座标识（`"codex"` / `"dsh"` / 第三方注册名） |
| `data` | 事件负载（各类型的口径见下文） |
| `raw` | 归一化前的原始块，默认不上 wire |
| `protocol_version` | 随每条事件下发，当前恒为 `EVENT_PROTOCOL_VERSION = 1` |

`to_wire()` 产出的 dict 固定包含 `v` / `type` / `session_id` / `turn_id` /
`sequence` / `timestamp` / `backend` / `data` 八个键；`from_wire()` 对非 dict 或
未知事件类型直接抛 `ValueError`。负载经 `_jsonable()` 兜底转换：Pydantic 对象走
`model_dump(mode="json")`、Enum 取 `.value`、bytes 按 UTF-8 解码，实在认不出的
对象退化为 `str(value)`——宁可丢结构，不可让推流炸掉。

## EventType 词表（v1）

`EventType` 是 `str` 枚举，**字符串值就是 wire 上的协议值**。v1 词表共 13 项
（`tests/test_events.py::test_event_type_vocabulary` 钉死全集合）：

| 事件 | 语义与 data 口径 |
|---|---|
| `turn.started` | 每轮流开始，先于任何块发出；data 恒为空 dict |
| `text.delta` | 文本增量，`data={"text": str}` |
| `reasoning.delta` | 思考增量（预留；legacy 流不伪造） |
| `tool.started` | 工具开始（预留；归一化层不伪造 started，未来由基座源头直接发） |
| `tool.completed` / `tool.failed` | 工具完成 / 失败，`data={"kind","name","summary","title","detail","ok", ...}` |
| `usage.updated` | 用量快照，`data={"usage": {...}}`，只含 > 0 的整数字段 |
| `user.input.request` / `user.input.resolved` | 需要用户回复 / 申请权限，及用户已回复 / 已决 |
| `turn.completed` | 本轮成功收尾，`data={"text","status","duration_ms","usage"}` |
| `turn.failed` | 本轮异常，`data={"error","error_type"}`（随后仍向上抛原异常） |
| `turn.cancelled` | 本轮被取消，`data={"reason"}`（随后仍抛取消类异常） |
| `session.checkpointed` | 会话状态已落盘（0.7.0 起由 ConversationRunner 在 checkpoint 成功后发出，先于最终 `turn.completed`——消费方据此区分「模型生成完」与「会话可归档」） |

工具事件的展示口径由归一化层统一生成：`summary` 是短素材（命令原文 / 「修改 N 个
文件」/ 工具名），`title` 是展示用一行（`运行命令 · …` / `修改文件 · …` /
`调用工具 · …`），`detail` 超过 `EVENT_DETAIL_MAX_CHARS = 4000` 字符时截断并注明
总长度。codex 的 `ThreadItem` 经 `_ITEM_KIND_ALIASES` 映射为
command / file / mcp / web / generic 五种 kind；agentMessage / reasoning / plan
等条目不展示，保持界面克制。

## usage 规则：信息流与计费口径分离

`normalize_usage()` 把两套基座的用量结构（codex 的嵌套
`ThreadTokenUsage(last/total)`、dsh 的 done 事件 usage 子对象或 `DshCallRecord`）
压成统一的扁平 dict，并且**只保留 > 0 的整数字段**——0 会被误读成「真的用了
0 token」，取不到字段直接省略；它必须先在原始对象上取 `last` / `total` 再往子
字段里取，先把对象压平会丢掉 `total_tokens`。

协议层的两条硬规则：

1. **`usage.updated` 只是信息流，不能作为计费 / 扣点依据**。权威用量取
   `turn.completed.data["usage"]`，且仅在成功落库之后扣点，避免按事件流重复扣。
2. done 块自身不带 usage 时（dsh），归一化层经可选的 `usage_provider` 回调从
   `last_record` 之类的记录对象补齐；provider 失败不拖垮收尾，只是没有
   `usage.updated`。

## 双入口：iter_agent_events 与 iter_session_events

- **`iter_agent_events(chunks, ...)`** 是底层归一化器：吃 codex / dsh 的
  `stream()` 异步迭代器，产出 `AgentEvent` 流。codex 与 dsh 两个内置会话的
  `stream_events()` 都复用它（dsh 传入 `usage_provider=lambda: self.last_record`），
  旧 `stream()` 逐字不变。关键参数：`backend`（基座标识）、`session_id` /
  `turn_id`、`usage_provider`、`start_sequence`（续传起点，默认 0 → 首条事件
  sequence=1）、`emit_turn_started`（默认补发 `turn.started`）、`strict`。
- **`iter_session_events(chat, prompt, ...)`** 是会话级入口，业务层唯一需要调用的
  流式接口：内置 codex / dsh 直接走 `chat.stream_events()`；只实现了旧 `stream()`
  （`StreamChunkSpec` 口径）的第三方适配器，由它自动剥掉调用方传入的
  `yield_items` 并以 `yield_items=True` 调 `chat.stream(...)` 交给
  `iter_agent_events` 归一化，业务代码零改动。`stream_kwargs`（`timeout` /
  `skills` / `effort`）与旧 `chat.stream(...)` 的同名关键字一致，透传给会话。

两条入口内部共用同一套终态词汇（`_TERMINAL_EVENTS`）与异常构造
（`_terminal_exception`），`ConversationRunner` 与 `StepRunner` 的取流都经
`iter_session_events`。

```mermaid
flowchart TD
    CS["CodexSession.stream()"] --> SE1["CodexSession.stream_events()"]
    DS["DshSession.stream()"] --> SE2["DshSession.stream_events()"]
    SE1 --> IAE["iter_agent_events 归一化"]
    SE2 --> IAE
    TP["第三方适配器（仅旧 stream）"] --> ISE["iter_session_events"]
    IAE --> ISE
    SE1 -->|"原生事件直通"| ISE
    SE2 -->|"原生事件直通"| ISE
    ISE --> CR["ConversationRunner（TerminalPolicy）"]
    ISE --> SR["StepRunner（TerminalStream）"]
```

事件流的两条消费路径：内置基座在 `stream_events()` 内即经 `iter_agent_events`
归一化，第三方适配器由 `iter_session_events` 兜底归一化，最终都交给 Runner 侧
的终态策略消费。

## strict 终态契约（events 层）：最后一个终态为准

`iter_agent_events` 与 `iter_session_events` 默认 `strict=True`，对**所有**基座
统一约定：

- 输入流自身抛错 → 先补发 `turn.failed`（或取消时 `turn.cancelled`）事件，再
  **原样上抛原异常**（不改写、不包装）；`iter_session_events` 透传原生流时若
  尚未见过终态，也会以续接的 sequence 补发一条 `turn.failed` 再上抛；
- done 块按 `status` 映射终态：`cancelled/canceled/interrupted` →
  `turn.cancelled`；`failed/error/timeout/parse_failed` → `turn.failed`；
  `TURN_SUCCESS_STATUSES`（`completed/success/succeeded`，空状态按 completed）
  → `turn.completed`；**未知状态一律按失败保底**（`error_type` 形如
  `unknown_status:xxx`），避免新 SDK 的 `incomplete/aborted/expired` 被静默当成成功；
- 流结束却没有任何终态事件 → 补发 `turn.failed`（`error_type` 为
  `HarnessIncompleteTurnError`）并抛 `HarnessIncompleteTurnError`——「没有终态」
  不等于成功，避免半截执行被当成成功落库；
- `turn.failed` → 事件先下发、迭代结束后抛 `HarnessTurnFailedError`；
  `turn.cancelled` → 先下发事件、结束后抛 `HarnessCancelledError`；
- 消费方提前 `break` / `aclose` → `finally` 里显式关闭上游迭代器，不依赖 GC 时机。

`strict=False` 仅用于观测 / 兼容旧行为（不抛终态异常），业务链路不应使用。

> **注意两层分工**：events 层的 strict 契约在出现多个终态事件时以**最后一个**
> 终态为准（终态变量被逐次覆盖）。它保证的是「失败 / 取消 / 缺失终态一定抛
> 异常」，但**不保证终态唯一**——底层先发 `turn.failed` 又补发
> `turn.completed` 时，events 层会安静地按 completed 收尾。「首个终态生效」由
> Runner 侧的 `TerminalPolicy` 统一保证，见下节。

## 与 TerminalPolicy（0.9.0）的分工

0.8.x 时终态规则分散在 `events.py`（最后一个终态）、`conversation.py`（首个
终态 + 异常恢复）、`steps.py`（结果提取）三处，产生过真实故障：StepRunner 把
「先 failed 后 completed」的失败执行当成功返回；ConversationRunner 抛出
`HarnessCancelledError` 而 Journal 记的是 `failed`。0.8.3 起逐步收敛、0.9.0 把
规则收进 `src/agent_harness/terminal.py`，成为 `ConversationRunner` 与
`StepRunner` 共用的**唯一终态真相源**：

1. **首个终态生效**：第一个 `turn.completed / failed / cancelled` 即定案，其后
   的事件一律拒收（`accept()` 返回 False）——不再外发、不再记账、不再污染结果。
2. **异常与终态一致**：终态后在 `drain_timeout` 宽限内把上游流走完取回原始
   异常；类型与已提交终态一致就原样抛出（保留 `TimeoutError` /
   `HarnessIncompleteTurnError` 等原始分类），冲突则抛「与终态一致的异常」并用
   异常链（`__cause__`）保留原始诊断信息。外部任务的 `asyncio.CancelledError`
   直接从 `resolve()` 抛出，不经过返回值。
3. **缺失终态**：流结束仍无终态 → `HarnessIncompleteTurnError`。
4. **显式关闭**：退出前显式 `aclose()` 上游流，不依赖 GC 时机。

简单消费方（StepRunner）用 `TerminalStream` 即用封装；需要自定义取数方式
（ConversationRunner 的可取消取数 `_TurnEventPump`）直接用 `TerminalPolicy`。
`TERMINAL_EVENT_TYPES` 与 `events._TERMINAL_EVENTS` 有防漂移测试钉死为同一集合。

| | events 层（strict） | Runner 层（TerminalPolicy） |
|---|---|---|
| 多终态时以谁为准 | 最后一个终态 | **首个终态生效**，其后拒收 |
| 是否保证终态唯一 | 否 | 是（对外语义） |
| 职责 | 归一化 + 「失败/取消/缺失必抛异常」的底线契约 | 首个终态定案、一致异常、限时 drain、显式关闭 |

1.0 的稳定性承诺同样按这个分工表述：**终态语义 = 首个终态生效**（Runner 层
保证），失败 / 取消一定抛异常，异常类型与已提交终态一致。

## HarnessError 异常族与 classify_error

`src/agent_harness/errors.py`（约 126 行）提供统一错误基类。`HarnessError` 继承
`RuntimeError`（兼容老代码 `except RuntimeError`），业务层只需要认它与
`classify_error`。既有异常名（`CodexServiceError` / `DshError` 等）全部保留并
继承本基类，老代码 `except CodexServiceError` / `except DshError` 行为不变。

各子类的 `kind` 即 `classify_error` 的返回类别：

| 异常类 | kind | 语义 |
|---|---|---|
| `HarnessError`（基类） | `harness` | 兜底 |
| `HarnessConfigError` | `config` | 配置非法（接入点 / provider / 协议 / 缺参数） |
| `HarnessNotStartedError` | `not_started` | 运行时 / 会话未启动（或已关闭） |
| `HarnessTimeoutError` | `timeout` | 调用超时（如池租约排队超时） |
| `HarnessCancelledError` | `cancelled` | 调用被取消 |
| `HarnessTurnFailedError` | `failed` | 本轮以失败终态收尾（收到 `turn.failed` 后才抛）；`error` / `error_type` 保留原事件里的错误信息 |
| `HarnessIncompleteTurnError` | `incomplete` | 事件流结束没收到任何终态事件，按中断处理 |
| `DuplicateTurnError` | `duplicate` | 同一轮次 ID 已存在（活跃中或已留存），拒绝重复执行 |

`classify_error(exc)` 把任意异常粗分为稳定类别，供重试 / 降级 / 告警分支使用：

- `HarnessError` 子类 → 各自的 `kind`（上表七种，基类兜底 `harness`）；
- `asyncio.CancelledError` → `cancelled`；内置 `TimeoutError` → `timeout`；
- 其余按类名关键字归类（`cancelled` / `timeout` / `not_started` / `config` /
  `parse`），都不匹配则 `fatal`。

因此**当前实现的返回值集合**（1.0 起纳入兼容性承诺）为十个值：
`cancelled`、`timeout`、`not_started`、`config`、`parse`、`harness`、`failed`、
`incomplete`、`duplicate`、`fatal`。`tests/test_public_api.py` 的
`CLASSIFY_VALUES` 断言返回值不得超出该集合。写重试分支时的两条提醒：
**取消类异常永远不要重试**；`config` / `not_started` / `duplicate` 三类重试
无意义（配置不变、未启动、轮次重复都不是瞬时故障）。

## 1.0 wire 稳定性承诺

自 1.0.0 起，事件协议按「新增不改旧」纳入兼容性承诺，并由
`tests/test_public_api.py` 变成可执行守卫——破坏其中任何一条都会让测试变红：

- **事件类型 wire 值固定**：`EventType` 每个成员的字符串值都是对外协议，改名即
  破坏性变更（`test_event_type_values_are_stable` 逐个钉死）。
- **协议版本钉死**：`EVENT_PROTOCOL_VERSION == 1`（`test_protocol_version_is_pinned`）；
  版本号随每条事件下发，消费方可据此分支。
- **`to_wire()` / `from_wire()` 往返无损**：`test_wire_round_trip_is_lossless`
  要求往返后 `type` / `session_id` / `turn_id` / `sequence` / `backend` / `data`
  全部一致；黄金样本测试还要求 `to_wire()` 结果可过 `json.dumps` 且默认不带
  `raw`。
- 承诺范围内的其余口径：`AgentEvent` / `EventType` 的字段名、事件序号规则（每轮
  从 1 连续递增）、异常层级与 `kind` 取值、`classify_error()` 返回值（十个值，
  见上）、终态语义（首个终态生效）均为 Stable。SDK 适配与 `_` 前缀私有实现是
  Internal，不保证跨版本稳定。

## 聚焦测试

- `tests/test_events.py`：黄金样本（`tests/fixtures/events_golden.json`，
  protocol_version 与事件序列逐条比对、wire 可 JSON 序列化且往返一致）；
  codex RootModel `ThreadItem` / 老版 pydantic / usage 嵌套与平铺的形状坑；
  上游异常先补 `turn.failed` 再原样上抛、取消先补 `turn.cancelled`；未知
  done 状态失败闭包；缺失终态判失败；strict=False 观测行为；提前 break 关闭
  上游；`from_wire` 校验；两家会话都保有 `stream_events` 与旧 `stream`。
- `tests/test_public_api.py`：wire 往返无损、事件类型值固定、协议版本钉死、
  `classify_error` 返回值不超承诺集合（`CLASSIFY_VALUES` 含 `duplicate`）、
  异常层级与 `kind` 不漂移。
- `tests/test_terminal.py`：首个终态生效与终态后拒收、缺失终态、一致异常
  （failed 保留 TimeoutError、failed+cancelled 冲突保 failed）、显式关闭、
  终态集合与事件层防漂移。
