---
type: workflow
title: 工作流：池租约调度、重建与回收（RuntimePool）
description: RuntimePool 端到端调度流程——(owner, session key) 池化动机、租约获取（busy 等待 / 容量 LRU 淘汰 / 健康检查）、config_fp 重建、崩溃判 stale（_CRASH_HINTS）、重建期取消安全、四条回收路径与 invalidate、stats() 指标全集口径与 include_owners=False 用法。
tags: [runtime-pool, session-lease, scheduling, lifecycle, observability, concurrency]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
sources:
  - id: openwiki-source-90fd63893ad1e1beda9b0fa4
    resource: repo://src/agent_harness/conversation.py
  - id: openwiki-source-43c961228ae312ef1ef715de
    resource: repo://src/agent_harness/pool.py
  - id: openwiki-source-04bd42d13652df0726ce38dc
    resource: repo://tests/test_pool.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
---

# 工作流：池租约调度、重建与回收（RuntimePool）

本页是 [pool.py](../../src/agent_harness/pool.py) 中 `RuntimePool` 的完整调度流程：
从一次 `pool.session(...)` 租约的获取分支，到 config_fp / 崩溃 / 健康检查三条重建路径，
再到四条回收路径与可观测指标。编排层摘要见
[会话编排层](../architecture/conversation-orchestration.md)，池细节以下沉到本页为准。

## 为什么要池化到 (owner, session key)

0.4.0 之前业务侧按**用户**持有一把 `asyncio.Lock`：同一用户开多个会话窗口（各自独立
cwd / 会话 key）也排成一条队。但锁不能简单从用户级换成会话级——runtime 里有**进程级
共享状态**：

- codex：`skills/extraRoots/set` 作用在整个 app-server 进程上（覆盖式），不同技能集的
  会话共用 runtime 会互相顶掉；
- dsh：`customSkillDirs` / 权限档位虽是子进程启动参数（进槽位 key），技能根不同的会话
  仍会各自拉起槽位，共享 runtime 收益有限。

因此池化粒度下沉到 `(owner, session key)`：每个会话一个独立 `SessionManager`
（→ 独立 `TaskAgentScope` → 独立基座进程），进程级状态天然隔离，不同会话真正并行。

```mermaid
flowchart TD
  A["owner（用户）"] --> B["RuntimePool"]
  B --> S1["槽位 (owner, key-A)"]
  B --> S2["槽位 (owner, key-B)"]
  S1 --> M1["SessionManager A"]
  S2 --> M2["SessionManager B"]
  M1 --> R1["基座进程 A（独立）"]
  M2 --> R2["基座进程 B（独立）"]
```

*图：池化层级——一个 owner 下每个会话 key 一个槽位，各槽位持有独立 SessionManager 与基座进程。*

已知边界：池隔离的是**进程级**状态；`CODEX_HOME` / `DSH_HOME` 仍是卷/环境级共享目录
（codex 的线程归档按 thread_id 分文件、skills 开关按技能路径写 config，各会话技能根目录
彼此独立）。dsh 侧多个运行时并发启动共享 `DSH_HOME` 的竞态已在 `backends.dsh` 用
**按 home 的进程级启动锁**（`_home_start_lock`，模块级共享、key 带事件循环 id）收敛：
0.5.0 起池为每个会话各建一个 `DshRuntime`，实例级锁挡不住跨 runtime 的并发启动；
启动阶段串行，启动完成后各槽位真正并行（详见
[configuration](../concepts/configuration.md) 与
[dsh-backend](../integrations/dsh-backend.md)）。

## 构造参数

`RuntimePool(manager_factory, *, max_per_owner=4, max_entries=32, idle_timeout=1800.0,
close_timeout=30.0, health_check=None)`。构造时校验：`manager_factory` 必须可调用
（`(owner, key) -> SessionManager`），否则 `TypeError`；`max_per_owner` / `max_entries`
为负抛 `ValueError`，**0 表示不限**。

| 参数 | 语义 |
| --- | --- |
| `max_per_owner` | 同一 owner 的槽位上限；满了先淘汰该 owner 的空闲 LRU 槽位，腾不出就等待 |
| `max_entries` | 全局槽位上限，淘汰规则同上 |
| `idle_timeout` | 空闲回收阈值（秒）；`<= 0` 时 `release_idle()` 直接返回空 |
| `close_timeout` | 关闭单个 manager 的超时（默认 `DEFAULT_CLOSE_TIMEOUT=30.0`）；超时只告警（子进程可能残留），不向上抛 |
| `health_check` | 可选同步回调 `(manager) -> bool`，复用空闲槽位前校验 |

内部用 `_entries: dict[(owner, key), _Entry]` 记账，每个 `_Entry` 有 `busy`（一轮在跑）、
`stale`（已判失效待回收）、`config_fp`、`last_active` 四个关键字段；等待者挂在按事件循环
惰性创建的 `asyncio.Condition` 上（避免跨 loop 复用绑定报错）。

## 租约获取：`session()` → `_acquire()`

入口是异步上下文管理器 `session(owner=..., key=..., config_fp="", timeout=None)`，产出
`SessionLease`（`manager` 租约期间归调用方独占，`rebuilt` 标记是否发生了配置重建）。
`timeout` 是排队等待上限（秒，`None`/`<=0` 不限）；超时抛 `HarnessTimeoutError` 并计入
`acquire_timeouts`——**超时只是放弃本次等待**，不影响槽位与后续请求。

核心不变量：**同一会话串行**（后来者在 `busy` 槽位上等待），**不同会话并行**（即使同
owner）；容量满时**绝不抽掉正在跑的会话**。

```mermaid
flowchart TD
  A["_acquire(owner, key, config_fp)"] --> B{"槽位存在？"}
  B -- "不存在" --> C{"能腾出容量？"}
  C -- "否" --> W["Condition 等待（超时抛 HarnessTimeoutError）"]
  W --> B
  C -- "是" --> D["淘汰空闲 LRU 受害者：出表 + 关 runtime（evictions 计数），重试"]
  C -- "无需腾容量" --> E["factory 冷启动新 manager（created / factory_calls 计数）"]
  B -- "存在且 busy" --> W
  B -- "存在且 stale 或健康检查失败" --> F["出表 + 关旧 manager（rebuild_reasons 记 stale / unhealthy），重试"]
  B -- "存在且 config_fp 变化" --> G["先置 busy，锁外关旧 manager，再 factory 建新并安装（config_changed 计数，rebuilt=True）"]
  B -- "存在且可复用" --> H["置 busy=True，刷新 last_active，直接复用"]
  E --> I["返回 SessionLease"]
  G --> I
  H --> I
```

*图：`_acquire` 的四个分支——冷启动、容量淘汰重试、stale/健康重建、config_fp 重建、busy 等待。*

一个槽位的完整生命周期（创建 → busy → 空闲 LRU → 淘汰/回收/重建）：

```mermaid
stateDiagram-v2
  [*] --> Busy: factory 冷启动 / config_fp 重建 / 淘汰重试后新建
  Busy --> Idle: 租约正常释放（刷新 last_active）
  Idle --> Busy: 新请求复用（健康检查通过且 config_fp 未变）
  Idle --> Idle: 被 touch 推迟回收
  Idle --> Evicted: 容量满时被选为 LRU 受害者（关 runtime，磁盘状态保留）
  Idle --> Released: release_idle 空闲回收 / invalidate 显式失效
  Busy --> Stale: 租约体抛崩溃类异常 / invalidate 命中在跑槽位（只打标）
  Stale --> Evicted: 释放时摘除并关闭（stale_releases）
  Evicted --> [*]
  Released --> [*]
```

*图：槽位生命周期——busy 槽位永不被动淘汰；崩溃/显式失效的 busy 槽位延迟到释放时才回收；所有关闭只关 runtime、磁盘会话状态保留。*

要点（对照源码逐条核实）：

- **容量淘汰**（`_pick_victims_locked`）：先算 owner 维度与全局维度各需腾几个名额，
  候选只取**非 busy** 的空闲槽位（含 stale 空闲槽位），按 `last_active` LRU 排序；先满足
  owner 名额，再补全局名额。**腾不出空闲槽位就返回 None → 等待**，绝不动 busy 槽位。
  淘汰 = 出表 + `busy=True` 防重入 + 锁外 `close_all()`（只关 runtime，磁盘会话状态保留）。
  守护测试：`test_max_per_owner_evicts_idle_lru`、`test_max_per_owner_waits_when_all_busy`、
  `test_max_entries_global`、`test_eviction_uses_slow_close_without_deadlock`。
- **健康检查**（`_unhealthy`）：只接受同步回调——协程结果会被 close 掉并告警忽略；
  返回 False 或回调自身抛异常都按不健康处理，`unhealthy` 计数 +1，出槽重建。
  守护测试：`test_health_check`（含抛异常分支）。
- **冷启动失败不漏容量**：factory 抛异常时 `factory_failures` 计数；此前已淘汰的空闲槽位
  保持关闭，`entries` 不会残留半成品。守护测试：
  `test_factory_failure_does_not_leak_capacity`。

## config_fp 重建路径

同一会话 `config_fp` 变化时：**先置 busy 占住槽位，锁外关闭旧 manager，再调 factory 建新
manager 安装进池**（`lease.rebuilt=True`，`rebuilds` + `rebuild_reasons["config_changed"]`
计数）。磁盘 `SessionState` 与原生上下文保留，下次 `resume` 走快路径。空 `config_fp` 不参与
判定，直接沿用已有实例。指纹本身由 [config.py](../../src/agent_harness/config.py) 的
`config_fingerprint` 单一事实源产出：只取影响 SDK 连接 / 构建期参数的键
（`provider_id` / `protocol` / `base_url` / `api_key` / `model` / `model_context_window` /
`model_max_output_tokens`，外加 `extra.reasoning_effort`——它是基座构建期参数，不进指纹
则换思考档位不重建），sha256 取前 16 位；非 dict / None 返回空串（= 不参与判定），
`api_key` 只进哈希原文、指纹本身不含明文（字段集与消费点口径见
[configuration](../concepts/configuration.md)）。

守护测试：`test_config_fp_change_rebuilds_and_closes_old`（含空 fp 沿用分支）。

## 崩溃判 stale：`_CRASH_HINTS`

租约体内抛异常时，`session()` 的 `except` 分支用 `_should_invalidate` 判定基座是否已不可用：

- `asyncio.CancelledError` **永不触发**（取消不是崩溃）；
- `HarnessError` 且 `kind == "not_started"`（如 `HarnessNotStartedError`）触发；
- 异常类名（小写）包含 `_CRASH_HINTS` 中任一特征触发：`transportclosed`、`processclosed`、
  `brokenpipe`、`connectionreset`、`connectionclosed`、`unexpectedeof`、`eof`。

判定为崩溃时释放阶段（`_release(stale=True)`）直接**摘除槽位并关闭 manager**（`stale_releases`
计数），下次请求重建基座。特征集刻意保守——只认明确的传输/进程断裂名，不误伤业务错误：
租约体内抛普通 `ValueError` 等异常时槽位正常复用。守护测试：
`test_exception_releases_without_destroying`、`test_crash_error_invalidates_runtime`。

## 重建期的取消安全（busy 槽位不泄漏）

配置重建的「关旧 → 建新 → 安装」窗口跨越锁边界，**任何失败/取消（包括 await 关闭旧
runtime 时被 cancel）**都会进入恢复分支：槽位绝不能停在 `busy=True`——否则等待者永远醒不来、
该会话永久卡死（idle 回收也跳过 busy 槽位）。恢复动作是：若槽位仍指向本条目则**摘除**
（下次请求重建）、复位 `busy=False`、`notify_all` 唤醒等待者；期间新建的 manager 若未安装
进池则自行 `close_all()` 防泄漏。此外，若关旧/建新期间池被 `close_all()`，新 manager 不进池、
由本请求负责关掉后抛 `HarnessError("RuntimePool 已关闭")`。

守护测试（不变量的直接证据）：
`test_cancel_during_rebuild_does_not_leak_busy_slot`（重建中 cancel 后 `busy==0` 且可重新
租到新 manager）、`test_rebuild_factory_failure_cleans_entry`（重建 factory 失败后
`entries==0`、`busy==0`）、`test_factory_failure_does_not_leak_capacity`。故障矩阵侧还有
`tests/test_fault_matrix.py::RuntimeFaultMatrixTests` 的 `test_cancel_during_rebuild_does_not_leak_slot`
与 `test_idle_release_racing_with_new_request`（回收与新请求竞争）。

## 四条回收路径与显式失效

| 路径 | 触发 | busy 槽位的行为 |
| --- | --- | --- |
| LRU 淘汰 | 容量满且新请求到达 | 只挑空闲槽位，busy 槽位绝不动 |
| 空闲回收 `release_idle()` | 超过 `idle_timeout` 未活动 | 跳过 busy；只关 runtime，磁盘状态保留；返回 `(owner, key)` 列表 |
| 崩溃 stale 回收 | 租约体内抛崩溃类异常 | 释放时摘除并关闭（`stale_releases`） |
| 显式失效 `invalidate(owner, key=None)` | 运维/业务主动调用 | 空闲的立即摘除关闭；**在跑的只标 `stale`，释放时才回收**（绝不强杀） |

辅助入口：`touch(owner, key=None)` 刷新 `last_active` 推迟回收（返回命中槽位数）；
`close_all()` 关闭并清空全部槽位，之后池不可再用（再 `session()` 抛 `HarnessError`），
但**在跑租约的释放路径不会崩**——`_release` 发现条目已被摘除时直接返回。`_safe_close_all`
统一兜底：关闭超时只告警、关闭异常只记日志，收尾路径不向上抛。

守护测试：`test_idle_release_skips_busy`、`test_release_idle_empty_and_disabled`、
`test_invalidate_idle_and_busy`、`test_invalidate_owner_all_keys`、
`test_close_all_and_closed_pool`。

## 编排层如何消费池

`ConversationRunner`（[conversation.py](../../src/agent_harness/conversation.py)）是池的主要
消费者：每轮先按 `config_fp or config_fingerprint(config)` 算指纹，`sweep_idle=True` 时轮前
`release_idle()`；随后经 `_acquire_session` 取租约——取租约与用户取消信号并发竞速，排队中
点停止也能立即退出（取消后若租约恰好已进入则补一次 `__aexit__` 释放，防泄漏）。拿到租约后
`resume_detailed` 跑一轮。轮次编排细节见
[会话编排层](../architecture/conversation-orchestration.md) 与
[对话轮次](conversation-turn.md)。

## stats() 指标口径

`stats(include_owners=True)` 返回快照，顶层是瞬时状态，`metrics` 是累计计数（进程内单调）：

- **瞬时**：`entries` / `busy` / `idle`（entries - busy）/ `waiting`（当前在 Condition 上
  排队的等待者数）/ `closed` / `max_entries` / `max_per_owner`；`include_owners=True` 时
  另含 `owners`（owner → 槽位数映射）。
- **`metrics` 累计口径**：
  - `attempts` 获取尝试数、`acquires` 成功租约数、`acquire_timeouts` 排队超时次数；
  - `avg_acquire_wait_ms` / `max_acquire_wait_ms`：**含排队等待**（同会话串行等待 + 容量
    满等待）的平均/最大耗时（秒转毫秒，保留两位）；
  - `rebuilds` 配置变更重建次数、`rebuild_reasons` 重建原因分类计数
    （`config_changed` / `stale` / `unhealthy`）；
  - `evictions` LRU 淘汰次数、`idle_releases` 空闲回收次数、`stale_releases` 崩溃回收次数、
    `unhealthy` 健康检查判失效次数；
  - `created` 新建槽位数、`factory_calls` / `factory_failures` 工厂调用数与失败数、
    `avg_factory_ms` / `max_factory_ms`（冷启动参考）。

**`include_owners=False`**：不返回 `owners` 明细，供健康接口等**非授权上下文**使用——
`ConversationRunner.stats()` 内嵌池快照时即传 `include_owners=False`，避免把 owner 标识
泄漏进面向外部的监控输出。守护测试：`test_pool_metrics_track_rebuild_and_evictions`
（含 `assertNotIn("owners", pool.stats(include_owners=False))`）、
`test_touch_delays_idle_release_and_stats`、`test_acquire_timeout_raises_and_records_metrics`
（等待期 `waiting==1`、超时后计数与 `acquires` 口径）。

## 关键测试地图

| 主题 | 测试（tests/test_pool.py 除注明外） |
| --- | --- |
| 同会话串行 / 异会话并行 / manager 复用 | `test_same_session_serial_different_sessions_parallel` |
| 容量 LRU 淘汰、全 busy 等待、全局容量、慢关闭无死锁 | `test_max_per_owner_evicts_idle_lru` 等四例 |
| config_fp 重建与空 fp 沿用 | `test_config_fp_change_rebuilds_and_closes_old` |
| 崩溃异常判 stale、业务异常不误伤 | `test_crash_error_invalidates_runtime`、`test_exception_releases_without_destroying` |
| 健康检查（含异常分支） | `test_health_check` |
| 重建期取消 / 重建工厂失败 / 工厂失败不漏容量 | `test_cancel_during_rebuild_does_not_leak_busy_slot` 等三例 |
| 空闲回收跳过 busy、invalidate、touch、close_all | `test_idle_release_skips_busy` 等 |
| 获取超时指标、stats 全集、include_owners=False | `test_acquire_timeout_raises_and_records_metrics`、`test_pool_metrics_track_rebuild_and_evictions` |
| 回收与新请求竞争、池饱和超时（故障矩阵） | [test_fault_matrix.py](../../tests/test_fault_matrix.py) |
