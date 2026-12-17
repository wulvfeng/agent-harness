---
type: workflow
title: 工作流：断线重连与 TurnJournal 回放
description: 讲清 TurnJournal 如何支撑断线重连——start/append/finish 记账、after_seq 游标回放、三类 reset_required 判定、容量截断与 running 保护、深拷贝快照隔离，以及消费方（GET /v1/chat/turns/{turn_id}/events 与 ConversationRunner.turn_events）与 Journal 状态机的对应。
tags: [turn-journal, replay, reconnect, after-seq, reset-required, snapshot-isolation]
sources:
  - id: openwiki-source-90fd63893ad1e1beda9b0fa4
    resource: repo://src/agent_harness/conversation.py
  - id: openwiki-source-771bca798630166790e4078d
    resource: repo://src/agent_harness/events.py
  - id: openwiki-source-90cc13fbc66c2f4d3c13d9df
    resource: repo://src/agent_harness/journal.py
  - id: openwiki-source-631fedd033aa8e75060835bd
    resource: repo://tests/test_conversation.py
  - id: openwiki-source-844b0c61648534bfab5dfe60
    resource: repo://tests/test_fault_matrix.py
  - id: openwiki-source-fedd8e7044407c7c5053e7d3
    resource: repo://tests/test_journal.py
  - id: openwiki-source-e57c0cc30106f6c130e549d1
    resource: repo://tests/test_public_api.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
---

# 工作流：断线重连与 TurnJournal 回放

统一事件协议给每条事件带上了 `turn_id` 与 `sequence`，但**协议本身不留存事件**：
网页断流或刷新后，客户端只能看到宿主已落盘的半截回复，既不知道这轮是否还在跑，
也拿不回缺失的增量。`TurnJournal`（[journal.py](../../src/agent_harness/journal.py)）
补上的正是这段**执行侧留存**：它在 `ConversationRunner` 旁边保存最近若干轮的
事件（有界内存、不落盘、线程安全），配合平台接口提供增量回放：

```
GET /v1/chat/turns/{turn_id}/events?afterSeq=4
→ {turn_id, status, events, last_sequence, truncated, reset_required, ...}
```

库内的对应入口是 `ConversationRunner.turn_events()`
（[conversation.py](../../src/agent_harness/conversation.py) `#L1156-L1166`），
它是对 `TurnJournal.get()` 的薄封装。轮次整体编排见
[ConversationRunner 轮次编排](conversation-turn.md)，事件字段口径见
<!-- openwiki: broken internal link [../concepts/event-protocol.md] file "../concepts/event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
[统一事件协议 v1](../concepts/event-protocol.md)。

## Journal 在轮次编排中的位置

`ConversationRunner.__init__` 接受可选的 `journal: TurnJournal` 参数，缺省自建一个
默认配置的实例（`conversation.py` `#L414-L435`）。一轮 `stream()` 中 Journal 只有
三类写点，全部围绕「先记账、再交付」：

1. **登记**：进入 `stream()` 后立即 `journal.start(turn_id, owner, key)`，把轮次
   置为 `running` 并挂上归属信息（`#L577`）。`start()` 对重复 `turn_id` 直接返回、
   不覆盖已有记录——Runner 注册阶段本就会用 `DuplicateTurnError` 拒绝重复执行，
   这里守住 Journal 内部一致性。
2. **追加**：内部 `record()` 闭包在**每个事件 yield 给消费方之前**同步
   `journal.append()`（`#L609-L611`）。也就是说 Journal 里的事件序列与消费方
   收到的序列一致，且写入总是先于交付。
3. **收尾**：`journal.finish(turn_id, status, ...)` 在四条终态路径上被调用，
   见下文状态机。

`turn_id` 的去重也依赖 Journal：请求方显式传入的 `turn_id` 若已存在于
`self._active` **或** `self.journal.has()`，直接抛 `DuplicateTurnError`；自动生成的
uuid 也会循环重取直到两者都不冲突（`#L549-L558`）。这保证回放接口的 `turn_id`
键空间在整个留存窗口内唯一。

## 轮次状态机与回放判定

`TurnRecord.status` 的取值由 `ConversationRunner` 的记账函数决定：

```mermaid
stateDiagram-v2
    [*] --> running : journal.start()
    running --> completed : finish("completed", result)
    running --> failed : finish("failed", error)
    running --> cancelled : finish("cancelled", error)
    running --> interrupted : finish("interrupted", error)
    completed --> [*]
    failed --> [*]
    cancelled --> [*]
    interrupted --> [*]
```

轮次状态机的五种状态与各自的 `finish()` 写入点：

| 状态 | 触发路径 | 写入点（conversation.py） |
| --- | --- | --- |
| `running` | `journal.start()`，进入 `stream()` 即置位 | `#L577` |
| `completed` | 收到成功终态且 checkpoint 落盘成功；`finish()` 带 `result`（`reply` / `usage` / `chars` / `session_id`） | `#L963-L969` |
| `failed` | 流内 `turn.failed` 终态、或流外阶段（acquire / resume / skills / checkpoint）异常补发终态后记账 | `account_failed`，`#L622-L629` |
| `cancelled` | `runner.cancel()` 触发的 `_UserCancelled`、流内 `turn.cancelled`、或外部 `asyncio.CancelledError` | `account_cancelled`，`#L613-L620` |
| `interrupted` | 消费方提前关闭生成器（`GeneratorExit`）——只记账不交付事件 | `account_interrupted`，`#L631-L638` |

三条关键记账规则：

- **终态承诺一次性**：`terminal_recorded` 标志保证终态只被记账一次。成功路径在
  checkpoint 完成后、交出 `session.checkpointed` / `turn.completed` **之前**就
  置位并 `finish("completed")`——消费方可能在收到终态事件后立即停止迭代，不能
  漏记。此后消费方关闭流、异常、甚至 `cancel()` 都不再改写终态（`#L946-L971`）。
- **`interrupted` 不交付事件**：消费方已经关闭，再 yield 有风险，所以只写
  Journal 与指标（`#L1037-L1040`）。
- **`finish()` 永不抛**：目标记录已被淘汰或从未 `start` 时，补建一条空归属
  记录而不是抛错——旁路日志不能打断主流程（`journal.py` `#L177-L201`）。

回放侧的判定流程（`TurnJournal.get()`，`journal.py` `#L204-L258`）：

```mermaid
flowchart TD
    A["get(turn_id, after_seq)"] --> B{"记录存在且 owner/key 匹配"}
    B -- 否 --> C["返回 None"]
    B -- 是 --> D["summary：status、first/last_sequence、truncated、result"]
    D --> E{"after_seq 大于 0"}
    E -- 否 --> F["reset_required=False 返回全部事件"]
    E -- 是 --> G["过滤 sequence 大于游标的事件"]
    G --> H{"判定三类不连续"}
    H --> I["①首条留存序号 大于 游标+1（容量截断淘汰了游标之前的记录）"]
    H --> J["②返回事件未从 游标+1 起连续递增（数据缺口）"]
    H --> K["③游标 大于 日志已知最大序号（客户端更超前）"]
    I --> L["reset_required=True"]
    J --> L
    K --> L
    H -- 均不命中 --> M["reset_required=False 返回增量事件"]
```

`after_seq` 增量回放判定：三类不连续逐一置 `reset_required=True`，客户端应重新
拉 `after_seq=0` 的完整快照。

三类 `reset_required` 场景与测试对应（[test_journal.py](../../tests/test_journal.py)）：

1. **容量截断**（`test_event_truncation_marks_flag_and_keeps_tail`）：单轮事件数
   超过 `max_events_per_turn` 时丢最旧、保尾部，`truncated=True`。客户端若已
   拿到 1..4 而游标之前的记录已被淘汰（首条留存 6 > 4+1），`after_seq=4` 命中
   规则①；若游标已推进到留存窗口内（`after_seq=6`），后续增量仍连续，**不**要求
   重置。`after_seq=0` 的完整快照即使截断也不置 `reset_required`——由调用方按
   `truncated` 标志自行决策。
2. **数据缺口**（`test_journal_sequence_gap_sets_reset_required`）：返回的事件
   序号没有从 `after_seq+1` 开始连续递增（如留存 1,2,4，`after_seq=2` 时期望 3
   实得 4）即命中规则②。正常轮次不会出现缺口，因为序号由编排层统一重排（见下节）。
3. **游标超前**（`test_cursor_ahead_of_journal_requires_reset`）：`after_seq`
   超出日志已知最大 `last_sequence`（或记录没有任何事件）时，客户端比日志更
   超前，增量续传无法校验，命中规则③。游标恰好等于最大序号表示「没有新事件」，
   返回空列表且**不**要求重置。

## 序号连续性：回放可信的前提

`sequence` 的口径是**每轮从 1 连续递增**（events.py 模块注释明确「供 SSE 断线
重连按序号续传 / 历史回放」，且 `raw` 逃生口不进 wire）。底层 SDK 自带的事件
可能带自己的 `turn_id` 与不连续的 `sequence`，所以 `ConversationRunner` 在写入
前**统一重排**：每个对外事件都经 `replace(raw_ev, turn_id=turn_id,
sequence=next_seq())` 用本轮的请求 `turn_id` 与单调计数器重新赋值
（`conversation.py` `#L824-L832`），`next_seq()` 每轮从 1 起严格递增。两个细节：

- **成功终态被扣住不占号**：收到 `turn.completed` 时先存下事件并 `break`，
  **不分配序号**——`session.checkpointed` 要先占下一个连续序号，最终
  `turn.completed` 再取再下一个（`#L811-L817`、`#L942-L946`）。这保证成功轮次
  的尾部序号序列是 `... checkpointed, completed` 且连续。
- **补发终态同样走 `next_seq()`**：失败 / 取消的补发终态事件（`terminal_event_for`）
  与消费方路径上的序号共用同一计数器，Journal 中不会出现重复或空洞的序号。

因此「Journal 内序号连续」是编排层的**不变量**而不是尽力而为；`get()` 的缺口
判定（规则②）只防意外，正常回放永远命中连续路径。字段级口径见
<!-- openwiki: broken internal link [../concepts/event-protocol.md] file "../concepts/event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
[统一事件协议 v1](../concepts/event-protocol.md)。

## 容量、淘汰与 running 保护

Journal 是**有界内存**结构，两个容量参数（构造参数，缺省见
`journal.py` `#L40-L41`）：

| 参数 | 缺省 | 超限行为 |
| --- | --- | --- |
| `max_turns` | 200（下限 1） | `_prune_locked()` 淘汰**已结束**的最旧记录 |
| `max_events_per_turn` | 2000（下限 10） | `append()` 丢最旧事件、保尾部最新上下文，置 `truncated=True` |

**淘汰绝不命中正在跑的轮次**是硬不变量：`_prune_locked()` 在 `start()` 与
`finish()` 后触发，逐条跳过 `status == "running"` 的记录，只淘汰已结束的
（`journal.py` `#L288-L298`）。`test_turn_eviction_keeps_running_turns` 验证了
`max_turns=2` 时旧记录被淘汰而 running 记录仍在。这也解释了为什么
`finish()` 必须容忍记录缺失：轮次跑完后可能在记账前就被后续轮次挤掉，此时
补一条空归属记录即可，主流程不受影响（`test_finish_on_evicted_record_does_not_raise`）。

归属校验同样是严格语义：`get()` 传入 `owner` 或 `key` 时，记录归属不符返回
`None`；**记录没留 owner/key 也不能被带过滤条件的查询命中**——不带归属参数的
查询才能看到它（`test_append_get_after_seq_and_owner_check` 末尾）。

## 快照隔离：写入与读取深拷贝

Journal 是旁路日志，必须保证「调用方改自己那份，污染不到内部；内部出问题，
打不断主流程」。实现集中在 `_safe_copy()`（`journal.py` `#L44-L62`）：

- 写入（`append` 的事件 wire 化、`finish` 的 `result`）与读取（`summary()` 的
  events / result、`get()` 返回的增量事件）都走 `_safe_copy` 深拷贝；
  `test_journal_snapshot_isolation` 验证了写入后改原对象、读取后改返回字典，
  都不会影响下一次 `get()`。
- 字段不可 `deepcopy` 时**退化为浅拷贝**（dict/list 复制顶层容器，其余原样），
  而不是抛异常：日志不因某个字段不可拷贝而打断主流程，回放接口也不因此 500
  （`test_uncopyable_payload_never_breaks_journal`）。退化时常见的「调用方改
  自己那份」仍被隔离，因为顶层容器已复制。
- 线程安全由单把 `threading.Lock` 保证：`append` / `get` / `stats` / `_prune`
  全部持锁，`test_journal_concurrent_append_and_read_thread_safe`
  （test_fault_matrix.py `#L1289-L1323`）用多线程写读验证无异常且终态完整。

## 消费方视角：turn_events 与平台回放接口

`ConversationRunner.turn_events(turn_id, after_seq=0, owner="", key="")` 直接
委托 `journal.get()`，返回 `None`（不存在 / 归属不符）或摘要 dict。平台侧的
`GET /v1/chat/turns/{turn_id}/events` 即对应这层语义，响应字段与
`TurnRecord.summary()` 对齐：

| 字段 | 含义 |
| --- | --- |
| `status` / `active` | 轮次状态；`active` 即 `status == "running"`，客户端据此判断「还在跑」还是「可回放终态」 |
| `events` | wire 格式事件列表（`to_wire()` 口径），`after_seq` 之后 |
| `first_sequence` / `last_sequence` | 留存窗口内的最小 / 最大序号，续传游标应推进到 `last_sequence` |
| `truncated` | 该轮事件是否发生过容量截断 |
| `reset_required` | 增量续传不可信，需重拉 `after_seq=0` 完整快照 |
| `result` | 成功轮次的 `reply` / `usage` / `chars` / `session_id` |
| `owner` / `key` / `error` | 归属与失败原因 |

1.0 公开 API 契约（test_public_api.py `#L47-L56`、`#L185-L207`）划清了承诺边界：
回放结果的**承诺字段**是 `turn_id / status / active / error / truncated /
event_count / first_sequence / last_sequence / created_at / updated_at / result /
events / reset_required`；`owner` 与 `key` 是**未承诺的内部字段**，传输层通常
会剥离，消费方不应依赖它们。同样，`max_turns` / `max_events_per_turn` 只是
Journal 的实现参数，**不在 1.0 承诺内**——客户端不应假设任何留存容量，只应
依赖 `truncated` / `reset_required` 信号做决策。

一次成功轮次的回放会看到 `text.delta` → … → `session.checkpointed` →
`turn.completed` 的完整序列，且 `result.reply` 与正文一致
（`test_success_journal_replays_full_terminal`，test_conversation.py `#L615-L631`）；
取消轮次回放到 `cancelled` 状态与 `turn.cancelled` 事件，且 `after_seq=100` 这类
超前游标返回空列表、他人 owner 查询返回 `None`
（`test_cancel_rejects_wrong_owner_and_journal_replays_events`，test_conversation.py
`#L575-L616`）。多读者增量续传的互不重叠口径见
`test_two_incremental_readers_get_disjoint_contiguous_sequences`
（test_fault_matrix.py `#L1242-L1271`）。

运维侧可经 `ConversationRunner.stats()["journal"]` 观察留存水位：`turns` 总数、
`active`（running 数）、`by_status` 分布与两个容量上限（`journal.py`
`#L269-L280`）。轮次计数守恒（0.8.4）：`turns_started ==
turns_completed + turns_failed + turns_cancelled + turns_interrupted +
turns_running`。

## 设计边界与扩展点

- **不落盘**：Journal 是进程内有界留存，重启即失忆；持久化回放（历史归档、
  跨进程）不在它的职责内。
- **默认容量即可用**：200 轮 × 2000 事件/轮的缺省面向单机调试与短留存；生产
  调参应同时评估淘汰频率与 `reset_required` 命中率。
- **可注入替换**：`ConversationRunner(journal=...)` 允许业务层共享或替换
  Journal 实例（如多 runner 共享一个留存窗口）；替换实现需保持 `has / start /
  append / finish / get` 的语义，尤其 `get()` 的三类 `reset_required` 判定与
  running 保护。
- **只读监控**：`active_turns()` / `stats()` / `clear()` 供监控与测试重置使用，
  不参与回放判定。
