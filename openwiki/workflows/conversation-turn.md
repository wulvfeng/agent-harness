---
type: workflow
title: 工作流：ConversationRunner 轮次编排
description: 描述一轮对话的完整生命周期——池租约获取、resume_detailed 判定与用户输入桥绑定、上下文与技能注入、_TurnEventPump 三路竞速取流、TextAccumulator 分段正文累计、终态严格校验、checkpoint 落盘、session.checkpointed 与 turn.completed 的顺序保证，含 TurnRequest 结构化输入、cancel 取消、ExecutionPhase 失败阶段、终态后 drain 取回原始异常、DuplicateTurnError 与 stats() 指标。
tags: [conversation-runner, turn-lifecycle, terminal-policy, cancellation, context-injection, checkpoint, event-pump]
sources:
  - id: openwiki-source-23775c3de52f3ab95a13cb8b
    resource: repo://README.md
  - id: openwiki-source-730afcb9bc96c9407cbf00aa
    resource: repo://src/agent_harness/__init__.py
  - id: openwiki-source-5741d26d4a4fcfa18b53ed26
    resource: repo://src/agent_harness/config.py
  - id: openwiki-source-90fd63893ad1e1beda9b0fa4
    resource: repo://src/agent_harness/conversation.py
  - id: openwiki-source-a69111bcdc3a199f30bc3cef
    resource: repo://src/agent_harness/errors.py
  - id: openwiki-source-90cc13fbc66c2f4d3c13d9df
    resource: repo://src/agent_harness/journal.py
  - id: openwiki-source-713a3c1614256d77398f1f66
    resource: repo://src/agent_harness/session.py
  - id: openwiki-source-e905527871d40f0e8ebdd80a
    resource: repo://src/agent_harness/terminal.py
  - id: openwiki-source-701c255d2520a0d196ac350f
    resource: repo://src/agent_harness/user_input.py
  - id: openwiki-source-631fedd033aa8e75060835bd
    resource: repo://tests/test_conversation.py
  - id: openwiki-source-844b0c61648534bfab5dfe60
    resource: repo://tests/test_fault_matrix.py
  - id: openwiki-source-e57c0cc30106f6c130e549d1
    resource: repo://tests/test_public_api.py
  - id: openwiki-source-604258050ac626a2f402fe05
    resource: repo://tests/test_user_input.py
verified:
  - by: openwiki/0.10.0
    at: 2026-12-16T16:17:32.625Z
generated: { by: "openwiki/0.10.0", at: "2026-12-16T16:17:32.625Z" }
---

# 工作流：ConversationRunner 轮次编排

`ConversationRunner`（[conversation.py](../../src/agent_harness/conversation.py)）是
一轮对话的**统一编排器**：本地聊天与容器聊天曾经各自复制同一套生命周期
（取池租约 → resume → 注入上下文 → 技能收敛 → 流式事件 → 终态检查 →
checkpoint → done），任何策略调整都要改两处且容易漂移。0.7.0 起这段编排收进
包内单一实现，业务层只负责「参数来源 + 传输」——组装 `TurnRequest`、把
`AgentEvent` 转成前端 wire 格式。

本页按当前源码口径描述一轮从进入到收尾的完整顺序、取消与失败分支、以及
支撑这些顺序的关键机制。池的租约细节见
[会话编排层：RuntimePool 与 TurnJournal](../architecture/conversation-orchestration.md)，
事件字段口径见 [统一事件协议 v1](../concepts/event-protocol.md)；
TurnJournal 的有界回放与断线重连续传口径见
[会话编排层的 TurnJournal 一节](../architecture/conversation-orchestration.md#turnjournal有界回放日志)。

## 入口：TurnRequest 结构化输入

业务层传给 `runner.stream()` 的是一轮的结构化输入，而不是拼好的提示词字符串：

```python
runner = ConversationRunner(pool, handoff_chars=4000, acquire_timeout=600)

request = TurnRequest(
    prompt="继续修改第四章",            # 用户原文，包内不再反解析标记
    history="",                        # 独立的历史回放正文
    skills=("/sessions/u/.skills/xxx",),
    timeout=None,                      # 透传给会话 stream 的超时
    task_context={"stage": "第四章修改"},
    turn_id="",                        # 留空由 runner 生成
)
async for ev in runner.stream(
    owner=user_key, key=session_key, backend="codex",
    config=cfg, cwd=workspace, model=model, sandbox="workspace-write",
    request=request, config_fp="",
):
    ...
```

`TurnRequest` 的字段划分是这套编排的**结构化输入**基础：

| 字段 | 语义 |
| --- | --- |
| `prompt` | 用户原文。包内自己拼提示词，**不依赖「用户提示词里是否含某段中文标记」来猜有没有历史回放** |
| `history` | 独立的历史回放正文（换基座 / 换模型 / 压缩换线程时由业务层准备），与 `prompt` 分离 |
| `skills` | 技能根目录元组；空值与缺失路径在注入前被过滤 |
| `timeout` | 仅在非 `None` 时作为 `timeout=` 透传给会话的流式接口 |
| `task_context` | 结构化任务上下文（`TaskContext` 或 dict），合并后随 checkpoint 持久化 |
| `turn_id` | 调用方生成并贯穿全链路的轮次 ID，用于主动取消与事件回放 |
| `allow_user_input` | 默认 `False`。为 `True` 时向基座注入用户输入桥，本轮可能在事件流中途产出 `user.input.request` 并**阻塞等待**调用方通过 `answer_user_input()` 回答；无人值守任务必须保持 `False`，否则遇到提问会被无限期挂起直到取消 |

`config_fp` 缺省时由 `config_fingerprint(config)` 计算（单一事实源，见
<!-- openwiki: broken internal link [../concepts/configuration.md] file "../concepts/configuration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
[配置与指纹口径](../concepts/configuration.md)）；`sweep_idle=True`
（默认）时本轮开始前顺带调一次 `pool.release_idle()`，失败只告警不影响本轮。
`Path(cwd)` 会被确保存在。

## 正常轮次的事件顺序

```mermaid
sequenceDiagram
    autonumber
    participant C as 调用方
    participant R as ConversationRunner
    participant P as RuntimePool
    participant M as SessionManager
    participant B as UserInputBridge
    participant S as 基座事件流
    participant J as TurnJournal

    C->>R: stream(owner, key, TurnRequest)
    R->>R: 校验 turn_id 防重并注册活跃轮次
    R->>J: start(turn_id)
    R->>P: 取会话租约（竞速取消事件）
    P-->>R: SessionLease
    R->>B: allow_user_input 时建桥并绑定到会话级 Router
    R->>M: resume_detailed(key, backend, config, cwd, user_input_handler)
    M-->>R: ResumeResult（resumed, reason, context, task_context）
    R->>R: apply_skills 与 enforce_skill_selection
    R->>R: 拼装提示词（任务上下文、历史回放或滚动摘要）
    R->>S: iter_session_events（strict）
    R->>R: 建 _TurnEventPump（SDK 流、取消事件、UI 桥三路竞速）
    loop 直到首个终态或 pump 耗尽
        S-->>R: text.delta / text.replace / tool.* / usage.updated
        B-->>R: 用户输入桥可能产出 request / resolved
        R->>R: policy.accept 定案首个终态
        R->>J: append（统一 turn_id 与连续序号）
        R-->>C: yield 事件
    end
    S-->>R: turn.completed（扣住，不分配序号）
    R->>R: detach_active，此后不再接受取消
    R->>R: TextAccumulator 兜底回填 reply_text 并改写终态 data.text
    R->>M: checkpoint(key, chat, context, task_context)
    M-->>R: SessionState
    R->>R: 先记指标、terminal_recorded、journal.finish(completed)
    R->>J: 先占序号再记 session.checkpointed 与 turn.completed
    R-->>C: yield session.checkpointed（序号 n）
    R-->>C: yield turn.completed（序号 n+1）
    R->>B: finally 中中止输入桥
    R->>S: 显式关闭事件泵与事件流
    R->>R: 关闭会话并释放租约（清理失败则 pool.invalidate）
```

图注：成功路径的固定顺序。关键是 `session.checkpointed` 只在 checkpoint
**成功后**发出，且先于最终 `turn.completed`——生成完成 ≠ 会话已保存。

这条顺序契约的三段含义：

1. **`text.delta` / `text.replace` / `tool.*` / `usage.updated`** 是过程事件，
   逐条改写为请求 `turn_id` 与连续 `sequence` 后对外发出，同时写入 Journal；
2. **`session.checkpointed`** 表示会话状态（`SessionState`）已落盘，`data` 带
   `session_id` / `resumed` / `resume_reason` / `previous_backend` /
   `history_applied` / `history_injected` / `summary_injected` /
   `task_context_injected` / `usage` / `received_chars` / `content_chars` /
   `reply` / `skills` / `duration_ms` / `first_token_ms` 等；
3. **`turn.completed`** 是最终成功事件，业务层据此再向前端发 `done`，也是
   权威用量的取数点。

`turn.started` 由底层事件流产出（协议层约定），Runner 不额外补发。
对外事件的序号由 Runner 统一重排：忽略底层 SDK 自带的 `turn_id` 与不连续的
`sequence`，保证 Journal 可按序号续传与回放（见
`tests/test_fault_matrix.py::test_all_events_share_request_turn_id`，底层给
`sequence=7/9` 与 `provider-id`，对外仍是 `req-turn-1` 的 `1,2,3`）。

## 取流引擎：_TurnEventPump 三路竞速

流式阶段的取数不是「取下一事件 + 监听取消」两条路，而是
`_TurnEventPump`（[conversation.py](../../src/agent_harness/conversation.py)）
合并的**三路竞速**：SDK 原始事件流、本轮取消事件 `cancel_event`、
`allow_user_input` 时的用户输入桥队列。`pump.next()` 返回
`("raw", AgentEvent)` 或 `("ui", {...})`，取消时抛内部信号 `_UserCancelled`。

两条关键设计：

- **未完成的 `__anext__` 任务跨调用复用**：当 SDK 线程阻塞在用户输入 handler
  上时，事件流不会产出新事件；此时等到了用户输入队列事件也**绝不能取消**那个
  `__anext__` 任务（取消会关掉业务流）。等用户回答后事件流恢复，同一个任务
  继续产出剩余事件。
- **取消收尾顺序固定**（1.1.1 修复）：先 `bridge.abort()` 唤醒可能阻塞在审批
  handler 里的 SDK 线程，再限时关闭泵任务，最后抛 `_UserCancelled`——否则会
  形成「pump 等流收尾 → 流等审批线程 → 审批线程等 abort → abort 等 pump 返回」
  的循环等待（`test_cancel_while_sdk_cleanup_waits_approval_no_deadlock`）。

`allow_user_input=True` 时，桥上的 `request` / `resolved` 操作被 Runner 直接
构造成 `user.input.request` / `user.input.resolved` 事件（统一 turn_id 与序号、
写 Journal、对外发出），协议字段口径见
[统一事件协议](../concepts/event-protocol.md)。

## 正文累计：TextAccumulator 按 (turn, step) 分段

流内的 `text.delta` 与 `text.replace` 交给
[TextAccumulator](../../src/agent_harness/text_accumulator.py) 按
`(turn, step)` 分段累计——同一 key 的多次 delta 追加合并到同一分段，
`text.replace` 只覆盖对应分段（空串表示重试清空、整体移除该分段），
分段顺序按首次出现位置保留。两个字符口径明确区分：

- `received_chars`：**实际收到**的 `text.delta` 增量字符数（含重试后被撤回的
  旧尝试）；
- `content_chars`：**最终有效正文**字符数（`len(text_state.text())`）。

`tests/test_conversation.py::test_text_replace_recorded_and_used_for_fallback_reply`
用「delta 3 字 + replace 清空 + delta 5 字 + replace 修正」验证：收到 8 字、
有效正文 6 字（`Hello!`），两个口径分别落在 `session.checkpointed.data` 与
Journal `result` 里。

## 终态唯一：首个终态生效后停止消费

终态判定不在 Runner 里手写，而是委托给
[终态策略 TerminalPolicy](../architecture/conversation-orchestration.md)：
`TerminalPolicy.accept()` 对**第一个** `turn.completed / turn.failed /
turn.cancelled` 定案，之后的事件一律拒收——不外发、不记账、不进 Journal。
Runner 因为需要「取下一个事件的同时监听取消信号与用户输入队列」，不能直接用
`TerminalStream` 封装，而是自己持有 `TerminalPolicy`、取数交给
`_TurnEventPump` 控制节奏。

由此得到两条对外可见的行为：

- **成功终态被「扣住」**：收到 `turn.completed` 时只暂存，**不分配序号**，等
  checkpoint 成功后先让 `session.checkpointed` 占下一个连续序号，再给
  `turn.completed`，保证两个终态事件序号连续；
- **终态之后的迟到事件一律丢弃**：行为异常的 SDK 在 done 之后补发的 delta /
  工具事件 / 重复终态不会污染最终正文与 Journal
  （`test_completed_then_delta_is_ignored`、`test_completed_then_completed_is_ignored`、
  `test_failed_then_completed_keeps_single_failed_terminal`）。

## 成功终态之后的落盘序列

收到成功终态后，Runner 先 `detach_active()`（把轮次从活跃表摘除，**此后不再
接受取消**），再做落盘：

1. **回复正文兜底**：部分基座的 done 不带正文，此时用 `text_state.text()`
   拼出按分段累计修正后的 `reply_text` 回填进终态事件，并**同步改写**
   `turn.completed` 的 `data.text`（两者不一致时 `replace` 出新事件），避免
   checkpoint / 上下文摘要 / Journal 写入空回复（`test_delta_only_response_saved_to_checkpoint`）；
2. **滚动摘要**：`handoff_chars > 0` 时调 `append_turn()` 生成新摘要——
   续接时在 `result.context` 上累加，**新建会话且本轮带了历史回放时从本轮重新
   起算**（不把回放再抄一遍）；`handoff_chars=0` 则传空串，顺带清空旧摘要；
3. **任务上下文**：`request.task_context` 与 `result.task_context` 经
   `TaskContext.merge()` 合并；两边都空时传 `None`（保留 store 里的旧值）；
4. **`manager.checkpoint(key, chat, context=new_context, task_context=...)`**；
5. **先记终态，再交事件**：成功指标（`turn_ms_total/max`、
   `first_token_samples/total/max`）、`terminal_recorded = True` 与
   `journal.finish("completed")`（result 带 `reply` / `usage` /
   `received_chars` / `content_chars` / `session_id`）都在
   `yield session.checkpointed` **之前**完成——消费方可能在收到终态事件后立即
   停止迭代，不能漏记或让 `aclose` 改写终态。

## 失败与取消分支

```mermaid
sequenceDiagram
    participant C as 调用方
    participant R as ConversationRunner
    participant P as RuntimePool
    participant B as UserInputBridge
    participant S as 基座事件流
    participant J as TurnJournal

    Note over R,J: 分支一：流内失败或取消终态
    S-->>R: turn.failed 或 turn.cancelled
    R->>J: append 终态事件，先 account_failed / account_cancelled 记账
    R-->>C: yield 终态事件
    R->>S: policy.resolve 限时 drain 取回上游异常
    R-->>C: raise 与终态一致的异常（无 checkpoint）

    Note over R,J: 分支二：流外阶段失败
    R->>P: 取租约或 resume 或 checkpoint 抛异常
    R->>J: terminal_event_for 补发 turn.failed（data.phase 标阶段）并记账
    R-->>C: yield 该终态事件后原样抛出原始异常

    Note over R,J: 分支三：用户主动取消
    C->>R: cancel(turn_id)
    R->>B: 先中止本轮输入桥，再置位 cancel_event
    R->>R: pump 竞速取消优先，abort 桥后限时收尾再抛信号
    R->>J: append turn.cancelled（reason=user）并 account_cancelled
    R-->>C: yield turn.cancelled
    R-->>C: raise HarnessCancelledError（不 checkpoint）
```

图注：三条非成功收尾分支的收口方式。失败/取消终态都是**先记账、再交付事件**
（`account_failed` / `account_cancelled` 先于 `yield`），随后按各自分支抛异常，
共同点是都不会产生 `session.checkpointed` / `turn.completed`。

### 失败终态不进 checkpoint

底层给出 `turn.failed` / `turn.cancelled` 时，Runner 记账并交付该事件后，
由 `policy.resolve()` 收口抛异常，**不会走到 checkpoint**
（`test_failed_terminal_raises_without_checkpoint` 断言 `manager.checkpoints == []`）。
底层事件流以 `strict=True` 消费，缺失终态按 `HarnessIncompleteTurnError` 处理，
半截执行绝不会被当成成功落库。

### 终态后 drain：原样抛出上游原始异常

失败/取消终态交付后，`TerminalPolicy.resolve()` 会在 `drain_timeout` 内把上游流
走完（丢弃事件，上限 `_MAX_DRAIN_EVENTS = 256` 条防事件饥饿拖死计时器），取回
它自己抛出的原始异常，再按一致性规则决定最终抛什么：

| 已提交终态 | 上游异常 | 处理 |
| --- | --- | --- |
| `failed` | `TimeoutError` / 各类失败 | 原样抛出（保留原始分类） |
| `failed` | `HarnessCancelledError` | 抛 failed 异常，原始异常挂在 `__cause__` |
| `cancelled` | `HarnessCancelledError` | 原样抛出 |
| `cancelled` | `HarnessTurnFailedError` 等 | 抛 cancelled 异常，原始异常挂在 `__cause__` |

这条规则保证「调用方按异常类型判断结果」与 Journal / 指标记录的终态**不打架**
（`test_failed_then_cancelled_exception_consistency`、
`test_cancelled_then_failed_exception_consistency` 同时断言
`ctx.exception.__cause__` 的类型）。上游什么都没抛时，按已交付的终态兜底构造
异常。`resolve()` 无论走哪条分支都会在 `finally` 里显式关闭上游流，不依赖 GC
时机；成功终态则**不 drain**（行为异常的 SDK 可能在 done 后阻塞），直接关闭。

**`terminal_drain_grace` 兜底**：构造参数 `terminal_drain_grace`（缺省取
`DEFAULT_DRAIN_TIMEOUT = 5.0` 秒）是终态交付后等待上游抛出原始异常的最长宽限。
超时则放弃 drain 并按已交付的终态事件兜底构造异常，绝不让行为异常的 SDK 把本轮
挂死（`test_terminal_then_blocking_upstream_does_not_hang` 用
`terminal_drain_grace=0.05` 加一个终态后 `sleep(3600)` 的会话验证快速收尾）。

### ExecutionPhase：失败发生在哪个阶段

`ExecutionPhase` 是写进失败/取消终态事件 `data["phase"]` 的阶段枚举，让消费方能
区分「模型本身执行失败」与「模型已生成完但状态保存失败」：

| 值 | 含义 |
| --- | --- |
| `acquire` | 排队等租约 / 取池槽位 |
| `startup` | 轮次起始段（指纹计算、空闲回收、建目录） |
| `resume` | `resume_detailed` 恢复或新建会话 |
| `skills` | 技能注入与逐轮收敛 |
| `streaming` | 事件流消费 |
| `checkpoint` | 会话状态落盘 |
| `cleanup` | 收尾（清理块自身不改写 phase） |

**流外阶段失败的统一表达**：`acquire` / `resume` / `skills` / `checkpoint` 等阶段
抛出的异常，以及流内未产出终态的异常，都会被 `terminal_event_for()` 补发成一条
统一终态事件（`turn.failed`，`data` 含 `error` / `error_type` / `turn_id` /
`phase`；取消类异常补发 `turn.cancelled`），先记账后 `yield`，随后**原始异常
原样抛出，不改写类型**。因此 checkpoint 写入失败时调用方既拿到带
`phase="checkpoint"` 的 `turn.failed` 事件，也拿到原始的 `OSError`
（`test_checkpoint_failure_emits_failed_with_phase`、
`test_checkpoint_failure_blocks_completion_signal`）；底层抛 `TimeoutError` 时
调用方拿到的仍是 `TimeoutError`（`test_preserve_timeout_error`）。

清理块（`finally`）**刻意不改写 phase**——否则 checkpoint 阶段抛出的异常会被
误标成 `cleanup`。清理顺序固定为：先 `release_ui()` 中止用户输入桥（阻塞在
handler 里的 SDK 线程必须被唤醒）→ `pump.aclose()` 关事件泵 →
`policy.close()` 限时关事件流 → 在 `close_timeout`（缺省
`DEFAULT_CLOSE_TIMEOUT = 5.0` 秒）内关会话。清理自身的异常只记日志不外抛。

**清理不彻底则废弃运行时**：只要出现「关会话超时（`deadline.expired()`）、
`policy.close_failed` 或 `pump.close_failed`」任一情况，就调
`pool.invalidate(owner, key)` 把该槽位作废，避免下一次会话复用可能已损坏的
SDK 状态。泵任务限时收尾用的是 `asyncio.wait(timeout=...)` 而非
`asyncio.timeout(...)` 包 `await task`——若 SDK 任务持续吞掉 `CancelledError`，
后者形同虚设；超时未退出的任务被登记为**孤儿泵任务**（保留引用 + done 回调
收尾），计入 `orphan_pump_stats()` 供定位异常 SDK。

## cancel：信号 + 竞速取数

`cancel(turn_id, owner=..., key=...)` 线程安全地请求中止活跃轮次，返回是否到达
活跃轮次。它不是直接中断迭代，而是**置位该轮专属的 `asyncio.Event`**：

- 接受取消时**先中止本轮输入桥**（1.1.3，先于置取消事件）：取消返回后任何迟到
  回答都会被 `answer_user_input()` / `bridge.answer()` 拒绝，SDK 侧阻塞的审批
  线程也会立刻被唤醒并拿到「取消/拒绝」（`test_cancel_aborts_bridge_immediately`、
  `test_answer_after_cancel_rejected`）；
- 跨事件循环调用时经 `loop.call_soon_threadsafe(event.set)`；循环已关闭或不可达时
  返回 `False`；`owner` / `key` 给了但与实际不符也返回 `False`；
- **流式阶段**：`_TurnEventPump.next()` 竞速 SDK 事件流、取消事件与用户输入
  队列，取消优先——先 `bridge.abort()` 再限时收尾泵任务，然后抛内部信号
  `_UserCancelled`；
- **排队等租约阶段**：`_acquire_session()` 同样竞速取消事件，并在取消/异常路径上
  用 `_release_acquire_task()` 回收 `cm.__aenter__` 可能已拿到的租约（否则该会话会
  永久卡在 busy）。取消排队者不影响已持有租约的轮次
  （`test_cancel_while_waiting_for_session_lease`）。

取消的对外表现固定为：**先产出 `turn.cancelled`（`data.reason="user"`、
`data.phase` 标阶段），再抛 `HarnessCancelledError`，且不 checkpoint**。

- 流式阶段取消：`stream` 的 `except _UserCancelled` 分支构造事件 → `record` →
  `account_cancelled` → `yield` → `raise HarnessCancelledError(...) from None`；
- 排队/取租约阶段取消：外层 `except BaseException` 的 `_UserCancelled` 分支做同样的
  事（此时还没有会话可关）；
- 幂等：`terminal_recorded` 已承诺后 `cancel` 不再命中（轮次已 `detach_active()`
  摘除），重复调用只返回 `False`（`test_rapid_repeated_cancel_is_idempotent`）；
  收到成功终态后先 `detach_active()`，因此完成后的 cancel 一律 `False` 且不改写
  Journal（`test_cancel_after_completion_keeps_completed_journal`、
  `test_cancel_inside_completed_event`）。

## DuplicateTurnError：轮次 ID 防重

轮次 ID 是「主动取消」与「事件回放」两个能力的锚点，因此 Runner 在进入编排前就做防重：

- 调用方给了 `turn_id` 且它在 `self._active`（活跃中）或 `self.journal`（已留存、
  尚未被淘汰）里 → 直接抛 `DuplicateTurnError`（`kind="duplicate"`，重试无意义）；
- 未给 `turn_id` → 生成 `uuid4().hex` 并循环避开冲突；
- 该检查发生在 `journal.start()` **之前**，`TurnJournal.start()` 对重复 turn_id
  也不覆盖已有记录，两侧守住同一口径。

`tests/test_fault_matrix.py::test_duplicate_turn_id_rejected` 分别覆盖「已完成的
轮次 ID 复用」与「活跃轮次 ID 复用」。注意 Journal 是有界的，被淘汰的旧 ID 可以
被复用——防重窗口是「活跃 + Journal 留存」。

## 上下文与技能注入

### 提示词拼装：`_compose_prompt`

拼装规则按恢复判定分两条路：

- **续接成功（`resumed=True`）**：直接用 `prompt` 原文，原生上下文已含历史；
- **新建会话（换基座 / 换模型 / home 丢失）**：按顺序前置注入
  「任务上下文 → 历史回放（优先）/ 滚动摘要 → 用户原文」，各段用 `\n\n` 连接。

滚动摘要的包裹串是两个模块级常量：

```python
SUMMARY_PREFIX = (
    "【上一会话的上下文摘要（会话已切换到新基座或原生上下文已丢失，"
    "请据此继续；回复不要重复这些内容）】\n"
)
SUMMARY_SUFFIX = "\n【上下文摘要结束，下面是用户的新消息】"
```

只有当**没有** `history` 且 `result.context` 非空且 `handoff_chars > 0` 时才注入
摘要（`history_injected` 优先于 `summary_injected`）。任务上下文块由
`TaskContext.render()` 产出（`【任务上下文】` 标题，空上下文返回空串，不塞空壳），
详见 [上下文交接](../concepts/context-handoff.md)。

### `history_applied`：回放确认与快照清除

`history_applied` 与 `history_injected` 是两个独立口径，这是消费方最容易误读的
一处：

- `session.checkpointed.data["history_applied"] = bool(history)`——只表示**本轮
  带了历史回放正文**；
- `data["history_injected"]`——表示这份回放**是否真的被拼进了本轮提示词**。

续接成功时回放不会被重复注入（原生上下文已有），但 `history_applied` 仍回报
`True`，供主机据此**清除本地快照**；反之若本轮失败（没有 checkpointed 事件），
主机应保留快照以便下轮重试。`test_resumed_ignores_history_but_acks_it` 断言
`prompts[-1] == "新问题"` 且 `history_applied=True` / `history_injected=False`；
`test_fresh_session_composes_task_context_history_and_prompt` 断言新会话时
`history_injected=True` 且提示词里含回放正文。

### 用户输入桥绑定：必须在拿到租约之后

`request.allow_user_input=True` 时，Runner 在**拿到会话独占租约之后**才创建
`UserInputBridge` 并绑定到会话级 `UserInputRouter`（Router 由 `SessionManager`
持有，生命周期与 RuntimePool 槽位一致；同一运行时跨轮次复用同一个 Router，
每轮只替换 Router 上的 Bridge）。若在排队阶段就 `set_bridge`，同会话排队的下一轮
会把正在执行轮次的审批请求抢到自己身上（A 等审批、B 等 A 释放租约 → 互相干等，
`test_queued_same_session_turn_does_not_steal_bridge`）。

`resume_detailed` 的 `user_input_handler` 参数是**显式下发**的：允许交互传
Router；不允许交互显式传 `None`——用于关闭同一运行时上可能残留的处理器
（交互模式开→关切换时基座需要收到「关闭」信号）。

### 技能收敛：每轮无条件执行

`_apply_skills()` 每轮**无条件**调用 `chat.apply_skills(list(roots))`——空列表也调，
用于清掉上一轮留下的技能；随后调 `chat.enforce_skill_selection(roots,
keep_system_skills=...)` 做逐轮开关收敛。两者失败都只告警并计入
`skill_apply_failures`，**不中断整轮**；返回值不是 dict 时降级成
`{"supported": False, "reason": "invalid apply_skills result"}`。

上报前还会剔除口径噪音：SDK 会把「注入的根目录名」也算进 `missing`（它按
`<root>/<技能>/SKILL.md` 归名，根本身归不出技能名，会得到 `.skills`），
Runner 按根目录名过滤后再报（`test_skills_always_applied_and_missing_root_name_filtered`）。
报告口径为 `{supported, requested, visible, suspended, missing, reason}`，随
`session.checkpointed.data["skills"]` 下发。

## 可观测性：ConversationMetrics 与 stats()

`ConversationMetrics` 是进程内累计计数，`snapshot()` 返回展示用快照：

| 快照字段 | 含义 |
| --- | --- |
| `turns_started` / `turns_completed` / `turns_failed` / `turns_cancelled` / `turns_interrupted` | 轮次终态分布 |
| `resumed` / `fresh` / `resume_rate` / `resume_reasons` | 恢复成功率与新建原因分类（`_record_resume` 按 `reason` 冒号前的标签聚合） |
| `handoff_injected` / `history_injected` / `task_context_injected` | 三类上下文注入次数 |
| `checkpoint_failures` / `skill_apply_failures` | checkpoint 与技能失败计数 |
| `avg_first_token_ms` / `max_first_token_ms` | 首 token 耗时（首个 `text.delta` 到达时刻；仅成功轮次计入样本） |
| `avg_turn_ms` / `max_turn_ms` | 整轮耗时（均值按 `turns_completed` 归一） |

`runner.stats()` 在此之上汇总：`metrics`（上述快照）、`pool`
（`RuntimePool.stats(include_owners=False)`，不含 owner 明细）、`journal`
（轮次日志状态分布与容量）、`orphan_pump`（孤儿泵任务快照），外加
`turns_running` 与活跃轮次的 `turn_id` / `age_ms` 明细。

**轮次计数守恒**是一条可用来对账的不变量：

```text
turns_started == turns_completed + turns_failed + turns_cancelled
              + turns_interrupted + turns_running
```

它由两条机制共同保证：`terminal_recorded` 一次性承诺（终态一旦记账，后续消费方
提前关闭 / 外部取消 / 异常都不得改写终态），以及「终态后不再接受事件」。
三类记账函数 `account_failed` / `account_cancelled` / `account_interrupted` 都先查
`terminal_recorded` 再累加并 `journal.finish()`。守护测试是
`test_metrics_conservation`（成功 / 失败 / 中断三种路径逐一核对）与
`test_terminal_metrics_and_events_exactly_once`（终态事件与指标各恰好一次）。

消费方**提前关闭**这条特殊路径需要单独说明：`GeneratorExit` 走
`account_interrupted("消费方提前关闭")`，Journal 记 `interrupted` 而**不向已关闭的
消费方发事件**；外部任务取消（`asyncio.CancelledError`）只记账不 `yield`（此时再
yield 有风险）。若终态已经承诺（例如已经交出 `session.checkpointed`），则
`aclose()` 不改写终态——`test_close_after_checkpoint_still_counts_completed` 里
消费方在 `session.checkpointed` 后 `aclose()`，仍然记 `completed` 且会话与事件流
都已关闭。

## 配套 API

| 方法 | 作用 |
| --- | --- |
| `cancel(turn_id, owner="", key="")` | 请求中止活跃轮次（先中止本轮输入桥再置取消事件），返回是否命中 |
| `answer_user_input(turn_id, request_id, approved/answer/answers, owner="", key="")` | 提交用户对提问 / 权限申请的回答；轮次已结束 / 归属不符 / 已请求取消 / 桥已中止时返回 `False` |
| `has_pending_user_input(turn_id)` | 该轮当前是否有等待回答的请求 |
| `active_turns()` | 当前活跃轮次摘要（`turn_id` / `owner` / `key` / `created_at` / `age_ms`），不含事件正文 |
| `turn_events(turn_id, after_seq=0, owner="", key="")` | 委托 `TurnJournal.get()`，取轮次状态与 `after_seq` 之后的事件用于回放 |
| `stats()` | 指标 + 池快照 + Journal 快照 + 孤儿泵快照 + 活跃轮次 |

Journal 的有界留存、`reset_required` 判定与并发读写隔离见
[journal.py](../../src/agent_harness/journal.py) 与
[会话编排层](../architecture/conversation-orchestration.md)；本页只关心 Runner
侧的调用时机：`start` 在注册活跃轮次后、`append` 在每条对外事件交出前、
`finish` 与终态记账同步。

## 关键测试地图

| 主题 | 测试 |
| --- | --- |
| 提示词拼装、`history_applied` 与摘要重置 | `tests/test_conversation.py::test_fresh_session_composes_task_context_history_and_prompt`、`test_resumed_ignores_history_but_acks_it`、`test_fresh_session_injects_rolling_summary_when_no_history`、`test_fresh_with_history_resets_digest_base`、`test_handoff_chars_zero_disables_summary_and_clears_context` |
| 事件顺序、序号连续与 done 语义 | `test_conversation.py::test_fresh_session_composes_task_context_history_and_prompt`（断言 `[1,2,3]` 与 checkpointed 先于 completed） |
| 正文分段累计与双字符口径 | `test_conversation.py::test_text_replace_recorded_and_used_for_fallback_reply`、`test_fault_matrix.py::test_delta_only_response_saved_to_checkpoint`、`tests/test_text_accumulator.py` |
| 终态唯一与终态后拒收 | `tests/test_fault_matrix.py::test_failed_then_completed_keeps_single_failed_terminal`、`test_cancelled_terminal_stops_consuming_later_events`、`test_completed_then_delta_is_ignored`、`test_completed_then_completed_is_ignored`、`test_completed_then_failed_obeys_terminal_policy` |
| 异常类型保留与一致性 | `test_fault_matrix.py::test_preserve_timeout_error`、`test_preserve_incomplete_turn_error`、`test_failed_then_cancelled_exception_consistency`、`test_cancelled_then_failed_exception_consistency` |
| drain 宽限兜底 | `test_fault_matrix.py::test_terminal_then_blocking_upstream_does_not_hang` |
| 取消（活跃 / 排队 / 幂等 / 完成后） | `test_conversation.py::test_cancel_active_turn_yields_cancelled_and_no_checkpoint`、`test_cancel_while_waiting_for_session_lease`、`test_fault_matrix.py::test_rapid_repeated_cancel_is_idempotent`、`test_cancel_after_completion_keeps_completed_journal`、`test_cancel_inside_completed_event` |
| 用户输入桥（绑定 / 取消 / 抢桥） | `tests/test_user_input.py::test_queued_same_session_turn_does_not_steal_bridge`、`test_cancel_aborts_bridge_immediately`、`test_answer_after_cancel_rejected`、`test_cancel_while_sdk_cleanup_waits_approval_no_deadlock` |
| 提前关闭与资源释放 | `test_conversation.py::test_close_after_checkpoint_still_counts_completed`、`test_early_close_during_stream_closes_stream_and_chat`、`test_fault_matrix.py::test_session_exit_after_terminal` |
| checkpoint 失败的阶段化表达 | `test_conversation.py::test_checkpoint_failure_blocks_completion_signal`、`test_fault_matrix.py::test_checkpoint_failure_emits_failed_with_phase` |
| 技能收敛与降级 | `test_conversation.py::test_skills_always_applied_and_missing_root_name_filtered`、`test_empty_skills_still_calls_apply`、`test_skill_failures_are_tolerated_and_counted`、`test_non_dict_skill_result_degrades` |
| 防重与指标守恒 | `test_fault_matrix.py::test_duplicate_turn_id_rejected`、`test_metrics_conservation`、`test_interrupted_metrics` |
| Journal 回放与并发 | `test_conversation.py::test_success_journal_replays_full_terminal`、`test_cancel_rejects_wrong_owner_and_journal_replays_events` |

`tests/test_public_api.py` 另外锁定对外承诺：`ConversationRunner` / `TurnRequest` /
`ExecutionPhase` 属于 Stable 导出，`ExecutionPhase` 的七个取值集合不得漂移，
`DuplicateTurnError.kind == "duplicate"` 也在承诺内。
