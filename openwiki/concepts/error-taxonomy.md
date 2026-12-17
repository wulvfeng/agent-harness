---
type: error-model
title: 错误分类学与终态策略（Error Taxonomy & Terminal-State Policy）
description: agent_harness 的两条收口规则——HarnessError 基类与 kind 标签子类、classify_error 的稳定分类表（1.0 起纳入兼容性承诺），以及以 TerminalPolicy / TerminalStream 为唯一真相源的终态收口（首个终态生效、限时 drain 原样重抛、显式关闭）与 ExecutionPhase 阶段化失败。
tags: [errors, error-taxonomy, terminal-state, terminal-policy, retry-policy, observability]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
---

# 错误分类学与终态策略（Error Taxonomy & Terminal-State Policy）

一轮对话可能以三种方式收尾：**模型执行失败**、**状态保存失败**、**底层基座
断了**。这三类问题在业务层需要走完全不同的分支（重试 / 告警 / 重建运行时），
所以包内把「错误怎么分类」与「终态怎么收口」各自收成一处：

- `src/agent_harness/errors.py`：**错误分类学**。一个基类 `HarnessError` + 一组
  带 `kind` 标签的子类，加一个把任意异常映射成稳定字符串的 `classify_error()`。
  业务层只认这两样东西。
- `src/agent_harness/terminal.py`：**终态策略**（0.9.0 起）。`ConversationRunner`
  与 `StepRunner` 共用的唯一终态真相源，负责「首个终态生效 + 一致异常 + 限时
  drain + 显式关闭」。

事件层的原始归一化与 strict 契约见
[统一事件协议 v1](event-protocol.md)；两个 Runner 如何把这两层接进一轮编排见
[轮次编排](../architecture/conversation-orchestration.md)。

## 一、错误分类学：一个基类、一组 kind 标签

### 1.1 基类与子类

`HarnessError` 直接继承 `RuntimeError`，这是刻意的历史兼容点：老代码里的
`except RuntimeError` 仍然能兜住所有包内可预期错误。每个子类只用一个类属性
`kind` 打标签，标签值就是 `classify_error()` 的返回值——**类名承载类型，
`kind` 承载策略**，两者解耦后新增异常类型不会改动分类逻辑。

| 异常类 | `kind` | 语义 |
|---|---|---|
| `HarnessError` | `harness` | 所有可预期错误的基类（`RuntimeError` 子类） |
| `HarnessConfigError` | `config` | 配置非法（接入点 / provider / 协议 / 缺参数） |
| `HarnessNotStartedError` | `not_started` | 运行时 / 会话未启动（或已关闭） |
| `HarnessTimeoutError` | `timeout` | 调用超时（含 `RuntimePool` 排队等租约超时） |
| `HarnessCancelledError` | `cancelled` | 调用被取消（用户取消 / 底层取消终态） |
| `HarnessTurnFailedError` | `failed` | 本轮以失败终态收尾（额外携带 `error` / `error_type`） |
| `HarnessIncompleteTurnError` | `incomplete` | 事件流结束时没有收到任何终态事件（0.8.x 新增） |
| `DuplicateTurnError` | `duplicate` | 同一轮次 ID 已存在，拒绝重复执行（0.8.x 新增） |

两条设计约束值得单独记住：

- **既有异常名不变**：基座侧的 `CodexServiceError`（`codex/service.py`）与
  `DshError`（`backends/dsh.py`）都保留原类名并继承 `HarnessError`，老代码
  `except CodexServiceError` / `except DshError` 行为完全不变——统一分类学是
  **加法**，不是替换。
- **`kind` 是策略入口，不是文案**：`failed` / `incomplete` / `cancelled` 三个
  终态相关 `kind` 与终态策略（第二节）一一对应；`HarnessTurnFailedError` 在
  构造时把终态事件里的 `error` / `error_type` 原样存到实例属性上
  （`self.error` / `self.error_type`），便于消费方落库与告警时不必再解析异常
  文本。

### 1.2 `classify_error()` 的稳定分类表

`classify_error(exc)` 把**任意** `BaseException`（含第三方 SDK 抛出的）映射成
一个短字符串，供重试 / 降级 / 告警分支使用。判定顺序是固定的，先命中先返回：

| 顺序 | 判定条件 | 返回 |
|---|---|---|
| 1 | `isinstance(exc, asyncio.CancelledError)` | `cancelled` |
| 2 | `isinstance(exc, HarnessError)` | 该实例的 `kind`（缺省兜底 `harness`） |
| 3 | `isinstance(exc, (TimeoutError, asyncio.TimeoutError))` | `timeout` |
| 4 | 类名含 `cancel` / `interrupt` | `cancelled` |
| 5 | 类名含 `timeout` / `timedout` | `timeout` |
| 6 | 类名含 `notstarted` / `not_started` | `not_started` |
| 7 | 类名含 `config` / `invalid` | `config` |
| 8 | 类名含 `structured` / `parse` | `parse` |
| 9 | 其余 | `fatal` |

注意 4–8 步是**按异常类名的小写子串**匹配：这是为了在不 import SDK 的前提下，
让第三方基座抛出的、名字里带语义的异常也能落到正确的重试分支；匹配不中一律
`fatal`（fail-closed，宁可当未知失败告警，也不误判成可重试）。

**操作约定**（写在 `classify_error` 的 docstring 里，接入方应据此写分支）：

- `cancelled` 类异常**永远不要重试**——取消是调用方的决定，重试等于无视它；
- `config` / `not_started` / `duplicate` **重试无意义**——分别是配置错误、
  运行时没起来、重复提交，都要改代码 / 改参数而不是重跑；
- `timeout` 才是可退避重试的类别；`parse` 通常值得换一次模型或降级；
- `fatal` 表示分类器不认识它，应先落日志再决定是否重试。

**1.0 起该返回值集合纳入兼容性承诺**：`README.md` 的「公共 API 稳定性（1.0 起）」
把「异常类型层级、各自 `kind` 取值、`classify_error()` 返回值」列为 Stable；
`tests/test_public_api.py` 把它变成可执行断言（见第五节）。

## 二、终态策略：`terminal.py` 是唯一真相源

### 2.1 为什么需要一个独立模块

0.8.x 时终态规则分散在三处，各维护一部分，改一处另一处就漏：`events.py` 做
SDK 事件归一化与 strict 校验（**以最后一个终态为准**）、`conversation.py` 做
首个终态与记账、`steps.py` 做结果提取与成功终态截断。由此产生过三类真实故障：

1. 底层先发 `turn.failed` 又发 `turn.completed` 时，StepRunner 以最后一个终态
   为准，把**失败执行当成成功返回**；
2. 底层先 `turn.failed` 又 `turn.cancelled` 时，ConversationRunner 抛
   `HarnessCancelledError`，而 Journal 记的是 `failed`——调用方按异常类型判断
   的结果与 Journal 冲突；
3. `break` 退出异步迭代后上游生成器没有显式关闭，清理时机由 GC 决定。

`terminal.py` 把规则收成一处，`TERMINAL_EVENT_TYPES`（`turn.completed` /
`turn.failed` / `turn.cancelled`）与 `events._TERMINAL_EVENTS` 保持一致，并有
测试防漂移。

### 2.2 四条规则

1. **首个终态生效**：第一个终态事件即定案，其后的事件一律拒收——不再外发、
   不再记账、不再污染结果。`TerminalPolicy.accept()` 返回 `False` 即表示拒收，
   调用方据此 `break`。
2. **异常与终态一致**：终态交付后在限定时间内把上游流走完取回原始异常；类型与
   已提交终态一致就**原样抛出**（保留 `TimeoutError` /
   `HarnessIncompleteTurnError` 等原始分类），冲突则抛「与终态一致的异常」并用
   异常链（`__cause__`）保留原始诊断。
3. **缺失终态**：流结束仍无任何终态 → `HarnessIncompleteTurnError`。「没有终态」
   不等于成功，按中断处理，避免半截执行被当成成功落库。
4. **显式关闭**：退出前显式 `aclose()` 上游流，不依赖 GC 时机。

### 2.3 `TerminalPolicy` 的状态与接口

```mermaid
stateDiagram-v2
    [*] --> Pending
    Pending --> Pending: accept 非终态事件，返回 True
    Pending --> Settled: 首个终态事件定案
    Pending --> Settled: 流结束仍无终态
    Settled --> Settled: accept 任意后续事件，返回 False
    Settled --> Resolve: resolve 开始收尾
    Resolve --> Done1: 成功终态或一致异常，返回 None 或原异常
    Resolve --> Done2: 上游未抛或 drain 超时，按已提交终态兜底
    Done1 --> [*]
    Done2 --> [*]
```

图注：`TerminalPolicy` 的状态迁移——首个终态定案后事件被拒收，收尾统一走
`resolve()` 的一致性判定与兜底。

- **状态属性**：`settled`（是否已见首个终态）、`kind`
  （`completed` / `failed` / `cancelled`，未定案为 `""`）、`succeeded`、
  `terminal`（原始终态事件）、`close_failed`（关闭失败标记）。
- **`expected_exception()`**：按已提交终态构造「应当抛出」的异常——成功终态或
  未定案返回 `None`；`turn.cancelled` → `HarnessCancelledError`；否则
  `HarnessTurnFailedError`（`error` / `error_type` 取终态 `data`）。
- **`resolve(stream_iter)`**：返回 `BaseException | None`，`None` 表示本轮成功。
  关键路径：
  - 未定案 → 关闭上游 + 返回 `HarnessIncompleteTurnError`；
  - 成功终态 → **不 drain**（行为异常的 SDK 可能在 done 后阻塞），直接关闭并
    返回 `None`；
  - 失败 / 取消终态 → `_drain()` 取回上游异常，再按一致性表处理；
  - `close()` 一律放在 `finally`：外部任务在 drain 期间取消时 `_drain` 会直接抛
    `CancelledError`，若不兜住就会跳过关闭，上游生成器的 `finally`（释放锁 /
    后台任务 / SDK 资源）只能等 GC。

**一致性规则表**（`resolve()` 的核心契约）：

| 已提交终态 | 上游异常 | 处理 |
|---|---|---|
| `failed` | `TimeoutError` / 各类失败 | 原样抛出（保留分类） |
| `failed` | `HarnessCancelledError` | 抛 `HarnessTurnFailedError` 并 `from` 链接 |
| `cancelled` | `HarnessCancelledError` | 原样抛出 |
| `cancelled` | `HarnessTurnFailedError` 等 | 抛 `HarnessCancelledError` 并 `from` 链接 |

一致性比对用 `_exception_kind()` 把异常粗分为「取消类 / 失败类」两类即可，
不必逐一比对类型——**调用方按异常类型判断结果时，不会与 Journal / 指标记录
的终态打架**。

外部任务取消（`asyncio.CancelledError`）**直接从 `resolve()` 抛出**，不走返回值：
取消不是上游的终态决策，必须尊重取消信号。`_drain()` 内部也显式放行
`CancelledError`，吞掉会把「超时」误当成上游抛出的终态异常。

### 2.4 限时 drain 与两个超时常量

`_drain()` 用 `asyncio.wait_for` 包住一个内部协程，双重设限：

- **时间**：`drain_timeout`（默认 `DEFAULT_DRAIN_TIMEOUT = 5.0` 秒）内没走完就
  放弃，返回 `None`，由调用方按已交付终态兜底构造异常——绝不让行为异常的 SDK
  把本轮挂死；
- **事件数**：`_MAX_DRAIN_EVENTS = 256`。丢弃事件达到上限同样放弃，且每 32 次
  让出一次事件循环（`asyncio.sleep(0)`），避免「立即可用的事件」把定时器饿死。

`close_timeout`（默认 `DEFAULT_CLOSE_TIMEOUT = 5.0`）限制 `aclose()` 的耗时；
`close()` 只吞 `Exception`，取消类 `BaseException` 仍向上传播，超时 / 取消 /
异常都只置 `close_failed` 并告警，收尾失败不覆盖主流程。重复关闭是安全的
（已耗尽的生成器 `aclose()` 是空操作）。

### 2.5 两个消费方：`TerminalStream` 与手工 `TerminalPolicy`

- **简单消费方用 `TerminalStream`**：`async for` 只产出「首个终态及其之前」的
  事件，退出上下文时完成 drain + 一致性异常 + 显式关闭。`StepRunner.run_chat()`
  就是这么用的（`steps.py` 把 `drain_timeout` / `close_timeout` 透传进去）。
  `__aexit__` 里有两条重要例外：消费方自己抛异常、或所在异步生成器被关闭
  （`GeneratorExit`）时**只负责显式关闭、不抛新异常**（否则生成器会报
  `ignored GeneratorExit`）；消费方**主动提前退出**（上游并未耗尽）时也不抛
  「缺失终态」——放弃本轮是消费方的选择，不该被当成契约违反。
- **需要自己控制取数方式的用 `TerminalPolicy`**：`ConversationRunner` 保留
  `_next_cancellable()`（取数与取消信号竞速）来驱动 `policy.accept()`，所以它
  不套 `TerminalStream`，而是手工循环 + 收尾 `policy.resolve()`。

## 三、`ExecutionPhase`：阶段化失败

`ExecutionPhase`（0.8.4）是写进失败 / 取消终态事件 `data["phase"]` 的枚举，让
消费方能区分「模型本身执行失败」与「模型已生成完但状态保存失败」：

```mermaid
flowchart TD
    A["STARTUP"] --> B["ACQUIRE 取池租约"]
    B --> C["RESUME 会话恢复"]
    C --> D["SKILLS 技能注入与收敛"]
    D --> E["STREAMING 事件流"]
    E --> F["CHECKPOINT 状态落盘"]
    F --> G["CLEANUP 关闭事件流与会话"]
```

图注：`ConversationRunner.stream()` 内 `phase` 的推进顺序；流外阶段抛出的异常
都会被补发成带该 `phase` 的统一终态事件。

编排上的关键约定：

- **流外失败也统一成终态事件**：`acquire` / `resume` / `skills` / `checkpoint`
  等阶段抛出的异常，以及流内未产出终态的异常，都会被 `terminal_event_for()`
  补发成一条 `turn.failed`（`data` 含 `error` / `error_type` / `turn_id` /
  `phase`），`HarnessCancelledError` 则补发 `turn.cancelled`；**原始异常随后原样
  抛出**，不在事件层被改写成别的类型。
- **`CLEANUP` 不参与失败标注**：`finally` 里的清理路径**不能改写 `phase`**，否则
  `CHECKPOINT` 阶段抛出的异常会被误标成 `cleanup`；清理自身的异常只记日志、
  不外抛。
- **指标守恒**：`stats()` 承诺
  `turns_started == turns_completed + turns_failed + turns_cancelled
  + turns_interrupted + turns_running`，与 `phase` 一起构成排障时的两条口径。

## 四、池层：崩溃信号识别与运行时重建

`RuntimePool`（`pool.py`）不生产分类，而是**消费**异常来做运行时生命周期决策：
lease 体内抛出的异常如果意味着「底层基座已不可用」，释放阶段就回收该 runtime，
下次请求重建基座。

`_should_invalidate(exc)` 的判定刻意保守：

- `asyncio.CancelledError` **一律不算崩溃**（取消是调用方的决定，不该销毁运行时）；
- `HarnessError` 且 `kind == "not_started"` → 判 stale；
- 其余按异常类名匹配 `_CRASH_HINTS` 小写子串：`transportclosed` /
  `processclosed` / `brokenpipe` / `connectionreset` / `connectionclosed` /
  `unexpectedeof` / `eof`。

命中即 `_release(lease, stale=True)`：槽位从池里摘除、`stats()` 的
`stale_releases` 计数 +1、旧 `SessionManager` 被安全关闭。只认明确的传输 /
进程断裂名，是为了**不误伤业务错误**——`ValueError("业务错误")` 之类的异常
不会导致槽位被回收（`tests/test_pool.py` 对此有专门断言）。

另有两条主动失效通道：`invalidate(owner, key)`（空闲的立即摘除关闭，在跑的标
`stale` 等释放时回收）与可选的 `health_check(manager)`（复用空闲槽位前校验，
返回 `False` 或抛异常都按失效处理，`unhealthy` 计数 +1）。ConversationRunner 的
清理路径也会兜底调用 `pool.invalidate()`：事件流 / 会话关闭失败（或
`policy.close_failed`）时主动失效槽位，避免把一个可能已损坏的 runtime 留在池里。

## 五、兼容性承诺与测试锚点

1.0 起，下列内容被 `README.md`「公共 API 稳定性」列为 Stable，并由
`tests/test_public_api.py` 断言守卫（破坏任何一条都会让该测试变红）：

- `ERROR_KINDS` 表：八个异常类的**子类归属与 `kind` 取值不得漂移**；
  `HarnessError` 必须是 `RuntimeError` 子类；
- `CLASSIFY_VALUES` 承诺集合：`cancelled` / `timeout` / `not_started` / `config` /
  `parse` / `harness` / `failed` / `incomplete` / `duplicate` / `fatal`——注意
  **`duplicate` 自 0.8.x 引入 `DuplicateTurnError` 起也在承诺集合内**，`classify_error`
  对任何样本异常都只能返回这十个值之一；
- `PHASES`：`ExecutionPhase` 的七个枚举值与失败事件 `data["phase"]` 口径；
- `TERMINAL_EVENT_TYPES`：恰好覆盖三个终态事件类型；
- **终态语义**：`tests/test_public_api.py::TerminalSemanticsTests` 直接验证
  「首个终态生效」（`turn.failed` 定案后拒收迟到的 `turn.completed`）与
  「失败终态永不解析为成功」（`succeeded` 为 `False` 且 `expected_exception()`
  非空）。

行为回归在以下三处：

- `tests/test_terminal.py`：策略层直测——终态集合防漂移、首个终态生效与后续
  事件拒收、缺失终态 → `HarnessIncompleteTurnError` 且上游被关闭、成功终态
  `resolve()` 返回 `None`、一致异常原样抛出、`failed`+取消 / `cancelled`+失败
  两种冲突用异常链保留诊断、drain 超时按已提交终态兜底、外部取消直接传播、
  关闭幂等、外部取消期间上游仍被显式关闭；以及 `TerminalStream` 的主动提前
  退出、消费方异常不被掩盖、`GeneratorExit` 不抛新异常。
- `tests/test_conversation.py`：Runner 接入——checkpoint 失败补发
  `phase == "checkpoint"` 的 `turn.failed` 且**绝不出现**
  `session.checkpointed` / `turn.completed`，原始异常原样抛出；取消终态只记
  `turns_cancelled`；重复 `turn_id` 抛 `DuplicateTurnError`（活跃轮次与已留存
  轮次都拒绝，且原记录不被改写）。
- `tests/test_pool.py`：崩溃类异常（`TransportClosedError` /
  `HarnessNotStartedError`）触发 runtime 回收与重建，普通业务错误不触发。