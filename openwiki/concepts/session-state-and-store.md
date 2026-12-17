---
type: concept
title: 会话状态、存储与 Home 打包
description: 解释 agent_harness 跨基座会话恢复的持久化基础设施——SessionState 冻结数据类（指纹 + context/task_context + opaque payload）、SessionStore 协议与 InMemory/FileSystem/Null 三档默认（原子写、key hash、AGENT_HARNESS_SESSIONS 根目录）、session_home 打包与 zip-slip 防线，以及 SessionManager 的快/慢恢复路径。
tags: [session-state, session-store, session-home, persistence, resume, portable-payload]
---

# 会话状态、存储与 Home 打包

「续接一个会话」的身份信息原本散落在多处：平台侧的 `_reusable_thread_id`
比对、容器里的 `session.json`、以及各 SDK 自己 home 目录下的持久化文件。每接
一个新基座都要重新理解一遍 codex 的归档语义与 dsh 的 resume 流程。本页覆盖
把它收拢成一套**零 SDK、零 Django、只依赖 stdlib** 的会话恢复基础设施的三个
模块，以及它们的编排者：

- `src/agent_harness/session_state.py`——`SessionState` 冻结数据类与
  `SessionEvent` 可观测事件；
- `src/agent_harness/session_store.py`——`SessionStore` 协议与三档默认实现；
- `src/agent_harness/session_home.py`——基座 home 的检测与打包工具（适配器
  专用）；
- `src/agent_harness/session.py`——`SessionManager`，快/慢恢复路径与
  checkpoint 的包内编排。

恢复工作流的完整时序见[会话恢复工作流](../workflows/session-resume.md)；
`context` / `task_context` 承载的上下文交接语义见[上下文交接](context-handoff.md)；
`resume` / `portable_export` 等能力声明见[能力模型](capability-model.md)；
整体编排位置见[会话编排架构](../architecture/conversation-orchestration.md)。

## SessionState：一份可序列化的会话身份

`SessionState` 是 `@dataclass(frozen=True)`：业务/系统侧只看通用字段加一段
opaque payload，各家 SDK 的文件布局差异由适配器的 `export_session` /
`import_session` 消化，系统永远不可见。

- **身份/指纹字段**：`backend`、`session_id`（codex 的 thread_id、dsh 的
  session_id 都归一到这里）、`model`、`cwd`、`skills`、`sandbox`。这些指纹
  字段是「能不能续接」的判据，语义与平台 `_reusable_thread_id` 一致，但下沉
  到包内。
- **时间戳**：`created_at` / `last_active_at`，checkpoint 写盘时更新
  （首次落盘保留旧 `created_at`）。
- **业务上下文**：`context`（业务上下文摘要字符串）与 `task_context`
  （结构化任务上下文的 dict 形态）。原生上下文无法续接（换基座 / 换模型 /
  home 丢失）时，`SessionManager.resume_detailed()` 原样带回，调用方可把它
  注入首轮提示词实现「跨基座 / 上下文丢失后继续」。包内只持久化与搬运，不
  解释内容。
- **opaque payload**：`payload: bytes`，默认空。只有产出它的适配器认识其内
  容，系统侧只搬运、不解析。它是二进制（zip）；base64 只在 json 落盘时做
  （`to_dict()` 的 `payload_b64` 键）。

序列化契约（`to_dict` / `from_dict`）向后兼容：`from_dict` 对缺失字段一律
回落默认值，空 dict 或 `None` 返回 `None`；base64 解码失败（坏 payload）时
静默回落空 bytes，不让一条坏数据毁掉整个会话状态的读取。

`SessionEvent` 是配套的恢复路径可观测事件（kind ∈ `new` / `resumed` /
`fallback` / `state_missing` / `created`），走独立的事件回调，不混进流式
`StreamChunk` 通道。

## SessionStore：三档默认实现

`SessionStore` 是一个 Protocol，只定义 `load(key)` / `save(key, state)` /
`delete(key)` 三个异步方法——系统可实现自己的 MySQL / Redis / S3 版本。包内
提供三档默认实现（`src/agent_harness/session_store.py`）：

| 实现 | 用途 | 行为 |
|---|---|---|
| `InMemorySessionStore` | 测试 / 离线 POC | 进程内 dict，进程退出即丢；save/delete 带 per-key `asyncio.Lock` |
| `FileSystemSessionStore` | **推荐默认** | json + 可选 payload.bin 落目录，零第三方依赖 |
| `NullSessionStore` | 一次性任务 / 老链路行为保持 | load 恒 `None`，save/delete no-op |

`SessionManager(store=None)` 时调用 `create_default_session_store()`，它返回
`FileSystemSessionStore`；根路径在模块导入时读取环境变量
`AGENT_HARNESS_SESSIONS`，默认 `~/.agent-harness/sessions`（也可用构造参数
或 `SessionManager(root=...)` 覆盖）。

### FileSystemSessionStore 的落盘细节

- **key hash 化**：任意 key（可能是 `user:xxx` / 邮箱 / 路径）经 `_safe_key`
  取 sha256 前 24 位十六进制作为文件名。明文 key 不进文件名——既避免泄漏用户
  标识，也杜绝 `../` 之类的路径穿越（碰撞概率在 96 bit 下可忽略）。落盘形态
  为 `<root>/<hash>.json` 加可选 `<root>/<hash>.payload.bin`
  （`tests/test_session_store.py::test_key_is_opaque` 验证）。
- **原子写**：`_atomic_write` 用同目录临时文件 + `fsync` + `os.replace`，
  并发或崩溃下不会读到半截 json；失败时清理临时文件再抛。
- **payload 分文件存**：`save` 时从 json 里摘掉 `payload_b64`（省约 1/3 体
  积），payload 单独写入 `.payload.bin`；`load` 因此**无条件**检查
  `.payload.bin` 是否存在并覆盖（不能用 `if state.payload` 判空，因为本
  store 从 json 还原的 payload 恒空）。
- **状态回退清理**：状态从 portable 退回就地引用（payload 为空）时，
  `save` 会删除旧的 `.payload.bin`，防止跨机迁移包残留
  （`test_payload_cleared_when_back_to_local` 验证）。
- **容错**：文件不存在 / json 损坏均记 warning 并返回 `None`（当作无状态），
  不把 IO 异常抛给会话恢复链路。
- **并发**：save/delete 在 per-key `asyncio.Lock` 下执行，并发写为
  last-write-wins（`test_concurrent_save_last_write_wins`）。

## session_home：适配器专用的检测与打包

各基座的 home 布局（codex 的 `CODEX_HOME/sessions/**/*.jsonl` +
`archived_sessions/`，dsh 的 `DSH_HOME` 下的 session 元数据）是各家 SDK 私有
细节，**只有适配器该知道**。`src/agent_harness/session_home.py` 把它们收敛成
三个函数，业务/系统侧永远看不到路径与文件格式：

- `home_has_session(home, session_id, subdirs)`：判断 home 下是否已有该会话
  的持久化记录。先按「文件名包含 session_id」匹配；文件名没命中时回落「内容
  首行命中」的轻量扫描（只读每个 jsonl 的前 64KB），避免 SDK 改名后误判丢失。
  空 session_id 直接返回 `False`。
- `pack_home(home, subdirs)`：把指定子目录打成 zip bytes。只打会话相关子目
  录，不打 `config.toml` / `installation_id` / skills——这些在新环境会重建或
  由配置下发，避免把凭据与机器绑定信息跨机搬运
  （`test_non_portable_export_skips_config` 验证 config 不入包）。
- `unpack_home(payload, home)`：解包 zip 到 home 并返回文件数。**zip-slip
  防线**：逐条校验 zip member——先归一化反斜杠，拒绝绝对路径（`/` 开头）与
  `..` 分量，命中即抛 `ValueError`；与 executor_server 的 `_safe_member` 同款
  防线（`test_unpack_rejects_zip_slip` 验证越界文件不会被写出）。

适配器侧的接线方式：codex（`src/agent_harness/codex/service.py`）与 dsh
（`src/agent_harness/backends/dsh.py`）都实现三个可选方法——
`session_home_exists()` 调 `home_has_session`，`export_session(session_id,
portable=True)` 调 `pack_home`（非 portable 直接返回空 bytes），
`import_session(state)` 调 `unpack_home` 把 payload 解回各自的 home。两者的
子目录白名单不同：codex 打 `sessions` + `archived_sessions`，dsh 打
`sessions` / `session` / `sessions_store` / `profiles` / `patches`。

## SessionManager：快/慢恢复路径

`SessionManager`（`src/agent_harness/session.py`）是包内编排：给一个 key、
一份入口配置和回调，不接触任何基座的文件布局。快慢路径、指纹校验、home 丢失
检测、事件发射全部在这里完成。所有基座交互都是 duck typing
（`getattr` + 能力声明），第三方适配器不实现可选方法时按能力声明降级，不会
AttributeError。

resume 判定顺序（`resume_detailed()`）：

1. `store.load(key)` 无状态、能力声明 `resume=False`、或 `session_id` 为空
   → 新会话（`no_state` / `resume_unsupported`）。
2. 指纹校验：backend 不同直接判不符；`capabilities.resume_requires` 列出的
   字段逐一比对，不符 = 新会话。注意 `skills` 的空元组是**有意义的值**
   （「本轮不选任何技能」），不参与「空值跳过比对」的豁免，否则取消全部技能
   后仍会命中旧会话；其余字段空值不参与比对（与平台存量兼容一致）。
3. 适配器可选实现 `session_home_exists`（未实现按「在」处理，fail-open，避免
   第三方基座因没实现可选方法被误判丢失；调用抛异常按丢失处理）。
4. home 在 → **快路径**：`runtime.session(thread_id=...)` 就地引用 home、零
   搬运恢复，发 `resumed` 事件。
5. home 不在但 payload 非空且 `portable_export=True` → **慢路径**：调
   `runtime.import_session(state)` 解包后恢复；import 失败或未实现 → 发
   `fallback` 事件并降级新会话（reason 保留异常信息）。
6. home 不在且 payload 空 → 发 `state_missing` 事件 + 新会话，**不静默
   降级**（调用方能从事件与 `ResumeResult.reason` 区分）。

`resume()` 是简版入口只返回 chat；`resume_detailed()` 返回
`ResumeResult`（`resumed` 标志、`reason`、上次 backend/session_id、以及
`context` / `task_context`），续接与新建都会原样带回上次 checkpoint 保存的
上下文摘要。返回的 chat 已 `__aenter__`，**由调用方负责退出**。

```mermaid
flowchart TD
    LOAD["store.load(key)"] --> CHECK{"有状态、能力 resume=True、指纹一致？"}
    CHECK -- "否" --> FRESH1["新会话，发 new 事件"]
    CHECK -- "是" --> EXISTS{"session_home_exists 判定 home 在？"}
    EXISTS -- "在（或未实现，fail-open）" --> FAST["快路径：session(thread_id=...) 零搬运，发 resumed"]
    EXISTS -- "不在" --> HASPAY{"payload 非空且 portable_export？"}
    HASPAY -- "是" --> IMPORT["慢路径：import_session 解包（zip-slip 校验）"]
    IMPORT --> IMP_OK{"import 成功？"}
    IMP_OK -- "是" --> FAST2["恢复旧会话，发 resumed"]
    IMP_OK -- "否" --> FRESH2["发 fallback 事件，降级新会话"]
    HASPAY -- "否" --> FRESH3["发 state_missing 事件，新会话（不静默降级）"]
```

图：`SessionManager.resume_detailed` 的判定顺序与快/慢路径分支。

checkpoint 侧（`checkpoint()`）：

- 从 chat 的 `thread_id` / `_model` / `_cwd` / `_permission_mode` 取指纹，
  缺失时回退到 resume 时记录的 `_LiveContext`。技能记录**调用方传入的原始
  值**而非适配器归一化后的 `chat._skill_roots`（如 dsh 会 resolve / 取父目
  录），否则下一轮指纹比对不一致，同一会话每轮都被误判成换技能而新建。
- `portable=True` 且 runtime 实现了 `export_session` 时，调
  `export_session(session_id, portable=True)` 取 payload；导出失败只记
  warning 并退回就地引用（payload 保持空）。默认 `portable=False` 时 payload
  为空 bytes——**payload 默认为空**是核心契约：状态就地引用各家 home（快路
  径，零搬运），只有显式 portable 才为跨机迁移打包（慢路径）。
- `context` / `task_context` 传 `None` 时保留旧值不覆盖清空；空
  `TaskContext` 经 `is_empty()` 判定后存成空 dict（详细规则见
  [上下文交接](context-handoff.md)）。
- 首次落盘（store 中原本无状态）发 `created` 事件，之后重复 checkpoint 不再
  发。

## 生命周期

- `touch(key)`：只更新 `_LiveContext.last_seen` 供系统 idle 计时；实际时间戳
  在 checkpoint 写盘时才更新。
- `detach(key)`：丢弃 `_LiveContext`、保留 runtime（短期离开的快恢复）。
- `close_all()`（也是 `__aexit__`）：清空 `_LiveContext`；若 manager 自建了
  `TaskAgentScope`（未注入 scope 时）则一并关闭 runtime。

## 安全约束小结

- payload 默认空，快路径零搬运；仅 `checkpoint(portable=True)` 且能力声明
  `portable_export=True` 才打包 home。
- `pack_home` 只打会话子目录，凭据与机器绑定配置（config.toml 等）不跨机搬。
- `unpack_home` 必须逐条校验 zip member（绝对路径 / `..` 分量抛
  `ValueError`），防 zip-slip。
- `FileSystemSessionStore` 文件名是 key 的 sha256 hash，不落明文 key，杜绝信
  息泄漏与路径穿越；写盘一律走原子写（临时文件 + `os.replace`）。
- 坏 payload / 坏 json 一律降级（空 payload / `None`），不让单条坏数据破坏整
  体会话读取；会话事件回调抛异常不影响恢复主流程。

## 相关测试

- `tests/test_session_state.py`：默认值、frozen 语义、json roundtrip、缺字
  段回落、坏 payload 不破坏加载。
- `tests/test_session_store.py`：三档 store 行为、key hash 化（无明文）、
  payload 回退清理、并发写、坏 json 返回 `None`、默认 store 为文件系统实现。
- `tests/test_session_home.py`：文件名 / 内容两种命中、打包解包 roundtrip、
  zip-slip 拒绝、config 不入包。
- `tests/test_session_manager.py`：resume 快慢路径、指纹不符、能力不支持、
  事件发射与 checkpoint 写盘的编排级验证。