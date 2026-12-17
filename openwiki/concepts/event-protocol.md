---
type: protocol
title: 统一事件协议 v1：AgentEvent、EventType 与流归一化
description: 解释 agent_harness 跨基座（codex / dsh / 第三方）的流式归一化事件协议 v1——事件类型与 data 口径、sequence/turn_id/protocol_version、to_wire/from_wire 往返、iter_agent_events 与 iter_session_events 的归一化路径、usage 计费规则（以 turn.completed.data[usage] 为准）、ev.raw 仅进程内调试，以及编排层补发的带 ExecutionPhase 的终态事件。
tags: [event-protocol, streaming, agent-event, normalization, errors]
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
---

# 统一事件协议 v1：AgentEvent、EventType 与流归一化

统一事件协议（v1）定义在 `src/agent_harness/events.py`，是流式执行过程
（`stream_events()`）的跨基座标准事件层。它把 codex 的 `StreamChunk` 对象与
dsh 的 dict 块归一成同一个 `AgentEvent` 结构，让消费方（SSE 推流、落库回放、
计费扣点、界面摘要）不需要按基座分支。

模块刻意保持**纯 stdlib、零 SDK / 零 Django 依赖**——`import agent_harness`
不会拉入任何重依赖。协议是**双轨新增**的：既有 `stream()` 旧通道（delta /
tool / item / done 块）逐字保留，`stream_events()` 是并行的新通道，业务迁移
可以按消费者逐个切换、双轨运行。`AgentEvent` / `EventType` 的字段名、事件
类型枚举值与 `to_wire()` / `from_wire()` 往返自 1.0 起纳入公共 API 兼容性
承诺（见 `README.md`「公共 API 稳定性」）。

## 事件类型表（v1）

`EventType` 是字符串枚举，其值即 wire 上的 `type` 字段（`events.py`
`#L66-L79`）。共 11 种：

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
| `turn.failed` | 本轮异常 | `{"error", "error_type"}`（随后仍向上抛原异常）；编排层补发时另带 `turn_id` 与 `phase` |
| `turn.cancelled` | 本轮被取消 | `{"reason"}`（随后仍抛 `CancelledError`）；编排层补发时另带 `turn_id` 与 `phase` |
| `session.checkpointed` | 会话状态已落盘 | `{"session_id", "resumed", "resume_reason", "usage", "chars", "skills", "history_applied", ...}`；由 `ConversationRunner` 在 checkpoint 成功后、最终 `turn.completed` 之前发出 |

三个终态事件构成闭包：`_TERMINAL_EVENTS = (TURN_COMPLETED, TURN_FAILED,
TURN_CANCELLED)`（`events.py` `#L520-L524`）。`session.checkpointed` 是唯一
不由归一化层产出的事件——它的发出点在编排层 `src/agent_harness/conversation.py`
（`#L607-L653`）：`manager.checkpoint()` 成功后构造该事件，`data` 带
`turn_id` / `session_id` / `resumed` / `resume_reason` /
`previous_backend` / `history_applied` / `history_injected` /
`summary_injected` / `task_context_injected` / `usage` / `chars` / `reply` /
`skills` / `duration_ms` / `first_token_ms`；随后给最终 `turn.completed`
分配下一个连续序号——消费方据此区分「模型生成完」与「会话可归档」。

两条编排层口径值得事件消费方注意（`conversation.py` `#L528-L578`）：
一是 **delta-only 兜底**——部分基座的 done 块不带正文，Runner 会用累计的
`text.delta` 增量拼出 `reply_text` 回填进 `turn.completed.data["text"]` 与
`session.checkpointed.data["reply"]`，避免 checkpoint / Journal 写入空回复；
二是**过程事件的统一改写**——每条对外事件先 `replace` 成请求 `turn_id` 与
连续序号再经 `record()` 写入 Journal 并 `yield`，失败/取消终态在交出前先记账
（`account_failed` / `account_cancelled`）。

### 编排层补发的终态事件与 `data["phase"]`

协议层（`events.py`）的 `turn.failed` / `turn.cancelled` 只带 `error` /
`error_type` / `reason`；**编排层补发的**终态事件会额外写入 `turn_id` 与
`phase`（0.8.4 引入的 `ExecutionPhase`，`conversation.py` `#L80-L93`）：

- `terminal_event_for()`（`conversation.py` `#L399-L431`）把流外阶段（acquire /
  resume / skills / checkpoint）与流内未产出终态的异常统一补发成终态事件：
  `HarnessCancelledError` → `turn.cancelled`（`data.reason` 取异常文本），
  其余 → `turn.failed`（`data.error` / `data.error_type` 取异常文本与类名），
  两者的 `data["phase"]` 都标明失败发生在哪个阶段；补发并记账后**原始异常
  原样抛出**，不在事件层被改写成别的类型；
- `ExecutionPhase` 七个取值：`acquire` / `startup` / `resume` / `skills` /
  `streaming` / `checkpoint` / `cleanup`。清理路径（`finally`）**刻意不改写
  phase**——否则 checkpoint 阶段抛出的异常会被误标成 `cleanup`；
- 用户主动取消（`cancel(turn_id)`）产出的 `turn.cancelled` 带
  `data.reason="user"` 与当时阶段（`conversation.py` `#L684-L696`）。

因此消费方按 `data["phase"]` 就能区分「模型本身执行失败」与「模型已生成完但
状态保存失败」；`ExecutionPhase` 的枚举值与 `data["phase"]` 口径同属 1.0
兼容性承诺。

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
  顶层含 `v`（协议版本 `EVENT_PROTOCOL_VERSION = 1`，随每条事件下发，供消费方
  在协议升级时分支）、`type`、`session_id`、`turn_id`、`sequence`、`timestamp`、
  `backend`、`data`。`data` 经 `_jsonable()` 兜底转换（Enum 取 `.value`、bytes
  UTF-8 解码、pydantic 对象 `model_dump(mode="json")`、认不出的对象退化为
  `str(value)`）——宁可丢结构，不可让推流炸掉。
- **`from_wire(payload)`** 反向还原：非 dict 或未知事件类型直接抛
  `ValueError`；`sequence` / `timestamp` 经容错转换（坏值回落默认值），`v`
  缺省按当前协议版本。
- **`raw` 是逃生口**：保留归一化前的原始块，**仅进程内调试用**，默认不上 wire
  （`include_raw=True` 才带）。业务层**不得依赖**它——迁移完成后应整体删除
  对 raw 的读取。
- **`sequence` 每轮从 1 递增**（`start_sequence` 默认 0 → 首条事件
  sequence=1），供 SSE 断线重连按序号续传 / 历史回放。注意两个层面各自维护
  序号：协议层 `iter_agent_events` 内部从 `start_sequence` 递增；编排层
  `ConversationRunner` 对外**统一重排**——忽略底层 SDK 自带的 `turn_id` 与
  不连续的 `sequence`，改用请求 `turn_id` 与本进程连续序号后写 Journal 并
  发出，保证回放可按序号续传（`conversation.py` `#L535-L541`）。

## 归一化路径：iter_agent_events 与 iter_session_events

```mermaid
flowchart TD
    A["codex/dsh stream() 旧块流"] --> B["iter_agent_events(归一化层)"]
    B --> C["AgentEvent 流(v1)"]
    D["内置基座 stream_events()"] --> E["iter_session_events(会话级入口)"]
    F["第三方适配器(仅实现旧 stream())"] --> E
    C --> D
    E --> G["业务层消费(ConversationRunner / StepRunner)"]
    E -->|strict=True 终态契约| H["抛 HarnessError 子类"]
```

图：两条归一化路径。内置基座在会话方法里直接调 `iter_agent_events`；第三方
适配器只需实现旧 `stream()` 也能经 `iter_session_events` 自动归一化。

**`iter_agent_events(chunks, *, backend, session_id, turn_id, usage_provider,
start_sequence, emit_turn_started, strict)`**（`events.py` `#L545-L650`）把
legacy 块流转成 `AgentEvent` 流：

1. 可选先发 `turn.started`；
2. 每个 legacy 块经 `_events_for_chunk()` 转成 0..N 个事件——`delta` 块 →
   `text.delta`；`item` 块 → `_codex_item_event()`（命令/文件/MCP/联网/通用
   工具条目），不展示的条目（agentMessage / reasoning / plan / 未知形状）直接
   跳过；`tool` 块 → `_dsh_tool_event()`；`done` 块 → usage 补齐 + 终态判定。单个畸形块转换失败不会打断整轮；
3. 上游 `asyncio.CancelledError` → 先发 `turn.cancelled` 再原样上抛；上游其它
   异常 → 先发 `turn.failed`（`error_type` 为异常类名）再原样上抛——
   `strict=True` 不改写原异常；
4. `finally` 里显式 `aclose()` 上游迭代器：消费方提前 `break` / `aclose` 时把
   上游流一起关掉（codex 的 `GeneratorExit` 分支靠这个触发中断后台 turn，
   避免继续消耗配额）。

**`iter_session_events(chat, prompt, ...)`**（`events.py` `#L652-L747`）是
业务层唯一需要调用的流式接口（`ConversationRunner.stream()` 与
`StepRunner.run_chat()` 都经它消费事件）：

- 会话对象实现了 `stream_events()`（内置 codex / dsh）→ 直接透传其原生事件，
  同时跟踪最大 `sequence` 与终态；原生流自身抛错且未先产出终态时，补发一条
  `turn.failed`（sequence 续接）保证严格契约与事件回放一致；
- 第三方适配器只实现了旧 `stream()`（`StreamChunkSpec` 口径）→ 自动剥掉调用方
  传入的 `yield_items` 并以 `yield_items=True` 调 `chat.stream(...)`，再交给
  `iter_agent_events` 归一化，业务代码零改动；
- `stream_kwargs`（`timeout` / `skills` / `effort`）透传给会话，与旧
  `chat.stream(...)` 的同名关键字一致。

内置基座的接线方式相同（`backends/dsh.py` `#L1320-L1345`、
`codex/service.py` `#L1649-L1678`）：`stream_events()` 与 `stream()` 同源
（复用同一 `_stream_iter` / 旧块流，旧流逐字不变），只是包一层
`iter_agent_events` 并填好 `session_id` / `turn_id`（形如
`{thread_id}:turn-{N}`，N 为轮次计数）；dsh 的 done 块不带 usage，额外传
`usage_provider=lambda: getattr(self, "last_record", None)`。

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

协议层只负责「首个终态之后不再归一化新块」这一层；编排层在事件之上还有
**首个终态生效**规则（`terminal.py` 的 `TerminalPolicy`：终态定案后的事件一律
拒收，失败/取消终态限时 drain 取回上游原始异常、异常类型与终态一致），详见
[错误分类学与终态策略](error-taxonomy.md)。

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
抛异常不拖垮收尾。对话轮编排见
[ConversationRunner 轮次编排](../workflows/conversation-turn.md)。

## HarnessError 异常族与 classify_error

异常族与分类的完整口径见 [错误分类学](error-taxonomy.md)；事件协议侧只需要
记住：三个终态事件分别对应 `HarnessTurnFailedError`（`kind="failed"`）、
`HarnessCancelledError`（`kind="cancelled"`）与
`HarnessIncompleteTurnError`（`kind="incomplete"`，流结束时没有任何终态）。
既有异常名（`CodexServiceError` / `DshError` 等）全部保留并继承
`HarnessError`，老代码 `except CodexServiceError` 行为不变。

`classify_error(exc)`（`errors.py` `#L93-L126`）把任意异常映射成稳定类别。
判定顺序固定、先命中先返回；`HarnessError` 子类直接返回各自的 `kind`，
因此 0.8.x 引入的 `failed` / `incomplete` / `duplicate` 也会原样透出：

| 顺序 | 判定条件 | 返回 |
|---|---|---|
| 1 | `isinstance(exc, asyncio.CancelledError)` | `cancelled` |
| 2 | `isinstance(exc, HarnessError)` | 该实例的 `kind`（基类兜底 `harness`） |
| 3 | `isinstance(exc, (TimeoutError, asyncio.TimeoutError))` | `timeout` |
| 4 | 类名含 `cancel` / `interrupt` | `cancelled` |
| 5 | 类名含 `timeout` / `timedout` | `timeout` |
| 6 | 类名含 `notstarted` / `not_started` | `not_started` |
| 7 | 类名含 `config` / `invalid` | `config` |
| 8 | 类名含 `structured` / `parse` | `parse` |
| 9 | 其余 | `fatal` |

1.0 起返回值集合纳入兼容性承诺，恰好十个值：`cancelled` / `timeout` /
`not_started` / `config` / `parse` / `harness` / `failed` / `incomplete` /
`duplicate` / `fatal`（`tests/test_public_api.py` 的 `CLASSIFY_VALUES`
断言守卫）。操作约定：**取消类异常永远不要重试；`config` / `not_started` /
`duplicate` 重试无意义**（docstring 原文即含这三类）。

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
  `iter_session_events` 对只产 delta 的原生 `stream_events` 抛
  `HarnessIncompleteTurnError`；
- **dsh 接线**：真实 `DshSession.stream_events`（无需 SDK）断言
  `turn_id="dsh-1:turn-1"`、done 无 usage 时经 `usage_provider` 补出
  `usage.updated` 与 `turn.completed.data["usage"]`，且含
  `model_context_window`；
- **双轨回归**：用 AST 检查 `DshSession` / `CodexSession` 同时定义了
  `stream_events` 与原 `stream`（不 import SDK）；
- **协议词汇表**：`EventType` 恰好 11 个取值（含 `session.checkpointed`）；
  `from_wire` 对非 dict / 未知类型抛 `ValueError`。

编排层的配套回归（终态事件、phase、delta-only 兜底、Journal 回放）见
`tests/test_conversation.py` / `tests/test_fault_matrix.py` /
`tests/test_terminal.py`，与
[ConversationRunner 轮次编排](../workflows/conversation-turn.md)页面的测试
地图对应。