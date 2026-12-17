---
type: workflow
title: 工作流：StepRunner 单步执行内核
description: 讲清工作流步骤与聊天共用的单轮执行内核——StepRequest 输入与 StepOutcome 结果归集口径（reply/status/text_chars/usage/tool_events/thread_id）、run()（TaskAgentScope 工作流入口）与 run_chat()（已建会话的容器执行器入口）两条路径、TaskContext 与技能注入，以及 0.9.0 起失败/取消终态必抛 HarnessError 子类、终态后限时 drain 与显式关闭的终态契约。
tags: [step-runner, terminal-policy, task-context, skill-injection, workflow-step, drain-timeout]
sources:
  - id: openwiki-source-771bca798630166790e4078d
    resource: repo://src/agent_harness/events.py
  - id: openwiki-source-0e5e621a1905aaed77a7fdc6
    resource: repo://src/agent_harness/scope.py
  - id: openwiki-source-43631466fcf0a29673d5d805
    resource: repo://src/agent_harness/steps.py
  - id: openwiki-source-e905527871d40f0e8ebdd80a
    resource: repo://src/agent_harness/terminal.py
  - id: openwiki-source-844b0c61648534bfab5dfe60
    resource: repo://tests/test_fault_matrix.py
  - id: openwiki-source-e510e56888bda49e28e3d969
    resource: repo://tests/test_steps.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
---

# 工作流：StepRunner 单步执行内核

`StepRunner`（[steps.py](../../src/agent_harness/steps.py)）是 agent-harness 0.8.0
引入的**单轮（单步）执行统一内核**。背景：多轮聊天已有
`ConversationRunner`（[conversation.py](../../src/agent_harness/conversation.py)）
负责编排，但工作流步骤在 Django 工作流、容器 Codex 执行器、容器 DSH 执行器三处
各自消费事件——事件口径、终态判定、结果归集三份实现改一处漏一处。`StepRunner`
把「单轮执行」的公共部分收拢为一处：

- 事件消费统一走 `iter_session_events`（strict 终态契约）；
- 结果归集统一口径：最终回复 / 文本字数 / 终态 status / usage / 工具事件 / thread_id；
- 可选注入 `TaskContext` 与技能；
- 取消 / 超时沿用底层异常类型（`HarnessError` 子类），**不吞异常**。

与 `ConversationRunner` 的分工：**ConversationRunner 管多轮聊天编排**（池租约、
resume、checkpoint、Journal 记账、用户输入桥——见
[ConversationRunner 轮次编排](conversation-turn.md)），**StepRunner 只管一轮
步骤的执行与结果归集**，不做会话恢复、不落 Journal。两者共享同一套底层契约：
事件流走 `iter_session_events`（事件字段口径见
[Capabilities 与统一事件](../concepts/capabilities.md)），
终态判定统一交给 terminal.py 的 `TerminalPolicy` / `TerminalStream`——这是两个
Runner 共用的**唯一终态真相源**，防规则漂移（有测试锁定，见下文）。

## 输入：StepRequest

单步执行输入是一个 dataclass，字段即「这一步需要什么」：

```python
StepRequest(
    prompt="完成第四章改写",     # 步骤指令
    backend="codex",             # 目标基座（run() 入口按它取 agent）
    skills=("/skills/a",),       # 本轮要注入的技能根目录
    timeout=None,                # 透传给会话 stream 的单轮超时
    task_context=None,           # TaskContext 或等价 dict，渲染后前置到 prompt
    thread_id="",                # 续接的会话线程；空 = 新会话
    cwd="", model="", sandbox="",  # 会话创建参数（run() 入口）
    stream_skills=None,          # 透传兼容位，见下
)
```

**`stream_skills` 的兼容语义**：部分基座（如 codex）的 stream 支持逐轮传
skills 参数。`stream_skills` 默认 `None`，含义是**不传**——只有显式给出时才作为
`skills=` 关键字透传给 `iter_session_events` 的下游 stream。它与会话创建时的
`request.skills`（决定技能根目录）是两条独立通道：前者是逐轮开关参数，后者是
注入/收敛的根清单。

## 输出：StepOutcome

单步结果统一归集为一个 `StepOutcome`：

| 字段 | 来源 |
| --- | --- |
| `reply` | `turn.completed` 事件的 `text`；为空时回落到 TEXT_DELTA 增量拼接 |
| `status` | `turn.completed` 的 `status` 字段 |
| `text_chars` | 所有 TEXT_DELTA 文本长度累计 |
| `usage` | `turn.completed` 的 `usage`（非 dict 时归一为空 dict） |
| `tool_events` | 每条 `tool.completed` / `tool.failed` 事件的 dict 拷贝（含 `type`） |
| `content` | 全部 TEXT_DELTA 增量拼接 |
| `thread_id` | 会话的 `thread_id`，回落到 request 里的值 |

注意：**成功终态之外的结局（失败/取消/缺失终态）不会产生 StepOutcome——一定抛
异常**（见「终态与异常」一节）。另外，`completed` 但 `reply` 为空是合法结果：
StepRunner 只负责执行契约，「声明了产物却没产出」由平台侧产物守卫判定，不会被
误判为异常（`test_success_without_artifacts_is_reported_as_completed_step`）。

## 两个入口：run() 与 run_chat()

```mermaid
flowchart TD
    A["StepRunner(scope, keep_system_skills)"] --> B["run(request)"]
    B --> C["scope.get(backend, config)"]
    C --> D["agent.session(thread_id, cwd, model, skills, sandbox)"]
    D --> E["run_chat(chat, apply_skills=True)"]
    F["容器 Codex/DSH 执行器（会话已建好）"] --> E
    E --> G["技能注入 apply_skills / enforce_skill_selection（失败仅告警）"]
    G --> H["TaskContext.render() 前置到 prompt"]
    H --> I["iter_session_events + TerminalStream"]
    I --> J["归集 StepOutcome 并返回"]
    I -->|"失败/取消/缺失终态"| K["抛 HarnessError 子类"]
```

图：StepRunner 的两条入口——`run()` 自建会话、`run_chat()` 直接消费已建会话；
终态失败路径以异常收尾而非返回 outcome。

**`StepRunner.run(request, config=..., on_event=...)`——面向持有
`TaskAgentScope` 的调用方（Django 工作流）。** scope 为 None 直接抛
`RuntimeError`。执行顺序：

1. `scope.get(request.backend, config=config)` 取（必要时构建）该基座的 agent；
   scope 是任务级 agent 池，同一任务内每个基座一个实例（见
   [scope.py](../../src/agent_harness/scope.py)）；
2. 组装会话参数并 `async with agent.session(...) as chat`：`thread_id` /
   `cwd` / `model` 空串归一为 `None`，`skills` 非空才传，`sandbox` 非空才传；
3. 委托 `run_chat(chat, request, apply_skills=True, keep_system_skills=...)`。

这保证了**工作流中途切换基座或模型时天然开新会话**：`run()` 每次都重新走
`scope.get` + `agent.session()`，旧线程不沿用
（`test_switch_backend_mid_workflow_uses_new_agent_and_model`）。

**`StepRunner.run_chat(chat, request, ...)`——面向已经建好会话的调用方（容器
Codex/DSH 执行器）。** 它是类方法，不依赖 scope；`scope` 只被 `run()` 使用。
关键参数：

- `apply_skills=False`（默认）：是否做技能注入/收敛；
- `keep_system_skills=False`：构造器级配置，控制收敛时是否保留基座自带系统技能；
- `drain_timeout`（默认 `DEFAULT_DRAIN_TIMEOUT = 5.0` 秒）与 `close_timeout`
  （默认 `DEFAULT_CLOSE_TIMEOUT = 5.0` 秒）：终态后收尾的两个时间预算，见下文。

`run_chat` 内部顺序：技能注入 → prompt 组装 → `TerminalStream` 消费事件 → 归集
返回。技能注入（`apply_skills=True` 时）依次尝试 `chat.apply_skills(roots)` 与
`chat.enforce_skill_selection(roots, keep_system_skills=...)`，**两者失败都只
告警不中断**——技能是增强项，不拖垮整步（`test_run_chat_apply_skill_failure_is_tolerated`）。
根目录会先去空白、去空项（`roots` 过滤）。`enforce_skill_selection` 的跨基座
收敛语义见 [skills.py](../../src/agent_harness/skills.py)。

## TaskContext 注入

`request.task_context` 接受 `TaskContext` 实例或等价 dict（`TaskContext.coerce`
统一，`from_dict` 永不抛）。非空时调用 `render()` 渲染成「【任务上下文】… 」
文本块（目标/阶段/产物/约束/已完成/下一步），以 `渲染块 + 空行 + 原 prompt`
**前置**拼进提示词；空上下文不塞空壳。`TaskContext` 的结构与跨基座交接定位见
[上下文交接](../concepts/context-handoff.md)。

```python
outcome = await StepRunner.run_chat(chat, StepRequest(
    prompt="继续第四章",
    skills=("/skills/a",),
    task_context={"objective": "完成论文", "artifacts": ["初稿.docx"]},
), apply_skills=True)
# chat 收到的 prompt：以「【任务上下文】\n目标：完成论文\n…」开头，
# 以「继续第四章」结尾
```

## 事件消费与 on_event 回调

事件流统一来自 `iter_session_events(chat, prompt, backend=..., **kwargs)`
（[events.py](../../src/agent_harness/events.py)）：内置 codex/dsh 直接消费
`chat.stream_events()`，只实现旧 `stream()` 的第三方适配器由 `iter_agent_events`
自动归一化。strict 契约（默认）下，`stream_kwargs`（如 `timeout`、`stream_skills`
透传出的 `skills`）与旧 `chat.stream(...)` 同名关键字一致。

`on_event` 回调逐事件收到 `AgentEvent`；支持同步或 async 回调（awaitable 结果
会被 await）。**回调抛异常只记 warning，绝不中断执行**——通知失败不能影响步骤
本身（`_emit` 兜底 `except Exception`）。

`run_chat` 消费时按事件类型归集：`TEXT_DELTA` 累计字数与增量列表；
`TOOL_COMPLETED` / `TOOL_FAILED` 追加到 `tool_events`；`TURN_COMPLETED` 提取
`status` / `usage` / `text` 作为最终口径。终态后的事件一律不再进入这些分支——
过滤由 `TerminalStream` 完成（见下）。

## 终态与异常：0.9.0 的硬契约

`run_chat` 的终态规则**不在 steps.py 里实现**，而是交给
[terminal.py](../../src/agent_harness/terminal.py) 的 `TerminalStream`（`TerminalPolicy`
的即用封装）。0.8.x 时终态逻辑分散在 events.py / conversation.py / steps.py
三处，产生过真实故障：底层先发 `turn.failed` 又补发 `turn.completed` 时，
StepRunner 曾把**失败执行当成成功返回**。0.9.0 起统一为四条规则：

1. **首个终态生效**：第一个 `turn.completed / failed / cancelled` 即定案，其后
   事件一律拒收——不外发（`on_event` 也收不到）、不记账、不污染 outcome
   （`test_run_chat_ignores_events_after_completed`）；
2. **失败/取消终态必抛异常，不返回 outcome**：`turn.failed` →
   `HarnessTurnFailedError`，`turn.cancelled` → `HarnessCancelledError`，缺失
   终态 → `HarnessIncompleteTurnError`。异常沿用底层 `HarnessError` 
   子类体系（[errors.py](../../src/agent_harness/errors.py)），**取消/超时语义
   原样传播、不吞**——`asyncio.CancelledError` 也从 drain 路径放行，取消不是
   上游的终态决策（`test_step_failed_then_completed_raises`、
   `test_step_cancelled_then_completed_raises`、
   `test_run_chat_propagates_terminal_errors`）；
3. **异常与终态一致**：终态后在 `drain_timeout` 内把上游流走完取回原始异常；
   类型与已提交终态一致（如失败终态对上 `TimeoutError`）就原样抛出保留分类，
   冲突则抛「与终态一致的异常」并用 `__cause__` 异常链保留原始诊断，保证调用方
   按异常类型判断结果时与 Journal / 指标一致；
4. **显式关闭**：退出前显式 `aclose()` 上游流（限时 `close_timeout`），不依赖
   GC 时机；关闭超时/失败只记 `close_failed` 标记，不覆盖主流程结果。

**`drain_timeout` 防终态后上游阻塞**：行为异常的 SDK 可能在终态后挂住流。
失败/取消终态下 drain 超过宽限即放弃，按已交付终态兜底抛异常——绝不让本轮挂死
（`test_step_failed_then_blocking_fails_fast`）；drain 期间还有 256 条事件的丢弃
上限，防止「立即可用」的事件把计时饿死（`test_drain_bounds_immediately_ready_events`）。
成功终态下**不 drain**（直接关闭），因为 SDK 可能在 done 后阻塞，白等没有意义。

消费方提前退出的两个语义细节（`TerminalStream.__aexit__`）：消费方自己抛异常或
生成器被关闭（GeneratorExit）时只显式关闭、不覆盖原异常；消费方**主动**提前
退出且上游未耗尽时只关闭、不抛「缺失终态」——放弃一轮是消费方的选择，不算
契约违反。外部任务取消（`task.cancel()`）时上游流仍被显式关闭一次
（`test_cancel_mid_step_closes_upstream_stream`）。

### 与 ConversationRunner 共享同一套终态规则

`TerminalPolicy` 是两个 Runner 的共用真相源：`ConversationRunner` 需要可取消的
取数（流中途等用户输入），直接用 `policy.accept()` 自行控制循环；`StepRunner`
用 `TerminalStream` 即用封装。`test_terminal_policy_shared_by_runners` 用同一个
「failed 后补 completed」的双终态会话分别驱动两个 Runner，断言两者都抛
`HarnessTurnFailedError` 且都显式关闭了上游流——防止规则再漂移。

## 配置与运维要点

- **超时透传**：`request.timeout` 非 None 时作为 `timeout=` 透传给会话 stream
  （`test_step_timeout_is_forwarded_to_session_stream`）；
- **收尾预算**：`drain_timeout` / `close_timeout` 默认各 5.0 秒；上游流的收尾
  挂住时最多拖这两个预算，不会无限期占住步骤；
- **技能失败降级**：`apply_skills` / `enforce_skill_selection` 失败仅告警，
  步骤照常执行；
- **失败重试策略归调用方**：原生线程损坏（如 codex 线程抛 RuntimeError）时
  StepRunner 如实抛异常；重试时应丢弃不可恢复的旧 `thread_id`（置空开新会话），
  而不是复用旧线程（`test_retry_with_fresh_thread_after_native_failure`）。

## 测试索引

聚焦测试分布在两处：

- [tests/test_steps.py](../../tests/test_steps.py)：结果归集与回调、TaskContext
  与技能注入、reply 回落增量、终态错误传播、首个终态生效（done 后事件不污染
  outcome）、failed/cancelled 后补 completed 必抛、失败后上游阻塞快速失败、
  返回前显式关闭流、`run()` 走 scope 的会话参数透传；
- [tests/test_fault_matrix.py](../../tests/test_fault_matrix.py)：drain 事件丢弃
  上限、close 超时不丢成功回复、双终态下两 Runner 规则一致、步骤中途取消关闭
  上游、timeout 透传、中途换基座/换模型开新会话、原生失败后换新线程重试、
  completed 空产物不误判为异常。
