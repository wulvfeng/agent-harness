---
type: concept
title: 统一事件协议 v1：AgentEvent、EventType 与错误分类
description: agent-harness 跨基座归一化事件协议 v1 的完整口径——AgentEvent 数据模型与 wire 序列化、iter_agent_events/iter_session_events 双入口、usage 规则、HarnessError 异常族与 classify_error；events 层「最后一个终态为准」与 Runner 侧 TerminalPolicy「首个终态生效」的分工、session.checkpointed 终态顺序，以及 DSH 流式桥接经 text_replace/text.replace 与 codeforge/assistant-chunk 增量事件的 1.2 语义（无标识旧流兼容按「身份优先于内容」判定连续完整消息，反向认领幂等按消息身份+签名去重）；含 1.0 起的事件协议稳定性承诺。
tags: [event-protocol, agent-event, event-type, wire-format, harness-error, classify-error, terminal-policy, usage, sequence, compatibility, text-replace, dsh-stream-bridge]
sources:
  - id: openwiki-source-23775c3de52f3ab95a13cb8b
    resource: repo://README.md
  - id: openwiki-source-2904bfc9c70da9bde8dd1b71
    resource: repo://src/agent_harness/backends/dsh_stream_state.py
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
  - id: openwiki-source-9ba30a503c477985ae7351a4
    resource: repo://src/agent_harness/text_accumulator.py
  - id: openwiki-source-87973655882d25fd8f1a07a8
    resource: repo://tests/fixtures/events_golden.json
  - id: openwiki-source-b3bba3e8acb11971ebad6d0f
    resource: repo://tests/test_dsh_stream_bridge.py
  - id: openwiki-source-8ae01425a4ed7de397d0fabf
    resource: repo://tests/test_events.py
  - id: openwiki-source-e57c0cc30106f6c130e549d1
    resource: repo://tests/test_public_api.py
generated: { by: "openwiki/0.10.0", at: "2026-12-19T11:17:43.976Z" }
verified:
  - by: openwiki/0.10.0
    at: 2026-12-16T16:17:32.625Z
---

# 统一事件协议 v1：AgentEvent、EventType 与错误分类

## 定位与设计要点

`src/agent_harness/events.py` 定义了 agent-harness 的**统一事件协议 v1**：codex 与
dsh 两套基座的流式执行块（`StreamChunk` / dict 块）被归一成同一套 `AgentEvent`
流，业务层只面对一种事件口径。协议模块是刻意的「纯 stdlib」实现——零 SDK、零
Django 依赖，`import agent_harness` 不会拉入任何重依赖。三条贯穿性设计原则：

- **新增不改旧**：既有 `stream()`（delta / tool / item / done 块）逐字保留，
  `stream_events()` 是并行的新通道；`text_replace` / `text.replace` 这类 1.2 新
  增事件同样走「旧通道原样、新口径并行」的双轨，业务迁移可按消费者逐个切换。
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

`EventType` 是 `str` 枚举，**字符串值就是 wire 上的协议值**。v1 词表共 14 项
（`tests/test_events.py::test_event_type_vocabulary` 钉死全集合）：

| 事件 | 语义与 data 口径 |
|---|---|
| `turn.started` | 每轮流开始，先于任何块发出；data 恒为空 dict |
| `text.delta` | 文本增量，`data={"text": str}`；legacy 块若带整数 `turn` / `step` 会原样进入 data |
| `text.replace` | **1.2 新增**：整段替换某个 `(turn, step)` 分段的正文，`data={"text", "reason"?}`（可带 `turn` / `step`）；`text=""` 表示重试清空。语义与消费口径见下文专节 |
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

## ConversationRunner 侧的终态顺序（1.1.x 现实现）

`ConversationRunner.stream()` 在 TerminalPolicy 之上定义了面向消费方的成功
收尾顺序：`turn.started` → 过程事件 → `session.checkpointed` → 最终
`turn.completed`。取数不走裸 `async for`，而是 `_TurnEventPump`（1.1.0）——
一个可取消的事件泵，同时合并两路输入：SDK 原始事件流与用户输入队列
（`UserInputBridge`）。泵把结果标成 `("raw", AgentEvent)` 或 `("ui", {...})`
两路；`ui` 路（`allow_user_input=True` 时由基座的提问 / 审批 handler 触发）
被直接构造成 `user.input.request` / `user.input.resolved` 事件，分配序号、写
Journal 并交出。泵的关键不变量：**未完成的 `__anext__` 任务跨调用复用**——
SDK 线程阻塞在审批 handler 上时事件流不产出新事件，此时等到了用户输入请求
也绝不能取消那个任务（取消会关掉业务流），等用户回答后同一个任务继续产出
剩余事件；取消时先中止输入桥再限时收尾，收尾超时的任务登记为孤儿
（`orphan_pump_stats()` 可观测）并置 `close_failed`，本轮结束后由池
`invalidate` 废弃该运行时，不带病复用。

主循环与终态处理：

- **成功终态先扣住**：循环里收到 `turn.completed` 不立即交出——先
  `replace(raw_ev, turn_id=turn_id)` 暂存为 `terminal_event` 并**立即结束取流
  循环**（此后行为异常的 SDK 在 done 之后补发的 delta / 工具 / 重复终态一律
  不再接受，此处不分配序号，留给 checkpointed 占位）；`manager.checkpoint()`
  成功后才构造 `session.checkpointed` 事件（data 带 `turn_id` / `session_id` /
  `resumed` / `resume_reason` / `previous_backend` / `history_applied` /
  `history_injected` / `summary_injected` / `task_context_injected` / `usage` /
  `chars`（旧口径，= 实际收到增量）/ `received_chars` / `content_chars` /
  `reply` / `skills` / `duration_ms` / `first_token_ms`）并取下一个连续序号；
  最终 `turn.completed` 再取再下一个序号，两事件先 `record()` 进 Journal、
  `journal.finish(turn_id, "completed", ...)` 落账并置 `terminal_recorded`，
  然后才依次 yield——消费方收到终态后立即停止迭代也不会漏记终态。
  checkpoint 失败则本轮以失败收尾（`metrics.checkpoint_failures` 计数），
  永远不产出 `session.checkpointed` / `turn.completed`。
- **done-only 兜底与分段正文**：部分基座的 done 块不带正文；此时用
  `TextAccumulator` 累计的分段正文（`text.delta` 追加、`text.replace` 修正后
  的 `text_state.text()`）回填 `reply_text`，避免 checkpoint / 滚动摘要 /
  Journal 写入空回复；回填时同步改写终态事件 data 的 `text`。
- **对外事件统一改号**：过程事件一律 `replace()` 成请求 `turn_id` 与连续序号
  （忽略底层 SDK 自带的 turn_id / 不连续 sequence），经 `record()` 先写
  Journal 再 `yield`，保证回放口径。
- **失败 / 取消先记账再交出**：循环内 `policy.accept()` 拒收终态后的任何事件
  （终态定案后不再 record / yield）；`turn.failed` / `turn.cancelled` 事件在
  yield 前先走 `account_failed` / `account_cancelled` 写指标并 finish Journal，
  `terminal_recorded` 一次性承诺保证后续消费方关闭 / 异常不再改写终态，也不
  再被 `cancel(turn_id)` 命中。失败 / 取消终态交付后由 `policy.resolve()`
  在 drain 宽限内取回与终态一致的异常抛出。流外阶段（acquire / resume /
  skills / checkpoint / cleanup）的失败由外层兜底统一补发带
  `data["phase"]`（`ExecutionPhase`，区分「模型执行失败」与「生成完但落盘
  失败」等阶段）的终态事件、记账后再抛原始异常。

```mermaid
flowchart TD
    P["pump.next 取数"] -->|"raw: text delta / tool / usage"| R["record 写 Journal 后 yield"]
    P -->|"ui: 提问 / 审批请求"| U["构造 user input 事件 record 后 yield"]
    P -->|"raw: turn completed"| T1["扣住终态 不分配序号 立即结束取流"]
    P -->|"raw: turn failed / cancelled"| T2["account failed / cancelled 记账后 yield"]
    P -->|"policy accept 拒收"| T3["终态已定案 后续事件一律丢弃"]
    T2 --> T4["policy resolve 限时 drain 取回与终态一致的异常抛出"]
    T1 --> C["manager checkpoint 落盘"]
    C -->|"成功"| K1["构造 session checkpointed 并取序号"]
    K1 --> K2["最终 turn completed 再取序号 record 两事件并 finish Journal"]
    K2 --> Y["依次 yield checkpointed 与 turn completed"]
    C -->|"失败"| F1["checkpoint failures 计数 外层补发带 phase 的失败终态"]
```

图示 `ConversationRunner.stream()` 主循环的取数分类与终态收尾顺序：成功终态
扣住待 checkpoint 后补 `session.checkpointed` 再交最终 `turn.completed`，
失败 / 取消先记账再交出并由 `policy.resolve()` 抛出一致异常。

## DSH 流式增量事件：codeforge/assistant-chunk 与 text_replace（1.2）

### 桥接增量的来源与位置

dsh 运行时内部有瞬态帧 `agent/assistant-stream`，官方 Python SDK 的 `sdk`
profile 不转发；`src/agent_harness/backends/dsh_stream_bridge.py` 经 `--patch`
注入纯 JS 插件（`resources/dsh_stream_bridge.js`），把 `text-delta` 帧包装成
持久 `session.event` 形态的通知——事件类型常量
`STREAM_BRIDGE_EVENT_TYPE = "codeforge/assistant-chunk"`。它位于**协议上游**：
不是 v1 `EventType` 词表的成员，而是 dsh 会话事件流里的通知；由
`DshStreamReconciler`（`backends/dsh_stream_state.py`）对账成 legacy 块
（`delta` / `text_replace` / `tool`），再经 `_events_for_chunk` 归一成 v1 的
`text.delta` / `text.replace` 事件上 wire。写盘 / 加载 / 安装失败一律降级为
非流式（step 结束整段输出），不阻断对话。

### DshStreamReconciler 的去重与对账规则

`DshStreamReconciler.feed()` 消费两类 dsh 会话事件，输出 legacy 块：

每个 `(turn, step)`（无标识旧流用 `None`）在 `_active` 里各持一个 `_StepState`
（`key` / `attempt` / `retired_attempts` / `streamed` / `visible` /
`seen_indexes`），已结算 step 的真相（最终正文 + 工具摘要 + 是否落在无标识
分段）记在 `_completed`（上限 512 条，超限淘汰最旧）。

- **身份去重**：桥接增量按 `(turn, step, attemptId, index)` 判身份——同
  `(turn, step)` 内重复 `index` 丢弃；`attemptId` 变化（上游重试）时旧 attempt
  记入 `retired_attempts`，先发一条 `text_replace(text="")`（`reason="retry"`）
  清掉旧尝试已展示文本，再流新尝试增量；已失效 attempt 的迟到事件直接忽略；
  已结算 step（`_completed`）的迟到 / 重复增量一律丢弃。
- **最终对账**：step 结束的完整 `assistant/message` 是该 step 的最终真相——
  已流式且正文一致时只保留 `tool-call` 工具事件；不一致（丢中间片段、乱序、
  改写）发 `text_replace(reason="reconcile")`，插入在首个非空 `text` 块位置
  以保持与工具的先后顺序；已结算 step 再收到不同内容同样用 `text_replace`
  覆盖而不是追加 delta（正文落在无标识分段的 step 更新对应影子分段后重发
  合并正文）；同签名（正文 + 工具摘要）重复消息静默丢弃，工具行只补发相对
  上一条消息的新增摘要。该 step 从未流过增量时保持旧行为：把完整消息的
  `text` 块按顺序回退成 delta。
- **多 step 独立**：状态按 `(turn, step)` 在 `_active` 中各自维护，交错到达不
  互相覆盖。
- **无标识旧流兼容**：缺 `turn/step` 的事件全部落在同一个 `None` 分段（前端
  `__plain__`）；内部用有序「影子分段」`_plain_parts` 记录已认领 step
  （`("step", (turn, step))`）与无标识完整消息（`("msg", seq)`），对外只发
  「前缀 + 当前流式增量」合并后的完整正文（无标识 `text_replace`），保证
  「无标识 A → step1 A → 无标识 B」最终拼成 `ABC` 而非 `BC`；带标识消息随后
  到达时若存在无标识流式状态，整段并入无标识分段而不另发带标识块（避免消费端
  键顺序错乱）。
- **连续无标识完整消息：身份优先于内容**：判断顺序由 `_on_message` 实现、模块
  文档为权威口径——
  1. 双方都带可识别消息身份且身份**不同** → 按**独立回复**追加为新影子分段
     （即使正文相同也保留，输出 `AA`）；
  2. 身份相同且内容相同 → 重复投递，丢弃；
  3. 身份相同但内容不同 → 同一影子分段的修正（`text_replace` 覆盖，不拼成
     `AAB`）；
  4. **双方都缺身份** → 才按内容兼容判断：相同丢弃，不同按同一分段的修正覆盖
     （避免 `A → AB` 拼成 `AAB`）。
  身份字段口径由 `_message_identity()` 钉死：只取消息级字段——message 上的
  `id` / `messageId` / `message_id`，或事件 data 上的 `messageId` / `message_id` /
  `attemptId`；刻意**不取事件/通知 id**，那种 id 每次事件都不同，会把重复消息
  误判成新回复。
- **反向认领幂等**：无标识完整消息到达时若没有无标识流状态、且恰好只有一个带
  标识 step 仍在流式中，视为该 step 的收尾消息（按其 `(turn, step)` 结算/修正，
  避免 A + A = AA），同时把该消息的身份与签名（正文 + 工具摘要）记入
  `_plain_last_msg`。此后迟到的同一条消息按身份 + 签名去重丢弃，不再产生
  `AA`；同身份但内容变化时按该 step 原 `(turn, step)` 发 `text_replace` 修正
  （正文仍落在无标识分段的认领 step 则继续发无标识合并正文，不触碰其它影子
  分段）；不同身份的无标识消息按独立回复追加，不覆盖已认领段。新增量开始到达
  会清掉 `_plain_last_msg`，结束该消息的修正窗口。
- **无标识旧流的边界**：缺 `turn/step` 的事件只作为单段旧流兜底——消费端所有
  无标识内容都落在同一个 `None` 分段；需要完整的多 step 分段语义时上游事件
  必须携带 `turn/step`（正常 DSH 桥接与持久事件都带）。带标识与无标识分段
  交替时消费端可能得到 `ACB` 这类键顺序错乱，属旧流单键语义的固有兼容
  限制，正常事件流不会触发。
- **合并窗口**：`merge_delta_chunks()` 合并相邻且 turn/step 相同的 delta；
  `DshSession.stream()` 配合 `stream_coalesce_ms`（默认 30ms）时间窗口降低 SSE
  帧数——首片立即发送，工具 / `text_replace` / done 块前强制刷新，保证时序不
  乱。

```mermaid
sequenceDiagram
    participant RT as dsh 运行时插件
    participant SE as DshSession.stream
    participant RC as DshStreamReconciler
    participant EV as _events_for_chunk
    participant CN as 消费端
    RT->>SE: codeforge assistant chunk 增量（turn step attemptId index）
    SE->>RC: feed 事件
    RC-->>SE: delta 块（经合并窗口，首片立即发）
    RC-->>SE: 同 step 换 attemptId 时 text_replace text=空 reason=retry
    SE-->>EV: legacy 块
    EV-->>CN: text.delta 事件（data 带 turn step）
    RT->>SE: step 结束 assistant message（完整正文）
    RC-->>SE: 与已流式一致则只出 tool 块；不一致出 text_replace reason=reconcile
    SE-->>EV: legacy 块
    EV-->>CN: text.replace 事件或 tool.completed 事件
```

该图展示 dsh 桥接增量从插件到 v1 事件的对账链路（详见
[DSH 流式桥接工作流](../workflows/dsh-stream-bridge.md)；本页的 Runner 侧
编排在 [对话编排](../architecture/conversation-orchestration.md)、轮次流程
见 [对话轮次工作流](../workflows/conversation-turn.md)）。

### text.replace 的消费语义（TextAccumulator）

`text_replace` 块与 `delta` 块一样经 `_events_for_chunk` 归一成 v1 事件上
wire：`text_replace` → `text.replace`，data 携带 `text` / `reason` 及源块上的
`turn` / `step` 整数（delta 的 turn/step 同样原样进入 `text.delta` 的 data；
`reason` 仅 replace 有）。消费侧的唯一实现是 `TextAccumulator`
（`src/agent_harness/text_accumulator.py`，`ConversationRunner` 与 `StepRunner`
共用）：按 `(turn, step)` 分段维护正文——`text.delta` 追加、`text.replace` 以
`data["text"]` 整段替换对应分段、`text=""` 即清空该分段（不留空段占位，后续
同 key 的增量按新时间顺序重新起段），无 turn/step 标识的内容归入 `None` 分段。指标口径明确区分：`received_chars` 是
实际收到的增量字符数（含被重试撤回的旧尝试），`content_chars` 是最终有效正文
长度。**消费方（SSE / 前端）需按分段做逐 step 覆盖渲染，不能假设 `text.delta`
只增不改**；`tests/test_dsh_stream_bridge.py::EventProtocolTests` 钉死块→事件
的映射（含 reason 与 turn/step 透传）。

## HarnessError 异常族与 classify_error

`src/agent_harness/errors.py` 提供统一错误基类。`HarnessError` 继承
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
  破坏性变更（`test_event_type_values_are_stable` 逐个钉死）；1.2 新增
  `text.replace` 走「新增不改旧」——只加成员、不动既有值。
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
  14 项事件词表钉死；codex RootModel `ThreadItem` / 老版 pydantic / usage 嵌套
  与平铺的形状坑；上游异常先补 `turn.failed` 再原样上抛、取消先补
  `turn.cancelled`；未知 done 状态失败闭包；缺失终态判失败；strict=False 观测
  行为；提前 break 关闭上游；`from_wire` 校验；两家会话都保有 `stream_events`
  与旧 `stream`。
- `tests/test_dsh_stream_bridge.py`：`DshStreamReconciler` 的去重 / 重试清空 /
  最终对账 / 无标识影子分段规则；`merge_delta_chunks` 尊重 step 边界；
  `EventProtocolTests` 钉死 delta / text_replace 块到 `text.delta` /
  `text.replace` 事件的映射（reason 与 turn/step 透传）。
- `tests/test_public_api.py`：wire 往返无损、事件类型值固定、协议版本钉死、
  `classify_error` 返回值不超承诺集合（`CLASSIFY_VALUES` 含 `duplicate`）、
  异常层级与 `kind` 不漂移。
- `tests/test_terminal.py`：首个终态生效与终态后拒收、缺失终态、一致异常
  （failed 保留 TimeoutError、failed+cancelled 冲突保 failed）、显式关闭、
  终态集合与事件层防漂移。
