---
type: architecture
title: 会话编排层：RuntimePool、ConversationRunner、TurnJournal 与 StepRunner
description: agent-harness 执行编排层的职责与不变量——按 (owner, session key) 池化运行时的 RuntimePool（串行/并行、容量淘汰、config_fp 重建、崩溃判 stale、空闲回收）、多轮编排的 ConversationRunner（done 顺序、终态策略 TerminalPolicy 统一收口、取消、阶段化失败）、有界回放的 TurnJournal、工作流/容器执行器共用的单步内核 StepRunner，以及两个 Runner 共用的终态真相源 TerminalPolicy/TerminalStream。
tags: [orchestration, runtime-pool, conversation-runner, turn-journal, step-runner, terminal-policy, serialization, observability]
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
---

# 会话编排层：RuntimePool、ConversationRunner、TurnJournal 与 StepRunner

本页覆盖 `agent-harness` 的**执行编排层**（位于契约/注册表核心层之上、基座适配层之上，
仍只依赖 stdlib，见[架构总览](overview.md)）。四个组件共同回答同一个问题：
一个用户会话的一轮执行，如何拿到运行时、如何跑完、事件如何留存、失败如何表达。
0.9.0 起，两个 Runner 的终态规则进一步收进共享的 `terminal.TerminalPolicy`（唯一
终态真相源），本页按当前源码口径描述。

| 组件 | 文件 | 职责一句话 |
| --- | --- | --- |
| `RuntimePool` | [pool.py](../../src/agent_harness/pool.py) | 按 `(owner, session key)` 池化 `SessionManager`：同会话串行、异会话并行、容量/空闲/配置/崩溃四条回收路径 |
| `ConversationRunner` | [conversation.py](../../src/agent_harness/conversation.py) | 多轮对话的统一编排：租约 → resume → 上下文交接 → 技能 → 事件流 → checkpoint → 终态顺序 |
| `TurnJournal` | [journal.py](../../src/agent_harness/journal.py) | 有界内存轮次日志（200 轮 / 每轮 2000 事件），供断线重连回放与监控 |
| `StepRunner` | [steps.py](../../src/agent_harness/steps.py) | 单步执行内核：Django 工作流用 `run()`，容器执行器用 `run_chat()` |
| `TerminalPolicy` / `TerminalStream` | [terminal.py](../../src/agent_harness/terminal.py) | 0.9.0 新增：两个 Runner 共用的终态策略（首个终态生效、一致异常、限时 drain、显式关闭） |

## 池化粒度为什么是 (owner, session key) 而不是用户

0.4.0 之前业务侧按**用户**持有 `SessionManager` 加一把 `asyncio.Lock`，同一用户开多个
会话窗口也排成一条队。但不能简单把用户锁换成会话锁——同一个 runtime 里有**进程级共享
状态**：

- codex 的 `skills` / `extraRoots` 作用于**整个 app-server 进程**（覆盖式），不同技能集的
  会话共用 runtime 会互相顶掉；
- dsh 的 `customSkillDirs` / 权限档位是子进程**启动参数**，技能根不同的会话仍要各自拉起槽位。

因此池化粒度下沉到 `(owner, session key)`：每个会话一个独立 `SessionManager` → 独立
`TaskAgentScope` → 独立基座进程，进程级状态天然隔离，不同会话才能真正并行。
已知边界：池隔离的是进程级状态，`CODEX_HOME` / `DSH_HOME` 仍是卷/环境级共享目录；
dsh 侧并发启动共享 `DSH_HOME` 的竞态已在 `backends.dsh` 用「按 home 的进程级启动锁」收敛。

## RuntimePool：租约、容量与重建

`RuntimePool.session(owner=..., key=..., config_fp=..., timeout=...)` 是异步上下文管理器，
产出一个 `SessionLease`（`manager` 在租约期间归调用方独占，`rebuilt` 标记本次是否发生了
配置重建）。核心不变量：

- **同一会话串行**：条目上的 `busy` 标志表示一轮在跑，后来者在 `asyncio.Condition` 上等待；
  **不同会话并行**：不同 `(owner, key)` 互不阻塞（即使 owner 相同）。
- **容量**：`max_per_owner`（同 owner 上限，默认 4）与 `max_entries`（全局上限，默认 32），
  0 = 不限。满了由 `_pick_victims_locked` 挑**空闲** LRU 槽位淘汰（出表、关 runtime、保留磁盘
  会话状态）；**没有空闲可淘汰就等待，绝不抽掉正在跑的会话**。
- **配置变更重建**：同一会话 `config_fp` 变化时关闭旧 manager 并重建
  （`lease.rebuilt=True`）。磁盘 `SessionState` 与原生上下文保留，下次 `resume` 走快路径。
  指纹口径由 [config.py](../../src/agent_harness/config.py) 的 `config_fingerprint` 单一
  事实源提供：`provider_id / protocol / base_url / api_key / model / model_context_window /
  model_max_output_tokens` 加 `extra.reasoning_effort`（构建期参数，必须进指纹）拼串取
  sha256 前 16 位；`api_key` 只进哈希原文，不落日志。
- **崩溃判 stale**：租约体内抛出 `_should_invalidate` 命中的异常——`HarnessError` 且
  `kind == "not_started"`，或异常类名（小写）包含 `_CRASH_HINTS` 中的明确传输/进程断裂
  特征（`transportclosed`、`processclosed`、`brokenpipe`、`connectionreset`、`connectionclosed`、
  `unexpectedeof`、`eof`）——释放时回收该 runtime 并标记 stale，下次请求重建基座。刻意保守：
  只认这些名字，不误伤业务错误；`asyncio.CancelledError` 永不触发。
- **可选健康检查**：构造时传 `health_check(manager) -> bool`（必须同步，协程结果会被忽略），
  复用空闲槽位前校验；返回 False 或抛异常都按失效处理，出槽重建。
- **空闲回收与显式失效**：`release_idle()` 关闭超过 `idle_timeout`（默认 1800s）未活动的
  空闲槽位（跳过 busy）；`invalidate(owner, key=None)` 对空闲槽位立即摘除关闭、对在跑的
  标 stale 释放时回收；`touch()` 刷新活跃时间推迟回收；`close_all()` 后池不可再用。

### 一轮租约的生命周期（含 stale / 重建分支）

```mermaid
sequenceDiagram
    autonumber
    participant R as ConversationRunner
    participant P as RuntimePool
    participant E as 池条目 Entry
    participant M as SessionManager

    R->>P: session(owner, key, config_fp)
    P->>E: 查找 (owner, key)
    alt 无条目
        P->>P: 挑空闲 LRU 槽位腾容量（腾不出则等待）
        P->>M: manager_factory(owner, key) 冷启动
    else 条目 stale 或健康检查失败
        P->>E: 出表，释放阶段关闭旧 manager
        P->>M: 重建新 manager（rebuild_reasons 记 stale 或 unhealthy）
    else 条目存在且 config_fp 变化
        P->>M: 关旧建新（rebuild_reasons 记 config_changed）
    else 条目 busy
        R->>P: 在 Condition 上等待（timeout 到点抛 HarnessTimeoutError）
    end
    P->>E: busy = True
    P-->>R: SessionLease
    R->>M: resume_detailed(key, ...)
    R->>R: 跑一轮事件流与 checkpoint
    R->>P: 释放租约
    alt 租约体内抛出崩溃类异常（not_started 或名字命中 _CRASH_HINTS）
        P->>E: 摘除槽位，关闭 manager（stale_releases 计数）
    else 正常
        P->>E: busy = False，刷新 last_active
    end
```

图注：一次租约从获取到释放的全部分支——容量淘汰、stale/健康重建、config_fp 重建、
busy 等待，以及释放时按异常类型决定回收还是复用。

### 重建路径的取消安全

配置重建期间任何失败/取消（**包括 await 关闭旧 runtime 时被 cancel**）都会走恢复分支：
槽位绝不留在 `busy=True`（否则等待者永远醒不来、该会话永久卡死，idle 回收也跳过 busy 槽位），
而是摘除槽位、复位 busy、唤醒等待者；期间新建的 manager 若未安装进池则自行关闭防泄漏。
对应守护测试：`tests/test_pool.py::test_cancel_during_rebuild_does_not_leak_busy_slot`、
`test_rebuild_factory_failure_cleans_entry`、`test_factory_failure_does_not_leak_capacity`。

## ConversationRunner：多轮编排

`ConversationRunner`（[conversation.py](../../src/agent_harness/conversation.py)，约 930 行）
把 0.6.x 时本地聊天（Django）与容器聊天（executor_server）各自复制的生命周期收进包内单一
实现，业务层只做「参数来源 + 传输」。入口是 `runner.stream(...)` 异步迭代器，输入为结构化的
`TurnRequest`（`prompt` 是用户原文、`history` 独立参数、可选 `task_context` / `skills` /
`turn_id`），包内自己拼提示词——不再靠「用户提示词里是否含某段中文标记」猜有没有历史回放。

一轮编排的固定顺序：租约（`_acquire_session`）→ `resume_detailed` → 技能注入 →
提示词拼装（`_compose_prompt`：任务上下文 → 历史回放 / 滚动摘要）→ 事件流（`iter_session_events`
strict + `TerminalPolicy` 定案）→ 成功终态扣住、落盘 checkpoint → `session.checkpointed` →
`turn.completed`；失败 / 取消终态先记账交付，再由 `policy.resolve()` drain 收口抛异常。

### 事件顺序与 done 语义

事件顺序契约：`turn.started` 由底层事件流发出，随后 `text.delta` / `tool.*` /
`usage.updated`，**checkpoint 成功后才发 `session.checkpointed`，最后才发
`turn.completed`**——生成完成 ≠ 会话已保存，业务层据 `turn.completed` 再向前端发 done。
失败 / 取消 / 缺失终态都会先产出对应终态事件再抛 `HarnessError` 子类
（`HarnessTurnFailedError` / `HarnessCancelledError` / `HarnessIncompleteTurnError`），
不会产生 `session.checkpointed` / `turn.completed`。

对外事件统一改写为请求的 `turn_id` 与从 1 连续递增的 `sequence`（忽略底层 SDK 自带的
turn_id / 不连续 sequence），保证 Journal 可回放。成功终态 `turn.completed` 被「扣住」：
checkpoint 成功后才交出（且此刻才分配序号，让 `session.checkpointed` 先占下一个连续序号），
且**从此不再接受任何后续事件**——行为异常的 SDK 在 done 之后补发的 delta / 工具事件 /
重复终态一律丢弃，避免污染最终正文与 Journal。

### 终态策略：TerminalPolicy 统一收口（0.9.0）

0.8.x 时终态规则分散在三处（events 归一化 + strict 校验、conversation 终态记账、
steps 结果提取），改一处另一处就漏，产生过三类真实故障：底层先 `turn.failed` 又补发
`turn.completed` 时 StepRunner 把失败当成功返回；底层先 `turn.failed` 又 `turn.cancelled`
时 Runner 抛的异常类型与 Journal 记录的终态冲突；`break` 退出迭代后上游生成器只能等 GC
收尾。0.9.0 起这些规则收进 [terminal.py](../../src/agent_harness/terminal.py) 的唯一真相源
`TerminalPolicy`（默认宽限 `DEFAULT_DRAIN_TIMEOUT=5.0` 秒，Runner 可经构造参数
`terminal_drain_grace` 覆盖），两个 Runner 共用同一套语义：

1. **首个终态生效**：第一个 `turn.completed / failed / cancelled` 即定案，其后的事件
   一律拒收（不再外发、不再记账、不再污染结果）。`TERMINAL_EVENT_TYPES` 与事件层的
   终态集合有防漂移测试对齐。
2. **异常与已提交终态一致**：终态后限时 drain（`_drain` 用 `asyncio.wait_for` 包住，
   超过 `drain_timeout` 放弃并告警，绝不让行为异常的 SDK 把本轮挂死）走完上游流取回
   原始异常；类型与已提交终态一致（同为失败类或同为取消类）就**原样抛出**（保留
   `TimeoutError` / `HarnessIncompleteTurnError` 等原始分类与异常链），冲突则抛「与终态
   一致的异常」并用 `__cause__` 保留原始诊断——保证调用方按异常类型判断结果时与
   Journal / 指标一致。上游没抛则按已交付终态兜底构造。
3. **缺失终态**：流结束仍无终态 → `HarnessIncompleteTurnError`（按中断处理，不把半截
   执行当成功）。
4. **显式关闭**：`resolve()` 无论成功、失败还是缺失终态，返回前都显式
   `aclose()` 上游流（放在 `finally`，外部任务在 drain 期间取消也保证关闭），不依赖
   GC 时机；外部任务取消（`asyncio.CancelledError`）直接抛出，不被吞掉。

`ConversationRunner` 因为需要「取下一事件的同时监听取消信号」（`_next_cancellable`
并发竞速 `__anext__` 与 `cancel_event.wait()`，取消优先并抛内部 `_UserCancelled`），
不能直接用封装好的 `TerminalStream`，而是自己持有 `TerminalPolicy` 控制取数节奏；
`StepRunner` 这类简单消费方则用即用封装 `TerminalStream`（`async with` 只产出首个终态
及其之前的事件，退出上下文时完成 drain + 一致异常 + 显式关闭）。

### 一轮事件流与终态时序

```mermaid
sequenceDiagram
    autonumber
    participant C as 调用方
    participant R as ConversationRunner
    participant TP as TerminalPolicy
    participant S as 基座事件流
    participant J as TurnJournal

    C->>R: stream(TurnRequest)
    R->>J: start(turn_id)
    R->>S: iter_session_events 取下一事件
    loop 直到首个终态
        R->>TP: accept(event)
        TP-->>R: True 接受
        R->>J: append（改写 turn_id 与连续序号）
        R-->>C: yield event
    end
    alt 终态是 turn.failed 或 turn.cancelled
        R->>J: finish(failed 或 cancelled)
        R->>TP: resolve(stream) 限时 drain
        TP-->>R: 与终态一致的异常
        R-->>C: raise（原始异常或终态一致异常）
    else 终态是 turn.completed（扣住）
        R->>R: 落盘 checkpoint（期间不接受取消）
        alt checkpoint 失败
            R-->>C: 补发 turn.failed（phase=checkpoint）后原样抛出
        else checkpoint 成功
            R->>J: append session.checkpointed 与 turn.completed
            R->>J: finish(completed)
            R-->>C: yield session.checkpointed
            R-->>C: yield turn.completed
        end
    end
    R->>S: 显式 aclose 上游流
```

图注：成功路径上 `session.checkpointed` → `turn.completed` 的先后关系，失败/取消路径
上「先记账、再 drain、异常类型与终态一致」的收口，以及返回前对上游流的显式关闭。

### 取消

`runner.cancel(turn_id, owner=..., key=...)` 线程安全地请求中止活跃轮次（跨事件循环时经
`loop.call_soon_threadsafe`）。取消不是直接中断迭代，而是一个**信号 + 竞速取数**机制：
每轮持有一个 `cancel_event`，事件流阶段用 `_next_cancellable` 并发竞速
`stream_iter.__anext__()` 与 `cancel_event.wait()`——取消事件先置位则取消取数任务并抛内部
信号异常 `_UserCancelled`，由 `stream` 捕获后补发带 `phase` 的 `turn.cancelled` 事件、
记账，再抛 `HarnessCancelledError`。排队等租约阶段同样可取消：`_acquire_session` 同时监听
取消事件，且负责回收可能已拿到的租约（调 `cm.__aexit__` 释放槽位，取消排队者不影响
已持有租约的轮次）。成功终态收到后先 `detach_active()` 再落盘，checkpoint 期间不再接受取消。

轮次 ID 防重：调用方给的 `turn_id` 若在活跃表或 Journal 中已存在，直接抛新增的
`DuplicateTurnError`（`kind="duplicate"`，见 [errors.py](../../src/agent_harness/errors.py)；
`classify_error` 的返回值集合因此扩展为含 `duplicate`，且属重试无意义类，详见
[事件协议](../concepts/event-protocol.md)）；未给时自动生成 `uuid4` 并循环避开冲突。

### 执行阶段与失败表达

每个失败/取消终态事件的 `data["phase"]` 标明失败发生在哪个阶段（`ExecutionPhase`：
`acquire / startup / resume / skills / streaming / checkpoint / cleanup`），让消费方能区分
「模型本身执行失败」与「模型已生成完但状态保存失败」。流外阶段（取租约、resume、技能、
checkpoint）的异常也会被补发成统一终态事件，原始异常原样抛出（不改类型）。清理块
**不改写 phase**——否则 checkpoint 阶段抛出的异常会被误标成 cleanup；清理自身先关事件流
再关会话，异常只记日志不外抛。

终态记录用 `terminal_recorded` 标志做一次性承诺：终态一旦记账（指标 + Journal），消费方
提前关闭（`GeneratorExit`，记 `interrupted`）、外部取消（只记账不 yield）、后续异常都
不得再改写终态——保证 `stats()` 的轮次计数守恒（见下文可观测性）。

### 上下文交接

新建会话（换基座 / 换模型 / home 丢失，由 `resume_detailed` 判定，见
[SessionManager](../../src/agent_harness/session.py) 的指纹校验）时按
「结构化任务上下文 → 历史回放（优先）/ 滚动摘要」顺序前置注入；续接成功时只用原生上下文，
历史回放不重复注入，但仍在 `session.checkpointed` 事件里确认 `history_applied`，供主机
清除快照。滚动摘要由 `handoff.append_turn` 维护，`handoff_chars=0` 可整体关闭；
本轮带完整历史回放时摘要从本轮重新起算，不把回放再抄一遍。

技能注入每轮无条件执行：`apply_skills`（空列表也调，清残留）+ 逐轮
`enforce_skill_selection`；失败只告警并计入 `skill_apply_failures`，不中断整轮。
SDK 按技能路径归名产生的根目录名噪音（如 `.skills`）会在上报前剔除。

## TurnJournal：有界回放日志

`TurnJournal` 在 Runner 旁保存最近若干轮的**统一事件协议**事件（不落盘、线程安全），
支撑 `GET /v1/chat/turns/{turn_id}/events?afterSeq=4` 式的断线重连
<!-- openwiki: broken internal link [../concepts/session-state.md] file "../concepts/session-state.md" does not exist. Fix the href or restore the target, then delete this comment. -->
（恢复流程见[会话状态](../concepts/session-state.md)）。

- **有界**：默认 `DEFAULT_MAX_TURNS=200` 轮、`DEFAULT_MAX_EVENTS_PER_TURN=2000` 事件。
  单轮事件超限丢最旧、保留尾部最新上下文并标 `truncated`；轮数超限**只淘汰已结束的
  最旧记录，绝不淘汰正在跑的轮次**（`_prune_locked`）。
- **快照隔离**：写入与读取都经 `_safe_copy` 深拷贝——调用方修改自己拿到的事件不会污染
  Journal 内部数据；字段不可 `deepcopy` 时退化为浅拷贝（仍复制顶层容器）。旁路日志永不
  打断主流程：写入/回放不因某个字段不可拷贝而抛错。
- **序号连续性**：`get(after_seq>0)` 识别三类不连续并置 `reset_required=True`：
  ①容量截断导致游标之前的记录已被淘汰；②返回的事件序号没有从 `after_seq+1` 开始连续
  递增（数据缺口，如 1,2,4 缺 3）；③游标超出日志已知最大序号（客户端比日志更超前）。
  此时客户端应重新拉 `after_seq=0` 的完整快照。
- **finish 永不抛**：`finish()` 遇到已被淘汰（或从未 `start`）的 turn_id 会补一条空归属
  记录，绝不因缺参数抛错——记录终态是旁路职责，不能反噬主流程。`start()` 对重复
  turn_id 不覆盖已有记录（Runner 侧已用 `DuplicateTurnError` 拒绝，这里守内部一致性）。
- 状态机：`running / completed / failed / cancelled / interrupted`，与 Runner 的
  `account_*` 记账一一对应；`active_turns()` / `stats()` 供监控。

对应守护测试：`tests/test_journal.py`（快照隔离、序号缺口 `reset_required`、游标超前、
不可拷贝 payload、淘汰保 running、finish 不抛）。

## StepRunner：单步执行内核

聊天已有 `ConversationRunner` 负责多轮编排；工作流步骤此前分散在 Django 工作流、容器
Codex 执行器、容器 DSH 执行器三处各自消费事件。`StepRunner` 把单轮执行的公共部分收拢：
统一走 `iter_session_events` 消费事件、归集统一口径的 `StepOutcome`（最终回复 / 文本字数 /
终态 status / usage / 工具事件 / thread_id）。两个入口按调用方形态划分：

- **`StepRunner.run(request, ...)`**：面向持有 `TaskAgentScope` 的调用方（Django 工作流）。
  经 `scope.get(backend)` 取 agent、`agent.session(...)` 开一轮会话（可带 thread_id / cwd /
  model / skills / sandbox），再委托 `run_chat`；无 scope 时抛 `RuntimeError`。
- **`StepRunner.run_chat(chat, request, ...)`**：面向**已经建好会话**的调用方（容器
  Codex/DSH 执行器），直接消费该 chat 的一轮事件。

模块约 190 行。两者统一走 `iter_session_events`（strict 终态契约：只有 `turn.completed`
算成功）消费事件；`run_chat` 用 `TerminalStream` 封装（`async with` 只产出首个终态及其
之前的事件，退出上下文时完成 drain + 一致异常 + 显式关闭），终态规则由 `TerminalPolicy`
统一保证（0.9.0）：首个终态生效，其后事件一律拒收；失败 / 取消终态一定抛异常而**不会**
返回 outcome（修复「失败后补发 completed 被当成成功」），异常类型与首个终态一致；缺失
终态抛 `HarnessIncompleteTurnError`；返回前显式关闭上游流，不依赖 GC 时机，也不吞异常。
与 Runner 不同的是技能与任务上下文策略更宽容：`apply_skills` /
`enforce_skill_selection` 失败只告警继续执行；`task_context` 渲染后前置拼进 prompt；
`stream_skills` 显式给出时才透传给基座。`_emit` 事件回调的失败只告警，不中断执行。

对应守护测试：`tests/test_steps.py::test_run_chat_propagates_terminal_errors`（终态错误
原样上抛）、`test_run_chat_ignores_events_after_completed`、`test_step_runner_run_uses_scope`，
以及 0.9.0 新增的 `test_step_failed_then_completed_raises`、`test_step_cancelled_then_completed_raises`、
`test_step_failed_then_blocking_fails_fast`（宽限超时快速失败）、`test_step_closes_stream_before_return`。

## 可观测性：pool.stats() 与 runner.stats()

`stats()` 在两处都是稳定的观测契约：

- **`RuntimePool.stats(include_owners=True)`**：槽位数 / busy / idle / waiting / 是否已关闭，
  加累计指标——`attempts` 与 `acquires` 成功租约数、`avg_acquire_wait_ms` / `max_acquire_wait_ms`
  （含同会话串行与容量满的排队等待）、`acquire_timeouts`、`created` / `factory_calls` /
  `factory_failures` / `avg_factory_ms` / `max_factory_ms`（冷启动参考）、`rebuilds` 与
  `rebuild_reasons`（stale / unhealthy / config_changed 分类计数）、`evictions`（LRU 淘汰）、
  `idle_releases`、`unhealthy`、`stale_releases`。`include_owners=False` 供健康接口等
  非授权上下文使用。
- **`ConversationRunner.stats()`**：汇总对话指标、池快照（不含 owner 明细）与 Journal 指标，
  外加 `turns_running` 与活跃轮次明细。对话指标含恢复成功率（`resume_rate` 与
  `resume_reasons`）、首 token 耗时（avg/max）、整轮耗时、上下文交接注入计数、
  `checkpoint_failures`、`skill_apply_failures`。

**轮次计数守恒**（0.8.4）：`turns_started == turns_completed + turns_failed +
turns_cancelled + turns_interrupted + turns_running`。这是 `terminal_recorded` 一次性承诺
与「终态后不再接受事件」两条机制共同保证的对外口径，监控侧可据此对账。

## 关键测试地图

| 主题 | 测试 |
| --- | --- |
| 池：同会话串行 / 异会话并行、LRU 淘汰、全 busy 等待、全局容量 | `tests/test_pool.py` |
| 池：config_fp 重建、崩溃类异常判 stale、健康检查、invalidate | `tests/test_pool.py` |
| 池：重建期间取消不泄漏 busy 槽位、工厂失败不泄漏容量、获取超时指标 | `tests/test_pool.py` |
| Journal：after_seq 回放、截断标记、淘汰保 running、序号缺口/游标超前 reset_required、快照隔离 | `tests/test_journal.py` |
| Runner：fresh/resumed 提示词拼装、历史回放确认、滚动摘要、任务上下文 | `tests/test_conversation.py` |
| Runner：失败终态不落 checkpoint、checkpoint 失败阻断完成信号、主动取消、排队中取消、Journal 回放 | `tests/test_conversation.py` |
| Runner：技能无条件 apply、失败容忍计数、提前关闭仍守恒计数、stats 汇总池指标 | `tests/test_conversation.py` |
| Steps：run_chat 归集与回调、终态错误上抛、completed 后事件忽略、run 走 scope、失败/取消后补 completed 必抛、返回前关流 | `tests/test_steps.py` |
| 终态策略：首个终态生效、一致异常与异常链、缺失终态、drain 超时兜底、显式关闭与外部取消 | `tests/test_terminal.py` |
| 终态策略接入回归（0.9.0）：先 failed 后 cancelled / 先 cancelled 后 failed 时异常与 Journal 一致、两 Runner 共用规则 | `tests/test_fault_matrix.py` |
| 轮次 ID 防重（重复 turn_id 拒绝）、完成后补发 delta/重复终态忽略、终态指标恰好一次 | `tests/test_fault_matrix.py` |
