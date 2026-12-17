---
type: workflow
title: 工作流：会话恢复与 checkpoint 交接
description: SessionManager 的端到端会话恢复判定流程——store.load → resume_requires 指纹比对 → home 检测 → 快路径/慢路径/state_missing——与 checkpoint 落盘链路（export_session → SessionState → store.save），各结局对应的 SessionEvent 与 ResumeResult 字段，以及上下文交接在其中的位置。
tags: [session-resume, session-state, checkpoint, handoff, session-manager, session-store]
sources:
  - id: openwiki-source-c0fd7a7089969408a2aaedfd
    resource: repo://src/agent_harness/backends/dsh.py
  - id: openwiki-source-2d90a9771871e69c96e36691
    resource: repo://src/agent_harness/capabilities.py
  - id: openwiki-source-a6fffa38aeed357d72644704
    resource: repo://src/agent_harness/codex/service.py
  - id: openwiki-source-90fd63893ad1e1beda9b0fa4
    resource: repo://src/agent_harness/conversation.py
  - id: openwiki-source-e9dd9dbbfe900147a9176dea
    resource: repo://src/agent_harness/registry.py
  - id: openwiki-source-fa736a64d1841a6d4d26cc71
    resource: repo://src/agent_harness/session_state.py
  - id: openwiki-source-b247ec997259ca0dece9eef4
    resource: repo://src/agent_harness/session_store.py
  - id: openwiki-source-713a3c1614256d77398f1f66
    resource: repo://src/agent_harness/session.py
  - id: openwiki-source-2beb2029195dc98dd55300d0
    resource: repo://tests/test_session_manager.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
---

# 工作流：会话恢复与 checkpoint 交接

本页讲 `SessionManager`（`src/agent_harness/session.py`）的**端到端流程与判定
顺序**：一次 `resume_detailed()` 从加载状态到返回 chat 的每个分支、每个结局发
什么 `SessionEvent`、`ResumeResult` 各字段怎么填，以及 checkpoint 如何把当前会
话落回 store。数据结构本身（`SessionState` 字段语义、`SessionStore` 三档实现、
`session_home` 打包细节）见概念页
[会话状态抽象](../concepts/session-state.md)；`context` / `task_context` 的交接
口径见[上下文交接](../concepts/context-handoff.md)；本流程在整轮对话中的位置见
[会话轮次工作流](conversation-turn.md)。

## 零 SDK 依赖的 duck typing 约定

`SessionManager` 与任何基座 SDK 都不耦合，所有基座交互都走
`getattr(runtime, name)` + `HarnessCapabilities` 能力声明：

- 可选方法（`session_home_exists` / `export_session` / `import_session` /
  `set_user_input_handler`）用 `_runtime_method()` 探测，`callable` 才调用；第三方
  适配器**不实现**这些方法时按能力声明降级，不会 `AttributeError`。
- 能力布尔默认保守 `False`（`resume` / `portable_export` 等，见
  [能力模型](../concepts/capabilities.md)）：第三方未声明 `resume=True` 即走
  新会话路径，绝不尝试恢复。
- 基座能力未注册到 registry 时，`_capabilities()` 捕获 `ValueError` 回落默认
  `HarnessCapabilities()`（不支持恢复）；连 `registry` 都没注入时同样回落
  `create_default_registry()`。
- `session_home_exists` 的探测结果语义有明确约定：**未实现 = 按「在」处理**
  （fail-open，避免第三方基座因没实现可选方法被误判成 `state_missing`）；
  **实现但抛异常 = 按丢失处理**（记 warning，走慢路径/state_missing 判定）。

调用点同理：`export_session` 的返回值既接受 `bytes` 也接受 `SessionState`
（取 `.payload`），同步/异步都支持（`hasattr(result, "__await__")` 时 await）。

## resume_detailed：完整判定流程

入口签名：

```python
result = await manager.resume_detailed(
    key, backend=..., config=..., cwd=...,
    model="", skills=(), sandbox="", user_input_handler=None,
)
# result: ResumeResult(chat, resumed, reason,
#     previous_backend, previous_session_id, context, task_context)
```

简版入口 `resume()` 是对 `resume_detailed()` 的薄包装，只返回
`result.chat`（已 `__aenter__`，调用方负责退出）——旧调用零改动，恢复逻辑
完全共用；需要知道「续接还是新建、为什么、上次上下文是什么」时直接用
`resume_detailed()`，它额外带回 `context` / `task_context` 等字段。
`ConversationRunner` 在 `ExecutionPhase.RESUME` 阶段调的就是后者
（`conversation.py`）。两个入口都接受可选的 `user_input_handler`
（管理器级稳定路由，见 `user_input.UserInputRouter`）：它经
`_get_runtime()` 随工厂 kwargs 下发或动态同步到已建 runtime，并以
`allow_user_input=handler is not None` 传给 `runtime.session()`；不传时
行为与历史逐字一致（无人值守任务不启用提问/审批）。

判定按以下**固定顺序**执行：

### 1. 加载状态

`state = await self._store.load(key)`。store 由构造注入，`store=None` 时自动落
`FileSystemSessionStore`（根路径来自 `AGENT_HARNESS_SESSIONS`，默认
`~/.agent-harness/sessions`）。加载时记下 `previous_backend` /
`previous_session_id` / `previous_context` / `previous_task_context`——它们无论
后续走哪个分支都会填进 `ResumeResult`。

### 2. 能力与无状态检查 → 新会话

- `cap.resume` 为 False → reason `resume_unsupported`，发 `new` 事件；
- `state is None` → reason `no_state`，发 `new` 事件；
- `state.session_id` 为空（有状态但没身份）→ 同样 reason `no_state`。

新会话走 `_new_session()`：`scope.get(backend)` 取 runtime，
`runtime.session(thread_id=None, ...)` 创建并 `__aenter__`。注意技能只在
`cap.skills_at_session_start=True` 的基座（dsh）随会话创建传入；codex 走会话内
逐轮 `apply_skills`，传进去反而让技能组合互相冲突。

### 3. 指纹校验 → 不符即新建

先做 backend 硬比对：`state.backend` 非空且与入参 `backend` 不同 → reason
`"backend: 'dsh' != 'codex'"` 形式，发 `new` 事件。再按
`capabilities.resume_requires` 声明的字段名逐一对比 supplied（本次入参）与
stored（上次 SessionState），规则有两条不对称豁免：

- **`skills` 的空元组是有意义的值**（「本轮不选任何技能」），不做「空值跳过
  比对」——否则 dsh 取消全部技能后仍会命中带 customSkillDirs 启动的旧会话，
  技能关不掉；
- 其余字段（model / cwd / sandbox 等）**任一侧为空即跳过比对**，与平台
  `_reusable_thread_id` 的「thread_model 为空不丢弃」存量兼容一致。

默认 registry 的声明（`registry.py`）：codex 是
`resume_requires=("session_id", "model")`（resume 不透传 model，不比对会让
「换模型」静默沿用旧模型）；dsh 是
`("session_id", "cwd", "model", "skills", "sandbox")`（运行时槽位 key 必须全
一致）。任何字段不符 → `_fresh(mismatch)`：发 `new` 事件、reason 保留
`"field: stored=... supplied=..."` 细节。

### 4. home 检测（fail-open）

`scope.get(backend, config=...)` 取 runtime 后，先记录一份
`_LiveContext`（backend/model/cwd/skills/sandbox/runtime/last_seen，checkpoint
回退用），再探测 `session_home_exists`：

```python
exists_fn = self._runtime_method(runtime, "session_home_exists")
exists = True                    # 未实现 = fail-open 按「在」
# 实现了：调用（兼容同步/异步），抛异常则 exists = False
```

底层实现在适配器侧：codex 的 `session_home_exists` 调
`session_home.home_has_session(CODEX_HOME, session_id, ("sessions", "archived_sessions"))`；
dsh 调 `home_has_session(DSH_HOME, session_id, ("sessions", "session", "sessions_store"))`。
文件名命中优先，未命中回落 jsonl 内容首 64KB 扫描。

### 5. home 在 → 快路径 resumed

直接带 thread_id 恢复，零搬运：

```python
chat = runtime.session(
    thread_id=state.session_id,
    cwd=cwd or state.cwd or None,        # 入参优先，缺省沿用旧值
    model=model or state.model or None,
    skills=(skill_tuple or state.skills or None) if cap.skills_at_session_start else None,
    sandbox=sandbox or state.sandbox or None,
)
await chat.__aenter__()
self._emit("resumed", key, f"session_id={state.session_id}")
```

`ResumeResult(resumed=True, reason="")`，`previous_*` / `context` /
`task_context` 从旧 state 原样带回。

### 6. home 不在 → 慢路径或 state_missing

- **慢路径**：`state.payload` 非空**且** `cap.portable_export=True` → 探测
  `import_session`：存在则调用 `import_fn(state)`（把 payload 解包回 home，
  如 codex 的 `unpack_home(payload, CODEX_HOME)`，含 zip slip 校验），成功后
  继续走快路径的 `runtime.session(thread_id=...)`，发 `resumed` 事件；
  import 抛异常 → 发 `fallback` 事件（reason 带异常类型与消息）+ `_fresh("import failed: ...")`；
  `import_session` 未实现 → 发 `fallback`（"import_session not implemented"）
  + `_fresh("import unsupported")`。
- **state_missing**：payload 空或 `portable_export=False` → 发 `state_missing`
  事件（reason `"home missing: <session_id>"`）+ `_fresh("state_missing")`。
  **不静默降级**：调用方能从事件与 `ResumeResult.reason` 明确区分「原生上下文
  丢了」与「本来就没有」。

### 判定流程图

```mermaid
flowchart TD
    LOAD["store.load(key)"] --> CAP{"cap.resume 且有状态且有 session_id？"}
    CAP -- "resume=False" --> FRESH_U["新会话：reason=resume_unsupported，发 new"]
    CAP -- "无状态 / session_id 空" --> FRESH_N["新会话：reason=no_state，发 new"]
    CAP -- 是 --> FP{"指纹校验：backend 相同且 resume_requires 各字段一致？"}
    FP -- 不符 --> FRESH_F["新会话：reason=字段差异，发 new"]
    FP -- 一致 --> HOME{"runtime.session_home_exists(session_id)？"}
    HOME -- "未实现（fail-open）/ 在" --> FAST["快路径：runtime.session(thread_id=...)，发 resumed，resumed=True"]
    HOME -- "不在" --> PAY{"payload 非空且 cap.portable_export？"}
    PAY -- 是 --> IMP{"runtime 实现了 import_session？"}
    IMP -- "是且导入成功" --> FAST
    IMP -- "抛异常" --> FB1["发 fallback + 新会话：reason=import failed"]
    IMP -- 否 --> FB2["发 fallback + 新会话：reason=import unsupported"]
    PAY -- 否 --> SM["发 state_missing + 新会话：reason=state_missing"]
```

图：`resume_detailed()` 的判定分支与各结局事件。每个 `_fresh()` 结局的
`ResumeResult` 均为 `resumed=False` + 对应 reason + 旧 state 的 `previous_*` /
`context` / `task_context`。

## checkpoint：export_session → SessionState → store.save

每轮对话结束后，编排层调用 `checkpoint(key, chat, portable=..., context=...,
task_context=...)`（`conversation.py` 的 `ExecutionPhase.CHECKPOINT`），把当前
会话落成 `SessionState` 并写 store：

1. **收集指纹字段**：优先从 chat 取（`thread_id` / `_model` / `_cwd` /
   `_permission_mode`），取不到回退 resume 时记录的 `_LiveContext`。技能刻意记
   **调用方传入的原始值**（`live.skills`）而非适配器归一化后的
   `chat._skill_roots`——否则 dsh resolve / 取父目录后，下一轮指纹比对拿原始
   入参和归一化值比永远不一致，同会话每轮都被判成换技能而新建。
2. **portable 导出（可选）**：仅当 `portable=True` 且 runtime 有
   `export_session` 时尝试 `export_fn(session_id, portable=True)`；返回值是
   `bytes` 直接作 payload，是 `SessionState` 则取其 `.payload`；**导出失败只
   记 warning，payload 退回空（就地引用）**，checkpoint 不会因此失败。默认
   `portable=False`，payload 恒为 `b""`（快路径语义：状态就地引用各家 home，
   零搬运）。
3. **上下文保留语义**：`context` 传字符串 = 覆盖保存；传 `None` / 不传 = 保留
   上一次已保存的值（旧调用零改动，不清空摘要）。`task_context` 传
   `TaskContext`/dict = 覆盖（经 `TaskContext.coerce().to_dict()`，且**空
   TaskContext 存成空 dict**，不持久化一堆空字段）；传 `None` = 保留旧值。
4. **构造并落盘**：`SessionState(version=1, ..., created_at=沿用旧值或 now,
   last_active_at=now)` → `await self._store.save(key, state)`。**仅首次落盘**
   （`old is None`）发 `created` 事件，后续 checkpoint 不发。

```mermaid
flowchart TD
    CK["manager.checkpoint(key, chat, portable=...)"] --> FIELDS["收集指纹：chat 属性优先，_LiveContext 回退；技能记调用方原始入参"]
    FIELDS --> PORT{"portable=True？"}
    PORT -- 是 --> EXP["export_session(session_id, portable=True) → payload；失败仅 warning 退回空"]
    PORT -- 否 --> EMPTY["payload = b''（就地引用）"]
    EXP --> CTX
    EMPTY --> CTX["context / task_context：传值覆盖，None 保留旧值"]
    CTX --> BUILD["构造 SessionState(version=1, 时间戳更新)"]
    BUILD --> SAVE["store.save(key, state)（FileSystemSessionStore：hash.json + 可选 payload.bin，原子写）"]
    SAVE --> EV{"old is None？"}
    EV -- 是 --> CREATED["发 created 事件"]
    EV -- 否 --> NONE["不发事件"]
```

图：checkpoint 落盘链路。store 侧细节（key hash 化、原子写、payload 分文件、
portable 回退清理）见[会话状态抽象](../concepts/session-state.md)。

## SessionEvent 与 ResumeResult 对照

`SessionEvent(kind, key, reason)` 走构造注入的 `on_event` 回调（独立于流式
`StreamChunk` 通道）；**回调抛异常被吞掉并记日志**，不会让会话恢复失败。

| 结局 | SessionEvent | ResumeResult.resumed | reason 形态 |
|---|---|---|---|
| 无状态 / 有状态无 session_id | `new` | False | `no_state` |
| 能力未声明 resume | `new` | False | `resume_unsupported` |
| backend 或 resume_requires 指纹不符 | `new` | False | `"backend: ... != ..."` / `"field: stored=... supplied=..."` |
| home 在，快路径续接 | `resumed` | True | 空串 |
| home 丢失但慢路径 import 成功 | `resumed` | True | 空串 |
| import 抛异常 | `fallback` + `new` | False | `"import failed: <exc>"` |
| import_session 未实现 | `fallback` + `new` | False | `import unsupported` |
| home 丢失且无可用 payload | `state_missing` + `new` | False | `state_missing` |
| checkpoint 首次落盘 | `created` | —（不经过 resume） | `session_id=...` |

注意 `state_missing` / `fallback` 结局会**连发两个事件**（先降级标记，后 `new`）；
`_fresh()` 返回的 `ResumeResult` 里 `previous_backend` / `previous_session_id` /
`context` / `task_context` 始终来自旧 state，供调用方做跨基座 / 上下文丢失后
的继续对话（注入首轮提示词的规则见
[上下文交接](../concepts/context-handoff.md)）。

## 生命周期与资源边界

- `touch(key)`：只更新 `_LiveContext.last_seen`（系统 idle 计时用；真正的时间
  戳在 checkpoint 写盘时更新）。
- `detach(key)`：丢 `_LiveContext` 记录、留 runtime（短期离开的快恢复；下一轮
  checkpoint 的指纹字段回退到空 `_LiveContext`，chat 属性优先）。
- `close_all()`：清 `_live`；仅当 scope 是 SessionManager 自建（构造未注入
  `scope`）时才 `scope.close()` 真关 runtime。`SessionManager` 自身是 async
  context manager，`__aexit__` 即 `close_all()`。

## 关键测试

- `tests/test_session_manager.py`：fake runtime 覆盖全部分支——无状态新建、快
  路径 `resumed`、慢路径 import、`state_missing`（断言事件序列
  `["state_missing", "new"]`）、import 失败 `fallback`、backend/model 指纹不
  符、`resume_unsupported`、checkpoint 写盘（`created` 只发一次）、portable
  导出、`touch`/`detach`/`close_all` 生命周期、FileSystemSessionStore 端到端
  roundtrip。
- `tests/test_session_home.py`：home 检测的文件名/内容双命中、pack/unpack
  roundtrip、zip slip 拒绝、config.toml 不入包。
- `tests/test_handoff.py`：`context` 字段 roundtrip 与 `ResumeResult.context`
  带回、`append_turn` 口径、`TaskContext` 序列化。

## 相关页面

- [会话状态抽象：SessionState、SessionStore 与 home 交接](../concepts/session-state.md)——数据结构与存储实现细节
- [上下文交接：TaskContext、append_turn 与滚动摘要](../concepts/context-handoff.md)——交接材料的生成与提示词注入口径
- [能力模型](../concepts/capabilities.md)——`resume` / `resume_requires` / `portable_export` 声明语义
- [会话轮次工作流](conversation-turn.md)——resume/checkpoint 在整轮编排中的位置
