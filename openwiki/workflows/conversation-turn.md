---
type: workflow
title: 工作流：ConversationRunner 轮次编排（1.0）
description: 描述一轮对话的完整生命周期——池租约获取、resume_detailed 判定、上下文与技能注入、流式事件消费、终态严格校验、checkpoint 落盘、session.checkpointed 与 turn.completed 的顺序保证，含 TurnRequest 结构化输入、cancel 取消、ExecutionPhase 失败阶段、终态后 drain 取回原始异常、DuplicateTurnError 与 stats() 指标。
tags: [conversation-runner, turn-lifecycle, terminal-policy, cancellation, context-injection, checkpoint]
sources:
  - id: openwiki-source-23775c3de52f3ab95a13cb8b
    resource: repo://README.md
  - id: openwiki-source-5741d26d4a4fcfa18b53ed26
    resource: repo://src/agent_harness/config.py
  - id: openwiki-source-90fd63893ad1e1beda9b0fa4
    resource: repo://src/agent_harness/conversation.py
  - id: openwiki-source-a69111bcdc3a199f30bc3cef
    resource: repo://src/agent_harness/errors.py
  - id: openwiki-source-90cc13fbc66c2f4d3c13d9df
    resource: repo://src/agent_harness/journal.py
  - id: openwiki-source-e905527871d40f0e8ebdd80a
    resource: repo://src/agent_harness/terminal.py
  - id: openwiki-source-631fedd033aa8e75060835bd
    resource: repo://tests/test_conversation.py
  - id: openwiki-source-844b0c61648534bfab5dfe60
    resource: repo://tests/test_fault_matrix.py
  - id: openwiki-source-e57c0cc30106f6c130e549d1
    resource: repo://tests/test_public_api.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
---

# 工作流：ConversationRunner 轮次编排（1.0）

`ConversationRunner`（[conversation.py](../../src/agent_harness/conversation.py)）是
一轮对话的**统一编排器**：本地聊天与容器聊天曾经各自复制同一套生命周期
（取池租约 → resume → 注入上下文 → 技能收敛 → 流式事件 → 终态检查 →
checkpoint → done），任何策略调整都要改两处且容易漂移。0.7.0 起这段编排收进
包内单一实现，业务层只负责「参数来源 + 传输」——组装 `TurnRequest`、把
`AgentEvent` 转成前端 wire 格式。

本页按当前源码口径描述一轮从进入到收尾的完整顺序、取消与失败分支、以及
支撑这些顺序的关键机制。池的租约细节见
[会话编排层：RuntimePool 与 TurnJournal](../architecture/conversation-orchestration.md)，
事件字段口径见 [统一事件协议 v1](../concepts/event-protocol.md)，
断线重连的回放接口由 [TurnJournal](../architecture/conversation-orchestration.md)
的留存与 `after_seq` 游标承担（`runner.turn_events()` 是其门面）。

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
    allow_user_input=False,            # 无人值守必须 False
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
| `task_context` | 结构化任务上下文（`TaskContext` 或 dict），合并后随 checkpoint 持久化；新建会话时注入 |
| `turn_id` | 调用方生成并贯穿全链路的轮次 ID，用于主动取消与事件回放；留空由 runner 生成 `uuid4().hex` |
| `allow_user_input` | 是否允许基座向用户提问 / 申请权限（默认 `False`）。`True` 时本轮可能中途产出 `user.input.request` 并**阻塞等待**调用方经 `answer_user_input()` 提交回答；无人值守任务必须保持 `False`，否则遇到提问会被无限期挂起直到取消 |

`config_fp` 缺省时由 `config_fingerprint(config)` 计算（单一事实源，见
[配置与指纹](../concepts/configuration-and-fingerprints.md)）；`sweep_idle=True`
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
    participant S as 基座事件流
    participant J as TurnJournal

    C->>R: stream(owner, key, TurnRequest)
    R->>R: 校验 turn_id 防重并注册活跃轮次
    R->>J: start(turn_id)
    R->>R: 计算配置指纹并顺带回收空闲会话
    R->>P: 取会话租约（监听取消信号）
    P-->>R: SessionLease
    opt allow_user_input
        R->>R: 创建本轮输入桥并绑定到 Router
    end
    R->>M: resume_detailed(key, backend, config, cwd, ...)
    M-->>R: ResumeResult（resumed, reason, context, task_context）
    R->>S: apply_skills 与 enforce_skill_selection
    R->>R: 拼装提示词（任务上下文、历史回放或滚动摘要）
    R->>S: iter_session_events（strict）经事件泵消费
    loop 直到首个终态
        S-->>R: text.delta / tool.* / usage.updated
        R->>J: append（统一 turn_id 与连续序号）
        R-->>C: yield 事件
    end
    S-->>R: turn.completed（扣住，不立即交出）
    R->>R: detach_active，此后不再接受取消
    R->>M: checkpoint(key, chat, context, task_context)
    M-->>R: SessionState
    R->>J: append session.checkpointed 与 turn.completed
    R->>J: finish(completed)
    R-->>C: yield session.checkpointed
    R-->>C: yield turn.completed
    R->>S: 显式关闭事件流
    R->>R: 关闭会话并释放租约
```

图注：成功路径的固定顺序。关键是 `session.checkpointed` 只在 checkpoint
**成功后**发出，且先于最终 `turn.completed`——生成完成 ≠ 会话已保存。

这条顺序契约的三段含义：

1. **`text.delta` / `tool.*` / `usage.updated`** 是过程事件，逐条改写为请求
   `turn_id` 与连续 `sequence` 后对外发出，同时写入 Journal；
2. **`session.checkpointed`** 表示会话状态（`SessionState`）已落盘，`data` 带
   `session_id` / `resumed` / `resume_reason` / `history_applied` / `usage` /
   `chars` / `reply` / `skills` / `duration_ms` / `first_token_ms` 等；
3. **`turn.completed`** 是最终成功事件，业务层据此再向前端发 `done`，也是
   权威用量的取数点。

`turn.started` 由底层事件流产出（协议层约定），Runner 不额外补发。
对外事件的序号由 Runner 统一重排：忽略底层 SDK 自带的 `turn_id` 与不连续的
`sequence`，保证 Journal 可按序号续传与回放（见
`tests/test_fault_matrix.py::test_all_events_share_request_turn_id`，底层给
`sequence=7/9` 与 `provider-id`，对外仍是 `req-turn-1` 的 `1,2,3`）。

## 终态唯一：首个终态生效后停止消费

终态判定不在 Runner 里手写，而是委托给 0.9.0 收口的
[终态策略 TerminalPolicy](../architecture/conversation-orchestration.md)：
`TerminalPolicy.accept()` 对**第一个** `turn.completed / turn.failed /
turn.cancelled` 定案，之后的事件一律拒收——不外发、不记账、不进 Journal。
Runner 因为需要「取下一个事件的同时监听取消信号」，不能直接用 `TerminalStream`
封装，而是自己持有 `TerminalPolicy` 控制取数节奏：取数由 `_TurnEventPump` 承担
（合并 SDK 事件流与用户输入队列，见下文「用户输入」一节），取消与用户输入请求
在同一个竞速循环里被感知。

由此得到两条对外可见的行为：

- **成功终态被「扣住」**：收到 `turn.completed` 时只暂存，**不分配序号**，等
  checkpoint 成功后才把序号给 `session.checkpointed`，再给 `turn.completed`，
  保证两个终态事件序号连续；
- **终态之后的迟到事件一律丢弃**：行为异常的 SDK 在 done 之后补发的 delta /
  工具事件 / 重复终态不会污染最终正文与 Journal
  （`test_completed_then_delta_is_ignored`、`test_completed_then_completed_is_ignored`、
  `test_failed_then_completed_keeps_single_failed_terminal`）。

## 成功终态之后的落盘序列

收到成功终态后，Runner 先 `detach_active()`（把轮次从活跃表摘除，**此后不再
接受取消**），再做落盘：

1. **回复正文兜底**：部分基座的 done 不带正文，此时用累计的 `delta_parts`
   拼出 `reply_text` 回填进终态事件，避免 checkpoint / 上下文摘要 / Journal
   写入空回复（`test_delta_only_response_saved_to_checkpoint`）；
2. **滚动摘要**：`handoff_chars > 0` 时调 `append_turn()` 生成新摘要——
   续接时在 `result.context` 上累加，**新建会话且本轮带了历史回放时从本轮重新
   起算**（不把回放再抄一遍）；`handoff_chars=0` 则传空串，顺带清空旧摘要；
3. **任务上下文**：`request.task_context` 与 `result.task_context` 经
   `TaskContext.merge()` 合并；两边都空时传 `None`（保留 store 里的旧值）；
4. **`manager.checkpoint(key, chat, context=new_context, task_context=...)`**；
5. **先记终态，再交事件**：指标、Journal `finish("completed")` 与
   `terminal_recorded = True` 在 `yield session.checkpointed` **之前**完成——
   消费方可能在收到终态事件后立即停止迭代，不能漏记或让 `aclose` 改写终态。

## 失败与取消分支

```mermaid
sequenceDiagram
    participant C as 调用方
    participant R as ConversationRunner
    participant P as RuntimePool
    participant S as 基座事件流
    participant J as TurnJournal

    Note over R,J: 分支一：流内失败或取消终态
    S-->>R: turn.failed 或 turn.cancelled
    R->>J: append 终态事件并 finish
    R-->>C: yield 终态事件
    R->>S: resolve() 限时 drain 取回上游异常
    R-->>C: raise 与终态一致的异常（无 checkpoint）

    Note over R,J: 分支二：流外阶段失败
    R->>P: 取租约或 resume 或 checkpoint 抛异常
    R->>J: 补发 turn.failed（data.phase 标阶段）并 finish
    R-->>C: yield 该终态事件后原样抛出原始异常

    Note over R,J: 分支三：用户主动取消
    C->>R: cancel(turn_id)
    R->>R: 置位 cancel_event，竞速取数优先取消
    R->>J: append turn.cancelled（reason=user）并 finish
    R-->>C: yield turn.cancelled
    R-->>C: raise HarnessCancelledError（不 checkpoint）
```

图注：三条非成功收尾分支的收口方式，共同点是「先交付终态事件、再抛异常」，
且都不会产生 `session.checkpointed` / `turn.completed`。

### 失败终态不进 checkpoint

底层给出 `turn.failed` / `turn.cancelled` 时，Runner 记账并交付该事件后，
由 `policy.resolve()` 收口抛异常，**不会走到 checkpoint**
（`test_failed_terminal_raises_without_checkpoint` 断言 `manager.checkpoints == []`）。
底层事件流以 `strict=True` 消费，缺失终态按 `HarnessIncompleteTurnError` 处理，
半截执行绝不会被当成成功落库。

### 终态后 drain：原样抛出上游原始异常

失败/取消终态交付后，`TerminalPolicy.resolve()` 会在 `drain_timeout` 内把上游流
走完（丢弃事件），取回它自己抛出的原始异常，再按一致性规则决定最终抛什么：

| 已提交终态 | 上游异常 | 处理 |
| --- | --- | --- |
| `failed` | `TimeoutError` / 各类失败 | 原样抛出（保留原始分类） |
| `failed` | `HarnessCancelledError` | 抛 failed 异常，原始异常挂在 `__cause__` |
| `cancelled` | `HarnessCancelledError` | 原样抛出 |
| `cancelled` | `HarnessTurnFailedError` 等 | 抛 cancelled 异常，原始异常挂在 `__cause__` |

这条规则保证「调用方按异常类型判断结果」与 Journal / 指标记录的终态**不打架**
（`test_failed_then_cancelled_exception_consistency`、
`test_cancelled_then_failed_exception_consistency` 同时断言
`ctx.exception.__cause__` 的类型）。上游什么都没抛时，按已交付的终态兜底构造异常。

**`terminal_drain_grace` 兜底**：构造参数 `terminal_drain_grace`（缺省取
`DEFAULT_DRAIN_TIMEOUT = 5.0` 秒）是终态交付后等待上游抛出原始异常的最长宽限。
超时则放弃 drain 并按已交付的终态事件兜底构造异常，绝不让行为异常的 SDK 把本轮
挂死（`test_terminal_then_blocking_upstream_does_not_hang` 用
`terminal_drain_grace=0.05` 加一个终态后 `sleep(3600)` 的会话验证快速收尾）。
`resolve()` 无论走哪条分支都会在 `finally` 里显式 `aclose()` 上游流，不依赖 GC 时机。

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
`phase`；异常本身是 `HarnessCancelledError` 时补发的则是 `turn.cancelled`），
记账后 `yield`，随后**原始异常原样抛出，不改写类型**。
因此 checkpoint 写入失败时调用方既拿到带 `phase="checkpoint"` 的
`turn.failed` 事件，也拿到原始的 `RuntimeError`
（`test_checkpoint_failure_emits_failed_with_phase`、
`test_checkpoint_failure_blocks_completion_signal`）；底层抛 `TimeoutError` 时
调用方拿到的仍是 `TimeoutError`（`test_preserve_timeout_error`）。
`terminal_recorded` 已承诺时（例如终态事件已交付）不再补发——`GeneratorExit` /
`asyncio.CancelledError` 两类路径只做记账，不向消费方发事件（见下文「提前关闭」）。

清理块（`finally`）**刻意不改写 phase**——否则 checkpoint 阶段抛出的异常会被误标成
`cleanup`。清理顺序是：先 `release_ui()` 中止本轮输入桥（阻塞在 handler 里的 SDK
线程必须被唤醒，否则关流 / 关会话可能被它卡住），再 `pump.aclose()` 关事件泵，
接着在策略未标记 `close_failed` 时关上游事件流（让基座流 / 后台轮次走 `finally`
取消），最后在 `close_timeout`（缺省 `DEFAULT_CLOSE_TIMEOUT = 5.0` 秒）内关会话；
清理自身的异常只记日志不外抛。清理不成功（关会话超时、关流失败，或泵里有任务
超时未收尾即 `pump.close_failed`）则调 `pool.invalidate(owner, key)` 把该槽位
作废，该运行时不再复用给下一次会话。

## cancel：信号 + 竞速取数

`cancel(turn_id, owner=..., key=...)` 线程安全地请求中止活跃轮次，返回是否到达
活跃轮次。它不是直接中断迭代，而是**置位该轮专属的 `asyncio.Event`**：

- 跨事件循环调用时经 `loop.call_soon_threadsafe(event.set)`；循环已关闭或不可达时
  返回 `False`；`owner` / `key` 给了但与实际不符也返回 `False`；
- **流式阶段**：`_next_cancellable()` 并发竞速 `stream_iter.__anext__()` 与
  `cancel_event.wait()`，取消优先——取消取数任务并抛内部信号 `_UserCancelled`；
- **排队等租约阶段**：`_acquire_session()` 同样监听取消事件，并在取消/异常路径上
  用 `_release_acquire_task()` 回收 `cm.__aenter__` 可能已拿到的租约（否则该会话会
  永久卡在 busy）。取消排队者不影响已持有租约的轮次
  （`test_cancel_while_waiting_for_session_lease`）。
- **取消同时中止本轮输入桥**：`cancel()` 被接受时先 `bridge.abort()` 再置位取消
  事件，阻塞在审批 handler 里的 SDK 线程立刻被唤醒并拿到「取消/拒绝」，迟到的
  回答也会被 `answer_user_input()` 拒绝（详见下文「用户输入」一节）。

取消的对外表现固定为：**先产出 `turn.cancelled`（`data.reason="user"`、
`data.phase` 标阶段），再抛 `HarnessCancelledError`，且不 checkpoint**。

- 流式阶段取消：`stream` 的 `except _UserCancelled` 分支构造事件 → `record` →
  `account_cancelled` → `yield` → `raise HarnessCancelledError(...) from None`；
- 排队/取租约阶段取消：外层 `except BaseException` 的 `_UserCancelled` 分支做同样的
  事（此时还没有会话可关）；
- 幂等：`terminal_recorded` 已承诺后 `cancel` 不再命中，重复调用只返回
  `False`（`test_rapid_repeated_cancel_is_idempotent`）；收到成功终态后先
  `detach_active()`，因此完成后的 cancel 一律 `False` 且不改写 Journal
  （`test_cancel_after_completion_keeps_completed_journal`、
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

`history` 与 `history_injected` 是两个独立口径，这是消费方最容易误读的一处：

- `session.checkpointed.data["history_applied"] = bool(history)`——只表示**本轮
  带了历史回放正文**；
- `data["history_injected"]`——表示这份回放**是否真的被拼进了本轮提示词**。

续接成功时回放不会被重复注入（原生上下文已有），但 `history_applied` 仍回报
`True`，供主机据此**清除本地快照**；反之若本轮失败（没有 checkpointed 事件），
主机应保留快照以便下轮重试。`test_resumed_ignores_history_but_acks_it` 断言
`prompts[-1] == "新问题"` 且 `history_applied=True` / `history_injected=False`；
`test_fresh_session_composes_task_context_history_and_prompt` 断言新会话时
`history_injected=True` 且提示词里含回放正文。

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
| `resumed` / `fresh` / `resume_rate` / `resume_reasons` | 恢复成功率与新建原因分类（按 `reason` 冒号前的标签聚合） |
| `handoff_injected` / `history_injected` / `task_context_injected` | 三类上下文注入次数 |
| `checkpoint_failures` / `skill_apply_failures` | checkpoint 与技能失败计数 |
| `avg_first_token_ms` / `max_first_token_ms` | 首 token 耗时（首个非空 `text.delta` 到达时刻） |
| `avg_turn_ms` / `max_turn_ms` | 整轮耗时（均值按 `turns_completed` 归一） |

`runner.stats()` 在此之上汇总四块：`metrics`（上述快照）、`pool`
（`RuntimePool.stats(include_owners=False)`，不含 owner 明细）、`journal`
（轮次日志状态分布与容量）、`orphan_pump`（孤儿事件泵任务快照
`orphan_pump_stats()`，见下文「关闭限时与孤儿泵任务」），外加 `turns_running`
与活跃轮次的 `turn_id` / `age_ms` 明细。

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
| `cancel(turn_id, owner="", key="")` | 请求中止活跃轮次，返回是否命中 |
| `active_turns()` | 当前活跃轮次摘要（`turn_id` / `owner` / `key` / `created_at` / `age_ms`），不含事件正文 |
| `turn_events(turn_id, after_seq=0, owner="", key="")` | 委托 `TurnJournal.get()`，取轮次状态与 `after_seq` 之后的事件用于回放 |
| `stats()` | 指标 + 池快照 + Journal 快照 + 活跃轮次 |

Journal 的有界留存、`reset_required` 判定与并发读写隔离见
[journal.py](../../src/agent_harness/journal.py) 与
[会话编排层](../architecture/conversation-orchestration.md)；本页只关心 Runner
侧的调用时机：`start` 在注册活跃轮次后、`append` 在每条对外事件交出前、
`finish` 与终态记账同步。

## 关键测试地图

| 主题 | 测试 |
| --- | --- |
| 提示词拼装、`history_applied` 与摘要重置 | `tests/test_conversation.py::test_fresh_session_composes_task_context_history_and_prompt`、`test_resumed_ignores_history_but_acks_it`、`test_fresh_with_history_resets_digest_base`、`test_handoff_chars_zero_disables_summary_and_clears_context` |
| 事件顺序、序号连续与 done 语义 | `test_conversation.py::test_fresh_session_composes_task_context_history_and_prompt`（断言 `[1,2,3]` 与 checkpointed 先于 completed） |
| 终态唯一与终态后拒收 | `tests/test_fault_matrix.py::test_failed_then_completed_keeps_single_failed_terminal`、`test_cancelled_terminal_stops_consuming_later_events`、`test_completed_then_delta_is_ignored`、`test_completed_then_failed_obeys_terminal_policy` |
| 异常类型保留与一致性 | `test_fault_matrix.py::test_preserve_timeout_error`、`test_preserve_incomplete_turn_error`、`test_failed_then_cancelled_exception_consistency`、`test_cancelled_then_failed_exception_consistency` |
| drain 宽限兜底 | `test_fault_matrix.py::test_terminal_then_blocking_upstream_does_not_hang` |
| 取消（活跃 / 排队 / 幂等 / 完成后） | `test_conversation.py::test_cancel_active_turn_yields_cancelled_and_no_checkpoint`、`test_cancel_while_waiting_for_session_lease`、`test_fault_matrix.py::test_rapid_repeated_cancel_is_idempotent`、`test_cancel_after_completion_keeps_completed_journal` |
| 提前关闭与资源释放 | `test_conversation.py::test_close_after_checkpoint_still_counts_completed`、`test_early_close_during_stream_closes_stream_and_chat`、`test_fault_matrix.py::test_session_exit_after_terminal` |
| checkpoint 失败的阶段化表达 | `test_conversation.py::test_checkpoint_failure_blocks_completion_signal`、`test_fault_matrix.py::test_checkpoint_failure_emits_failed_with_phase` |
| 技能收敛与降级 | `test_conversation.py::test_skills_always_applied_and_missing_root_name_filtered`、`test_empty_skills_still_calls_apply`、`test_skill_failures_are_tolerated_and_counted`、`test_non_dict_skill_result_degrades` |
| 防重与指标守恒 | `test_fault_matrix.py::test_duplicate_turn_id_rejected`、`test_metrics_conservation`、`test_interrupted_metrics` |
| Journal 回放与并发 | `test_conversation.py::test_success_journal_replays_full_terminal`、`test_cancel_rejects_wrong_owner_and_journal_replays_events` |

`tests/test_public_api.py` 另外锁定对外承诺：`ConversationRunner` / `TurnRequest` /
`ExecutionPhase` 属于 Stable 导出，`ExecutionPhase` 的七个取值集合不得漂移，
`DuplicateTurnError.kind == "duplicate"` 也在承诺内。
