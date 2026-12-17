---
type: workflow
title: 工作流：会话恢复与 checkpoint（SessionManager）
description: SessionManager 端到端会话工作流——resume 判定链（store.load、指纹校验、home 检测）的快路径/慢路径/state_missing 三分支，checkpoint 落盘（export_session → SessionState → store.save）与 ResumeResult/SessionEvent 语义，以及 resume() 与 resume_detailed() 的关系。
tags: [session-resume, checkpoint, session-state, session-store, resume, event]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
---

# 工作流：会话恢复与 checkpoint（SessionManager）

`SessionManager`（`src/agent_harness/session.py`）是会话恢复的包内编排器：调用方
只给一个 key、一份入口配置和事件回调，**不接触任何基座（codex / dsh / 第三方）
的文件布局**。快慢路径判定、指纹校验、home 丢失检测、事件发射全部在
`resume_detailed()` 里完成；会话跑完后经 `checkpoint()` 把状态落回 store。

模块头把两条主流程写得非常清楚（`session.py` 模块 docstring）：

- **resume 流程（系统不可见）**：`store.load(key)` → 指纹校验 → home 检测 →
  快路径（`session(thread_id=...)` 零搬运）/ 慢路径（`import_session(state)` 后
  resume）/ `state_missing` 事件 + 新会话；
- **checkpoint 流程**：从 chat（或 resume 时记录的上下文）取
  session_id / model / cwd / skills / sandbox → `runtime.export_session(session_id,
  portable=...)` 得 payload（默认空）→ 构造 `SessionState` → `store.save(key, state)`
  → 首次落盘发 `created` 事件。

相关页面：会话状态数据模型与交接材料见[上下文交接](../concepts/context-handoff.md)
及 `SessionState` 概念页（`concepts/session-state.md` 主题），轮次级编排
（`ConversationRunner` 何时调用 resume/checkpoint）见[对话轮次工作流](conversation-turn.md)。

## 组件与职责边界

| 模块 | 职责 |
|---|---|
| `session.py`（`SessionManager` / `ResumeResult` / `_LiveContext`） | resume/checkpoint 编排、快慢路径判定、指纹校验、事件发射 |
| `session_state.py`（`SessionState` / `SessionEvent`） | 跨基座可序列化的会话身份与事件；payload 只搬运、不解析 |
| `session_store.py`（`SessionStore` 协议 + `InMemory` / `FileSystem` / `Null` 三档实现） | save/load/delete 持久化；系统不实现也能跑 |
| `session_home.py` | **适配器专用**：home 检测、zip 打包/解包（含 zip slip 防线），stdlib only |
| `capabilities.py`（`HarnessCapabilities`） | 恢复相关能力声明：`resume` / `resume_requires` / `portable_export` / `resume_scope` |

### duck typing：零 SDK 依赖的交互边界

`SessionManager` 对基座运行时的**所有**交互都是 duck typing（`getattr` + 能力
声明），不会因第三方适配器缺方法而 `AttributeError`：

- `_runtime_method()` 用 `getattr(runtime, name, None)` 探测可选方法
  （`session_home_exists` / `export_session` / `import_session` /
  `set_user_input_handler`），拿到可调用对象才调，且同时兼容同步与协程返回
  （`hasattr(result, "__await__")`）；
- `_capabilities()` 查询注册表能力；后端**未注册**能力声明时返回保守默认
  `HarnessCapabilities()`（恢复相关字段全 False → 走新会话路径）；
- `HarnessCapabilities` 的布尔能力保守默认 False，适配器主动声明 True
  （`capabilities.py` 设计原则第 3 条）。因此第三方不实现可选方法时按能力声明
  降级，而不是崩溃。

内置两家（`registry.py` 的 `create_default_registry()`）都完整实现了三个可选
方法：codex 的 `session_home_exists` / `export_session` / `import_session`
走 `CODEX_HOME/sessions` + `archived_sessions`（`codex/service.py`）；dsh 走
`DSH_HOME` 下的 `sessions` / `session` / `sessions_store`（export 另加
`profiles` / `patches`，`backends/dsh.py`）。home 布局细节收敛在
`session_home.py`，通用层（`SessionManager`）从不 import 它。

## resume 判定链：快路径 / 慢路径 / state_missing

`resume_detailed(key, *, backend, config, cwd, model="", skills=(), sandbox="",
user_input_handler=...)` 是核心入口；判定顺序（`session.py`）：

1. `state = await self._store.load(key)`；无状态或 `session_id` 为空 →
   新会话，reason=`no_state`；
2. `cap.resume=False` → 新会话，reason=`resume_unsupported`（能力不支持声明时
   保守不恢复）；
3. **指纹校验**：先比 `state.backend != backend`（换基座直接新建）；再按
   `capabilities.resume_requires` 逐字段比对（`_fingerprint_mismatch()`），不符 →
   新会话，reason 是形如 `model: stored='old' supplied='new'` 的文本。
   **指纹不符 = 新会话**，绝不带着不一致的上下文续接旧线程；
4. `_get_runtime()` → `scope.get(backend, config=...)` 取（必要时构建）运行时，
   并把 `_LiveContext`（backend/model/cwd/skills/sandbox/runtime）记入
   `self._live[key]` 供 checkpoint 回退用；
5. **home 检测**：运行时若实现 `session_home_exists` 则调用它；
   - **未实现 = 按「在」处理（fail-open）**——避免第三方基座因为没实现可选方法
     就被误判成 `state_missing`；
   - 调用抛异常 = **按丢失处理（保守）**，记 warning 日志后 `exists=False`；
6. 三分支判定（见下图）。

```mermaid
flowchart TD
    load["store.load(key)"] --> st{"有 SessionState 且有 session_id"}
    st -- 否 --> f1["新会话 reason=no_state"]
    st -- 是 --> cap{"cap.resume 声明支持恢复"}
    cap -- 否 --> f2["新会话 reason=resume_unsupported"]
    cap -- 是 --> fp{"指纹一致（backend + resume_requires 字段）"}
    fp -- 否 --> f3["新会话 reason=指纹不匹配文本"]
    fp -- 是 --> home{"session_home_exists（未实现按在；抛异常按丢失）"}
    home -- 在 --> fast["快路径：runtime.session(thread_id=旧 id) 续接"]
    home -- 丢失 --> pl{"payload 非空 且 cap.portable_export"}
    pl -- 是 --> imp{"实现了 import_session"}
    imp -- 是 --> slow["慢路径：import_session(state) 解包 home"]
    slow -- 导入成功 --> fast
    imp -- 否或导入抛异常 --> f4["fallback 事件 + 新会话"]
    pl -- 否 --> f5["state_missing 事件 + 新会话（不静默降级）"]
    fast --> r["发 resumed 事件，返回 ResumeResult(resumed=True)"]
    f1 --> n["发 new 事件，返回 ResumeResult(resumed=False)"]
    f2 --> n
    f3 --> n
    f4 --> n
    f5 --> n
```

上图：`resume_detailed()` 的续接判定树——指纹不符、能力不支持、home 丢失且无
payload 各自走新建分支；慢路径导入失败发 `fallback` 事件后同样新建。

### state_missing：不静默降级

home 不在且 payload 为空时，管理器**先发射 `state_missing` 事件**（reason 含丢失
的 `session_id`），再新建会话（新会话的 `new` 事件 reason 也是 `state_missing`）——
调用方能从事件流里明确观测到「原生状态丢了」，而不是静默拿到一个看似正常的新
会话。`tests/test_session_manager.py::
test_home_missing_no_payload_marks_state_missing` 断言事件序列恰为
`["state_missing", "new"]`。与之对照，慢路径的 `import_session` 失败或适配器未
实现时发的是 `fallback` 事件（reason 含异常类型或 `import_session not
implemented`），语义是「尝试恢复但降级」。

### 指纹比对的两条特殊规则

`_fingerprint_mismatch()` 里 skills 与其他字段规则不同：

- **`skills` 是严格比对**：空元组是「本轮不选任何技能」的**有意义值**，不能按
  「空值不参与比对」跳过——否则 dsh 取消全部技能后仍会命中旧会话（旧会话启动时
  带 customSkillDirs，技能关不掉）。`tests/test_handoff.py::
  test_empty_supplied_skills_triggers_new_dsh_session` 固化了该行为；
- **其余字段空值不参与比对**：与平台「thread_model 为空不丢弃」的存量兼容一致。

参与比对的字段名由 `capabilities.resume_requires` 声明。默认注册表两家的差异：

| 基座 | resume_scope | resume_requires | 备注 |
|---|---|---|---|
| codex | `thread` | `("session_id", "model")` | thread 归档在 `CODEX_HOME`，恢复时 cwd/sandbox/model 沿用旧线程；model 必须进指纹——resume 不透传 model，不比对会让「换模型」静默沿用旧模型 |
| dsh | `session` | `("session_id", "cwd", "model", "skills", "sandbox")` | session 持久化在 `DSH_HOME`；运行时槽位 key = (cwd, model, skills, permission_mode) 必须一致 |

### 快路径的 session 参数

快路径（及慢路径导入后的续接）调用
`runtime.session(thread_id=旧 id, cwd=..., model=..., skills=..., sandbox=...,
allow_user_input=...)`，`cwd`/`model`/`sandbox` 用「本轮入参优先、缺省回落旧
状态值」。`skills` 只在 `cap.skills_at_session_start=True` 的基座（dsh，进程级
启动参数）随会话创建传入；codex 走会话内逐轮 `apply_skills`，传进去反而让不同
技能组合互相冲突。

## ResumeResult 与 resume() / resume_detailed() 的关系

`resume()` 是 `resume_detailed()` 的简版包装：内部完整调用
`resume_detailed(...)` 后只返回 `result.chat`。**旧调用零改动**——所有旧代码
`chat = await manager.resume(key, ...)` 的行为不变；需要知道「本次是续接还是
新建、为什么、上次留下的上下文是什么」时才用 `resume_detailed()`，它额外带回
`context` / `task_context`。

`ResumeResult` 字段（`session.py`）：

| 字段 | 语义 |
|---|---|
| `chat` | **已 `__aenter__` 的**会话对象（调用方负责 `__aexit__`） |
| `resumed` | `True` = 续接原生会话（快/慢路径成功）；`False` = 新建会话 |
| `reason` | 新建原因：`no_state` / `resume_unsupported` / `state_missing` / `import failed: …` / `import unsupported` / 指纹不匹配文本（如 `backend: 'codex' != 'dsh'`） |
| `previous_backend` / `previous_session_id` | 上次 checkpoint 记录的基座与原生会话 ID（无状态时为空串） |
| `context` | 上次 checkpoint 保存的业务上下文摘要（`SessionState.context`）——**无论续接还是新建都原样返回** |
| `task_context` | 上次保存的结构化任务上下文（dict 形态，0.7.0） |

关键不变量：**新建会话时 `context` / `task_context` 仍然返回**。换基座 / 换模型 /
home 丢失导致 `resumed=False` 时，调用方可把旧摘要作为首轮提示词的前置上下文
（拼法由业务层决定），实现「跨基座 / 上下文丢失后继续」；续接时也原样返回，便于
滚动累加。`tests/test_handoff.py` 覆盖了 backend 切换、model 不匹配、home 丢失
三种场景下 `result.context` 均保持不变，以及 `resume()` 包装仍只返回 chat。

`resume_detailed` 还有会话级交互开关 `allow_user_input` 的两层语义（1.1.4
文档澄清）：运行时级 `user_input_handler`（未指定 = 保持运行时现有配置；显式
`None` = 关闭；对象 = 启用/更新）决定 runtime 是否保留交互处理能力；而传给
`runtime.session(...)` 的 `allow_user_input` 表示**本轮是否允许触发交互**，未指定
handler 时按 `False` 处理，与历史默认行为兼容。

## checkpoint：export_session → SessionState → store.save

`checkpoint(key, chat, *, portable=False, context=None,
task_context=None) -> SessionState`（`session.py`）：

1. **取指纹字段**：`session_id` 取 `chat.thread_id`；model/cwd/sandbox 取 chat
   属性（`_model` / `_cwd` / `_permission_mode`），缺失回落 resume 时记录的
   `_LiveContext`。**skills 记调用方传入的原始技能根**（`_LiveContext.skills`），
   而非适配器归一化后的 `chat._skill_roots`——dsh 会 resolve / 取父目录，用归一化
   值下一轮指纹比对永远不一致，同会话每轮都被误判成换技能而新建
   （`tests/test_handoff.py::test_checkpoint_keeps_supplied_skills_form` 固化）；
2. **portable 导出**：`portable=True` 且 runtime 实现了 `export_session` 时调用
   `export_session(session_id, portable=True)`；返回值是 bytes 直接用，是
   `SessionState` 则取其 payload。导出抛异常只 warning、**退回空 payload**
   （就地引用），不阻断 checkpoint；`portable=False`（默认）时 payload 为空——
   状态「就地引用」各家 home，零搬运；
3. **组装 SessionState**：先 `store.load(key)` 取旧值——`created_at` 复用旧值、
   `last_active_at` 更新为当前时间；`context` / `task_context` 的保留/覆盖语义：
   - `context`：传字符串 = 覆盖保存；传 `None` / 不传 = **保留**上一次已保存的值
     （旧调用方零改动，不会把摘要清空）；显式传空串才能清空；
   - `task_context`：传 `TaskContext`/dict = 覆盖保存（`TaskContext.coerce(...)`
     归一）；传 `None` / 不传 = 保留旧值；空 `TaskContext`（`is_empty()` 判定）
     被存成空 dict——显式传空对象等价于清空，避免持久化一堆空字段；
4. `await self._store.save(key, state)`；**只有首次落盘**（store 里没有旧状态）
   发 `created` 事件（`tests/test_session_manager.py::test_checkpoint_writes_state`
   断言第二次 checkpoint 不再发 `created`）。

## SessionEvent：五种可观测事件

`SessionEvent(kind, key, reason)` 走独立的 `on_event` 回调（构造 `SessionManager`
时传入），**不混进 `StreamChunk` 流式通道**。`SessionEventKind` 五种语义
（`session_state.py`）：

| kind | 语义 |
|---|---|
| `new` | 无状态 / 能力不支持 / 指纹不符 / home 丢失（含 import 失败降级），开了新会话 |
| `resumed` | 命中 home（快路径，或慢路径导入成功后续接），原地恢复旧会话 |
| `fallback` | 尝试恢复但失败（`import_session` 抛异常或未实现），降级新会话 |
| `state_missing` | home 里找不到 session_id，且没有 portable payload——不静默降级的显式信号 |
| `created` | checkpoint 首次落盘 |

事件回调自身抛异常只记日志，不会让会话恢复失败——`_emit()` 用 try/except 包住
`self._on_event(event)`。

## SessionStore：三档存储

`SessionStore` 是只定义 `load` / `save` / `delete` 的 Protocol——系统可实现自己的
MySQL / Redis / S3 版本。`SessionManager(store=None)` 时经
`create_default_session_store(root)` 自动落 `FileSystemSessionStore`（根路径来自
`root` 参数或环境变量 `AGENT_HARNESS_SESSIONS`，默认
`~/.agent-harness/sessions`）。三档实现（`session_store.py`）：

- **`InMemorySessionStore`**：进程内 dict + per-key `asyncio.Lock`，测试 / 离线
  POC 用，进程退出即丢；
- **`FileSystemSessionStore`**（推荐默认）：`<root>/<hash>.json` + 可选
  `<hash>.payload.bin`，零第三方依赖；
- **`NullSessionStore`**：显式 no-op（load 恒 None、save/delete 无操作），一次性
  任务 / 需要严格保持「不引入任何会话状态」的老链路。

`FileSystemSessionStore` 的运维要点：

- **key 做 opaque 化**：文件名是 sha256 前 24 位 hex（96 bit，碰撞可忽略），不带
  明文 key / 路径进文件名——key 可能是 `user:xxx` / 邮箱，明文当文件名既泄漏标识
  又可能带路径穿越（`../`）；
- **原子写**：同目录临时文件 + `os.replace`（写前 fsync），并发/崩溃下不会读到
  半截 json；per-key `asyncio.Lock` 串行化 save/delete；
- **payload 独立二进制**：save 时特意从 json 摘掉 `payload_b64`（省约 1/3 体积），
  所以 load **无条件**检查 `payload.bin` 是否存在并覆盖（不能用
  `if state.payload` 判——那是 from_dict 从 b64 还原的值，本 store 恒空）；
- **状态从 portable 退回就地引用时清掉旧 `payload.bin`** 防残留；
- **容错读**：文件不存在 / 读失败 / json 损坏都返回 None（warning 日志），不让坏
  文件阻断会话。

## SessionState 与序列化契约

`SessionState`（`session_state.py`）是冻结数据类，把散在平台侧
`_reusable_thread_id`、容器 `session.json` 与各家 SDK home 文件里的「续接身份」
收成一份可序列化状态；零 SDK / 零 Django 依赖，只依赖 stdlib。字段分三类：

- **会话身份与指纹**：`backend`（产出该状态的基座注册名，resume 先比它）、
  `session_id`（归一的原生会话 ID：codex 的 thread_id、dsh 的 session_id 都放
  这里；为空视为无状态）、`model` / `cwd` / `skills` / `sandbox`（是否参与比对
  由 `capabilities.resume_requires` 决定）、`version`；
- **时间戳**：`created_at`（首次落盘定，后续复用）、`last_active_at`（每次
  checkpoint 更新；`touch()` 只更新内存 `_LiveContext.last_seen` 供 idle 计时）；
- **交接材料（包只持久化与搬运，不解释内容）**：`context`（滚动摘要字符串）、
  `task_context`（`TaskContext.to_dict()` 形态，空 dict = 未设置）、`payload`
  （opaque bytes：只有产出它的适配器认识；默认空 = 就地引用 home 快路径；
  `portable=True` 时打包 home。用 bytes 而非 str，base64 只在 json 落盘时做）。

序列化契约：`to_dict()` 把 payload 转成 `payload_b64`；`from_dict()` 永不抛——
空/非 dict 返回 None，字段缺失一律回落默认值（向后兼容），坏 base64 回落空
payload（坏 payload 不该让整个会话状态读不出来）。

## 生命周期

- `touch(key)`：更新内存活跃时间（供系统 idle 计时；实际时间戳在 checkpoint
  写盘时更新）；
- `detach(key)`：只丢 `_LiveContext`、留 runtime，供短期离开的快恢复；
- `close_all()`：清空 `_live`；管理器自建 scope（`_owns_scope=True`）时才真关
  scope 持有的所有 runtime；
- `SessionManager` 支持 `async with`，退出自动 `close_all()`；
- `user_input_router()`：惰性创建跨轮次复用的稳定用户输入路由，生命周期与本
  管理器（RuntimePool 槽位）一致。

在 `RuntimePool` 场景下，一个会话一个 `SessionManager`（→ 独立基座进程），
`lease.manager.resume(session_key, ...)` 即本页入口；同会话 `config_fp` 变化会
重建 manager（磁盘会话状态保留），见[池调度工作流](pool-scheduling.md)。

## 相关测试

- `tests/test_session_manager.py`：fake runtime 覆盖全部分支——无状态新建（仅
  `new` 事件）、快路径续接（`resumed` 事件、零 import）、慢路径导入、home 丢失且
  无 payload 的 `state_missing`（断言事件序列 `["state_missing", "new"]`）、import
  失败 `fallback`、backend/model 指纹不符、未声明恢复能力的 `resume_unsupported`、
  checkpoint 写盘与 `created` 只发一次、portable checkpoint、touch/detach/
  close_all 生命周期、FileSystemSessionStore 经管理器的端到端往返；
- `tests/test_session_store.py`：三档 store 的往返 / 删除 / 恒空；key opaque 化
  （文件名不含明文）；payload 退回空时清残留；损坏 json 返回 None；并发 save
  last-write-wins；默认 store 是 FileSystemSessionStore；
- `tests/test_handoff.py`：resume 各新建分支带回 `context`/`task_context`；
  checkpoint 的保留 / 覆盖 / 清空语义；空技能触发新 dsh 会话；checkpoint 记原始
  技能根而非归一化值；
- `tests/test_session_home.py`：home 检测（文件名 / 内容命中）、pack/unpack 往返、
  zip slip 拒绝（绝对路径与 `..` 分量均抛 ValueError）。

交接材料（`append_turn` 口径、`TaskContext` 字段与 `render()`、`ConversationRunner`
的注入顺序）在[上下文交接](../concepts/context-handoff.md)详述；轮次级编排见
[对话轮次工作流](conversation-turn.md)。