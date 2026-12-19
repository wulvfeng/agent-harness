---
type: workflow
title: 工作流：DSH 真流式桥接（--patch 插件 → 对账状态机 → text.replace）
description: dsh 基座真 token 级流式输出的端到端链路——瞬态帧 agent/assistant-stream 经 --patch 注入的 ESM 桥接插件转成 codeforge/assistant-chunk 通知、dsh_stream_bridge.py 的内容寻址安装与并发锁、DshStreamReconciler 的去重/重试/最终对账/无标识影子分段规则、GEN_DSH_STREAM_MODE 与合并窗口开关，以及失败时回退 step 结束整段输出的降级语义。
tags: [dsh, streaming, stream-bridge, reconciler, text-replace, workflow]
sources:
  - id: openwiki-source-ce4e26e4187bc69f58f2a290
    resource: repo://src/agent_harness/backends/dsh_stream_bridge.py
  - id: openwiki-source-2904bfc9c70da9bde8dd1b71
    resource: repo://src/agent_harness/backends/dsh_stream_state.py
  - id: openwiki-source-c0fd7a7089969408a2aaedfd
    resource: repo://src/agent_harness/backends/dsh.py
  - id: openwiki-source-cca242b8aba9140350a32e38
    resource: repo://src/agent_harness/backends/resources/dsh_stream_bridge.js
  - id: openwiki-source-771bca798630166790e4078d
    resource: repo://src/agent_harness/events.py
  - id: openwiki-source-9ba30a503c477985ae7351a4
    resource: repo://src/agent_harness/text_accumulator.py
  - id: openwiki-source-b3bba3e8acb11971ebad6d0f
    resource: repo://tests/test_dsh_stream_bridge.py
generated: { by: "openwiki/0.10.0", at: "2026-12-16T16:17:32.625Z" }
verified:
  - by: openwiki/0.10.0
    at: 2026-12-16T16:17:32.625Z
---

# 工作流：DSH 真流式桥接（--patch 插件 → 对账状态机 → text.replace）

## 为什么需要桥接

dsh 运行时内部有瞬态流式帧 `agent/assistant-stream`（`text-delta` 等，Web/Desktop
客户端据此逐 token 渲染），但官方 Python SDK 的 `sdk` profile 只转发持久
`session.event`，不转发该瞬态帧。适配层早期只能等 step 结束后从完整
`assistant/message` 取文本——页面表现为整段一次性输出。1.1.8 起的解法是：启动
dsh 时通过 `--patch` 注入一个纯 ESM 小插件，监听 `agent/assistant-stream`，把
`text-delta` 帧包装成 `session.event` 形态的 JSON-RPC 通知写到 stdout；Python 侧
按普通通知收下后对账成流式块。1.2.0 起代码拆分为三个模块：

| 模块 | 职责 |
| --- | --- |
| [resources/dsh_stream_bridge.js](../../src/agent_harness/backends/resources/dsh_stream_bridge.js) | dsh 启动期插件：瞬态帧 → `codeforge/assistant-chunk` 通知 |
| [dsh_stream_bridge.py](../../src/agent_harness/backends/dsh_stream_bridge.py) | 插件/patch 的内容寻址安装、并发安全与流式模式归一 |
| [dsh_stream_state.py](../../src/agent_harness/backends/dsh_stream_state.py) | `DshStreamReconciler` 对账状态机与 `merge_delta_chunks` 合并 |

`DshRuntime` / `DshSession`（[dsh.py](../../src/agent_harness/backends/dsh.py)）
负责 `--patch` 注入时机与事件泵；安装入口与降级语义的接入层视角见
[dsh 后端集成](../integrations/dsh-backend.md)，事件口径见
[事件协议](../concepts/event-protocol.md)。

## 端到端时序

```mermaid
sequenceDiagram
    participant DS as dsh 运行时
    participant PL as 桥接插件 apply
    participant FW as _session_event_forwarder
    participant Q as asyncio Queue
    participant RS as DshSession stream
    participant RC as DshStreamReconciler
    participant EV as _events_for_chunk
    participant CN as 消费端 TextAccumulator
    DS-->>PL: agent assistant-stream 瞬态帧
    PL->>PL: start 帧记录 attemptId 到 turn step
    PL-->>FW: session.event 通知 codeforge/assistant-chunk
    FW->>Q: 按 sessionId 过滤后 call_soon_threadsafe 入队
    Q->>RS: 事件泵轮询取出
    RS->>RC: feed 事件
    RC-->>RS: delta 块经合并窗口 首片立即发
    RS-->>EV: legacy 块
    EV-->>CN: text.delta 事件 data 带 turn step
    DS-->>FW: step 结束 assistant message 完整正文
    FW->>Q: 入队
    Q->>RS: 事件泵取出
    RS->>RC: feed 事件
    RC-->>RS: 一致则只出 tool 块 不一致出 text_replace reason=reconcile
    RS-->>EV: legacy 块
    EV-->>CN: text.replace 事件或 tool.completed 事件
```

这张图展示从 dsh 瞬态帧到消费端分段渲染的完整链路；重试与迟到事件的对账
分支见下一节状态机。

## 插件渲染与 --patch 安装（dsh_stream_bridge.py）

### 插件本体

[dsh_stream_bridge.js](../../src/agent_harness/backends/resources/dsh_stream_bridge.js)
是纯 ESM（无第三方依赖、无 `import`），插件 id 为
`codeforge-assistant-stream-bridge`，由 `render_stream_bridge_plugin()` 原样读取
打包源码。运行时行为：

- 监听 `agent/assistant-stream`；`start` 帧把 `attemptId → {turn, step}` 记入
  `attempts` 映射（chunk 帧本身不带 turn/step，由 start 帧补记），`end` 帧删除
  映射条目；
- 只对 `chunk.type === 'text-delta'` 且文本非空的帧生成输出：把 `{text, turn,
  step, attemptId, index}` 包装成 `method: 'session.event'`、
  `event.type: 'codeforge/assistant-chunk'` 的 JSON-RPC 通知（`STREAM_BRIDGE_EVENT_TYPE`）
  逐行写到 `process.stdout`——Python SDK 按普通 `session.event` 通知收下；
- 所有 `send` 与帧处理都包在 try/catch 里：桥接失败或单帧异常不影响本轮，step
  结束时 SDK 仍会下发完整 `assistant/message`。

### 内容寻址安装与并发安全

`install_stream_bridge(dsh_home, log=...)` 返回 patch 路径（失败返回 `None`），
机制全部在 [dsh_stream_bridge.py](../../src/agent_harness/backends/dsh_stream_bridge.py)：

- **内容寻址不可变文件**：插件与 patch 文件名分别取内容 SHA-1 前 12 位
  （`codeforge-stream-bridge-<digest>.mjs`、`stream-bridge-<digest>.yml`，写入
  `$DSH_HOME/patches/`）。内容一致时 `_write_immutable` 直接返回、永不重写，
  避免多进程争抢同一个目标文件。
- **进程内按 dsh_home 加锁**：`_HOME_LOCKS` 以规范化路径为键维护
  `threading.RLock`，同进程多线程并发初始化串行化。
- **唯一临时文件名 + 有限重试**：写临时文件名带 pid、线程 id 与随机串；
  `os.replace` 失败（Windows 上被杀软/索引器短暂占用）时最多重试
  `_WRITE_RETRIES = 6` 次、间隔递增 0.02s；若竞争的另一方已写好同一内容，直接
  复用成功。
- patch 文件只有一行 `insert`（`id: codeforge-assistant-stream-bridge`、
  `name: ./<plugin_filename>`），由 `render_stream_bridge_patch()` 渲染，相对路径
  锚定到同目录插件。

`_stream_bridge_patch_path()`（[dsh.py](../../src/agent_harness/backends/dsh.py)）
按 `stream_mode` 决定：`off` 不注入（连 `patches/` 都不建）；`auto` / `bridge`
安装并返回 patch 路径。当前 `auto` 语义上应优先原生增量通道，但 dsh SDK 尚无
该能力，故实际等价于 `bridge`。安装成功后置 `_stream_bridge_installed = True`，
patch 与路由/技能根/MCP 三层一起进 `DeepSeekHarnessConfig.patches`（各层 id 互不
相同，顺序不影响结果），即 dsh 子进程**启动期**生效——流式桥接是进程级能力，
不是逐轮开关。

## 事件回收：跨线程与合并窗口

运行时通知回调 `_session_event_forwarder`（[dsh.py](../../src/agent_harness/backends/dsh.py)）
在 worker 线程触发：只放行 `method == 'session.event'` 且 `sessionId` 与本会话
匹配的通知（inbox 回执、`session.status` 等一律过滤），桥接插件转出的
`codeforge/assistant-chunk` 因 method/sessionId 完全一致走同一条通道。

`DshSession.stream()` 把事件经 `loop.call_soon_threadsafe` 送回事件循环（唯一
安全入口，不能在回调里直接 yield），每轮新建一个 `DshStreamReconciler`，再套上
合并窗口（1.2.0 P3、1.2.1 P3 修复）：

- `merge_delta_chunks` 合并相邻且 turn/step 相同的 delta，其余块（tool、
  text_replace、done）作为边界原样保留；
- `stream_coalesce_ms`（`GEN_DSH_STREAM_COALESCE_MS`）默认 30ms、上限 1000ms、
  `0` 关闭合并；该值刻意不经 `_blank_to_none`——数字 `0` 是合法取值，被归一成
  `None` 会静默回落默认 30ms（1.2.1 P3 修复点）；
- 窗口内**首片立即发送**，后续小片段合并；工具 / `text_replace` / done 前强制
  刷新并重置 `first_sent`，保证事件时序不乱；
- 观测：收到首个桥接事件时记「流式桥接已生效」info 并置
  `_stream_bridge_observed`；本轮装了桥却没收到任何增量时记一条 debug
  （「可能无文本步骤或插件未生效，已按完整消息输出」）。

`_map_events` 保留为向后兼容的单事件映射入口（传 `state` 时把 reconciler 挂在
`state["_reconciler"]` 上保持跨事件状态；新代码直接用 `DshStreamReconciler`）。

## 对账状态机：DshStreamReconciler

[dsh_stream_state.py](../../src/agent_harness/backends/dsh_stream_state.py) 的
`feed()` 只认两种事件：桥接增量 `codeforge/assistant-chunk` 与 step 结束的
`assistant/message`，输出 legacy 块 `delta` / `text_replace` / `tool`（再由
`events.py` 归一成 `text.delta` / `text.replace`，见
[事件协议](../concepts/event-protocol.md)）。核心规则（模块文档为权威口径）：

1. **事件身份去重**：桥接增量按 `(turn, step, attemptId, index)` 去重；已按完整
   消息结算过的 step 再收到迟到增量、重复 index、重复 `assistant/message` 一律
   丢弃（`duplicate_chunks` / `duplicate_messages` 计数）。
2. **多 step 独立状态**：`_active` 按 `(turn, step)` 各自维护当前 attempt、已输出
   正文、已接收 index、是否已流式；不同 step 的事件交错到达互不覆盖。
3. **重试修正 + 失效 attempt 过滤**：同一 step 内 `attemptId` 变化（上游重试）时
   旧 attempt 记入 `retired_attempts`，先发 `text_replace(text="", reason="retry")`
   清掉已展示的旧尝试文本再流新尝试；已失效 attempt 的迟到事件直接忽略
   （`stale_chunks`），不会再次清空/覆盖当前新尝试。无标识流里清空只能恢复到
   影子分段已确认的正文，不把整个无标识分段抹掉。
4. **最终对账**：`assistant/message` 的完整正文是该 step 的最终真相；与已流式
   文本不一致（丢中间片段、乱序、改写）时发 `text_replace`
   （`reason="reconcile"`）以完整文本覆盖该 step。无流式增量时保持旧行为：按
   content 块顺序逐个 `delta` + `tool`。已结算的 step 再收到不同内容的完整消息
   同样用 `text_replace` 覆盖，而不是追加成 `AAB`；工具摘要相对上一条完整消息
   去重后输出。`reasoning` 刻意不透传。
5. **无标识旧流兜底（影子分段）**：没有 `turn/step` 的事件只作为单段旧流兜底，
   消费端所有无标识内容都落在同一个 `None` 键（前端 `__plain__`）。内部维护有序
   影子分段 `_plain_parts`（被认领的 step、无标识完整消息各占一段），对外始终只
   向内联的无标识分段发**合并后的完整正文**：任一影子分段变化（认领、对账修正、
   重试清空）即重发，连续「无标识 A → step1 A → 无标识 B → step2 BC」最终得到
   `ABC` 而非 `BC`，TextAccumulator / 前端 / 简易按 key 拼接器结果一致。带标识
   step 被无标识流认领后，后续修正仍发无标识合并正文；恰好只有一个带标识 step
   在流式中时收到的无标识完整消息视为该 step 的收尾（按其 `(turn, step)`
   结算/修正），并记录消息身份与签名，迟到的重复消息不再产生 `AA`。
6. **`_message_identity` 判定（身份优先于内容）**：身份只从消息自身或事件 data
   的消息级字段取（`message.id` / `messageId` / `message_id` /
   `data.messageId` / `data.attemptId`；不取每次事件都不同的通知 id）。连续无
   标识完整消息：身份不同 → 独立回复追加（正文相同也保留，输出 `AA`）；身份相同
   且内容相同 → 丢弃；身份相同内容不同 → 同段修正；缺身份 → 按内容兼容判断
   （相同丢弃、不同按修正覆盖）。
7. **已知兼容性限制**：带标识与无标识分段交替出现时，无标识内容始终落在同一个
   无标识键，消费端可能得到 `ACB` 顺序——这是旧流单键语义的固有边界，正常 DSH
   事件都带 `turn/step`，不会触发，修复需消费端协议级改动，暂不处理。

`_completed` 表保留每个 step 的最终正文/工具签名/是否落在无标识分段（容量
`_COMPLETED_LIMIT = 512`，超限淘汰最旧），供迟到事件丢弃与二次对账使用。

## 降级路径（不阻断对话）

任何一环失败都回退到「step 结束按完整 `assistant/message` 整段输出」的旧行为：

- **写盘失败 / 缺少 dsh_home**：`install_stream_bridge` 返回 `None` →
  `_stream_bridge_patch_path` 记 warning、`_stream_bridge_installed = False`，
  不注入插件；
- **插件加载/运行失败**：插件内部 try/catch 吞掉单帧异常；桥接缺失时
  reconciler 无增量可收，`assistant/message` 按旧行为整段 `delta` 输出；
- **`GEN_DSH_STREAM_MODE=off`**：不注入、不建目录，`normalize_stream_mode` 对
  非法值回落 `auto`（大小写不敏感）。

## 配置

| 环境变量 | 取值 | 说明 |
| --- | --- | --- |
| `GEN_DSH_STREAM_MODE` | `auto` / `bridge` / `off` | `off` 禁用桥接；当前 `auto` 等价 `bridge`。平台级取舍，不经接入点 extra 透传，经 `normalize_stream_mode` 归一 |
| `GEN_DSH_STREAM_COALESCE_MS` | 整数毫秒 | 合并窗口，默认 30ms、上限 1000ms、`0` 关闭；不经 `_blank_to_none`，数字 `0` 合法 |

其余系统默认项（`GEN_DSH_HOME` 等）见
<!-- openwiki: broken internal link [../concepts/configuration.md] file "../concepts/configuration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
[配置](../concepts/configuration.md)。

## 消费侧口径（本页不重复细节）

消费端的分段渲染由 `TextAccumulator`
（[text_accumulator.py](../../src/agent_harness/text_accumulator.py)）统一实现：
`text.delta` 追加、`text.replace` 按 `(turn, step)` 整段替换、`text=""` 移除空分段、
无标识内容归入同一个 `None` 分段——详见
[对话编排](../architecture/conversation-orchestration.md)。`text.replace` 的 v1
事件语义（`reason` 透传、turn/step 保留）见
[事件协议](../concepts/event-protocol.md)。

## 测试守护范围

[tests/test_dsh_stream_bridge.py](../../tests/test_dsh_stream_bridge.py) 覆盖：

- `ReconcilerTests`：增量映射与 turn/step 元数据、重试清空、中间片缺失/乱序的
  最终对账修正、重复 index 与重复消息丢弃、迟到事件忽略、`retired_attempts`
  过滤、多 step 交错独立状态、无标识影子分段的认领/修正/身份优先/反向认领幂等等
  全部对账规则，以及 `_map_events` 兼容入口；
- `StreamIntegrationTests`：`DshSession.stream()` 全链路（重试替换后最终显示
  `Hello` 而非 `HelHello`、去重与工具保留）、合并窗口生效与 `0` 关闭逐片保留；
- `BridgeInstallTests`：内容寻址文件名、同内容复用不重写、`os.replace` 瞬时占用
  重试、Windows 竞争同内容复用、并发安装无失败且无临时文件泄漏、旧固定名坏文件
  不影响安装、`_stream_coalesce_ms` 解析（含数字 `0` 经 `_read_settings` 生效）；
- `RuntimeBridgeModeTests`：`off` 跳过安装与 `patches/` 目录、`_spawn_blocking`
  注入/不注入 stream-bridge patch；
- `EventProtocolTests`：legacy 块 → v1 事件映射（`reason` 与 turn/step 透传）、
  `merge_delta_chunks` 尊重 step 边界。
