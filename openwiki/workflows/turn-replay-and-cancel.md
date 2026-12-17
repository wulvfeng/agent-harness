---
type: workflow
title: "工作流：轮次取消、断线重放与 Journal 运维"
description: "ConversationRunner.cancel(turn_id) 的线程安全取消闭环、TurnJournal 的有界留存与快照隔离、after_seq 增量回放契约与 reset_required 三类不连续的运维口径。"
tags: [turn-cancel, event-replay, turn-journal, turn-id, duplicate-turn, interruption]
sources:
  - id: openwiki-source-90fd63893ad1e1beda9b0fa4
    resource: repo://src/agent_harness/conversation.py
  - id: openwiki-source-a69111bcdc3a199f30bc3cef
    resource: repo://src/agent_harness/errors.py
  - id: openwiki-source-90cc13fbc66c2f4d3c13d9df
    resource: repo://src/agent_harness/journal.py
  - id: openwiki-source-631fedd033aa8e75060835bd
    resource: repo://tests/test_conversation.py
  - id: openwiki-source-844b0c61648534bfab5dfe60
    resource: repo://tests/test_fault_matrix.py
  - id: openwiki-source-fedd8e7044407c7c5053e7d3
    resource: repo://tests/test_journal.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
---

# 工作流：轮次取消、断线重放与 Journal 运维

本页覆盖统一事件协议中「轮次」维度的两条运维通路：**主动取消**（网页/任务系统
随时中止一轮执行）与**断线重放**（消费方断流后用 `after_seq` 游标取回缺失增量）。
两者都依赖同一个贯穿全链路的 `turn_id`：取消按它定位活跃轮次，回放按它取回事件。
轮次编排本身的完整生命周期见 [对话轮次](conversation-turn.md)，事件字段口径见
[统一事件协议](../concepts/event-protocol.md)，编排器整体职责见
[对话编排](../architecture/conversation-orchestration.md)。

## turn_id 贯穿全链路

`TurnRequest.turn_id` 由调用方（网页/任务系统）生成，可留空：留空时
`ConversationRunner.stream()` 自动生成一个仅本进程可见的 UUID
（见 `src/agent_harness/conversation.py` 中 `TurnRequest` 的注释与
`stream()` 开头逻辑）。无论来源如何，runner 在写入事件前会把每个对外事件
`replace(raw_ev, turn_id=turn_id, sequence=next_seq())`——忽略底层 SDK 自带的
turn_id 与不连续 sequence，保证 Journal 中每轮序号从 1 连续递增、且全部事件
归属同一个请求 turn_id。这一重排是 `after_seq` 增量回放能成立的前提。

### DuplicateTurnError 防重

`stream()` 入口处先做防重检查：请求的 `turn_id` 只要命中活跃轮次表
`self._active` **或** Journal 留存（`journal.has()`，含活跃与已结束未淘汰的
记录），立即抛 `DuplicateTurnError`（`errors.py` 中 `kind = "duplicate"`），
不会启动第二轮执行。自动生成 ID 时同样以「活跃 ∪ Journal」为命名空间做碰撞
规避。Journal 侧 `start()` 对重复 turn_id 直接忽略、不覆盖已有记录，双层守住
一致性。`test_duplicate_turn_id_rejected`（tests/test_fault_matrix.py）验证了
已完成轮次与活跃轮次两种重复场景都被拒绝、且原记录不被改写。

## 取消闭环：cancel(turn_id) 的线程安全路径

`ConversationRunner.cancel(turn_id, *, owner="", key="")`（conversation.py，
约 L1109）是线程安全的：可从 HTTP/任务线程调用。

1. **定位与归属校验**：在 `_active` 表按 turn_id 查活跃轮次；`owner`/`key`
   非空时必须匹配，不匹配返回 False。轮次已结束（已从 `_active` 摘除）
   或不存在的 ID 一律返回 False——已完成的轮次不能再取消。
2. **先中止输入桥，再置取消事件**：若本轮启用了用户输入（1.1.3 口径），
   先 `bridge.abort()` 唤醒可能阻塞在审批 handler 里的 SDK 线程，再设置
   取消事件。此后任何迟到的 `answer_user_input()` 都会被拒绝，避免
   「显示已取消但 SDK 收到允许」。
3. **跨事件循环派发**：若当前正处在该轮所属事件循环上，直接 `event.set()`；
   否则通过 `active["loop"].call_soon_threadsafe(event.set)` 把置位投递回
   执行循环；loop 已关闭或投递抛 RuntimeError 时返回 False。

取消信号在轮次的两个阶段分别被消费：

- **排队/取租约阶段**：`_acquire_session()` 用 `asyncio.wait` 同时等待池租约
  获取与 `cancel_event.wait()`，排队时被取消可立即退出，并通过
  `_release_acquire_task` 释放可能已拿到的租约（否则该会话会永久 busy）。
  `test_cancel_while_waiting_for_session_lease` 验证取消排队者不影响已持有
  租约的轮次。
- **流式阶段**：`_TurnEventPump.next()` 把取消事件与 SDK 事件流、用户输入
  队列三方竞速；取消优先时先 `bridge.abort()` 再限时关闭事件流
  （避免「pump 等流收尾 → 流等审批线程 → 审批线程等 abort」的循环等待），
  然后抛内部信号 `_UserCancelled`。

```mermaid
sequenceDiagram
    participant CT as "调用方线程 (HTTP/任务)"
    participant RN as "ConversationRunner.cancel"
    participant EV as "asyncio.Event (执行循环)"
    participant PM as "_TurnEventPump.next"
    CT->>RN: "cancel(turn_id, owner, key)"
    RN->>RN: "校验 _active 与 owner/key 归属"
    RN->>RN: "bridge.abort() 中止本轮输入桥"
    alt "同事件循环"
        RN->>EV: "event.set()"
    else "跨线程"
        RN->>EV: "loop.call_soon_threadsafe(event.set)"
    end
    PM->>EV: "竞速等待 cancel_event"
    EV-->>PM: "取消置位"
    PM->>PM: "abort 输入桥并 aclose 事件流"
    PM-->>RN: "抛 _UserCancelled"
    RN-->>CT: "yield turn.cancelled 后抛 HarnessCancelledError"
```

取消信号传播：从跨线程置位到流内竞速、再到终态事件交付的完整时序。

`stream()` 捕获 `_UserCancelled`（或外层 `except` 捕获排队阶段取消）后：
写入带 `data["phase"]` 的 `turn.cancelled` 事件（reason="user"）、
`journal.finish(turn_id, "cancelled", ...)`、指标 `turns_cancelled += 1`，
先 yield 终态事件再抛 `HarnessCancelledError`。失败/取消终态之后**不会**产生
`session.checkpointed` / `turn.completed`，也不落 checkpoint（测试断言
`manager.checkpoints == []`）。

### 终态记账的不可逆性

`terminal_recorded` 标志保证终态只记一次：一旦写入指标与 Journal，后续
消费方关闭或异常不得改写终态，cancel 也无法再命中该轮。成功路径在交出
`session.checkpointed` / `turn.completed` **之前**先记账（消费方可能在收到终态
后立即停止迭代）；`account_cancelled` / `account_failed` /
`account_interrupted` 均幂等。

## 消费方提前关闭：interrupted 只记账

消费方对生成器提前 `aclose()`（如断网后不再消费）触发 `GeneratorExit`：
runner 走 `account_interrupted("消费方提前关闭")`——只写 Journal 状态
`interrupted` 与指标 `turns_interrupted`，**不向已关闭的消费方 yield 任何事件**
（对外不可见）。外部任务取消（`asyncio.CancelledError`）同理只记账不再 yield。
`test_interrupted_metrics`（tests/test_fault_matrix.py）验证了该口径。
配合成功路径的「先记账后交事件」，轮次计数守恒：
`turns_started == turns_completed + turns_failed + turns_cancelled
+ turns_interrupted + turns_running`（`test_metrics_conservation`）。

## TurnJournal：有界内存日志

`TurnJournal`（`src/agent_harness/journal.py`）是 runner 旁的**旁路**日志：
有界内存、不落盘、线程安全（`threading.Lock`），供断线重连与事后排查。
`ConversationRunner` 默认自建一个 Journal，也可注入自定义实例
（`ConversationRunner(journal=...)`）。

边界与默认值：

- **容量**：默认 `DEFAULT_MAX_TURNS = 200` 轮、
  `DEFAULT_MAX_EVENTS_PER_TURN = 2000` 事件/轮（构造参数下限分别为 1 与 10）。
- **事件截断保尾部**：单轮事件超过上限时丢最旧事件、保留最新上下文，并置
  `truncated=True` 供消费方决策；游标早于留存起点的增量请求会被判为
  `reset_required`（见下节）。
- **轮次淘汰保 running**：`_prune_locked()` 只淘汰已结束（非 `running`）的
  最旧记录，正在跑的轮次永不被淘汰。
- **重复 start 不覆盖**：已有记录（活跃或已结束）时 `start()` 直接返回。
- **finish 永不抛**：记录可能已被淘汰（或从未 start）——`finish()` 会补建一条
  空归属记录（owner/key 为空串），旁路日志不能打断主流程；该补建记录不带
  owner/key，因此带归属过滤的查询不会命中它。
- **快照隔离**：`append()` 写入与 `get()` 读取都做 `_safe_copy`（深拷贝）；
  字段不可 `deepcopy` 时退化为浅拷贝（复制顶层容器），保证日志既不打断主流程
  也不让回放接口 500。调用方改自己拿到的事件/结果不会污染 Journal
  （`test_journal_snapshot_isolation`、`test_uncopyable_payload_never_breaks_journal`）。

**1.0 承诺边界**：`TurnRecord` 上的 `owner` / `key` 归属字段与带归属过滤的
`get()` 属于内部字段/内部契约，不纳入 1.0 兼容性承诺；对外承诺的是平台接口
`GET /v1/chat/turns/{turn_id}/events?afterSeq=N` 的响应形态与状态口径。

## after_seq 增量回放与 reset_required

`ConversationRunner.turn_events(turn_id, *, after_seq=0, owner="", key="")`
直接委托 `journal.get()`，返回摘要 + `events`（wire 格式）+ 游标语义字段：
`status`（`running / completed / failed / cancelled / interrupted`）、
`active`、`first_sequence` / `last_sequence`、`truncated`、`reset_required`、
`result` 等。`after_seq=0` 返回完整快照；`after_seq>0` 只返回序号大于游标的
事件，供断线客户端续传。

`after_seq>0` 时 Journal 同时识别**三类序号不连续**并置
`reset_required=True`，提示客户端重新拉 `after_seq=0` 的完整快照：

1. **容量截断**：游标之前的记录已被淘汰（留存的首个序号 > after_seq+1）；
2. **数据缺口**：返回的事件序号没有从 after_seq+1 开始连续递增（如 1,2,4 缺 3）；
3. **游标超前**：after_seq 超过日志已知最大序号（客户端比日志更超前，续传
   无法校验）——包括空记录场景。

注意两个「不要求重置」的边界：`after_seq=0` 的完整快照即使 `truncated=True`
也不置 reset（由调用方按 truncated 自行处理）；游标恰好等于最大序号或已拿到
留存起点（如截断后 `after_seq=6` 续 7）时增量仍连续，不需要重置。

```mermaid
stateDiagram-v2
    direction LR
    state "消费方回放游标" as C {
        [*] --> Snapshot: "after_seq=0 完整快照"
        Snapshot --> Streaming: "按 last_sequence 续传"
        Streaming --> Streaming: "get(after_seq) 增量连续"
        Streaming --> Stale: "容量截断 / 序号缺口 / 游标超前"
        Stale --> Snapshot: "reset_required=True 重拉完整快照"
    }
```

回放游标状态机：增量续传只在序号连续时成立，三类不连续都收敛为「重拉快照」。
对应测试：`test_event_truncation_marks_flag_and_keeps_tail`、
`test_journal_sequence_gap_sets_reset_required`、
`test_cursor_ahead_of_journal_requires_reset`（tests/test_journal.py）。

## 运维要点

- `stats()` 汇总 Journal 容量与状态分布（`turns` / `active` / `by_status` /
  `max_turns` / `max_events_per_turn`），另有 `active_turns()` 列出当前活跃
  轮次（不含事件正文），可用于排查「轮次是否还在跑」。
- 成功轮的 Journal 回放包含完整终态链（`text.delta … session.checkpointed →
  turn.completed`）与 `result.reply`（`test_success_journal_replays_full_terminal`、
  `test_journal_replays_events` 类用例）。
- 取消闭环的端到端验证见 `test_cancel_active_turn_yields_cancelled_and_no_checkpoint`
  与 `test_cancel_rejects_wrong_owner_and_journal_replays_events`
  （tests/test_conversation.py）：先收到 `turn.cancelled` 事件、再抛
  `HarnessCancelledError`、不 checkpoint，且 Journal 状态与回放一致。
