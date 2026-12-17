---
type: workflow
title: 工作流：一轮对话的端到端编排（ConversationRunner.stream）
description: 以时序图走通 runner.stream() 全链路——turn_id 防重、可取消的池租约获取、resume_detailed、技能注入与提示词拼装、TerminalPolicy 消费事件流、checkpoint 落盘、session.checkpointed 与 turn.completed 的严格顺序，以及失败/取消/中断的补发终态与异常路径。
tags: [conversation-runner, turn-lifecycle, terminal-policy, turn-journal, cancellation, execution-phase, metrics]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
---

# 工作流：一轮对话的端到端编排（ConversationRunner.stream）

本页走通 `ConversationRunner.stream()` 的一次完整执行：从 `turn_id` 防重注册，到
池租约、会话恢复、技能注入、提示词拼装、事件流消费、checkpoint 落盘，最后到
`session.checkpointed` → `turn.completed` 的严格交出顺序；再覆盖失败 / 取消 /
中断时的补发终态、异常保真与 finally 清理。组件职责全景见
[会话编排层](../architecture/conversation-orchestration.md)，事件协议字段见
[事件协议](../concepts/event-protocol.md)，历史回放的拼装规则见
[上下文交接](../concepts/context-handoff.md)。

## 输入：TurnRequest 的结构化契约

`stream()` 不接收拼好的提示词，而是接收一个结构化 `TurnRequest`
（[conversation.py](../../src/agent_harness/conversation.py)）：

- `prompt` 是用户原文；`history` 是**独立参数**（换基座 / 换模型 / 压缩换线程时由
  业务层准备的历史正文）。包内自己拼提示词，不再依赖「用户提示词里是否含某段
  中文标记」来反解析有没有历史回放。
- `skills` 是技能根元组；`timeout` 仅在**非 None** 时才透传给会话流式接口
  （`iter_session_events` 的 `timeout` 关键字）；`task_context` 可传结构化任务
  上下文，合并后随 checkpoint 持久化。
- `turn_id` 由调用方生成并贯穿全链路（用于主动取消与事件回放）；留空时 runner
  自动生成一个仅本进程可见的 ID，并循环重试直到不与活跃轮次或 Journal 冲突。
- `allow_user_input`（默认 False）开启后，本轮可能在事件流中途产出
  `user.input.request` 并阻塞等待 `answer_user_input()` 回答；无人值守任务必须
  保持 False。

## 主链路时序

下图是成功路径的完整时序（阶段名对应 `ExecutionPhase` 枚举值）：

```mermaid
sequenceDiagram
    autonumber
    participant C as Caller
    participant R as ConversationRunner
    participant P as RuntimePool
    participant M as SessionManager
    participant TP as TerminalPolicy
    participant J as TurnJournal

    C->>R: stream(owner, key, backend, request)
    R->>R: turn_id 防重检查，登记 _active，journal.start
    R->>P: release_idle 空闲回收（sweep_idle 时）
    R->>P: session 租约获取（可取消，phase=acquire）
    P-->>R: 独占租约 lease，manager 归本轮独占
    R->>M: resume_detailed(key, backend, config, ...)（phase=resume）
    M-->>R: result（chat, resumed, reason, context, task_context）
    R->>M: apply_skills 与 enforce_skill_selection（phase=skills，失败只告警）
    R->>R: _compose_prompt 拼提示词（任务上下文、历史回放或滚动摘要、用户原文）
    R->>M: iter_session_events 取流，_TurnEventPump 取数（phase=streaming）
    M-->>R: text.delta 等事件
    R->>TP: accept 逐条事件（首个终态定案）
    TP-->>R: turn.completed 定案，成功终态被扣住不交出
    R->>M: checkpoint(key, chat, context, task_context)（phase=checkpoint）
    M-->>R: state 落盘成功
    R->>J: 记指标、journal.finish(completed)、record 两条事件
    R-->>C: yield session.checkpointed
    R-->>C: yield turn.completed
    R->>R: finally 先关事件流再关会话（phase 不改写）
```

图注：成功路径从 turn_id 防重到 `session.checkpointed` → `turn.completed` 的完整
时序；`journal.finish` 与两条事件的 `record` 都发生在 yield 之前。

## 逐段拆解

### 1. turn_id 防重与登记（startup）

`stream()` 入口先做防重：调用方显式传入的 `turn_id` 若已存在于 `_active`
（正在跑）或 `journal.has()`（已结束但仍在 Journal 留存窗口内），直接抛
`DuplicateTurnError`，**任何状态都不改动**；留空则生成随机 ID 并循环直到不冲突
（`tests/test_fault_matrix.py` 的 `test_duplicate_turn_id_rejected` 两个分支都验证
了这一点）。随后：

- `metrics.turns_started += 1`（轮次计数守恒的入口，见下文）；
- 局部闭包初始化：`terminal_recorded = False`（终态一次性承诺）、`seq_counter = 0`、
  `phase = ExecutionPhase.STARTUP`、`cancel_event`；
- 登记 `self._active[turn_id]`（owner/key/事件/事件循环/创建时间），供 `cancel()`、
  `answer_user_input()`、`active_turns()` 寻址；
- `journal.start(turn_id, owner, key)` 建 Journal 记录（状态 `running`）。

### 2. 指纹、空闲回收与可取消租约（acquire）

进入 `AsyncExitStack` 后，`phase` 切到 `ACQUIRE`。前置动作：

- `fp = config_fp or config_fingerprint(config)`——指纹口径由
  [config.py](../../src/agent_harness/config.py) 单一事实源提供；
- `sweep_idle=True` 时先 `pool.release_idle()` 回收空闲槽位（失败只告警，不影响
  本轮）；`Path(cwd).mkdir(parents=True, exist_ok=True)` 准备工作目录。

租约获取走模块级 `_acquire_session()`：它把 `pool.session(...)` 的 `__aenter__`
与 `cancel_event.wait()` 一起丢进 `asyncio.wait(FIRST_COMPLETED)`，因此**排队等待
阶段点停止也能立即退出**。取消路径由 `_release_acquire_task()` 兜底——即使外层
被取消，只要 enter 任务已完成或恰好返回了租约，也必须调用 `cm.__aexit__` 释放
池槽位，否则该会话会永久卡在 busy。拿到租约后 `stack.push_async_exit(...)` 把
释放挂到退出栈上。池的串行/并行/容量语义见
[会话编排层](../architecture/conversation-orchestration.md) 的池化小节
（`RuntimePool.session` 租约、串行/并行、容量淘汰与 `config_fp` 重建）。

### 3. 输入桥绑定与 resume_detailed

拿到**独占租约之后**才创建并绑定本轮 `UserInputBridge`（`allow_user_input=True`
时）：同会话排队的下一轮若在排队阶段就 `set_bridge`，会把正在执行轮次的审批请求
抢到自己身上。Router 归 SessionManager 所有（跨轮复用同一个对象），每轮只替换
Router 上的 Bridge。

随后 `phase = RESUME`，调 `manager.resume_detailed(key, backend=..., config=...,
cwd=..., model=..., sandbox=..., skills=roots, user_input_handler=...)`。注意
`user_input_handler` 是**显式传参**：允许交互传 Router，不允许交互显式传 None，
以便关闭同一运行时上可能残留的处理器（交互模式开→关切换时 DSH/Codex 都需要收到
「关闭」信号）。返回的 `result` 携带 `chat / resumed / reason / context /
task_context / previous_backend`，恢复判定细节见
[会话编排层](../architecture/conversation-orchestration.md) 与
[上下文交接](../concepts/context-handoff.md)。

### 4. 技能注入与提示词拼装（skills）

`phase = SKILLS` 后先 `_apply_skills(chat, roots)`：每轮**无条件**调
`apply_skills`（空列表也调，清残留），再逐轮 `enforce_skill_selection` 收敛开关；
两者失败只累加 `skill_apply_failures` 并告警，绝不中断整轮。返回的报告
（`requested / visible / suspended / missing / reason`）会进 `session.checkpointed`
事件；SDK 把「注入根目录名」误算进 missing 的口径噪音会被剔除。

接着合并任务上下文（`result.task_context` 与 `request.task_context` merge），
由 `_compose_prompt()` 按恢复判定拼装：

- **续接成功（resumed=True）**：直接用 `prompt`，原生上下文已含历史；但若传了
  `history` 仍在结果里确认 `history_applied=True`，供主机清除快照。
- **新建会话**：按「任务上下文 → 历史回放（优先）/ 滚动摘要」顺序前置，摘要用
  `SUMMARY_PREFIX / SUMMARY_SUFFIX` 包裹旧上下文。

拼装结果决定 `history_injected / summary_injected / task_injected` 三个指标计数。

### 5. 事件流消费：TerminalPolicy + _TurnEventPump（streaming）

`phase = STREAMING`。`iter_session_events(chat, effective_prompt, backend=...,
**stream_kwargs)`（strict 默认 True）产出统一 `AgentEvent`；`request.timeout`
非 None 时透传。取数不走普通的 `async for`，而是 `_TurnEventPump`：它把 SDK
原始事件流、用户输入队列（若启用）与 `cancel_event` 三方一起 `asyncio.wait`，
取消优先并抛 `_UserCancelled`。

终态规则统一交给 `TerminalPolicy`（[terminal.py](../../src/agent_harness/terminal.py)，
与 StepRunner 共用的唯一终态真相源）：

- `accept()` 对**第一个** `turn.completed / turn.failed / turn.cancelled` 定案，
  其后的事件一律拒收（不再外发、不再记账、不进 Journal）——行为异常 SDK 在
  done 之后补发的 delta / 工具事件 / 重复终态不会污染最终正文与 Journal。
- 收到 `turn.completed` 时成功终态被**扣住**（`terminal_event` 暂存、不分配序号、
  立即 break），因为 checkpoint 还没落盘；收到 `turn.failed / turn.cancelled`
  则当场记账（`account_failed / account_cancelled`）并 yield。
- 对外事件统一 `replace(turn_id=请求 turn_id, sequence=next_seq())`：忽略底层
  SDK 自带的 turn_id 与不连续 sequence，保证 Journal 可回放、序号每轮从 1 连续。
- `text.delta` 累计 `delta_chars / delta_parts`，首个 delta 记 `first_token_ms`。

流结束后的分支：

- **失败/取消终态已交付**：`policy.resolve(stream_iter)` 限时 drain 取回上游原始
  异常，保证「异常类型与已提交终态一致」——一致则原样抛出（保留 `TimeoutError` /
  `HarnessIncompleteTurnError` 等分类），冲突则抛与终态一致的异常并用异常链保留
  原始诊断，避免调用方按异常类型判断结果时与 Journal / 指标矛盾。
- **缺失终态**：strict 下不应到达，保守抛 `HarnessIncompleteTurnError`，不把半截
  执行当成功。
- **成功终态**：`detach_active()` 先把本轮从 `_active` 摘掉——此后落盘期间不再接受
  取消；`reply_text` 缺失时用已收增量兜底，再滚动更新上下文摘要（`append_turn`，
  新建会话且带完整历史回放时摘要从本轮重新起算）。

### 6. checkpoint 与终态顺序（checkpoint）

`phase = CHECKPOINT`，`manager.checkpoint(key, chat, context=new_context,
task_context=task_for_state)` 落盘；失败时累加 `checkpoint_failures` 并把原始异常
（如 `OSError`）原样上抛——由外层统一处理（见下文），**绝不产生
`session.checkpointed` / `turn.completed`**。

落盘成功后，顺序是硬性的：

1. 构造 `session.checkpointed`（携带 session_id、resumed、resume_reason、注入
   标记、usage、chars、reply、skills 报告、duration_ms、first_token_ms），占一个
   连续序号；
2. 给扣住的成功终态重新分配序号；
3. **先记账**：`terminal_recorded = True`、成功指标、`journal.finish(completed)`、
   两条事件的 `record`——消费方可能在收到事件后立即停止迭代，不能漏记或改写终态；
4. **再交出**：先 `yield session.checkpointed`，最后 `yield turn.completed`
   （业务层据此再发前端 `done`）。生成完成 ≠ 会话已保存，这个顺序就是给业务层
   的语义承诺。

### 7. finally 清理（cleanup 语义，但不改 phase）

内层 `finally` 的顺序与约束：

1. 先 `release_ui()` 中止本轮输入桥——阻塞在审批 handler 里的 SDK 线程必须被
   唤醒，否则关流 / 关会话可能被它卡住；
2. `pump.aclose()` 关事件泵（未完成的 `__anext__` 任务限时取消；超时的任务登记为
   孤儿并保留引用，`orphan_pump_stats()` 可观测）；
3. `policy.close(stream_iter)` 显式关上游流（触发其 finally 收尾，不依赖 GC）；
4. 限时 `chat.__aexit__` 关会话。

**这里不能改写 phase**——否则 checkpoint 阶段抛出的异常会被误标成 cleanup。清理
自身的异常只记日志、不外抛。若关闭超时或策略/泵标记 `close_failed`，本轮的运行时
**不再复用**：`await self._pool.invalidate(owner_s, key_s)` 交给池淘汰，避免下一次
会话踩坏可能已损坏的 SDK 状态。最外层 `finally` 兜底 `release_ui()` +
`detach_active()`，保证活跃表与输入桥在任何路径下都不残留。

## 失败 / 取消 / 中断：补发终态与异常保真

`ExecutionPhase`（`acquire / startup / resume / skills / streaming /
checkpoint / cleanup`）写进补发终态事件的 `data["phase"]`，让消费方能区分「模型
本身执行失败」与「模型已生成完但状态保存失败」。外层 `except BaseException` 分四路：

- **`_UserCancelled`**（排队 / 取租约 / 流中途被取消）：补发带 phase 的
  `turn.cancelled`，`account_cancelled` 记账，yield 后抛 `HarnessCancelledError`。
  流内取消在 `streaming` 阶段、租约阶段在 `acquire` 阶段，phase 值不同。
- **`GeneratorExit`**（消费方提前 `aclose()`）：只走 `account_interrupted()`——
  Journal 记 `interrupted`、`turns_interrupted += 1`，**不向已关闭的消费方发任何
  事件**。
- **`asyncio.CancelledError`**（外部任务取消）：此时再 yield 有风险，只
  `account_cancelled()` 记账，不外发事件。
- **其余异常**（acquire / resume / skills / checkpoint 等流外阶段失败，或流内未
  产出终态）：`terminal_event_for()` 按异常构造统一的 `turn.failed`（`HarnessCancelledError`
  则构造 `turn.cancelled`），`data` 携带 `error / error_type / turn_id / phase`；
  记账后 yield，随后**原始异常原样抛出、不改写类型**。因此 checkpoint 写入失败时
  调用方既看到 `phase="checkpoint"` 的失败事件，也拿到原始 `OSError`
  （`tests/test_conversation.py` 的 `test_checkpoint_failure_blocks_completion_signal`
  与 `tests/test_fault_matrix.py` 的 `test_checkpoint_failure_emits_failed_with_phase`
  分别验证了事件层与异常保真）。

关键不变量：**失败 / 取消路径绝不产生 `session.checkpointed` / `turn.completed`**；
失败终态的轮次也不会执行 checkpoint（`test_failed_terminal_raises_without_checkpoint`
断言 `manager.checkpoints == []`）。

## 取消、幂等与终态一次性承诺

- `cancel(turn_id, owner=, key=)` 是线程安全的：归属不符返回 False；命中活跃轮次
  时先 `bridge.abort()`（迟到回答随即被拒），再置 `cancel_event`（跨事件循环时
  `call_soon_threadsafe`）。
- 幂等由两层共同保证：`terminal_recorded` 一次性承诺——终态一旦记账（写指标 +
  `journal.finish`），`account_cancelled / account_failed / account_interrupted`
  再进来都直接返回；`detach_active()`——成功终态在 checkpoint 前先摘出 `_active`，
  失败/取消记账时也会摘出。因此**完成后的 cancel 一律返回 False 且不改写
  Journal**（`test_cancel_after_completion_keeps_completed_journal`、
  `test_cancel_inside_completed_event`、`test_rapid_repeated_cancel_is_idempotent`）。
- 取消窗口覆盖全链路：排队等租约（`_acquire_session` 内监听）、流式等待
  （`_TurnEventPump` 内监听）、流结束后进入 checkpoint 前 `detach_active()` 关闭
  窗口。

## 轮次计数守恒与指标

`stats()` 承诺守恒公式（`test_metrics_conservation` 对完成 / 失败 / 中断三种路径
逐一校验）：

```text
turns_started == turns_completed + turns_failed + turns_cancelled
              + turns_interrupted + turns_running
```

成立的原因是两条机制的叠加：`terminal_recorded` 保证终态只记一次账（后续提前
关闭 / 外部取消 / 异常都不得改写终态），终态定案后不再接受事件保证不会重复计数；
`turns_running` 即 `len(self._active)`，与 `detach_active` 的摘除时机一一对应。

`ConversationMetrics` 的耗时口径：`first_token_ms` 取首个 `text.delta` 到达时刻
（聚合为 `avg_first_token_ms / max_first_token_ms`），整轮 `elapsed_ms` 计入
`turn_ms_total / turn_ms_max`（`avg_turn_ms` 按 `turns_completed` 归一）；
`resume_rate = resumed / (resumed + fresh)`，`resume_reasons` 按 reason 冒号前
标签聚合新建原因（`_record_resume`）。`stats()` 另附池快照、Journal 统计与孤儿泵
观测（`orphan_pump_stats()`）。

## 事件回放与取消的对外接口

- `turn_events(turn_id, after_seq=, owner=, key=)`：从 `TurnJournal` 取轮次状态与
  `after_seq` 之后的事件；序号连续性被破坏（容量截断 / 缺口 / 游标超前）时置
  `reset_required=True`，客户端应全量重拉。回放语义见
  [会话编排层](../architecture/conversation-orchestration.md) 的 TurnJournal 小节。
- `answer_user_input(turn_id, request_id, ...)`：提交用户回答（线程安全，HTTP
  线程可调用）；轮次已结束、归属不符、已请求取消（`cancel_event` 已置位）或桥已
  abort 时都返回 False。
- `active_turns()` / `stats()`：活跃轮次摘要与监控快照（不含事件正文）。

## 配置与调优点

| 参数 | 作用 |
| --- | --- |
| `handoff_chars`（默认 4000） | 滚动上下文摘要上限；0 表示禁用摘要并清空 context |
| `acquire_timeout` | 租约排队等待上限（None 不限）；传给 `pool.session(timeout=...)` |
| `sweep_idle`（默认 True） | 每轮开始前回收空闲槽位 |
| `keep_system_skills` | `enforce_skill_selection` 是否保留系统技能 |
| `journal` | 注入自定义 `TurnJournal`（默认自建，有界内存不落盘） |
| `terminal_drain_grace` / `close_timeout`（默认 5.0s） | 终态后 drain 宽限与各类关闭限时 |

`examples/quickstart.py` 展示的是不经过 Runner 的裸 `chat.stream()` 路径（直接
消费 `StreamChunkSpec`）；走编排层的完整调用形态（池 + Runner + TurnRequest）见
模块 docstring 与 [会话编排层](../architecture/conversation-orchestration.md)。

## 聚焦测试

- `tests/test_conversation.py`：成功路径的事件顺序与序号连续性、checkpoint 失败
  阻断完成信号、技能注入容错、取消与 Journal 回放、提前关闭计数。
- `tests/test_fault_matrix.py`：终态恰好一次、双终态只认首个、done 后补发 delta
  被拒、异常保真（TimeoutError / IncompleteTurnError）、取消幂等、计数守恒、
  终态后上游阻塞不挂死、消费方 done 后关闭仍记成功。