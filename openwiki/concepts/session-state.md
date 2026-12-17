---
type: concept
title: 会话状态抽象：SessionState、SessionStore 与 home 交接
description: 解释 agent_harness 中跨基座会话身份的统一抽象——SessionState 冻结数据类、三档默认 SessionStore（内存/文件/Null）的文件落盘与安全细节、session_home 打包与 zip slip 防线，以及快路径（就地引用 home）与慢路径（portable payload 跨机迁移）的区别。
tags: [session-state, session-store, persistence, portable-payload, resume]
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
  - id: openwiki-source-7c0a71fb8199967e13f16f71
    resource: repo://tests/test_session_home.py
  - id: openwiki-source-ca6e3dc6cbe3cb4ae1e553aa
    resource: repo://tests/test_session_state.py
  - id: openwiki-source-859e92497f5aca89da9cc850
    resource: repo://tests/test_session_store.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
---

# 会话状态抽象：SessionState、SessionStore 与 home 交接

「续接一个会话」的身份信息原本散落在多处：平台侧的 thread id 比对、容器里的
`session.json`、以及各 SDK 自己 home 目录下的持久化文件。每接一个新基座都要重
新理解一遍 codex 的归档语义与 dsh 的 resume 流程。
`src/agent_harness/session_state.py` 把这层身份收成一个冻结数据类
`SessionState`，配合 `src/agent_harness/session_store.py` 的存储抽象和
`src/agent_harness/session_home.py` 的 home 打包工具，形成一套**零 SDK、零
Django、只依赖 stdlib** 的会话恢复基础设施（编排逻辑在
`src/agent_harness/session.py` 的 `SessionManager`）。

恢复工作流的完整时序见[会话恢复工作流](../workflows/session-resume.md)；存储
<!-- openwiki: broken internal link [configuration.md] file "configuration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
根目录等环境变量约定见[配置](configuration.md)；`context` / `task_context`
字段承载的上下文交接语义见[上下文交接](context-handoff.md)；整体编排位置见
<!-- openwiki: broken internal link [../architecture/conversation-orchestration.md] file "../architecture/conversation-orchestration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
[会话编排架构](../architecture/conversation-orchestration.md)。

## SessionState：一份可序列化的会话身份

`SessionState` 是 `@dataclass(frozen=True)`，业务/系统侧只看通用字段加一段
opaque payload：

- **身份字段**：`backend`、`session_id`（codex 的 thread_id、dsh 的
  session_id 都归一到这里）、`model`、`cwd`、`skills`、`sandbox`。这些指纹
  字段是「能不能续接」的判据，比对规则与平台 `_reusable_thread_id` 一致，
  但下沉到包内。
- **时间戳**：`created_at` / `last_active_at`，checkpoint 写盘时更新。
- **业务上下文**：`context`（业务上下文摘要字符串）与 `task_context`
  （结构化任务上下文的 dict 形态）。原生上下文无法续接（换基座 / 换模型 /
  home 丢失）时，`SessionManager.resume_detailed()` 原样带回，调用方可把它
  注入首轮提示词实现「上下文丢失后继续」。包内只持久化与搬运，不解释内容。
- **opaque payload**：`payload: bytes`，默认空。只有产出它的适配器认识其内容，
  系统侧只搬运、不解析。它是 zip 二进制；base64 只在 json 落盘时做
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
`FileSystemSessionStore`；根路径来自环境变量 `AGENT_HARNESS_SESSIONS`，默认
`~/.agent-harness/sessions`（模块导入时读取，也可用构造参数或
`SessionManager(root=...)` 覆盖）。

### FileSystemSessionStore 的落盘细节

- **key hash 化**：任意 key（可能是 `user:xxx` / 邮箱 / 路径）经 `_safe_key`
  取 sha256 前 24 位十六进制作为文件名。明文 key 不进文件名——既避免泄漏用户
  标识，也杜绝 `../` 之类的路径穿越。落盘形态为
  `<root>/<hash>.json` 加可选 `<root>/<hash>.payload.bin`
  （`tests/test_session_store.py::test_key_is_opaque` 验证）。
- **原子写**：`_atomic_write` 用同目录临时文件 + `fsync` + `os.replace`，
  并发或崩溃下不会读到半截 json；失败时清理临时文件。
- **payload 分文件存**：`save` 时从 json 里摘掉 `payload_b64`（省约 1/3 体
  积），payload 单独写入 `.payload.bin`；`load` 因此**无条件**检查
  `.payload.bin` 是否存在并覆盖（不能用 `if state.payload` 判空，因为本
  store 从 json 还原的 payload 恒空）。
- **状态回退清理**：状态从 portable 退回就地引用（payload 为空）时，
  `save` 会删除旧的 `.payload.bin`，防止跨机迁移包残留。
- **容错**：文件不存在 / json 损坏均记 warning 并返回 `None`（当作无状态），
  不把 IO 异常抛给会话恢复链路。
- **并发**：save/delete 在 per-key `asyncio.Lock` 下执行，并发写为
  last-write-wins（`test_concurrent_save_last_write_wins`）。

## session_home：适配器专用的打包与检测

各基座的 home 布局（codex 的 `CODEX_HOME/sessions/**/*.jsonl` +
`archived_sessions/`，dsh 的 `DSH_HOME` 下的 session 元数据）是各家 SDK 私有
细节，**只有适配器该知道**。`src/agent_harness/session_home.py` 把它们收敛成
三个函数，业务/系统侧永远看不到路径与文件格式：

- `home_has_session(home, session_id, subdirs)`：判断 home 下是否已有该会话
  的持久化记录。先按「文件名包含 session_id」匹配；文件名没命中时回落「内容
  首行命中」的轻量扫描（只读每个 jsonl 的前 64KB），避免 SDK 改名后误判丢
  失。空 session_id 直接返回 `False`。
- `pack_home(home, subdirs)`：把指定子目录打成 zip bytes。只打会话相关子目
  录，不打 `config.toml` / `installation_id` / skills——这些在新环境会重建或
  由配置下发，避免把凭据与机器绑定信息跨机搬运
  （`test_non_portable_export_skips_config` 验证 config 不入包）。
- `unpack_home(payload, home)`：解包 zip 到 home 并返回文件数。**zip slip
  防线**：逐条校验 zip member——先归一化反斜杠，拒绝绝对路径（`/` 开头）与
  `..` 分量，命中即抛 `ValueError`；与 executor_server 的 `_safe_member` 同款
  防线（`test_unpack_rejects_zip_slip` 验证越界文件不会被写出）。

适配器侧的接线方式（以 codex 为例，`src/agent_harness/codex/service.py`）：
`session_home_exists()` 调 `home_has_session`，`export_session(session_id,
portable=True)` 调 `pack_home`（非 portable 直接返回空 bytes），
`import_session(state)` 调 `unpack_home` 把 payload 解回 home。

## 快路径与慢路径

核心契约：**payload 默认为空**——状态「就地引用」各家的 home（快路径，零搬
运）；只有 checkpoint 显式传 `portable=True` 且能力声明
`capabilities.portable_export=True` 时才打包 home 进 payload（慢路径，跨机
迁移）。`HarnessCapabilities` 中 `resume` / `portable_export` 默认全
`False`，第三方基座不声明即不支持恢复。

```mermaid
flowchart TD
    subgraph ST["SessionState（冻结数据类）"]
        F1["身份指纹 backend / session_id / model / cwd / skills / sandbox"]
        F2["context 摘要 + task_context 结构化任务上下文"]
        F3["payload: bytes（zip，默认空）"]
    end
    STORE["SessionStore.save(key, state)"] --> JSON["hash.json：to_dict() 摘掉 payload_b64"]
    STORE --> BIN["hash.payload.bin：payload 有值才写，退回空时删除"]
    JSON --> LOAD["load：json 还原 + 无条件读回 payload.bin 覆盖"]
    F3 --> LOAD
    RM["SessionManager.resume_detailed"] --> FP{"指纹校验通过且 home 存在？"}
    F1 --> FP
    FP -- "是：快路径" --> FAST["runtime.session(thread_id=...) 就地引用 home，零搬运"]
    FP -- "否：home 丢失但有 payload 且能力允许" --> SLOW["runtime.import_session(state) → unpack_home 解包，zip slip 校验"]
    FP -- "否：home 丢失且 payload 空" --> FRESH["state_missing 事件 + 新会话"]
    F2 --> RCTX["ResumeResult.context / task_context 带回调用方"]
    F3 --> CK{"checkpoint portable=True？"}
    CK -- "是" --> EXP["export_session(portable=True) → pack_home 生成 payload"]
    CK -- "否" --> EMPTY["payload 保持 b''"]
```

图：SessionState 各字段与 store 落盘、resume 快慢路径的关系。

resume 判定顺序（`SessionManager.resume_detailed`）：

1. `store.load(key)` 无状态、能力不支持恢复、或指纹不符（backend 不同、
   `capabilities.resume_requires` 列出的字段不一致）→ 新会话；注意 `skills`
   的空元组是**有意义的值**（「本轮不选任何技能」），不参与「空值跳过比对」
   的豁免，否则取消全部技能后仍会命中旧会话。
2. 适配器可选实现 `session_home_exists`（未实现按「在」处理，fail-open；调
   用抛异常按丢失处理）。home 在 → 快路径：`runtime.session(thread_id=...)`
   零搬运恢复，发 `resumed` 事件。
3. home 不在但 payload 非空且 `portable_export=True` → 慢路径：调
   `runtime.import_session(state)` 解包后恢复；import 失败或未实现 → 发
   `fallback` 事件并降级新会话（reason 保留异常信息）。
4. home 不在且 payload 空 → 发 `state_missing` 事件 + 新会话，**不静默
   降级**（调用方能从事件与 `ResumeResult.reason` 区分）。

checkpoint 侧：从 chat（或 resume 时记录的 `_LiveContext` 回退值）取指纹字
段；技能记录**调用方传入的原始值**而非适配器归一化后的形式，避免下一轮指纹
比对误判。`portable=True` 时尝试 `export_session(session_id, portable=True)`，
导出失败只记 warning 并退回就地引用（payload 保持空）。`context` /
`task_context` 传 `None` 时保留旧值，不覆盖清空。首次落盘发 `created` 事件。

## 安全约束小结

- payload 默认空，快路径零搬运；仅 `portable=True` 才打包 home。
- `pack_home` 只打会话子目录，凭据与机器绑定配置（config.toml 等）不跨机搬。
- `unpack_home` 必须逐条校验 zip member（绝对路径 / `..` 分量抛
  `ValueError`），防 zip slip。
- `FileSystemSessionStore` 文件名是 key 的 sha256 hash，不落明文 key，杜绝信
  息泄漏与路径穿越。
- 坏 payload / 坏 json 一律降级（空 payload / `None`），不让单条坏数据破坏整
  体会话读取；事件回调抛异常不影响恢复主流程。

## 相关测试

- `tests/test_session_state.py`：默认值、frozen 语义、json roundtrip、缺字
  段回落、坏 payload 不破坏加载。
- `tests/test_session_store.py`：三档 store 行为、key hash 化（无明文）、
  payload 回退清理、并发写、坏 json 返回 `None`、默认 store 为文件系统实现。
- `tests/test_session_home.py`：文件名 / 内容两种命中、打包解包 roundtrip、
  zip slip 拒绝、config 不入包。
- `tests/test_session_manager.py`：resume 快慢路径与事件发射的编排级验证。
