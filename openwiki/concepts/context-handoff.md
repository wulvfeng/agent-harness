---
type: concept
title: 上下文交接：TaskContext、append_turn 与滚动摘要
description: 跨基座、换模型或 home 丢失后的上下文恢复机制——SessionState.context 滚动摘要（append_turn 口径）、结构化 TaskContext 字段与 render()、ResumeResult 语义，以及 ConversationRunner 新会话首轮提示词的注入顺序。
tags: [context-handoff, session-state, task-context, resume, conversation-runner]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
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

职责边界很明确：**包只负责持久化摘要并把材料原样带回来，不解释业务内容**；
存储层（`session_state.py`）只序列化与搬运，`SessionState.context` 对包来说
就是一段不透明字符串。提示词的拼装分两处：手动编排的业务层自己拼；走
`ConversationRunner` 时由 Runner 按固定顺序注入（见下文
[`_compose_prompt()`](#conversationrunner-的注入顺序与-history_applied)）。

## SessionState.context 与 checkpoint 保留语义

`SessionState` 里与交接相关的两个字段（`session_state.py`，数据结构细节见
[会话状态抽象](session-state.md)）：

- `context: str`——业务方保存的滚动摘要文本，包内不解析其内容；
- `task_context: dict`——`TaskContext.to_dict()` 的形态，空 dict 表示未设置；
  `from_dict()` 遇到非 dict 值（例如 `"task_context": "not-a-dict"`）一律回落空
  dict，坏数据不会让整份会话状态读不出来。

两者随 `checkpoint()` 落盘，规则不对称但都可预测（`session.py` 的 `checkpoint()`）：

- `context`：传字符串 = 覆盖保存；**传 `None` / 不传 = 保留上一次已保存的值**，
  旧调用 `checkpoint(key, chat)` 不会把摘要清空；显式传空串 `""` 才能清空。
- `task_context`：传 `TaskContext`/dict = 覆盖保存；传 `None` / 不传 = 保留旧值。
  注意**空 `TaskContext` 会被存成空 dict**（`is_empty()` 判定后不持久化一堆空字段），
  即显式传空对象等价于清空。

`checkpoint()` 记录的技能是调用方**传入**的技能根（不是适配器归一化后的
`chat._skill_roots`），避免下一轮指纹比对永远不一致导致每轮误判新建会话。

## append_turn 的口径

`append_turn(previous, user_text, assistant_text, *, max_chars=4000)` 是零依赖
纯函数（默认上限 `CONTEXT_DEFAULT_MAX_CHARS = 4000`），返回新摘要文本：

- 每轮渲染为 `用户：…` + `助手：…` 两段，用 `\n` 追加到旧摘要之后；
- 单条消息先归一化（空白折叠成单空格），超过 `_PER_MESSAGE_MAX_CHARS = 800`
  时裁中间（保留开头一半与结尾，中间用 `…` 连接），避免一条超长回复把历史挤掉；
- 总长超过 `max_chars` 时**从头部截断**（保留尾部最近内容，头部加 `…` 提示
  还有更早历史）；`max_chars=1` 是特例，直接返回 `"…"`；`max_chars<=0` 不限长；
- 本轮两段都为空（清洗后）时原样返回 `previous`，不产生空行。

```mermaid
flowchart TD
    IN["append_turn(previous, user, assistant, max_chars)"] --> CLEAN["清洗：空白折叠成单空格，再逐项裁剪到 800 字符"]
    CLEAN --> EMPTY{"清洗后两段都为空？"}
    EMPTY -- 是 --> KEEP["原样返回 previous"]
    EMPTY -- 否 --> JOIN["拼成 用户：… 与 助手：… 两段，追加到 previous 之后"]
    JOIN --> LIMIT{"max_chars > 0 且总长超限？"}
    LIMIT -- 否 --> OUT["返回新摘要"]
    LIMIT -- 是 --> ONE{"max_chars == 1？"}
    ONE -- 是 --> DOTS["返回 …"]
    ONE -- 否 --> TAIL["截头部：省略号 + 尾部 max_chars-1 字符"]
```

图：`append_turn()` 的裁剪口径——先单条裁中间，再对总长截头部保尾。

`ConversationRunner.__init__` 的 `handoff_chars` 默认 **4000**，与
`CONTEXT_DEFAULT_MAX_CHARS` 同口径；`handoff_chars > 0` 时每轮（`stream()`
终态处理段，`conversation.py` 约 L879-L904）调用它滚动摘要，滚动基数有两条
规则：

- 续接成功（`resumed=True`）时以 `result.context` 为基数**继续累加**；
- 新建会话且本轮带了完整历史回放（`history` 非空）时，摘要基数**重置为空**——
  历史已整体重放，不必再把旧摘要抄一遍；
- 滚动摘要**只记本轮用户原文** `request.prompt`，不记注入进去的历史正文与
  任务上下文块（`prompt` 与 `history` 是 `TurnRequest` 上分离的字段，摘要里
  因此不会出现「用户：…」形式的历史回放噪音）；
- `handoff_chars=0` 时不做摘要（每轮把 `context` 保存为空串）。

摘要里的「助手」正文取本轮最终回复：`turn.completed` 不带正文时（部分基座）
用累计的 `text.delta` 兜底拼出 `reply_text`，避免把空回复写进摘要 / Journal
（`tests/test_fault_matrix.py::test_delta_only_response_saved_to_checkpoint`）。

## TaskContext：字段与 render()

`TaskContext`（`handoff.py`）字段全部可 JSON 序列化：`objective`、`stage`、
`notes`、`completed`、`artifacts`、`decisions`、`constraints`、`next_action`、
`version`（默认 `TASK_CONTEXT_VERSION = 1`）。行为要点：

- `__post_init__` 做归一化：标量折叠空白；列表去空、去重、逐项裁剪（单项上限
  200 字符）并保留原顺序；`version` 容错（非数字/非正数回落到当前版本）。
- `from_dict` 永不抛：非 dict / 空值返回空 `TaskContext`；`coerce()` 把
  `None` / dict / TaskContext 统一成 TaskContext。
- `merge(other)`：用 `other` 的非空字段覆盖，返回**新对象**（不改原对象）。标量
  是「非空才覆盖」；列表是「非空才**整体替换**」——不是逐元素合并，替换语义最
  可预测，调用方通常传完整快照。
- `render(title="任务上下文")` 产出可直接前置到提示词的中文文本块
  （`【任务上下文】` + 目标 / 当前阶段 / 补充摘要 / 已完成 / 已有产物 /
  已确认决定 / 约束条件 / 下一步）；**空上下文返回空串**，不往提示词里塞空壳。

`ConversationRunner` 在每轮开始时把 `result.task_context`（上次持久化的快照）
与 `request.task_context`（本轮请求携带的增量）做 `merge`，得到本轮生效的
`merged_task`；checkpoint 时合并结果非空则随 `task_context` 持久化，**两边都空
时传 `None`**——这样 store 里的旧值不会被意外清空。

## ResumeResult：resume_detailed 返回什么

`SessionManager.resume_detailed()` 返回 `ResumeResult`（`session.py`）：

| 字段 | 语义 |
|---|---|
| `chat` | 已 `__aenter__` 的会话对象（调用方负责退出） |
| `resumed` | `True` = 续接原生会话（快/慢路径）；`False` = 新建会话 |
| `reason` | 新建原因：`no_state` / `resume_unsupported` / `state_missing` / `import failed: …` / `import unsupported` / 指纹不匹配文本（如 `backend: 'codex' != 'dsh'`、`model: …`、`skills: …`） |
| `previous_backend` / `previous_session_id` | 上次 checkpoint 记录的基座与原生会话 ID |
| `context` | 上次保存的滚动摘要，**无论续接还是新建都原样带回** |
| `task_context` | 上次保存的结构化任务上下文（dict 形态的副本） |

关键语义：**新建会话时 `context` / `task_context` 仍然返回**——这正是交接的
核心：换基座 / 换模型 / home 丢失导致 `resumed=False` 时，调用方（或
`ConversationRunner`）拿到旧摘要，把它注入首轮提示词实现「上下文丢失后继续」。
`resume_detailed()` 在 `store.load()` 之后、进入任何分支之前就先取出
`prev_context` / `prev_task_context`，各新建分支统一经内部 `_fresh()` 装配
`ResumeResult`，所以不会漏带；无状态时二者自然为空。测试 `test_handoff.py`
覆盖了 backend 切换、model 不匹配、home 丢失、`no_state` 四种场景下
`res.context` / `res.task_context` 的预期值。

简版入口 `resume()` 只是 `resume_detailed()` 的包装、只返回 `chat`，旧调用零改动。

resume 的判定链（都发生在 `session.py::resume_detailed`，业务不可见）：

```mermaid
flowchart TD
    load["store.load(key)"] --> take["先取出旧 context 与 task_context"]
    take --> state{"有 SessionState 且有 session_id？"}
    state -- 否 --> fresh1["新会话 reason=no_state"]
    state -- 是 --> cap{"能力声明支持恢复？"}
    cap -- 否 --> fresh2["新会话 reason=resume_unsupported"]
    cap -- 是 --> fp{"指纹一致？按 capabilities.resume_requires 比对 backend/model/cwd/skills/sandbox"}
    fp -- 否 --> fresh3["新会话 reason=指纹不匹配"]
    fp -- 是 --> home{"session_home_exists？未实现按在，fail-open"}
    home -- 在 --> fast["快路径：session(thread_id=...) 续接，resumed=True"]
    home -- 丢 --> payload{"有 portable payload 且支持导出？"}
    payload -- 是 --> slow["慢路径：import_session 后 resume；失败则 fallback 新会话"]
    payload -- 否 --> fresh4["新会话 reason=state_missing（发 state_missing 事件，不静默降级）"]
```

上图：`resume_detailed()` 的续接判定链；任何新建分支都会把旧 `context` /
`task_context` 装进 `ResumeResult` 带回（完整时序与事件对照见
[会话恢复工作流](../workflows/session-resume.md)）。

细节：指纹比对中 `skills` 是**严格比对**（空元组是「本轮不选任何技能」的有
意义值），其余字段空值不参与比对；`session_home_exists` 未实现或抛异常时按
「在 / 丢失」分别处理——检测异常按丢失处理（保守），未实现按在（fail-open，
避免第三方基座被误判 `state_missing`）。

## ConversationRunner 的注入顺序与 history_applied

轮次编排（详见[会话轮次工作流](../workflows/conversation-turn.md)）
把交接材料拼进首轮提示词。拼装策略是**收在包内的结构化逻辑**：`TurnRequest` 把
`prompt`（用户原文）与 `history`（历史回放正文）作为两个独立字段传入，Runner
自己决定怎么拼，**不再靠「用户提示词里是否含某段中文字符串标记」反解析**有没有
回放（0.6.x 时本地与容器两份实现各自靠字符串匹配识别历史，正是这段编排被收进
包内的动因）。

`_compose_prompt()`（`conversation.py`）的规则：

- **续接成功（`resumed=True`）**：直接用用户原文 `prompt`，原生上下文已含历史，
  任务上下文与滚动摘要都不注入；但若请求带了 `history`，仍在成功 checkpoint
  之后的 `session.checkpointed` 里回报 `history_applied=True`，业务据此清除自己的
  历史快照——本轮失败则不会有该事件，快照保留以便下轮重试。
- **新建会话**：按「**任务上下文 → 历史回放（优先）/ 滚动摘要 → 用户原文**」
  顺序用 `\n\n` 连接前置注入：
  1. `merged_task.render()` 非空才放（不塞空壳）；
  2. 有 `history` 就注入 history，**没有** history 才注入
     `result.context` 包裹在 `SUMMARY_PREFIX` / `SUMMARY_SUFFIX` 常量里
     （提示模型「会话已切换到新基座或原生上下文已丢失，请据此继续；回复不要重复
     这些内容」），且要求 `handoff_chars > 0`；
  3. 最后是用户原文 `prompt`。

即：历史回放与滚动摘要**二选一**，历史优先；两者同时存在时旧摘要不进提示词
（测试 `test_fresh_session_composes_task_context_history_and_prompt` 断言旧摘要
不出现）。

`session.checkpointed` 事件回报三个注入标志：`history_injected`、
`summary_injected`、`task_context_injected`，以及 `history_applied`（= 本轮是否
带了 history 正文，与是否真的注入无关）。指标侧对应 `ConversationMetrics` 的
`handoff_injected`（摘要）/ `history_injected` / `task_context_injected` 计数。

## 手动交接（不经 ConversationRunner）

不使用 Runner 的业务层可以直接组合三个 API（README「上下文交接」一节）：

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
`handoff.py` 的模块 docstring 也点明这条边界：包不解释业务内容、存储层只持久化
与搬运。

## 相关测试

- `tests/test_handoff.py`：`append_turn` 的累积 / 空输入保留 / 空白折叠 /
  单条裁剪 / 总长截断保尾 / `max_chars=1` 特例 / `max_chars=0` 不限长；
  `SessionState.context` 与 `task_context` 的 dict 往返与旧 JSON 缺省兼容；
  `resume_detailed` 各新建分支带回 `context` / `task_context`；`checkpoint` 的
  保留 / 覆盖 / 清空语义；空技能触发新 dsh 会话、技能记原始入参。
- `tests/test_conversation.py`：新会话的任务上下文 + 历史拼装顺序、续接时
  history 只确认不注入（`history_applied=True` 且 `history_injected=False`）、
  无历史时注入滚动摘要、带历史时摘要基数重置、`handoff_chars=0` 关闭摘要、
  续接时任务上下文不注入但仍持久化、两边都空时 `task_context` 传 `None`。

## 相关页面

- [会话状态抽象：SessionState、SessionStore 与 home 交接](session-state.md)
- [会话恢复工作流](../workflows/session-resume.md)
- [会话轮次工作流](../workflows/conversation-turn.md)
- [断线重连与 TurnJournal 回放](../workflows/turn-replay.md)