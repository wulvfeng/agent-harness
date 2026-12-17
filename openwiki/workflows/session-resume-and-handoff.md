---
type: workflow
title: 工作流：会话恢复与交接（SessionManager 快慢路径）
description: SessionManager.resume_detailed() 的端到端判定链——store.load、能力声明与指纹校验、session_home_exists 快/慢路径、state_missing 不静默降级，以及 checkpoint 落盘与 context/task_context 的保留覆盖语义；含 SessionState 字段详述与 SessionStore 三档存储。
tags: [session-resume, checkpoint, session-state, session-store, handoff, resume]
sources:
  - id: openwiki-source-c0fd7a7089969408a2aaedfd
    resource: repo://src/agent_harness/backends/dsh.py
  - id: openwiki-source-2d90a9771871e69c96e36691
    resource: repo://src/agent_harness/capabilities.py
  - id: openwiki-source-a6fffa38aeed357d72644704
    resource: repo://src/agent_harness/codex/service.py
  - id: openwiki-source-e9dd9dbbfe900147a9176dea
    resource: repo://src/agent_harness/registry.py
  - id: openwiki-source-de9a14d9675c538ef8510216
    resource: repo://src/agent_harness/session_home.py
  - id: openwiki-source-fa736a64d1841a6d4d26cc71
    resource: repo://src/agent_harness/session_state.py
  - id: openwiki-source-b247ec997259ca0dece9eef4
    resource: repo://src/agent_harness/session_store.py
  - id: openwiki-source-713a3c1614256d77398f1f66
    resource: repo://src/agent_harness/session.py
  - id: openwiki-source-0786a713333709c8a98e0cf0
    resource: repo://tests/test_handoff.py
  - id: openwiki-source-7c0a71fb8199967e13f16f71
    resource: repo://tests/test_session_home.py
  - id: openwiki-source-859e92497f5aca89da9cc850
    resource: repo://tests/test_session_store.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
---

# 工作流：会话恢复与交接（SessionManager 快慢路径）

原生会话续接只在「同基座 + 指纹一致 + 基座 home 还在」时成立。`SessionManager`
（`src/agent_harness/session.py`）把这套判定全部收进包内编排：调用方给一个 key、
一份入口配置和回调，不接触任何基座（codex / dsh / 第三方）的文件布局。系统侧只做
「对接」——快慢路径、指纹校验、home 丢失检测、事件发射全部在 `resume_detailed()`
里完成。相关编排上下文见[对话轮次工作流](conversation-turn.md)与
[上下文交接概念页](../concepts/context-handoff.md)。

## 组件与职责边界

| 模块 | 职责 |
|---|---|
| `session.py`（`SessionManager` / `ResumeResult`） | resume/checkpoint 编排、快慢路径判定、指纹校验、事件发射 |
| `session_state.py`（`SessionState` / `SessionEvent`） | 跨基座可序列化的会话身份与事件（只搬运、不解析 payload） |
| `session_store.py`（`SessionStore` 协议 + 三档实现） | save/load/delete，系统不实现也能跑 |
| `session_home.py` | **适配器专用**：home 检测、zip 打包/解包（含 zip slip 防线），stdlib only |
| `handoff.py`（`append_turn` / `TaskContext`） | 滚动摘要与结构化任务上下文的纯函数工具（详见概念页） |

**零 SDK 依赖的 duck typing 边界**：`SessionManager` 对基座运行时的所有交互都是
`getattr` + 能力声明（`session.py` 的 `_runtime_method()` / `_capabilities()`）。
可选方法（`session_home_exists` / `export_session` / `import_session`）不实现时按
能力声明降级，不会 `AttributeError`；第三方基座未在注册表声明能力时，
`_capabilities()` 返回保守默认 `HarnessCapabilities()`（恢复相关字段全 False）。

## resume 判定链（快/慢路径）

`resume_detailed(key, backend=..., config=..., cwd=..., model=..., skills=..., sandbox=...)`
的判定顺序（`session.py`）：

1. `store.load(key)` → 无状态（或 `session_id` 为空）→ 新会话，reason=`no_state`；
2. 能力声明 `capabilities.resume=False` → 新会话，reason=`resume_unsupported`；
3. 指纹校验：先比 `state.backend != backend`（换基座直接新建），再按
   `capabilities.resume_requires` 逐字段比对（`_fingerprint_mismatch()`）；不符 →
   新会话，reason 是形如 `model: stored='old' supplied='new'` 的文本；
4. `scope.get(backend, config=...)` 取运行时（`TaskAgentScope` 按基座缓存，
   并发首次调用不会各起一个子进程）；
5. **home 检测**：运行时若实现 `session_home_exists` 则调用它；
   - **未实现 = 按「在」处理（fail-open）**——避免第三方基座因为没实现可选方法
     就被误判成 `state_missing`；
   - 调用抛异常 = **按丢失处理（保守）**，发 warning 日志；
6. 判定分支（下图）：home 在 → 快路径；home 丢且 payload 在且
   `cap.portable_export` → 慢路径；home 丢且无 payload → `state_missing`。

```mermaid
flowchart TD
    load["store.load(key)"] --> st{"有 SessionState 且有 session_id"}
    st -- 否 --> f1["新会话 reason=no_state"]
    st -- 是 --> cap{"cap.resume 声明支持恢复"}
    cap -- 否 --> f2["新会话 reason=resume_unsupported"]
    cap -- 是 --> fp{"指纹一致（backend + resume_requires 字段）"}
    fp -- 否 --> f3["新会话 reason=指纹不匹配文本"]
    fp -- 是 --> home{"session_home_exists（未实现按在，fail-open；抛异常按丢失）"}
    home -- 在 --> fast["快路径：runtime.session(thread_id=旧 id) 续接"]
    home -- 丢失 --> pl{"payload 非空 且 cap.portable_export 且实现了 import_session"}
    pl -- 是 --> slow["慢路径：import_session(state) 解包后走快路径续接"]
    slow -- 导入失败 --> f4["fallback 事件 + 新会话"]
    pl -- 否 --> f5["state_missing 事件 + 新会话（不静默降级）"]
    fast --> r["ResumeResult(resumed=True) 并带 context/task_context"]
    f1 --> n["ResumeResult(resumed=False) 并带 context/task_context"]
    f2 --> n
    f3 --> n
    f4 --> n
    f5 --> n
```

上图：`resume_detailed()` 的续接判定树；任何新建分支都会把上次 checkpoint 留下的
`context` / `task_context` 装进 `ResumeResult` 带回（详见下节）。

**state_missing 的「不静默降级」语义**：home 不在且 payload 为空时，管理器先发射
`state_missing` 事件（reason 含丢失的 `session_id`），再新建会话（reason 也是
`state_missing`）——调用方能从事件流里明确观测到「原生状态丢了」，而不是静默拿到一个
看似正常的新会话。与之对照，慢路径的 `import_session` 失败或适配器未实现时发的是
`fallback` 事件（reason 含异常类型或 `import_session not implemented`），语义是
「尝试恢复但降级」。

## ResumeResult：本次是续接还是新建

`ResumeResult`（`session.py`）字段语义：

| 字段 | 语义 |
|---|---|
| `chat` | 已 `__aenter__` 的会话对象（调用方负责 `__aexit__`） |
| `resumed` | `True` = 续接原生会话（快/慢路径）；`False` = 新建会话 |
| `reason` | 新建原因：`no_state` / `resume_unsupported` / `state_missing` / `import failed: …` / `import unsupported` / 指纹不匹配文本（如 `backend: 'codex' != 'dsh'`） |
| `previous_backend` / `previous_session_id` | 上次 checkpoint 记录的基座与原生会话 ID（无状态时为空串） |
| `context` | 上次 checkpoint 保存的滚动摘要——**无论续接还是新建都原样返回** |
| `task_context` | 上次保存的结构化任务上下文（dict 形态） |

关键不变量：**新建会话时 `context` / `task_context` 仍然返回**。这正是交接的核心——
换基座 / 换模型 / home 丢失导致 `resumed=False` 时，`ConversationRunner` 拿到旧摘要
注入首轮提示词（拼装顺序见[上下文交接](../concepts/context-handoff.md)），实现
「跨基座 / 上下文丢失后继续」；`tests/test_handoff.py` 覆盖了 backend 切换、model
不匹配、home 丢失三种场景下 `result.context` 均保持不变。

简版入口 `resume()` 只是 `resume_detailed()` 的包装、只返回 `chat`，旧调用零改动。

## 能力声明消费：resume / resume_requires / portable_export

`HarnessCapabilities`（`src/agent_harness/capabilities.py`）里恢复相关字段的默认值
全部保守（第三方未声明 = 不支持恢复）：

- `resume: bool = False`——不支持则直接走新建路径（reason=`resume_unsupported`）；
- `resume_requires: tuple[str, ...] = ()`——恢复时必须一致的指纹字段名（对应
  `SessionState` 字段名）；`resume_scope` 声明续接粒度（thread/session/none）；
- `portable_export: bool = False`——是否支持把 home 打包进 payload（跨机迁移）；
  False 时即使 home 丢了也没有慢路径可走，只能 `state_missing` 新建。

默认注册表（`src/agent_harness/registry.py`）的两家声明差异：

| 基座 | resume_scope | resume_requires | 备注 |
|---|---|---|---|
| codex | `thread` | `("session_id", "model")` | thread 归档在 `CODEX_HOME`，退出即归档；model 必须进指纹——resume 不透传 model（沿用旧线程设置），不比对会让「换模型」静默沿用旧模型 |
| dsh | `session` | `("session_id", "cwd", "model", "skills", "sandbox")` | session 持久化在 `DSH_HOME`；运行时槽位 key = (cwd, model, skills, permission_mode) 必须一致 |

指纹比对的两条特殊规则（`_fingerprint_mismatch()`）：

- **`skills` 是严格比对**：空元组是「本轮不选任何技能」的有意义值，不能按
  「空值不参与比对」跳过——否则 dsh 取消全部技能后仍会命中旧会话（旧会话启动时
  带 customSkillDirs，技能关不掉）。`tests/test_handoff.py::
  test_empty_supplied_skills_triggers_new_dsh_session` 固化了该行为；
- **其余字段空值不参与比对**：与平台「thread_model 为空不丢弃」的存量兼容一致。

另外快路径续接时 `skills` 只在 `cap.skills_at_session_start=True` 的基座（dsh，
进程级启动参数）随会话创建传入；codex 走会话内逐轮 `apply_skills`，传进去反而让
不同技能组合互相冲突。

## 快路径 / 慢路径与 checkpoint 时序

快路径零搬运：`payload` 默认为空，状态「就地引用」各家 home。只有 checkpoint 显式
`portable=True` 才调 `runtime.export_session(session_id, portable=True)` 打包 home
进 payload（慢路径，跨机迁移用）。

```mermaid
sequenceDiagram
    participant Caller as 调用方
    participant MGR as SessionManager
    participant RT as Runtime 适配器
    participant Store as SessionStore

    Note over Caller,Store: resume 阶段
    Caller->>MGR: resume_detailed(key, backend, cwd, model, skills)
    MGR->>Store: load(key)
    Store-->>MGR: SessionState 或 None
    MGR->>RT: session_home_exists(session_id)（可选，未实现按在）
    alt home 在（快路径）
        MGR->>RT: session(thread_id=旧 id, ...)
        MGR-->>Caller: resumed=True 事件 + ResumeResult
    else home 丢且有 payload（慢路径）
        MGR->>RT: import_session(state) 解包 home
        MGR->>RT: session(thread_id=旧 id, ...)
        MGR-->>Caller: resumed 事件 + ResumeResult
    else 都不可用
        MGR-->>Caller: state_missing/fallback 事件 + 新会话
    end

    Note over Caller,Store: 本轮跑完后
    Caller->>MGR: checkpoint(key, chat, portable=?, context=?, task_context=?)
    MGR->>RT: export_session(portable=True)（仅 portable 时；失败退回空 payload）
    MGR->>Store: load(key) 取旧值（保留语义 + created_at 复用）
    MGR->>MGR: 组装 SessionState（指纹字段 + context/task_context）
    MGR->>Store: save(key, state)
    MGR-->>Caller: 首次落盘发 created 事件
```

上图：resume 判定到 checkpoint 落盘的完整时序；慢路径导入失败时同样降级为新会话。

## checkpoint：落盘与保留/覆盖语义

`checkpoint(key, chat, *, portable=False, context=None, task_context=None)`
（`session.py`）从 chat 或 resume 时记录的 `_LiveContext` 取指纹字段并写 store：

- `session_id` 取 `chat.thread_id`；model/cwd/sandbox 取 chat 属性、缺失回落
  `_LiveContext` 记录的 resume 入参；
- **skills 记调用方传入的原始技能根**（`_LiveContext.skills`），而非适配器归一化后的
  `chat._skill_roots`——dsh 会 resolve / 取父目录，用归一化值下一轮指纹比对拿它和原始
  入参比会永远不一致，同会话每轮都被误判成换技能而新建（`tests/test_handoff.py::
  test_checkpoint_keeps_supplied_skills_form` 固化）；
- `portable=True` 时调 `export_session`；导出抛异常只 warning、退回空 payload
  （就地引用），不阻断 checkpoint；
- `created_at` 复用旧状态的值，`last_active_at` 更新为当前时间；
- `context` / `task_context` 的**保留覆盖语义**（不对称但都可预测）：
  - `context`：传字符串 = 覆盖保存；传 `None` / 不传 = **保留**上一次已保存的值
    （旧调用方零改动，不会把摘要清空）；显式传空串 `""` 才能清空；
  - `task_context`：传 `TaskContext`/dict = 覆盖保存；传 `None` / 不传 = 保留旧值；
    空 `TaskContext`（`is_empty()` 判定）被存成空 dict——显式传空对象等价于清空，
    避免持久化一堆空字段；
- 只有**首次**落盘（store 里没有旧状态）发 `created` 事件。

## SessionState：字段详述

`SessionState`（`src/agent_harness/session_state.py`）是冻结数据类，把散落在平台侧
`_reusable_thread_id`、容器 `session.json` 与各家 SDK home 文件里的「续接身份」收成
一份可序列化状态。零 SDK / 零 Django 依赖，只依赖 stdlib。字段分三类：

**会话身份与指纹（「能不能续接」的判据）**

| 字段 | 语义 |
|---|---|
| `version: int = 1` | 状态格式版本 |
| `backend: str` | 产出该状态的基座注册名；resume 时先比它，不符直接新建 |
| `session_id: str` | 归一的原生会话 ID（codex 的 thread_id、dsh 的 session_id 都放这里）；为空视为无状态 |
| `model` / `cwd` / `skills` / `sandbox` | 指纹字段；是否参与比对由 `capabilities.resume_requires` 决定 |

**时间戳**：`created_at`（checkpoint 首次落盘时定，后续复用）、`last_active_at`
（每次 checkpoint 更新；`touch()` 只更新内存 `_LiveContext.last_seen` 供 idle 计时）。

**交接材料（包只持久化与搬运，不解释内容）**

| 字段 | 语义 |
|---|---|
| `context: str` | 业务上下文滚动摘要（`append_turn()` 的产物）；原生上下文无法续接时由 `resume_detailed()` 原样带回，调用方可注入首轮提示词 |
| `task_context: dict` | `TaskContext.to_dict()` 形态（目标 / 阶段 / 产物 / 决定 / 约束 / 下一步）；空 dict = 未设置 |
| `payload: bytes` | opaque：只有产出它的适配器认识；系统侧只搬运、不解析。默认空 = 就地引用 home（快路径）；`portable=True` 时打包 home（zip 二进制）。用 bytes 而非 str，base64 只在 json 落盘时做 |

序列化契约：`to_dict()` 把 payload 转成 `payload_b64`；`from_dict()` 永不抛——
空/非 dict 返回 None，字段缺失回落默认值（向后兼容），坏 base64 回落空 payload
（坏 payload 不该让整个会话状态读不出来）。

## SessionEvent：可观测事件

`SessionEvent(kind, key, reason)` 走独立的 `on_event` 回调，不混进 `StreamChunk`
流式通道。`SessionEventKind` 五种：

| kind | 语义 |
|---|---|
| `new` | 无状态 / 能力不支持 / 指纹不符 / home 丢失（含 import 失败降级），开了新会话 |
| `resumed` | 命中 home（快路径或慢路径导入成功），原地恢复旧会话 |
| `fallback` | 尝试恢复但失败（`import_session` 抛异常或未实现），降级新会话 |
| `state_missing` | home 里找不到 session_id，且没有 portable payload——不静默降级的显式信号 |
| `created` | checkpoint 首次落盘 |

事件回调自身抛异常只记日志，不会让会话恢复失败（`_emit()` 的 try/except）。

## SessionStore：三档存储

`SessionStore` 是只定义 `load` / `save` / `delete` 的 Protocol——系统可实现自己的
MySQL / Redis / S3 版本；`SessionManager(store=None)` 时经
`create_default_session_store()` 自动落 `FileSystemSessionStore`。

- **`InMemorySessionStore`**：进程内 dict，测试 / 离线 POC 用，进程退出即丢；
- **`FileSystemSessionStore`**（推荐默认）：`<root>/<hash>.json` + 可选
  `<hash>.payload.bin`，零第三方依赖；
- **`NullSessionStore`**：显式 no-op（load 恒 None），一次性任务 / 需要严格保持
  「不引入任何会话状态」的老链路。

`FileSystemSessionStore` 的运维要点（`session_store.py`）：

- **key 做 opaque 化**：文件名是 sha256 前 24 位 hex（96 bit，碰撞可忽略），不带
  明文 key / 路径进文件名——key 可能是 `user:xxx` / 邮箱，明文当文件名既泄漏标识
  又可能带路径穿越（`../`）；
- **原子写**：同目录临时文件 + `os.replace`，并发/崩溃下不会读到半截 json；
  per-key `asyncio.Lock` 串行化 save/delete；
- **payload 独立二进制**：save 时特意从 json 摘掉 `payload_b64`（省约 1/3 体积），
  所以 load 无条件检查 `payload.bin` 是否存在并覆盖（不能用 `if state.payload` 判——
  那是 from_dict 从 b64 还原的值，本 store 恒空）；
- **状态退回就地引用时清掉旧 payload.bin** 防残留；
- **容错读**：json 损坏 / 读失败返回 None（warning 日志），不让坏文件阻断会话；
- 根路径来自环境变量 `AGENT_HARNESS_SESSIONS`，默认 `~/.agent-harness/sessions`。

## session_home.py：适配器专用工具

`src/agent_harness/session_home.py` 把「基座 home 布局」这个只有适配器该知道的私有
细节收敛成三个 stdlib-only 函数，业务/系统侧永远看不到路径与文件格式：

- `home_has_session(home, session_id, subdirs)`：按文件名包含 session_id 匹配
  （codex 的 jsonl 文件名含 thread id、dsh 的 session 文件名含 session id）；文件名
  没命中时回落到「内容首 64KB 命中」的轻量扫描，避免 SDK 改名后误判丢失；
- `pack_home(home, subdirs)`：只打会话相关子目录成 zip bytes——不打 config.toml /
  installation_id / skills，避免把凭据 / 机器绑定信息跨机搬运；
- `unpack_home(payload, home)`：解包并校验 zip member——拒绝绝对路径与 `..` 分量
  （抛 `ValueError`），与 executor_server 的 `_safe_member` 同款防线防 zip slip
  （`tests/test_session_home.py::test_unpack_rejects_zip_slip` 固化）。

调用方只有两个适配器：codex 运行时用
`CODEX_HOME/sessions` + `archived_sessions`（`codex/service.py` 的
`session_home_exists` / `export_session` / `import_session`），dsh 运行时用
`DSH_HOME` 下的 `sessions` / `session` / `sessions_store`（export 另加
`profiles` / `patches`）。**通用层（`SessionManager`）从不 import 本模块**——它是
适配器的实现细节，不是系统 API。

## 生命周期

- `touch(key)`：更新内存活跃时间（供系统 idle 计时；实际时间戳在 checkpoint 写盘时更新）；
- `detach(key)`：只丢 `_LiveContext`、留 runtime，供短期离开的快恢复；
- `close_all()`：清空 `_live` 并真关 scope 持有的所有 runtime（管理器自建 scope 时才关）；
  `SessionManager` 支持 `async with`，退出自动 `close_all()`。

## 相关测试

- `tests/test_session_manager.py`：fake runtime 覆盖全部分支——无状态新建、快路径
  续接（`resumed` 事件、零 import）、慢路径导入、home 丢失且无 payload 的
  `state_missing`（断言事件序列 `["state_missing", "new"]`）、import 失败 fallback、
  backend/model 指纹不符、未声明恢复能力的 `resume_unsupported`、checkpoint 写盘与
  `created` 只发一次、portable checkpoint、touch/detach/close_all 生命周期、
  FileSystemSessionStore 经管理器的端到端往返。
- `tests/test_session_store.py`：三档 store 的往返 / 删除 / 恒空；key opaque 化
  （文件名不含明文）；payload 退回空时清残留；损坏 json 返回 None；并发 save；
  默认 store 是 FileSystemSessionStore。
- `tests/test_session_home.py`：按文件名与内容命中检测、空 id 返回 False、
  pack/unpack 往返、zip slip 拒绝（`../escape.txt` 与绝对路径均抛 ValueError 且
  不落盘）、pack 不打 config.toml。
- `tests/test_handoff.py`：resume 各新建分支带回 `context`/`task_context`；
  checkpoint 的保留 / 覆盖 / 清空语义；空技能触发新 dsh 会话；checkpoint 记原始
  技能根而非归一化值。

交接材料（`append_turn` 口径、`TaskContext` 字段与 `render()`、`ConversationRunner`
的注入顺序）在[上下文交接](../concepts/context-handoff.md)详述；轮次级编排（池租约、
事件泵、终态策略）见[对话轮次工作流](conversation-turn.md)。
