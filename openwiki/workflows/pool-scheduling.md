---
type: workflow
title: 工作流：池调度与租约生命周期
description: 跨系统工作流页——RuntimePool 租约从 session() 进入到释放的完整生命周期：同会话串行/异会话并行、容量 LRU 淘汰、config_fp 变化重建、崩溃判 stale、健康检查、busy 等待与取消安全、空闲回收，以及 stats() 指标口径与轮次计数守恒。
tags: [runtime-pool, session-lease, lru-eviction, config-fingerprint, crash-invalidation, idle-reclaim, pool-metrics, cancellation-safety]
sources:
  - id: openwiki-source-c0fd7a7089969408a2aaedfd
    resource: repo://src/agent_harness/backends/dsh.py
  - id: openwiki-source-5741d26d4a4fcfa18b53ed26
    resource: repo://src/agent_harness/config.py
  - id: openwiki-source-90fd63893ad1e1beda9b0fa4
    resource: repo://src/agent_harness/conversation.py
  - id: openwiki-source-43c961228ae312ef1ef715de
    resource: repo://src/agent_harness/pool.py
  - id: openwiki-source-844b0c61648534bfab5dfe60
    resource: repo://tests/test_fault_matrix.py
  - id: openwiki-source-04bd42d13652df0726ce38dc
    resource: repo://tests/test_pool.py
  - id: openwiki-source-a4705dd60ff1ea0de46fa087
    resource: repo://tests/test_v040.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
---

# 工作流：池调度与租约生命周期

`RuntimePool`（[pool.py](../../src/agent_harness/pool.py)）是 agent_harness 的多会话
并发运行时池，池化粒度是 **(owner, session key)**：每个会话一个独立
`SessionManager`（→ 独立 `TaskAgentScope` → 独立基座进程），进程级共享状态
（codex 的 `skills/extraRoots` 覆盖式开关、dsh 的启动参数）天然按会话隔离，
不同会话因此可以真正并行。

池对外只暴露一个租约入口 `session()`；进入时决定「复用 / 等待 / 重建 / 淘汰后
新建」，退出时按异常类型决定「复用 / 回收」。本页描述这条完整生命周期，以及
容量、失效、取消、回收与观测的口径。轮次编排如何使用租约见
[ConversationRunner 轮次编排](conversation-turn.md)；租约之后的基座构造与
恢复判定见 [会话状态](../concepts/session-state.md) 与
[会话恢复流程](session-resume.md)。

## 为什么是 (owner, key) 粒度

0.4.0 之前业务侧按**用户**持有一把 `SessionManager` + 一把 `asyncio.Lock`，
同一用户开多个会话窗口也会被排成一条队。直接换成会话锁也不行——同一 runtime
里有进程级共享状态：codex 的 `skills/extraRoots/set` 作用在整个 app-server
进程上（覆盖式），不同技能集的会话共用 runtime 会互相顶掉；dsh 的
`customSkillDirs`/权限档位虽是子进程启动参数（进槽位 key），但技能根不同的
会话共享 runtime 收益有限。因此下沉到每会话一个 `SessionManager`。

已知边界：池隔离的是**进程级**状态；`CODEX_HOME` / `DSH_HOME` 仍是卷/环境级
共享目录。dsh 侧多运行时并发启动共享 `DSH_HOME` 的竞态已在 `backends.dsh`
用「按 home 的进程级启动锁」收敛（见 [backends/dsh.py](../../src/agent_harness/backends/dsh.py)）。

## 核心语义

| 语义 | 机制 |
| --- | --- |
| 同一会话串行 | `_Entry.busy` 占用期间，后来的同 key 请求在 `asyncio.Condition` 上等待 |
| 不同会话并行 | 不同 key（即使同 owner）互不阻塞 |
| 容量 | `max_per_owner`（同 owner 上限）/ `max_entries`（全局上限），`0` = 不限；满了先淘汰**空闲**槽位（LRU 按 `last_active`），腾不出名额就等待 |
| 空闲回收 | `release_idle()` 关闭 `idle_timeout` 未活动的空闲槽位（默认 1800s，`<=0` 禁用） |
| 配置变更重建 | 同 key 的 `config_fp` 变化 → 关闭旧 manager 并重建，`lease.rebuilt=True` |
| 异常重建 | `invalidate()` 显式失效，或 lease 体内抛基座崩溃类异常 → 标 stale，释放时回收，下次请求重建 |
| 健康检查 | 可选同步 `health_check(manager) -> bool`，复用空闲槽位前校验，False/抛异常按失效处理 |

构造校验：`manager_factory` 不可调用抛 `TypeError`；`max_per_owner` /
`max_entries` 为负抛 `ValueError`
（守护：`test_constructor_validation`）。

## 租约生命周期总览

```mermaid
stateDiagram-v2
    state "空闲（已入池）" as IDLE
    state "busy（租约持有中）" as BUSY
    [*] --> ACQUIRE: session() 进入 _acquire
    ACQUIRE --> IDLE: 无条目且容量足够 → 工厂新建（冷启动）
    ACQUIRE --> BUSY: 复用 / 重建 / 淘汰后新建，置 busy=True
    IDLE --> BUSY: 同 key 再次进入（config_fp 相同则直接复用）
    IDLE --> ACQUIRE: stale 或不健康 → 出表并关闭，retry 重建
    IDLE --> [*]: release_idle 超时回收
    BUSY --> IDLE: 正常释放 → busy=False，刷新 last_active
    BUSY --> [*]: 崩溃释放（lease.rebuilt 时重建）或 invalidate 标 stale 后回收
```

租约状态机的两条主路径：进入时的 acquire 分支决策，退出时按异常类型分流。

## 获取路径：`_acquire()` 的五个分支

`session(owner, key, config_fp="", timeout=None)` 内部调 `_acquire()`，在按事件
循环惰性取得的 `asyncio.Condition`（`_cond()` 按 `id(loop)` 缓存，避免跨 loop
复用绑定报错）保护下检查池状态，循环重试直到拿到租约或超时：

1. **池已关闭**（`close_all()` 之后）→ 抛 `HarnessError`；
2. **同 key 条目 busy** → `await self._wait(cond, deadline)` 排队等待；`timeout`
   超时（`<=0`/`None` = 不限）抛 `HarnessTimeoutError` 并计入
   `acquire_timeouts`；等待期间 `_waiters` 计数（`stats().waiting`）；
3. **同 key 条目 stale 或不健康** → `_note_rebuild_reason("stale"/"unhealthy")`，
   条目**先出表**再置 busy（防止其他等待者拿到同一个坏 manager），关闭其
   manager 后 `retry` 回到循环重建；
4. **同 key 条目健康且 `config_fp` 变化** → 走重建分支（见下节）；`config_fp`
   为空串表示「不参与判定」，直接沿用已有实例；
5. **无条目** → `_pick_victims_locked()` 挑淘汰对象：
   - 容量足够：工厂新建（`_build_manager()` 计 `factory_calls`/`factory_failures`
     与工厂耗时），入池计 `created`；
   - 有可淘汰的**空闲**槽位：出表、置 busy、关闭后 `retry` 新建，计
     `evictions`；淘汰候选按 `last_active` 升序（LRU），先满足同 owner 配额再
     补全局配额；候选中排除目标 key 本身；
   - **腾不出名额：`victims is None` → 等待**。这是核心不变量之一——**绝不抽掉
     正在跑的会话腾容量**（守护：`test_max_per_owner_waits_when_all_busy`：
     `max_per_owner=1` 且 s1 在跑时，s2 必须等 s1 结束才进入）。

淘汰候选的挑选与 busy 保护由 `test_max_per_owner_evicts_idle_lru`、
`test_max_entries_global`、`test_idle_release_skips_busy` 覆盖；淘汰路径的慢
关闭不持锁（先出表再在锁外 `_safe_close_all`），守护
`test_eviction_uses_slow_close_without_deadlock`。

工厂失败不泄漏容量：淘汰出的旧槽位已关闭、新条目未入池，池计数归零且下一轮
请求恢复正常（`test_factory_failure_does_not_leak_capacity`）。

### 获取阶段整体流程图

```mermaid
flowchart TD
    A["session(owner, key, config_fp, timeout)"] --> B{"池已关闭？"}
    B -- 是 --> E1["抛 HarnessError"]
    B -- 否 --> C{"同 key 条目存在？"}
    C -- 是 --> D{"busy？"}
    D -- 是 --> W["在 Condition 上等待（可带 timeout）"]
    W --> B
    D -- 否 --> F{"stale 或不健康？"}
    F -- 是 --> G["出表 + 关旧 manager + 记 rebuild_reason"] --> R["retry 重建"] --> B
    F -- 否 --> H{"config_fp 非空且变化？"}
    H -- 是 --> I["重建分支：锁外关旧建新，再装回"]
    H -- 否 --> J["复用：busy=True，刷新 last_active"] --> OK["返回 SessionLease（rebuilt=False）"]
    C -- 否 --> K{"容量够 / 有空闲 LRU 可淘汰？"}
    K -- 否 --> W2["等待空闲槽位（绝不抽掉在跑的会话）"] --> B
    K -- 是 --> L["出表淘汰（计 evictions）→ retry"] --> B
    K -- 名额足够 --> M["工厂新建（计 created/factory_calls）"] --> OK
    I --> N{"重建期间失败或取消？"}
    N -- 是 --> O["摘除槽位 + 复位 busy + 唤醒等待者 + 关闭新 manager"] --> E2["原样抛出异常"]
    N -- 否 --> P["装回新 manager，计 rebuilds/config_changed"] --> Q["返回 SessionLease（rebuilt=True）"]
```

获取分支全景：五个决策点与两条重试回边。

## config_fp 变化：关闭旧基座再重建

`config_fp` 的口径是 `config_fingerprint(config)` 的 16 位十六进制摘要
（非 dict 返回空串 = 不参与判定），完整字段清单与算法见
[配置体系](../concepts/configuration.md)。
`ConversationRunner.stream()` 里 `fp = config_fp or config_fingerprint(config or
{})`——调用方显式传入优先（见 [conversation.py](../../src/agent_harness/conversation.py)）。

重建分支的执行顺序值得注意（源码注释明确标注为取消安全设计）：

1. 条目**留在池里**但置 `busy=True`（等待者继续等，不会拿到旧 manager）；
2. **锁外** `_safe_close_all([old_manager])` 关闭旧基座（慢关闭不阻塞其他调度）；
3. 工厂新建 manager；
4. 重新拿锁装回：`entry.manager = new_manager`、更新 `config_fp` 与
   `last_active`；若期间池被 `close_all()`（槽位已被摘除），新 manager 不在池
   里，必须自己关掉防泄漏并抛 `HarnessError`；
5. 计 `rebuilds` 与 `rebuild_reasons["config_changed"]`，返回
   `lease.rebuilt=True`。

磁盘上的 `SessionState` 与原生上下文在重建中**保留**——下次 `resume` 走快路径
（`SessionManager.resume_detailed` 的指纹快/慢路径逻辑见
[session.py](../../src/agent_harness/session.py)）。守护测试：
`test_config_fp_change_rebuilds_and_closes_old`（同 fp 复用同一 manager、异 fp
重建并关闭旧的、空 fp 沿用实例）。

注意与任务级 `TaskAgentScope` 的分工：scope 内部的 `get(backend, config=...)`
也维护 `_config_fps` 并在显式 config 变化时重建 agent 实例，但那是**单任务内**
的基座缓存；池级重建发生在租约获取层，两者口径一致（都要求双方 fp 非空且
不同才重建）。

## 崩溃判 stale 与 `_CRASH_HINTS` 的保守名单

`session()` 的 `try/except BaseException` 捕获 lease 体内的异常，用
`_should_invalidate(exc)` 判定是否意味着底层基座已不可用：

- `asyncio.CancelledError` **永远返回 False**——用户取消 / 外部任务取消不是
  基座故障，绝不能因此销毁 runtime；
- `HarnessError` 且 `kind == "not_started"` 返回 True；
- 其余按**异常类型名的小写子串**匹配 `_CRASH_HINTS`：`transportclosed`、
  `processclosed`、`brokenpipe`、`connectionreset`、`connectionclosed`、
  `unexpectedeof`、`eof`。

名单刻意保守：只认明确的传输/进程断裂名，**不误伤业务错误**——业务异常
（如 `ValueError`）释放后 runtime 原样保留、下次继续复用
（`test_exception_releases_without_destroying`）。命中崩溃特征则
`_release(lease, stale=True)`：条目出表、`stale_releases` 计数、锁外关闭，
下次请求重建基座（`test_crash_error_invalidates_runtime` 同时验证
`TransportClosedError` 与 `HarnessNotStartedError`）。

`invalidate(owner, key=None)` 提供显式失效：空闲槽位**立即**摘除并关闭；在跑的
槽位只标 `stale=True`，等其租约释放时才回收——正在跑的会话不会被强杀
（`test_invalidate_idle_and_busy`）。`ConversationRunner` 的清理路径在
`chat.__aexit__` 失败/超时时调 `pool.invalidate(owner, key)` 兜底。

## 健康检查

可选的同步 `health_check(manager) -> bool` 在**复用空闲槽位前**调用
（`_unhealthy()`）：

- 返回 False → 按失效处理（出表、关闭、记 `unhealthy`、重建）；
- 抛异常 → 按不健康处理（`except Exception` 捕获并告警）；
- 传入协程 → 不 await，关闭协程对象并告警「health_check 必须是同步函数」，
  本次按健康放行（同步语义由调用方保证）。

守护：`test_health_check` 验证返回 False 与抛异常都触发重建换 manager。

## busy 等待、取消与「槽位不泄漏」

取消安全是本页最重的不变量：**任何路径都不允许槽位停在 `busy=True` 却无人
负责**。三层机制配合：

1. **重建期间取消不泄漏 busy 槽位**。重建分支的 `except BaseException` 兜底：
   关旧 runtime 时被 cancel（`await close` 是取消的常见落点）、或工厂抛错，都
   必须「摘除槽位（下次请求重建）+ 复位 `entry.busy=False` + `notify_all()`
   唤醒等待者 + 关闭已建的新 manager」，否则等待者永远醒不来、该会话永久卡死
   （idle 回收也跳过 busy 槽位）。守护：
   `test_cancel_during_rebuild_does_not_leak_busy_slot`——用阻塞式
   `close_all()` 模拟重建期取消，断言取消后 `busy == 0`、`entries == 0`，且
   下一次请求能立即重建；
   `test_rebuild_factory_failure_cleans_entry` 覆盖重建期工厂失败的同类清理。
2. **排队/获取阶段的取消**。`ConversationRunner` 的 `_acquire_session()` 把
   `cm.__aenter__()` 与 `cancel_event.wait()` 放进 `asyncio.wait` 竞速：用户在
   排队阶段点停止也能立即退出；异常路径上 `_release_acquire_task()` 保证
   「enter 任务已完成（或取消前恰好返回了租约）」时也必须调 `cm.__aexit__`
   释放池槽位，否则该会话永久 busy（见
   [conversation.py](../../src/agent_harness/conversation.py)）。
3. **等待超时只影响本次**。`_wait()` 超时抛 `HarnessTimeoutError` 后槽位与后续
   请求不受影响（`test_acquire_timeout_raises_and_records_metrics`：超时后
   `acquire_timeouts` 计 1、`waiting` 归 0、holder 的 busy 槽位仍在，随后新请求
   正常复用同一 manager）。

`close_all()` 是终局路径：置 `_closed`、摘除全部条目、把它们的 `busy` 置 True
（防止释放路径误以为槽位还有效）、唤醒全部等待者，然后在锁外逐个关闭；之后
的 `session()` 一律抛 `HarnessError`，但仍在跑的租约释放路径不会崩
（`test_close_all_and_closed_pool`）。

## 空闲回收与 touch

`release_idle()` 遍历条目，**跳过 busy**（正在跑的绝不能关），出表
`last_active` 早于 `idle_timeout` 的槽位、锁外关闭，计 `idle_releases`，返回
被回收的 `(owner, key)` 列表；`idle_timeout <= 0` 直接禁用返回空。
`touch(owner, key=None)` 刷新活跃时间推迟回收（`test_touch_delays_idle_release_and_stats`）。
`ConversationRunner` 默认 `sweep_idle=True`：每轮开始前顺带调一次
`release_idle()`，失败只告警不影响本轮。

回收只关 runtime，**会话状态/原生上下文保留在磁盘**——被淘汰或回收的会话下次
请求会重新 `resume`，不丢上下文。

## 释放路径：复用还是回收

`_release(lease, stale=False)` 在锁内做三选一：

- **条目已不在池里或 manager 已被换掉**（期间被 `close_all()`/重建替换）→
  直接返回，已不归池管；
- **`stale=True` 或 `entry.stale`**（lease 体崩溃 / invalidate 标记）→ 出表、
  计 `stale_releases`、锁外关闭 victim manager；
- **正常** → `busy=False`、刷新 `last_active`、`notify_all()` 唤醒同 key 的
  排队者——槽位保留供复用（同 manager，见
  `test_same_session_serial_different_sessions_parallel` 的同会话复用断言）。

## stats() 指标口径

`stats(include_owners=True)` 返回快照（`include_owners=False` 供健康接口等
非授权上下文，不带 owner 明细）。字段以 pool.py 当前源码为准：

**顶层**：`entries`（当前条目数）、`busy`（占用中）、`idle`（entries - busy）、
`waiting`（正在 `_wait()` 的等待者数）、`closed`、`max_entries`、
`max_per_owner`、`metrics`，以及 `include_owners=True` 时的 `owners`
（owner → 条目数映射）。

**metrics 累计计数器**（`_counters`）：

| 字段 | 口径 |
| --- | --- |
| `attempts` | `_acquire()` 被调次数（含最终超时的） |
| `acquires` | 成功租约数 |
| `acquire_timeouts` | 等待超时次数 |
| `rebuilds` | config_fp 变化重建次数 |
| `evictions` | LRU 淘汰次数 |
| `idle_releases` | 空闲回收次数 |
| `unhealthy` | 健康检查判失效次数 |
| `stale_releases` | 释放时回收（崩溃/invalidate）次数 |
| `created` | 新建 manager 入池次数 |
| `factory_calls` | 工厂被调次数（含失败） |
| `factory_failures` | 工厂抛错次数 |

**metrics 派生值**：`avg_acquire_wait_ms` / `max_acquire_wait_ms`（含排队等待
的平均/最大耗时，分母是 `acquires`）、`avg_factory_ms` / `max_factory_ms`
（SessionManager 创建耗时，冷启动参考）、`rebuild_reasons`
（`{"stale"/"unhealthy"/"config_changed": n}` 计数）。

轮次层面的计数守恒在 Runner 层：`ConversationRunner.stats()` 汇总
`metrics`（含 `turns_started/completed/failed/cancelled/interrupted`）、
`pool`（即本页 `stats(include_owners=False)`）与 `journal`，并满足
`turns_started == turns_completed + turns_failed + turns_cancelled +
turns_interrupted + turns_running`（`turns_running = len(_active)`）。
池指标与轮次指标的分层见 [ConversationRunner 轮次编排](conversation-turn.md)。

## 聚焦测试对照

| 测试（tests/test_pool.py） | 守护的不变量 |
| --- | --- |
| `test_same_session_serial_different_sessions_parallel` | 同会话串行 + 异会话并行 + 同 manager 复用 |
| `test_max_per_owner_waits_when_all_busy` | 绝不抽掉正在跑的会话腾容量 |
| `test_config_fp_change_rebuilds_and_closes_old` | 空 fp 不判定、异 fp 重建关旧 |
| `test_cancel_during_rebuild_does_not_leak_busy_slot` | 重建期取消不泄漏 busy 槽位 |
| `test_crash_error_invalidates_runtime` / `test_exception_releases_without_destroying` | 崩溃回收 vs 业务错误保留 |
| `test_health_check` | 同步健康检查 False/抛异常触发重建 |
| `test_idle_release_skips_busy` / `test_release_idle_empty_and_disabled` | 空闲回收跳过 busy、可禁用 |
| `test_close_all_and_closed_pool` | 关闭后池拒绝新租约且释放路径不崩 |
| `test_factory_failure_does_not_leak_capacity` / `test_rebuild_factory_failure_cleans_entry` | 工厂失败不泄漏容量/槽位 |
| `test_acquire_timeout_raises_and_records_metrics` | 超时等待只影响本次请求 |
| `test_pool_metrics_track_rebuild_and_evictions` | stats() 各计数器口径 |

指纹公式本身的守护（16 位摘要、effort 敏感、非 dict 返回空串）在
[tests/test_v040.py](../../tests/test_v040.py) 的 `TestConfigFingerprint`。

单元级之外，[tests/test_fault_matrix.py](../../tests/test_fault_matrix.py) 的
「运行时」故障组用慢关闭 manager 制造真实竞态窗口做端到端回归：
`test_idle_release_racing_with_new_request`（空闲回收与新请求并发不破坏池）、
`test_acquire_timeout_when_pool_saturated`（容量满时等待超时且之后可恢复）、
`test_cancel_during_rebuild_does_not_leak_slot`（重建期取消后槽位不残留 busy、
下次请求可重建）——与 test_pool.py 的对应单元用例互为补充。

## 相关页面

- [ConversationRunner 轮次编排](conversation-turn.md)：租约在轮次生命周期中的
  使用位置、排队阶段取消、Runner 层指标汇总。
- [配置体系](../concepts/configuration.md)：接入点 dict 约定键、
  `config_fingerprint` 字段集与算法、池与任务级 Scope 两个消费点。
- [会话状态](../concepts/session-state.md)：被淘汰/回收会话的磁盘状态与
  resume 快路径。
