---
type: concept
title: 上下文交接：TaskContext、append_turn 与滚动摘要
description: 跨基座、换模型或 home 丢失后的上下文恢复机制——SessionState.context 滚动摘要（append_turn 口径）、结构化 TaskContext 字段与 render()、ResumeResult 语义，以及 ConversationRunner 的摘要滚动、checkpoint 持久化与首轮提示词注入顺序。
tags: [context-handoff, session-state, task-context, resume, conversation-runner]
sources:
  - id: openwiki-source-90fd63893ad1e1beda9b0fa4
    resource: repo://src/agent_harness/conversation.py
  - id: openwiki-source-70a2ee526987e8b736691007
    resource: repo://src/agent_harness/handoff.py
  - id: openwiki-source-fa736a64d1841a6d4d26cc71
    resource: repo://src/agent_harness/session_state.py
  - id: openwiki-source-713a3c1614256d77398f1f66
    resource: repo://src/agent_harness/session.py
  - id: openwiki-source-631fedd033aa8e75060835bd
    resource: repo://tests/test_conversation.py
  - id: openwiki-source-0786a713333709c8a98e0cf0
    resource: repo://tests/test_handoff.py
generated: { by: "openwiki/0.10.0", at: "2026-12-16T16:17:32.625Z" }
verified:
  - by: openwiki/0.10.0
    at: "2026-12-16T16:17:32.625Z"
---

# 上下文交接：TaskContext、append_turn 与滚动摘要

原生会话续接只在「同基座 + 指纹一致 + home 还在」时成立。换基座、换模型或
基座 home 丢失时，`SessionManager.resume_detailed()` 会新建会话，此时上一会话
留下的业务上下文是唯一的连续性来源。`handoff.py` 提供两份互补的交接材料：

- **滚动摘要**（`append_turn()`）：每轮对话滚成一段有长度上限的纯文本摘要，
  存进 `SessionState.context`；
- **结构化任务上下文**（`TaskContext`）：目标 / 阶段 / 产物 / 决定 / 约束 /
  下一步的交接清单，存进 `SessionState.task_context`，适合「切换模型后继续改
  论文第四章」这类产物驱动任务。

职责边界很明确：**包只负责持久化摘要并把材料原样带回来，提示词怎么拼、业务
内容怎么解释都由上层决定**。存储层（`session_state.py`）只序列化与搬运，不解析。

## SessionState.context 与 checkpoint 保留语义

`SessionState`（`session_state.py`）里与交接相关的两个字段：

- `context: str`——业务方保存的滚动摘要文本；
- `task_context: dict`——`TaskContext.to_dict()` 的形态，空 dict 表示未设置。

两者随 `checkpoint()` 落盘，规则不对称但都可预测（`session.py` 的
`checkpoint()`）：

- `context`：传字符串 = 覆盖保存；**传 `None` / 不传 = 保留上一次已保存的值**，
  旧调用 `checkpoint(key, chat)` 不会把摘要清空；显式传空串 `""` 才能清空。
- `task_context`：传 `TaskContext`/dict = 覆盖保存；传 `None` / 不传 = 保留旧值。
  注意**空 `TaskContext` 会被存成空 dict**（`is_empty()` 判定后不持久化一堆空字段），
  即显式传空对象等价于清空。

`checkpoint()` 记录的技能是调用方**传入**的技能根（不是适配器归一化后的
`chat._skill_roots`），避免下一轮指纹比对永远不一致导致每轮误判新建会话。

## append_turn 的口径

`append_turn(previous, user_text, assistant_text, *, max_chars=4000)` 是零依赖
纯函数（默认上限 `CONTEXT_DEFAULT_MAX_CHARS = 4000`，见 `handoff.py`），返回
新摘要文本：

- 每轮渲染为 `用户：…` + `助手：…` 两段，追加到旧摘要之后；
- 单条消息先归一化（空白折叠成单空格），超过 `_PER_MESSAGE_MAX_CHARS = 800`
  时裁中间（保留开头一半与结尾，中间用 `…` 连接），避免一条超长回复把历史挤掉；
- 总长超过 `max_chars` 时**从头部截断**（保留尾部最近内容，头部加 `…` 提示
  还有更早历史）；`max_chars=1` 是特例，直接返回 `"…"`；`max_chars<=0` 不限长；
- 本轮两段都为空（清洗后）时原样返回 `previous`，不产生空行。

`ConversationRunner` 在 `handoff_chars > 0` 时每轮调用它滚动摘要，且滚动基数
有两条规则（`conversation.py` L889-L898 的 stream 主循环）：

- 续接成功（`resumed=True`）时以 `result.context` 为基数**继续累加**；
- 新建会话且本轮带了完整历史回放（`history` 非空）时，摘要基数**重置为空**——
  历史已整体重放，不必再把旧摘要抄一遍（测试
  `test_fresh_with_history_resets_digest_base` 断言新摘要不含旧摘要）；
- `handoff_chars<=0` 时不做摘要：`new_context` 直接取空串，checkpoint 以空串
  覆盖保存——即**关闭滚动摘要的同时会把已存的旧摘要清空**，且 `_compose_prompt`
  里的摘要注入同样以 `self.handoff_chars > 0` 为条件，两侧口径一致
  （测试 `test_handoff_chars_zero_disables_summary_and_clears_context`）。

```mermaid
flowchart TD
    start["本轮成功终态后"] --> cap{"handoff_chars 大于 0？"}
    cap -- 否 --> clear["new_context 取空串，checkpoint 覆盖清空旧摘要"]
    cap -- 是 --> resumed{"resumed 为 True？"}
    resumed -- 是 --> base1["摘要基数 = result.context，继续累加"]
    resumed -- 否 --> hist{"本轮带了 history？"}
    hist -- 是 --> base2["摘要基数重置为空，从本轮起算"]
    hist -- 否 --> base3["摘要基数 = result.context，继续累加"]
    base1 --> roll["append_turn(base, request.prompt, reply_text)"]
    base2 --> roll
    base3 --> roll
    roll --> ck["manager.checkpoint(key, chat, context=new_context, task_context=...)"]
```

上图：`ConversationRunner` 每轮成功后滚动摘要的基数选择与落盘路径；
`handoff_chars<=0` 是唯一的「清空」分支。

## TaskContext：字段与 render()

`TaskContext`（`handoff.py`）字段全部可 JSON 序列化：`objective`、`stage`、
`notes`、`completed`、`artifacts`、`decisions`、`constraints`、`next_action`、
`version`（默认 `TASK_CONTEXT_VERSION = 1`）。行为要点：

- `__post_init__` 做归一化：标量折叠空白；列表去空、去重、逐项裁剪（单项上限
  200 字符）并保留原顺序；`version` 容错（非数字/非正数回落到当前版本）。
- `from_dict` 永不抛：非 dict / 空值返回空 `TaskContext`；`coerce()` 把
  `None` / dict / TaskContext 统一成 TaskContext。
- `merge(other)`：用 `other` 的非空字段覆盖，返回**新对象**。标量是「非空才覆盖」；
  列表是「非空才整体替换」（替换语义最可预测，调用方通常传完整快照）。
- `render(title="任务上下文")` 产出可直接前置到提示词的中文文本块
  （`【任务上下文】` + 目标 / 当前阶段 / 已完成 / 已有产物 / 已确认决定 /
  约束条件 / 下一步）；**空上下文返回空串**，不往提示词里塞空壳。

`ConversationRunner` 在每轮开始时把 `result.task_context`（上次持久化的快照）
与 `request.task_context`（本轮请求携带的增量）做 `merge`，得到本轮生效的
`merged_task`；checkpoint 时若非空则随 `task_context` 一并持久化。即使本轮
请求没带 `task_context`，新建会话时上次快照仍会被注入提示词（测试
`test_task_context_injected_on_fresh_even_without_request_update`）。

## ResumeResult：resume_detailed 返回什么

`SessionManager.resume_detailed()` 返回 `ResumeResult`（`session.py`）：

| 字段 | 语义 |
|---|---|
| `chat` | 已 `__aenter__` 的会话对象（调用方负责退出） |
| `resumed` | `True` = 续接原生会话（快/慢路径）；`False` = 新建会话 |
| `reason` | 新建原因：`no_state` / `resume_unsupported` / `state_missing` / `import ...` / 指纹不匹配文本（如 `backend: 'codex' != 'dsh'`、`model: ...`） |
| `previous_backend` / `previous_session_id` | 上次 checkpoint 记录的基座与原生会话 ID |
| `context` | 上次保存的滚动摘要，**无论续接还是新建都原样带回** |
| `task_context` | 上次保存的结构化任务上下文（dict 形态） |

关键语义：**新建会话时 `context` / `task_context` 仍然返回**——这正是交接的
核心：换基座 / 换模型 / home 丢失导致 `resumed=False` 时，调用方（或
`ConversationRunner`）拿到旧摘要，把它注入首轮提示词实现「上下文丢失后继续」。
测试 `test_handoff.py` 覆盖了 backend 切换、model 不匹配、home 丢失三种场景
下 `res.context` 均保持不变。

简版入口 `resume()` 只是 `resume_detailed()` 的包装、只返回 `chat`，旧调用零改动。

resume 的判定链（都发生在 `session.py::resume_detailed`，业务不可见）：

```mermaid
flowchart TD
    load["store.load(key)"] --> state{"有 SessionState 且有 session_id？"}
    state -- 否 --> fresh1["新会话 reason=no_state"]
    state -- 是 --> cap{"能力声明支持恢复？"}
    cap -- 否 --> fresh2["新会话 reason=resume_unsupported"]
    cap -- 是 --> fp{"指纹一致？backend/model/cwd/skills/sandbox（按 capabilities.resume_requires）"}
    fp -- 否 --> fresh3["新会话 reason=指纹不匹配"]
    fp -- 是 --> home{"session_home_exists？（未实现按在，fail-open）"}
    home -- 在 --> fast["快路径：session(thread_id=...) 续接，resumed=True"]
    home -- 丢 --> payload{"有 portable payload 且支持导出？"}
    payload -- 是 --> slow["慢路径：import_session 后 resume；失败则 fallback 新会话"]
    payload -- 否 --> fresh4["新会话 reason=state_missing（发 state_missing 事件，不静默降级）"]
```

上图：`resume_detailed()` 的续接判定链；任何新建分支都会把旧 `context` /
`task_context` 装进 `ResumeResult` 带回。

细节：指纹比对中 `skills` 是**严格比对**（空元组是「本轮不选任何技能」的有
意义值），其余字段空值不参与比对；`session_home_exists` 未实现或抛异常时按
「在 / 丢失」分别处理——检测异常按丢失处理（保守），未实现按在（fail-open，
避免第三方基座被误判 `state_missing`）。

## ConversationRunner 的注入顺序与 history_applied

轮次编排（详见 [conversation-orchestration](../architecture/conversation-orchestration.md)）
把交接材料拼进首轮提示词。`_compose_prompt()`（`conversation.py` L1268-L1301）
返回 `(effective_prompt, meta)`，`meta` 是三个注入标志
`history_injected` / `summary_injected` / `task_injected` 的规则：

- **续接成功（`resumed=True`）**：直接用用户原文 `prompt`，原生上下文已含历史，
  三个标志全为 False，滚动摘要与任务上下文都不注入。但若请求带了 `history`，
  仍在结果里回报 `history_applied=True`（在成功 checkpoint 之后），业务据此
  清除自己的历史快照——失败则保留重试。
- **新建会话**：按「**任务上下文 → 历史回放（优先）/ 滚动摘要 → 用户原文**」
  顺序用 `\n\n` 连接前置注入：
  1. `merged_task.render()` 非空才放（不塞空壳），置 `task_injected`；
  2. 有 `history` 就注入 history 并置 `history_injected`，**没有** history 才
     注入 `result.context` 包裹在 `SUMMARY_PREFIX` / `SUMMARY_SUFFIX` 常量里
     （提示模型「会话已切换到新基座或原生上下文已丢失，请据此继续」），置
     `summary_injected`——且摘要非空与 `handoff_chars > 0` 同时成立才注入；
  3. 最后是用户原文 `prompt`。

即：历史回放与滚动摘要**二选一**，历史优先；两者同时存在时旧摘要不进提示词
（测试 `test_fresh_session_composes_task_context_history_and_prompt` 断言旧摘要
不出现）。

`session.checkpointed` 事件回报三个注入标志
`history_injected` / `summary_injected` / `task_context_injected`（前两个与
内部 meta 同名，第三个对应 meta 的 `task_injected`），以及 `history_applied`
（= 本轮是否带了 history 正文，与是否真的注入无关——续接时它为 True 但
`history_injected` 为 False）。该事件在 `manager.checkpoint()`
成功落盘之后才构造与发出（`conversation.py` L921-L951），并同时带上
`resumed` / `resume_reason` / `previous_backend`；checkpoint 失败时本轮只有
`turn.failed`（phase=checkpoint），不会有 `history_applied` 回报。指标侧
`ConversationMetrics` 的计数口径：`history_injected` / `task_context_injected`
与事件标志一一对应，而滚动摘要注入计在 **`handoff_injected`**（事件叫
`summary_injected`、指标叫 `handoff_injected`，是同一件事的两个名字）。

## 手动交接（不经 ConversationRunner）

不使用 Runner 的业务层可以直接组合三个公开 API（`agent_harness` 包顶层导出
`append_turn` / `CONTEXT_DEFAULT_MAX_CHARS` / `TaskContext` /
`TASK_CONTEXT_VERSION`，见 `__init__.py` 的「上下文交接」分组）：

```python
result = await manager.resume_detailed(key, backend="dsh", config=cfg, cwd=work)
prompt = user_prompt
if not result.resumed and result.context:      # 换基座 / 换模型 / home 丢失
    prompt = "【上一会话摘要】\n" + result.context + "\n【新消息】\n" + user_prompt
# ... 跑完本轮 ...
new_context = append_turn(result.context, user_prompt, reply_text, max_chars=4000)
await manager.checkpoint(key, chat, context=new_context)
```

拼提示词完全由业务层决定；包只保证摘要持久化 + 告诉你本次是不是新会话。

## 相关测试

- `tests/test_handoff.py`：`append_turn` 的累积 / 空输入保留 / 空白折叠 /
  单条裁剪 / 总长截断保尾 / `max_chars=0` 不限长 / `max_chars=1` 特例；
  `SessionState.context` 与 `task_context` 的 dict 往返与旧 JSON 缺省兼容；
  `resume_detailed` 各新建分支带回 `context`；`checkpoint` 的保留 / 覆盖 /
  清空语义（含空 `TaskContext` 清空）；空技能触发新 dsh 会话；checkpoint
  记录调用方传入的技能根。
- `tests/test_conversation.py`：新会话的任务上下文 + 历史拼装顺序（旧摘要
  不出现）、续接时 history 只确认不注入（`history_applied=True` 且
  `history_injected=False`）、无历史时注入滚动摘要、带历史时摘要基数重置、
  `handoff_chars=0` 关闭摘要并清空已存 context、续接时任务上下文不注入但
  持久化、新会话即使请求未更新也注入上次任务上下文快照；`TaskContext` 的
  render / merge / 归一化 / 异常输入容错。
