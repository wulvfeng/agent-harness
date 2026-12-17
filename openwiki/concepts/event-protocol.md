---
type: protocol
title: 统一事件协议 v1：AgentEvent、EventType 与错误分类
description: 解释 agent_harness 跨基座（codex / dsh / 第三方）的流式归一化事件协议 v1——事件类型与 data 口径、to_wire/from_wire、iter_agent_events 与 iter_session_events 的归一化路径、usage 计费规则，以及 HarnessError 异常族与 classify_error 分类。
tags: [event-protocol, streaming, agent-event, errors, normalization]
sources:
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
  - id: openwiki-source-45122c1a523b713eb3a19b1f
    resource: repo://src/agent_harness/text.py
  - id: openwiki-source-8ae01425a4ed7de397d0fabf
    resource: repo://tests/test_events.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
---

# 统一事件协议 v1：AgentEvent、EventType 与错误分类

统一事件协议（v1）定义在 `src/agent_harness/events.py`，是流式执行过程
（`stream_events()`）的跨基座标准事件层。它把 codex 的 `StreamChunk` 对象与
dsh 的 dict 块归一成同一个 `AgentEvent` 结构，让消费方（SSE 推流、落库回放、
计费扣点、界面摘要）不需要按基座分支。

模块刻意保持**纯 stdlib、零 SDK / 零 Django 依赖**——`import agent_harness`
不会拉入任何重依赖。协议是**双轨新增**的：既有 `stream()` 旧通道（delta /
tool / item / done 块）逐字保留，`stream_events()` 是并行的新通道，业务迁移
可以按消费者逐个切换、双轨运行。

## 事件类型表（v1）

`EventType` 是字符串枚举，其值即 wire 上的 `type` 字段（`events.py`
`#L65-L79`）。共 11 种：

| 类型 | 阶段 | `data` 口径 |
|---|---|---|
| `turn.started` | 轮开始 | 恒为空 dict `{}`；先于任何块发出，可用 `emit_turn_started=False` 关闭 |
| `text.delta` | 文本增量 | `{"text": str}` |
| `reasoning.delta` | 思考增量（预留） | `{"text": str}`；当前归一化层对 reasoning 条目不产出事件 |
| `tool.started` | 工具开始（预留） | —— legacy 流只在完成时给块，归一化层**不伪造 started**；未来由基座源头直接发 |
| `tool.completed` | 工具完成 | `{"kind", "name", "summary", "title", "detail", "ok": True, ...}`，kind 见下文工具事件字段 |
| `tool.failed` | 工具失败 | 同 `tool.completed`，`ok=False` |
| `usage.updated` | 用量快照 | `{"usage": {input/output/total/cached..., 仅 >0 的整数字段}}` |
| `turn.completed` | 本轮成功收尾 | `{"text", "status", "duration_ms", "usage"}`，可能附带 `result` |
| `turn.failed` | 本轮异常 | `{"error", "error_type"}`（随后仍向上抛原异常） |
| `turn.cancelled` | 本轮被取消 | `{"reason"}`（随后仍抛 `CancelledError`） |
| `session.checkpointed` | 会话状态已落盘 | `{"session_id", "resumed", "resume_reason", "usage", "chars", "skills", "history_applied", ...}`；由 `ConversationRunner` 在 checkpoint 成功后、最终 `turn.completed` 之前发出 |

三个终态事件构成闭包：`_TERMINAL_EVENTS = (TURN_COMPLETED, TURN_FAILED,
TURN_CANCELLED)`。`session.checkpointed` 的发出点在
`src/agent_harness/conversation.py`（约 `#L620-L650`）：会话落盘成功后构造该
事件（带 `turn_id`/`session_id`/`resumed`/`resume_reason`/`usage`/`chars`/
`skills`/`duration_ms`/`first_token_ms` 等字段），随后把终态事件的
`sequence` 前移——消费方据此区分「模型生成完」与「会话可归档」。

## AgentEvent 与 wire 格式

`AgentEvent` 是 frozen dataclass，除 `raw` 外全部字段可 JSON 序列化：

```python
@dataclass(frozen=True)
class AgentEvent:
    type: EventType
    session_id: str = ""
    turn_id: str = ""
    sequence: int = 0
    timestamp: float = 0.0
    backend: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    raw: Any = None
    protocol_version: int = EVENT_PROTOCOL_VERSION
```

- **`to_wire(include_raw=False)`** 转成可直接 `json.dumps` / 推 SSE 的 dict：
  顶层含 `v`（协议版本，随每条事件下发，供消费方在协议升级时分支）、`type`、
  `session_id`、`turn_id`、`sequence`、`timestamp`、`backend`、`data`。
  `data` 经 `_jsonable()` 兜底转换（Enum 取 `.value`、bytes UTF-8 解码、
  pydantic 对象 `model_dump(mode="json")`、认不出的对象退化为 `str(value)`）——
  宁可丢结构，不可让推流炸掉。
- **`from_wire(payload)`** 反向还原：非 dict 或未知事件类型直接抛
  `ValueError`。
- **`raw` 是逃生口**：保留归一化前的原始块，仅进程内调试用，默认不上 wire
  （`include_raw=True` 才带）。业务层**不得依赖**它——迁移完成后应整体删除
  对 raw 的读取。
- **`sequence` 每轮从 1 递增**（`start_sequence` 默认 0 → 首条事件
  sequence=1），供 SSE 断线重连按序号续传 / 历史回放
  （参见 [Turn 回放](../workflows/turn-replay.md)）。

## 归一化路径：iter_agent_events 与 iter_session_events

```mermaid
flowchart TD
    A["codex/dsh stream() 旧块流"] --> B["iter_agent_events(归一化层)"]
    B --> C["AgentEvent 流(v1)"]
    D["内置基座 stream_events()"] --> E["iter_session_events(会话级入口)"]
    F["第三方适配器(仅实现旧 stream())"] --> E
    C --> D
    E --> G["业务层消费"]
    E -->|strict=True 终态契约| H["抛 HarnessError 子类"]
```

上图：两条归一化路径。内置基座在会话方法里直接调 `iter_agent_events`；
第三方适配器只需实现旧 `stream()` 也能经 `iter_session_events` 自动归一化。

**`iter_agent_events(chunks, *, backend, session_id, turn_id, usage_provider,
start_sequence, emit_turn_started, strict)`**（`events.py` `#L545-L660`）把
legacy 块流转成 `AgentEvent` 流：

1. 可选先发 `turn.started`；
2. 每个 legacy 块经 `_events_for_chunk()` 转成 0..N 个事件——`delta` 块 →
   `text.delta`；`item` 块 → `_codex_item_event()`（命令/文件/MCP/联网/通用
   工具条目），不展示的条目（agentMessage / reasoning / plan / 未知形状）直接
   跳过；`tool` 块 → `_dsh_tool_event()`；`done` 块 → usage 补齐 +
   终态判定。单个畸形块转换失败不会打断整轮；
3. 上游 `asyncio.CancelledError` → 先发 `turn.cancelled` 再原样上抛；上游其它
   异常 → 先发 `turn.failed`（`error_type` 为异常类名）再原样上抛——
   `strict=True` 不改写原异常；
4. `finally` 里显式 `aclose()` 上游迭代器：消费方提前 `break` / `aclose` 时把
   上游流一起关掉（codex 的 `GeneratorExit` 分支靠这个触发中断后台 turn，
   避免继续消耗配额）。

**`iter_session_events(chat, prompt, ...)`**（`events.py` `#L660-L750`）是
业务层唯一需要调用的流式接口：

- 会话对象实现了 `stream_events()`（内置 codex / dsh）→ 直接透传其原生事件，
  同时跟踪最大 `sequence` 与终态；原生流自身抛错且未先产出终态时，补发一条
  `turn.failed`（sequence 续接）保证严格契约与事件回放一致；
- 第三方适配器只实现了旧 `stream()`（`StreamChunkSpec` 口径）→ 自动以
  `yield_items=True` 调 `chat.stream(...)` 并交给 `iter_agent_events`
  归一化，业务代码零改动；
- `stream_kwargs`（`timeout` / `skills` / `effort`）透传给会话，与旧
  `chat.stream(...)` 的同名关键字一致。

内置基座的接线方式相同（`backends/dsh.py` `#L1313-L1333`、
`codex/service.py` `#L1649-L1676`）：`stream_events()` 与 `stream()` 同源
（复用同一 `_stream_iter` / 旧块流，旧流逐字不变），只是包一层
`iter_agent_events` 并填好 `session_id` / `turn_id`（形如
`{thread_id}:turn-{N}`，N 为轮次计数）；dsh 的 done 块不带 usage，额外传
`usage_provider=lambda: self.last_record`。

## 严格终态契约与 TURN_SUCCESS_STATUSES

`strict=True`（默认）时，两条入口对**所有**基座统一终态契约，消费方只需
try/except：

- 收到 `turn.failed` → 事件先下发，迭代结束后抛 `HarnessTurnFailedError`；
- 收到 `turn.cancelled` → 先下发事件，结束后抛 `HarnessCancelledError`；
- 流结束却**没有任何终态事件** → 补发一条 `turn.failed`
  （`error_type=HarnessIncompleteTurnError`）并抛 `HarnessIncompleteTurnError`。
  只有 `turn.completed` 才算成功，避免半截执行被当成成功落库。

`strict=False` 仅用于观测/兼容旧行为，业务链路不应使用。

done 块的状态判定是**失败闭包**（fail-closed）：

```python
TURN_SUCCESS_STATUSES = frozenset({"completed", "success", "succeeded"})
```

- 空 / 缺省状态按 `completed` 处理（DSH 的 done 块不带 status）；
- `cancelled` / `canceled` / `interrupted` → `turn.cancelled`；
- `failed` / `error` / `timeout` / `parse_failed` → `turn.failed`；
- **其余未知值一律按失败保底**：`turn.failed`，`error_type` 为
  `unknown_status:{status}`，严格模式抛 `HarnessTurnFailedError`——避免新 SDK
  的 `incomplete` / `aborted` / `expired` 等状态被静默当成成功。

## 工具事件字段口径

工具事件的 `kind` 有 `command` / `file` / `tool`（MCP、联网、通用）三类来源：

- **command**：`kind="command"`、`name="command"`、`summary` 为命令原文、
  `detail` 为聚合输出（`_clip` 裁剪，上限 `EVENT_DETAIL_MAX_CHARS = 4000`
  字符，超长截断并注明总长度）、`exit_code` / `duration_ms` / `command`。
  `ok = exit_code in (0, None)`；退出码非 0 发 `tool.failed`；
- **file**：`kind="file"`、`name="file_change"`、`summary="修改 N 个文件"`、
  `paths` 列表、`detail` 为换行拼接的路径。status 为
  `failed` / `error` / `rejected` / `declined` 时 `ok=False`；
- **tool**（MCP / web / 通用 dynamicToolCall，以及 dsh 的 `工具名 · 要点`
  文本块）：`kind="tool"`、`name` 为工具名、`ok=True`。

`title` 是展示用一行文案（`运行命令 · …` / `修改文件 · …` / `调用工具 · …`），
业务层直接展示它。摘要里的绝对路径经 `src/agent_harness/text.py` 的
`short_path` / `shorten_paths` / `truncate_line` 统一压缩——该模块是跨层共用
的纯文本工具，保证两个基座的摘要风格一致（含 Windows 盘符路径识别，且用负向
后顾避免把 URL scheme 误当盘符）。

## usage 计费规则

`normalize_usage()` 把两套基座的用量结构压成扁平 dict：

- 兼容 codex 的 `ThreadTokenUsage(last=TokenUsage(...), total=TokenUsage(...),
  model_context_window=...)`（必须先在原始对象上取 `last` / `total` 子对象，
  先压平会丢字段）与 dsh 的 `usage` 子对象 / 平铺字段 / `DshCallRecord`；
- 只保留 `> 0` 的整数字段：0 会被误读成「真的用了 0 token」，取不到字段直接
  省略；bool 不算整数。

**关键约束：`usage.updated` 只是信息流，不能作为计费 / 扣点依据**——权威用量
取 `turn.completed.data["usage"]`，且仅在成功落库之后扣点（避免按事件流重复
扣）。done 块自身不带 usage 时（dsh）经 `usage_provider` 兜底补齐，provider
抛异常不拖垮收尾。对话轮编排见 [Conversation Turn](../workflows/conversation-turn.md)。

## HarnessError 异常族与 classify_error

`src/agent_harness/errors.py` 定义统一错误基类，业务层只需要认
`HarnessError` 与 `classify_error`。既有异常名（`CodexServiceError` /
`DshError` 等）全部保留并继承本基类——老代码 `except CodexServiceError` 行为
不变。

| 异常类 | `kind` | 语义 |
|---|---|---|
| `HarnessError` | `harness` | 所有可预期错误的基类（继承 `RuntimeError` 兼容旧捕获） |
| `HarnessConfigError` | `config` | 配置非法（接入点 / provider / 协议 / 缺参数） |
| `HarnessNotStartedError` | `not_started` | 运行时 / 会话未启动（或已关闭） |
| `HarnessTimeoutError` | `timeout` | 调用超时 |
| `HarnessCancelledError` | `cancelled` | 调用被取消 |
| `HarnessTurnFailedError` | `failed` | 本轮以失败终态收尾（携带 `error` / `error_type`） |
| `HarnessIncompleteTurnError` | `incomplete` | 事件流结束时没有收到任何终态事件 |
| `DuplicateTurnError` | `duplicate` | 同一轮次 ID 已存在，拒绝重复执行 |

`classify_error(exc)` 把任意异常粗分为稳定类别（`cancelled` / `timeout` /
`not_started` / `config` / `parse` / `harness` / `fatal`），供重试 / 降级 /
告警分支使用：先看 `asyncio.CancelledError`，再看 `HarnessError.kind`，然后
`TimeoutError`，最后按异常类名关键字兜底（含 cancel/interrupt → cancelled，
timeout → timeout，config/invalid → config，parse/structured → parse，都不
命中则 `fatal`）。操作约定：**取消类异常永远不要重试；`config` /
`not_started` 重试无意义。**

## 测试锚点

`tests/test_events.py` + `tests/fixtures/events_golden.json` 是不依赖 SDK 的
回归基线（用 dict / SimpleNamespace 模拟两套基座形状）：

- **黄金样本**：4 个 case 覆盖 codex 文本+命令+done、命令失败退出码、文件
  修改/跳过条目、dsh delta+tool+usage_provider；逐条断言事件序列、`sequence`
  从 1 递增、wire 可 JSON round-trip 且 `to_wire()` 不带 `raw`；
- **失败闭包**：未知状态（`unknown` / `incomplete` / `aborted` / `expired` /
  `rejected`）严格模式抛 `HarnessTurnFailedError` 且 `error_type` 为
  `unknown_status:{status}`；非严格模式也能观测到 `turn.failed`；
- **终态语义**：上游异常先发 `turn.failed` 再原样抛；`CancelledError` 先发
  `turn.cancelled`；无终态 = 中断失败；提前 `aclose` 关闭上游流；
- **双轨回归**：用 AST 检查 `DshSession` / `CodexSession` 同时定义了
  `stream_events` 与原 `stream`（不 import SDK）。
