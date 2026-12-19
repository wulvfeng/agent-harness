---
type: integration
title: 集成：DSH 流式桥接与增量对账（dsh_stream_bridge / dsh_stream_state / TextAccumulator）
description: DSH 真流式链路（1.1.8–1.2.3）：--patch 注入 JS 插件把 agent/assistant-stream 的 text-delta 桥接成 session.event 通知，DshStreamReconciler 按 (turn, step) 对账成 delta / text_replace / tool 块，消费端 TextAccumulator 统一分段累计口径。
tags: [dsh, stream-bridge, reconciler, text-accumulator, streaming, event-protocol, configuration]
verified:
  - by: openwiki/0.10.0
    at: 2026-12-16T16:17:32.625Z
---

# 集成：DSH 流式桥接与增量对账

## 概览

dsh 运行时内部有瞬态流式帧 `agent/assistant-stream`（Web/Desktop 客户端据此逐
token 渲染），但官方 Python SDK 的 `sdk` profile 只转发持久 `session.event`，
不转发该瞬态帧——适配层若只等 step 结束后的完整 `assistant/message`，页面表现
就是整段一次性输出。1.1.8 起平台通过 `--patch` 注入一个纯 ESM 桥接插件解决这个
断点；1.2.0–1.2.3 又围绕它完成了重试清空、最终对账、无标识旧流兼容与统一消费
口径的多轮加固。

整条链路由三个模块加一个消费组件构成：

- [`src/agent_harness/backends/dsh_stream_bridge.py`](../../src/agent_harness/backends/dsh_stream_bridge.py)：
  桥接插件与 patch 的安装、降级管理（内容寻址不可变文件、并发安全写盘）。
- [`resources/dsh_stream_bridge.js`](../../src/agent_harness/backends/resources/dsh_stream_bridge.js)：
  启动期注入 dsh 的 JS 插件本体。
- [`src/agent_harness/backends/dsh_stream_state.py`](../../src/agent_harness/backends/dsh_stream_state.py)：
  `DshStreamReconciler` 增量对账状态机与合并窗口函数 `merge_delta_chunks`。
- [`src/agent_harness/text_accumulator.py`](../../src/agent_harness/text_accumulator.py)：
  消费端唯一实现的分段累计组件 `TextAccumulator`。

## 端到端数据流

```mermaid
flowchart TD
  RT["dsh runtime 瞬态帧 agent/assistant-stream"] --> JS["JS 桥接插件 dsh_stream_bridge.js（--patch 注入）"]
  JS -->|"JSON-RPC 通知 session.event（type=codeforge/assistant-chunk）"| FWD["Python _session_event_forwarder（按 sessionId 过滤）"]
  FWD --> REC["DshStreamReconciler.feed（按 turn/step 对账）"]
  MSG["持久事件 assistant/message（step 结束）"] --> REC
  REC -->|"delta / text_replace / tool 块"| COAL["合并窗口 + 收尾刷新（dsh.py stream）"]
  COAL -->|"iter_agent_events 归一化"| EV["AgentEvent：text.delta / text.replace / tool.completed"]
  EV --> ISE["iter_session_events（strict 终态契约）"]
  ISE --> RUN["ConversationRunner / StepRunner"]
  RUN --> ACC["TextAccumulator（按 turn,step 分段累计）"]
```

> 图示：dsh 瞬态帧经 JS 插件转成 `session.event` 通知，Python 侧对账为 legacy
> 块，再归一化为统一事件协议，最终由 TextAccumulator 按 `(turn, step)` 分段累计。

跨线程细节：`Session.run(on_notification=...)` 的回调跑在 worker 线程里，
`_forward` 必须经 `loop.call_soon_threadsafe(queue.put_nowait, event)` 把事件送回
事件循环后再 yield，不能在回调里直接 yield。

## JS 桥接插件（dsh_stream_bridge.js）

插件在 dsh 启动期经 `--patch` 加载，监听 `agent/assistant-stream`：

- `start` 帧：把 `attemptId -> {turn, step}` 记入内部 Map——**chunk 帧本身不带
  turn/step**，全靠 start 帧补记身份。
- `end` 帧：删除对应 attempt 记录。
- `chunk` 帧且 `chunk.type === 'text-delta'` 且文本非空：包装成
  `{"jsonrpc": "2.0", "method": "session.event", "params": {...}}` 形态的
  JSON-RPC 通知写到 stdout，事件类型是平台私有名
  `codeforge/assistant-chunk`（`STREAM_BRIDGE_EVENT_TYPE`），data 携带
  `text / turn / step / attemptId / index`。
- 桥接发送失败与单帧异常都被吞掉：step 结束时 SDK 仍会下发完整
  `assistant/message`，桥接坏了不影响本轮对话。
- `reasoning-delta` 等其它帧类型刻意不透传（量大、噪音多）。

## 插件安装与降级（dsh_stream_bridge.py）

`install_stream_bridge(dsh_home, log=...)` 负责生成/复用启动期 patch，核心是
**并发安全的降级设计**（1.2.0 P1，Windows 实测踩坑）：

- **内容寻址不可变文件**：插件文件名
  `codeforge-stream-bridge-<sha1前12位>.mjs`、patch 文件名
  `stream-bridge-<sha1前12位>.yml`，都写入 `$DSH_HOME/patches/`。内容一致永
  不重写，多进程争抢同一目标文件不再是问题。
- **进程内按 dsh_home 加锁**（`_HOME_LOCKS` 按规范化绝对路径取 RLock），同进程
  多线程并发初始化串行化。
- **唯一临时文件名 + `os.replace` 原子替换 + 有限重试**（6 次、递增退避）：目标
  被杀软/索引器短暂占用时重试；若竞争的另一方已写好相同内容则直接复用。
- patch 文件只有一个 `- insert:` 条目引用插件相对路径；**落盘内容永不含机密**
  （凭据一律走 env 注入子进程）。

**降级语义**：缺少 `dsh_home`、写盘失败、任何 `OSError` 都返回 `None` 并记录
日志——`_stream_bridge_patch_path` 随后按 `stream_mode` 降级为「step 结束按完整
消息整段输出」，**不阻断对话**。dsh.py 侧还会在收到首个增量事件时打一条「桥接
已生效」日志；本轮没收到增量则打 debug 日志提示可能无文本步骤或插件未生效。

## 配置

| 环境变量 | 取值 | 语义 |
| --- | --- | --- |
| `GEN_DSH_STREAM_MODE` | `auto`（默认）/ `bridge` / `off` | 流式桥接模式；非法值回落 `auto`（`normalize_stream_mode`） |
| `GEN_DSH_STREAM_COALESCE_MS` | 整数毫秒 | 高频增量合并窗口，默认 30ms，上限 1000ms，`0` 关闭 |

- `auto` 语义上应「优先原生增量通道 → 桥接插件 → 降级整段」，但当前 dsh SDK 尚
  无原生增量通道，故等价于 `bridge`；`off` 完全不注入插件，保持旧行为。
- 两项都是**平台级配置**，不经接入点 `extra` 透传（见 `_read_settings`）。
- ⚠️ 合并窗口值**不能经过 `_blank_to_none`**：数字 `0` 是合法取值（关闭合并窗
  口），被归一成 `None` 会静默回落默认 30ms——这是 1.2.1 P3 修过的坑，
  `test_read_settings_numeric_zero_disables_coalesce` 是回归用例。

### 合并窗口行为（dsh.py `stream()`）

`_stream_coalesce_ms` 解析出窗口后，`stream()` 在 yield 循环里做增量合并：

- **首片立即发送**（`first_sent` 标记），后续 delta 进入 `pending` 缓冲并在时间
  窗口内合并（`merge_delta_chunks` 只合并相邻且 turn/step 相同的 delta）；
- **工具 / text_replace / done 前强制刷新**，保证「说话 → 工具 → 说话」时序不
  乱；窗口到期由轮询超时驱动 flush；
- `window <= 0`（配置为 0）时逐块直发，不缓冲。

## DshStreamReconciler 对账状态机

`dsh_stream_state.py` 的模块文档给出 6 条关键规则，这里是权威口径：

**输出块类型**：`delta`（文本增量，带 turn/step）、`text_replace`（用完整文本替
换指定 step 正文，reason 为 `retry` / `reconcile`）、`tool`（工具摘要）。

1. **事件身份去重**：桥接增量按 `(turn, step, attemptId, index)` 去重——同一
   step 已结算（`_completed`，上限 512 条按插入序淘汰）后的迟到增量、重复的
   `index`、重复的 `assistant/message` 一律丢弃。
2. **多 step 独立状态**：`_active` 按 `(turn, step)` 各自维护 `_StepState`
   （当前 attempt / 已输出正文 visible / 已接收 index / 是否已流式），不同 step
   的事件交错到达不会互相覆盖或丢失未结算状态（1.2.1）。
3. **重试修正 + 失效 attempt 过滤**：同一 step 内 `attemptId` 变化（上游重试）
   时，旧 attempt 记入 `retired_attempts`，先发一条 `text_replace(text="")`
   清掉已展示的旧尝试文本（不再出现 `HelHello`），再流新尝试的增量；已失效
   attempt 的迟到事件直接忽略（计入 `stale_chunks`），**不会**被当成「又发生一
   次重试」去清空当前新尝试。
4. **最终对账**：`assistant/message` 的完整正文是该 step 的最终真相。与已流式
   文本不一致（丢中间片、乱序、改写）时发 `text_replace` 整段修正，修正块插在
   首个非空 text 块位置以保持与工具的先后顺序；无流式增量时保持旧行为（按
   content 块顺序逐个 `delta`）；已结算过的 step 再收到不同内容的完整消息时
   用 `text_replace` 覆盖正文（而不是再追加一段 delta 拼成 `AAB`）。工具摘要
   只输出相对上一条完整消息**新增**的部分。
5. **无标识旧流兜底（影子分段）**：正常 DSH 事件都带 `turn/step`；缺失的事件只
   作为单段旧流兜底，消费端所有无标识内容都落在同一个 `None`（前端
   `__plain__`）分段。为此内部维护有序「影子分段」`_plain_parts`（已认领的
   step、无标识完整消息各占一段），对外**始终只向内联的无标识分段发对账后的
   合并结果**（1.2.2）：
   - 任一影子分段变化（认领、对账修正、重试清空）时，用无 turn/step 的
     `text_replace` 把合并后的完整正文发到无标识分段——不留空段占位。连续
     「无标识 A → step1 A → 无标识 B → step2 BC」最终正文为 `ABC` 而不是 `BC`。
   - 无标识分段内某个 step 后续再被修正时，只替换该 step 影子分段并重发合并
     正文，不影响其它无标识 step 已生成的正文。
   - 无标识完整消息到达时若没有无标识流状态、且恰好只有一个带标识 step 仍在
     流式中，视为该 step 的收尾消息（按其 `(turn, step)` 结算/修正），不会凭空
     多出一份无标识副本（避免 `A + A = AA`）。
6. **幂等与身份优先于内容（1.2.3）**：重复 `assistant/message`（同 step 同签名）
   静默丢弃；无标识流被唯一在流 step 反向认领后，同样记录消息身份与签名，迟到
   的重复无标识完整消息按去重丢弃（不再出现 `AA`）；同身份内容变化按原
   `(turn, step)` 发 `text_replace` 修正。无标识连续完整消息的判断顺序
   **身份优先于内容**，共 4 步：
   1. 双方都有可识别消息身份（`message.id` / `messageId` / `message_id` /
      `data.messageId` / `data.attemptId`，只取消息级字段、不取事件/通知 id）
      且身份不同 → 按**独立回复**追加为新影子分段（即使正文相同也保留，输出
      `AA`）；
   2. 身份相同且内容相同 → 重复消息丢弃；
   3. 身份相同但内容不同 → 同一影子分段的修正（`text_replace` 覆盖）；
   4. 缺少身份 → 按内容兼容判断：相同丢弃，不同按同一分段的修正覆盖（避免
      `A → AB` 拼成 `AAB`）。

### 已知兼容性限制（ACB 边界）

带标识与无标识分段**交替**出现时（如「无标识 A → step1 完成 → 带标识 step2
B → 无标识 C → step3 完成」），无标识内容始终落在同一个无标识键里，消费端可
能先看到 `AC` 再看到带标识的 `B` 而得到 `ACB`。这是**旧流单键语义的固有边界**，
1.2.3 明确记录、暂不处理：正常 DSH 事件都带 `turn/step`，不会触发；如需修复需
消费端协议级改动。需要完整多 step 分段语义时，上游必须携带 `turn/step`。

此外，`_map_events`（向后兼容的单事件映射入口，主仓库 smoke 脚本仍引用）内部
就是 `DshStreamReconciler.feed`：传 `state` 时把 reconciler 挂在
`state["_reconciler"]` 上保持跨事件状态。

## 统一事件协议映射（events.py）

`stream()` 产出的 legacy 块经 `iter_agent_events` / `_events_for_chunk` 归一化：

- `delta` → `text.delta`，data 携带 `text` 及整型的 `turn` / `step`（缺失则不
  带，对应无标识分段）；
- `text_replace` → `text.replace`，data 携带 `text`（可为空串）、`reason`
  （`retry` / `reconcile`）与 `turn` / `step`；
- `tool` → `tool.completed`（摘要 `工具名 · 要点` 拆出 name）；
- `done` → `usage.updated`（如有）+ `turn.completed` / `turn.failed` /
  `turn.cancelled` 终态。

业务层唯一入口是 `iter_session_events`（strict 模式统一终态契约：只有
`turn.completed` 算成功），详见[统一事件协议](../concepts/event-protocol.md)。

## 消费端：TextAccumulator 口径

`TextAccumulator` 是聊天（`ConversationRunner`）、单步工作流（`StepRunner`）与
Django 聊天视图三处的**唯一**分段累计实现（1.2.1 前各自复制导致口径漂移）：

- `apply(event)` 同时接受 `AgentEvent`、wire dict（`text.delta` / `text.replace`）
  与 legacy 块（`delta` / `text_replace`）三种输入；
- 同一 key 的多次 `delta` 追加合并到同一分段；`text.replace` 只覆盖对应
  `(turn, step)` 分段，不影响其它分段；
- `replace("")`（重试清空）把该分段**整体移除**（1.2.2 统一语义，前端
  `applyTextReplace("")` 同口径）：不留空段在前，后续同 key 增量按新时间顺序重
  新起段——无标识分段被迁移清空后，新无标识内容排在已迁出的 `(turn, step)` 分
  段之后，拼接顺序仍正确；
- 无标识事件（缺 `turn/step`）全部落到同一个 `None` 分段（前端 `__plain__`）；
- `text()` = 各分段按首次出现顺序拼接；`segments()` 输出可落库/回放的快照。

**指标口径（P3 明确区分）**：

- `received_chars`：实际收到的 `text.delta` 字符数，**含重试后被撤回的旧尝试**；
- `content_chars`：最终有效正文字符数（即 `len(text())`）；
  `StepOutcome.text_chars` 保持有效正文口径。

## 测试回归

- [`tests/test_dsh_stream_bridge.py`](../../tests/test_dsh_stream_bridge.py)（约
  50 个用例）：增量/工具映射、重试清空与最终对账、中间片缺失修复、重复
  index/message、迟到事件丢弃、step 隔离、`retired_attempts` 过滤、影子分段与
  反向认领（1.2.2/1.2.3 的 7+4 项回归）、合并窗口（首片立即/窗口合并/数字 0
  关闭）、内容寻址并发安装、`stream_mode` 归一化与 off 跳过、启动期 patch 注入。
- [`tests/test_text_accumulator.py`](../../tests/test_text_accumulator.py)：按
  step 追加与替换、wire/legacy dict 双口径、空串 replace 移除分段并重排、无标识
  分段顺序。

## 相关页面

- [dsh 基座集成](dsh-backend.md)：运行时池、`--patch` 叠加顺序与流式桥接的安装入口。
- [统一事件协议](../concepts/event-protocol.md)：`text.delta` / `text.replace` 的
  wire 口径与终态契约。
- [会话轮次工作流](../workflows/conversation-turn.md)：ConversationRunner 消费
  事件流与分段正文的编排位置。