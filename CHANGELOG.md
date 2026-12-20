# Changelog

## 1.3.0 (2026-12-20)

### MCP 凭据承载扩展（header / query / env）

- `mcp_overrides` / `render_dsh_mcp_patch` 支持服务项可选 `auth={location,name,prefix,env_var,value_env}`：
  - `header`：codex 默认 `Authorization + Bearer ` 仍走 `bearer_token_env_var`，其他头名/前缀走 `env_http_headers`；DSH 写 `headers.<name>: !!js process.env.<value_env>`；不传 `auth` 时与旧版逐字一致；
  - `query`：DSH 用 `!!js` 表达式在运行时拼 `?<name>=<encodeURIComponent(token)>`（token 不进 patch 文件）；codex 无此机制，跳过并告警；
  - `env`（stdio）：codex `env_vars` / DSH `env` 按配置的变量名引用。
  - 显式 `auth` 不合法、或承载位置与端点类型不匹配（远端配 env、stdio 配 header/query）时跳过该服务并告警，绝不静默降级成无鉴权挂载。
- 新增 `placement_supported(backend, location)`：codex 支持 header/env、不支持 query；DSH 三者皆支持。
- 新增 `tests/test_mcp_carrier.py` 11 条单测；M0 实测：codex 0.172 接受 `env_http_headers`，DSH `--dump-config` 接受 `!!js` URL 表达式（含 `encodeURIComponent`）。

## 1.2.3 (2026-12-19)

### DSH 流式末轮审查收尾（消息身份优先级 + 反向认领幂等）

- **P2 不同消息 ID 相同正文不再误去重**：无标识完整消息的判断顺序改为身份优先于内容 —— 双方都有身份且不同 → 独立回复追加（`msg-1 A` + `msg-2 A` 得到 `AA`）；身份相同且内容相同 → 重复丢弃；身份相同但内容不同 → 同段修正；缺少身份时才按内容做兼容判断。
- **P2 反向认领后重复完整消息不再重复正文**：无标识完整消息被唯一在流 step 反向认领（`step1 delta A` → 无标识 `message(id=1) A`）时同步记录已消费消息的身份与签名，迟到/重复的同一条消息按去重丢弃（不再出现 `AA`）；同身份内容变化按原 `(turn, step)` 发 `text_replace` 修正，不同身份则作为独立回复追加。
- **P3 已知兼容性限制记录**：带标识与无标识分段交替出现时（如「无标识 A → step1 → 带标识 step2 B → 无标识 C → step3」）消费端可能得到 `ACB`，属旧流单键语义的固有边界；正常 DSH 事件都带 `turn/step`，写入模块文档与 `CHANGELOG`，暂不增加复杂状态机。
- **验证**：新增 4 项回归用例，全量 **410 tests OK**。

## 1.2.2 (2026-12-19)

### DSH 流式收尾项（无标识流兼容策略 + 分段顺序）

- **P2 无标识旧流兼容策略明确化**：没有 `turn/step` 的事件只作为单段旧流兜底，并在模块文档写清边界；正常 DSH 桥接/完整事件均携带 `turn/step`，不受影响。
- **P2 多个无标识 step 不再互相覆盖**：无标识分段内部维护有序影子分段（已认领 step / 无标识完整消息），任一影子分段变化时向无标识分段发「合并后的完整正文」`text_replace`，不留下空段占位、也不制造额外键顺序问题；连续 `无标识 A/step1、无标识 B/step2(BC)` 在 TextAccumulator、前端及简易按 key 拼接器下均得到 `ABC`（而非 `BC`）。
- **P2 反向孤立场景**：带标识 step 正在流式时收到无标识完整消息，若恰好只有一个在流 step，则视为该 step 的收尾（按其 `(turn, step)` 结算/修正），不再多出无标识副本造成 `AA`。
- **P2 连续无标识完整消息策略**：优先使用消息身份（`message.id` / `messageId` / `message_id` / `data.messageId` / `attemptId`）——身份不同视为独立回复追加、身份相同视为同段修正；缺少身份时默认按同一无标识分段的修正覆盖（避免 `A→AB` 拼成 `AAB`），边界写入文档。
- **分段清空语义统一**：`TextAccumulator.replace("")` 与前后台聊天气泡 `applyTextReplace("")` 改为移除空分段（后续同 key 增量重新起段），保证无标识段迁移/重试清空后拼接顺序正确。
- **验证**：新增 7 项 Reconciler / TextAccumulator 回归用例，全量 **406 tests OK**；真实 dsh `0.3.0rc2`（独立包）与 `0.2.2rc2`（主项目）各配合本地假 Anthropic Messages SSE 网关 E2E 通过（增量实时到达、`done` 正文无重复）；Portal `useWorkflowRun` 实时预览改为按 `(turn, step)` 分段累计后截尾 400 字。

## 1.2.1 (2026-12-19)

### DSH 流式审查剩余项修复（P1–P3）

- **P1 工作流全链路 `text_replace`**：本地工作流（Django `services.py`）、容器事件转发（`dispatcher.py`）、事件能力声明（`job_package.py`）、管理端工作台与门户工作流过程展示统一消费 `text_replace`，保留 `turn`/`step`/`reason` 并按 `(turn, step)` 分段替换（重试清空 / 最终对账修正不覆盖其它 step）。
- **P2 多 step 独立状态**：`DshStreamReconciler` 改为 `_active` 按 `(turn, step)` 维护独立状态（attempt / 正文 / index / 已流式），不同 step 事件交错到达不再互踩；新增 `stale_chunks` 统计。
- **P2 失效 attempt 过滤**：`_StepState.retired_attempts` 记录被重试取代的旧 attempt，其迟到事件直接忽略，不会再次清空/覆盖新尝试正文。
- **P2 边界修复**：无 step 增量后接带 step 完整消息时，修正发到同一（无标识）分段，不再拼成 `AAB`；同 step 第二条不同内容完整消息改为 `text_replace` 覆盖，不再追加成 `AAB`；工具摘要按新增去重。
- **P3 配置修复**：`GEN_DSH_STREAM_COALESCE_MS` 不再经过 `_blank_to_none`，数字 `0` 正确关闭合并窗口（此前静默回落 30ms）。
- **P3 公共组件**：新增 `TextAccumulator`（按 `(turn, step)` 分段累计正文，统一 `ConversationRunner` / `StepRunner` / Django 聊天视图）；明确字数口径：`received_chars`（实际接收增量，含重试撤回）与 `content_chars`（最终有效正文，`StepOutcome.text_chars` 保持有效正文口径）。

## 1.2.0 (2026-12-19)

### DSH 流式桥接加固（审查 P1–P3）

- **P1 并发安装**：插件/patch 改为内容寻址不可变文件（文件名带内容哈希），新增进程内按 `dsh_home` 加锁、唯一临时文件名、`os.replace` 有限次重试与同内容复用；修复 Windows 并发初始化时流式静默降级。
- **P1 重试文本一致**：统一事件协议新增 `text.replace`（legacy 块 `text_replace`）。同一 step 内 `attemptId` 变化时先发 `text_replace(text="")` 清掉旧尝试已展示文本再流新尝试，不再出现 `HelHello` 重复；执行器 SSE、Django 本地/远程透传与落库、历史回放及前后台聊天页均按 `(turn, step)` 分段替换，不覆盖其它 step。
- **P2 最终对账**：`assistant/message` 作为该 step 最终真相；与已流式文本不一致时发 `text_replace` 整段修正（丢中间片/乱序/改写均可修复）；按 `(turn, step, attemptId, index)` 去重增量，丢弃迟到增量与重复完整消息；step 隔离避免旧 step 残留抑制新 step 正文。
- **P3 结构/配置/性能**：拆分为 `dsh_stream_bridge.py`、`dsh_stream_state.py`、`resources/dsh_stream_bridge.js`；新增 `GEN_DSH_STREAM_MODE`（`auto`/`bridge`/`off`）与 `GEN_DSH_STREAM_COALESCE_MS`（默认 30ms，首片立即发送，工具/修正/done 前强制刷新）；增加插件安装、首个增量生效、降级非流式日志；保留 `_map_events` 等兼容入口。

## 1.1.8 (2026-12-19)

### 新增：DSH 真流式输出（实时文本增量桥接）

- **根因**：dsh 运行时内部有瞬态流式帧 `agent/assistant-stream`（`text-delta` / `reasoning-delta` / `tool-call-delta` 等，Web/Desktop 客户端据此逐 token 渲染），但官方 Python SDK 的 `sdk` profile（`sdk-jsonrpc-server`）只转发持久 `session/event`，不转发该瞬态帧；适配层此前只从 step 结束后的完整 `assistant/message` 取文本 → 页面表现为整段一次性输出。
- **修复**：启动 dsh 时通过 `--patch` 注入纯 ESM 小插件（`codeforge-stream-bridge.mjs`，写入 `$DSH_HOME/patches/`），监听 `agent/assistant-stream`，把 `text-delta` 帧包装成 `session.event` 形状的 JSON-RPC 通知写到 stdout；Python 侧 `_session_event_forwarder` 原样接收，`_map_events` 映射为 `delta`（真 token 级流式），并在该 step 的完整 `assistant/message` 到达时跳过已流式输出的正文、只保留 `tool-call` 工具事件。写盘失败 / 插件缺失时回退旧行为（step 结束整段输出），不阻断对话。
- 仅依赖 dsh 核心的 `agent/assistant-stream` 事件与 `--patch` 本地插件加载能力（0.2.2rc2 实测；0.3.x 源码核对一致）。
- **验证**：新增 8 项单元测试（流式映射、正文去重、无桥接回退、启动期 patch 注入）；全量 **361 OK**；打包版 dsh runtime + 本地假 Messages SSE 网关端到端实测，文本增量按 0.5s 间隔实时到达且最终正文不重复。

### 基座 SDK 升级与兼容性记录

- Codex Python SDK 和 CLI 从 `0.172.0` 升至 [`0.179.0`](https://pypi.org/project/openai-codex/0.179.0/)，DeepSeek Harness SDK 和运行时从 `0.2.2rc2` 升至 [`0.3.0rc2`](https://pypi.org/project/deepseek-harness-sdk/0.3.0rc2/)。
- **适配原则**：保留现有调用方式。仅在确认 SDK 变化影响现有对接时调整适配代码，并为受影响的路径补充回归测试。上游新增可选字段或参数本身不触发适配。
- 新版依赖在独立 Python 3.12 环境中通过依赖检查和 353 项单元测试。使用真实 CLI 和本地模拟模型接口验证了两个基座的启动、流式回复、用量事件、重启续聊和旧版会话恢复，另验证了 DSH 自定义 OpenAI 兼容路由。未验证真实模型触发的工具调用、审批和用户提问。
- 后续复查点：Codex 新增 `client_turn_id` 和 `thread/sample/textDelta`，当前未依赖已移除的 `WebSearchProvider`。DSH 新增可选 `time_zone` 和恢复参数 `permission_mode`；省略后者会保留历史会话权限。若发现恢复后的实际权限与请求档位不符，优先复现并修正该路径。

## 1.1.7 (2026-12-17)

### 修复

- DSH 启动任务持有同一事件循环内的 DSH_HOME 启动锁。调用方取消后可立即退出，重试会等待原启动结束及迟到实例回收。排队期间已取消的请求不再启动子进程。
- `close()` 对进行中的启动仅等待 `spawn_close_wait` 秒（默认 1 秒）。等待超时或外层取消不会取消后台回收任务。超时返回时仍可能有未完成的启动线程。
- 新增同一运行时及跨运行时重试、排队取消、关闭超时和关闭期间取消的回归测试。

## 1.1.6 (2026-12-17)

### 修复：DSH 运行时启动与关闭/取消/切换处理器的并发竞态（1.1.5 审查 P1）

- **启动中 `close()` 导致子进程泄漏**：`_ensure_started` 改为创建受追踪的
  `_spawn_harness` 任务（`_spawn_tasks`）；启动完成后在池锁内复查
  `_closed` / `slot.stale`，命中则关闭刚拉起的实例并抛 `DshError`，不再把
  已脱离运行时池的实例赋给槽位。`close()` 在池锁内快照并**限时等待**进行中的
  启动任务落地（`spawn_close_wait`，默认 1.0s；超时后启动任务仍会自行回收），
  关闭返回前不残留存活实例。
- **启动中取消等待导致迟到实例泄漏**：`_spawn_harness` 用
  `asyncio.shield(run_in_executor)` 等待后台线程；任务被取消时登记
  `_discard_late_spawn` 收尾任务（纳入 `_closing_slots`），等线程落地后立即
  关闭实例，不再因 `to_thread` 无法取消而丢失结果。
- **启动中处理器切换**：忙槽位已标 `stale`，启动完成时被识别并关闭旧实例；
  `_acquire` 失败清理路径移除未启动的 stale 槽位，避免残留活跃池/退役表。
- 抽取 `_close_harness()` 供槽位关闭与迟到实例回收复用；`_close_slot` 行为不变。
- 新增 5 项生命周期回归测试：`test_close_during_spawn`、
  `test_close_waits_for_starting_slots`、`test_cancel_during_spawn`、
  `test_handler_change_during_spawn`、`test_no_live_process_after_close`；
  全量 **348 OK**。

## 1.1.5 (2026-12-17)

### 修复：DSH 退役槽位关闭遗漏、旧进程审批归属（1.1.4 审查 P1）

- **P1 `Runtime.close()` 遗漏退役忙碌槽位**：新增 `_retired_slots` 统一登记
  「已从活跃 `_slots` 摘除但仍被进行中会话占用」的过期槽位；`_acquire` 跳过
  stale 槽位时登记，`_release` 释放归零时移除，`close()` 同时关闭活跃槽位与
  退役槽位（此后旧会话再释放为空操作）。池淘汰关闭改走 `_schedule_close`，
  统一纳入 `_closing_slots` 等待。
- **P1 旧进程审批请求被新 Handler 接管**：`_start_approval_pump(harness,
  ui_handler)` 在**启动时**绑定 `ui_handler.dsh_approval_handler`，不再每次请求
  动态读取全局 `_user_input_handler`。旧进程 A 的 `approval/request` 始终交给
  启动期处理器 A；A 已解除桥 / 关闭时 fail-closed 返回 `cancelled`（未绑定
  处理器时 `rejected`）。与 `on_user_question` 的进程级绑定语义一致。
- 测试：更新 `test_approval_pump_uses_spawn_handler`（旧进程请求不落到新桥），
  新增 `test_close_closes_retired_busy_slot`、
  `test_close_closes_stale_busy_slot_after_handler_switch`；全量 **343 OK**。

## 1.1.4 (2026-12-17)

### 新增：交互可观测性与文档（1.1.3 审查 P2 / 设计细节）

- **孤儿事件泵任务可观测**：新增 `orphan_pump_stats()`（并从包根导出），
  返回 `orphan_tasks_current` / `orphan_tasks_total` / `orphan_tasks_recovered`
  / `pump_close_timeouts` 以及 `items` 明细（task 名、backend、turn_id、
  创建时间、存活时长 age_ms、超时原因、是否存活）。
  `ConversationRunner.stats()` 新增 `orphan_pump` 字段；
  `_TurnEventPump` 接收 `backend` / `turn_id` 供孤儿登记使用；任务最终退出时
  计入 `orphan_tasks_recovered` 并清理明细。
- **交互语义文档澄清**：`SessionManager.resume_detailed()` 与 README 明确区分
  「运行时级 `user_input_handler`（保持/关闭/更新）」与「会话级
  `allow_user_input`（本会话是否允许触发交互；未指定 handler 时为 False、不
  继承上一轮）」，以及取消语义与孤儿任务查询方式。
- 新增 `test_orphan_task_metrics` 回归测试，全量 **341 OK**。

## 1.1.3 (2026-12-17)

### 修复：取消与审批竞态、DSH 忙槽位处理器切换（1.1.2 审查发现）

- **取消后仍可能批准权限申请（P0）**：
  - `ConversationRunner.cancel()` 接受取消时立即 `bridge.abort()`（先于设置
    取消事件并返回），取消返回后任何迟到回答都会被拒绝；SDK 侧阻塞的
    审批/提问线程同步唤醒并拿到取消/拒绝结果。
  - `answer_user_input()` 增加 `active["event"].is_set()` 与
    `bridge.aborted` 检查；`UserInputBridge.answer()` 在锁内检查 `_aborted`，
    与 `abort()` 用同一把锁确定先后顺序：取消先落定则一律拒绝，回答先落定
    则视为取消前已提交（无法事后撤销）。
- **DSH 忙槽位切换处理器后继续复用旧配置（P1）**：
  - `_Slot` 新增 `stale` 标记；`set_user_input_handler()` 对空闲槽位立即摘除
    并关闭，对 `inflight > 0` 的槽位标记 `stale`（不打断本轮）。
  - `_release()` 在 `inflight` 归零且 `stale` 时按身份摘除并后台关闭；
    `_acquire()` 遇到 `stale` 槽位绝不复用而是另建新槽位（同 key 不冲突），
    旧槽位释放时也不会误删新槽位；`close()` 会等待后台关闭任务收尾。
- 新增 9 项回归测试（取消后迟到回答、跨线程取消、桥立即中止、并发
  cancel/approve 序列化、DSH 忙槽位 stale / 释放关闭 / 新会话不复用等），
  全量 340 OK。

## 1.1.2 (2026-12-17)

### 修复：用户输入（1.1.1 审查发现的两项问题 + 交互开关语义）

- **DSH 第二轮审批 / 提问失效（P1）**：`UserInputRouter` 改由
  `SessionManager` 持有（`user_input_router()`），生命周期与 RuntimePool 槽位
  一致——同一运行时跨轮次复用同一个 Router，dsh 启动期绑定的
  `on_user_question` 与审批泵方法引用不会因轮次结束而指向已废弃的旧对象；
  每轮只替换 Router 上的 `UserInputBridge`；槽位被池淘汰时 Router 一起释放。
  `ConversationRunner` 移除自维护的 `_ui_routers` 表。
- **事件泵关闭超时失效（P1）**：`_TurnEventPump.aclose()` 改用
  `asyncio.wait(timeout=...)`；此前 `asyncio.timeout` 包 `await task`，遇到
  持续吞 `CancelledError` 的任务会被无限拖住。超时后放弃等待、登记孤儿任务
  （保留引用 + done 回调收尾）、置 `close_failed`，Runner 据此
  `pool.invalidate` 废弃该运行时。
- **交互模式切换（开→关）残留处理器**：
  - `SessionManager` 用哨兵区分 `user_input_handler`：未指定 = 保持原配置、
    显式 `None` = 关闭、对象 = 启用/更新；`ConversationRunner` 每轮显式下发
    （不允许交互时传 `None`）。
  - DSH `set_user_input_handler`：处理器身份变化（含非空→非空）即关闭空闲
    槽位让下次 spawn 重新绑定；审批泵每次请求动态读取当前处理器。
  - Codex 非交互恢复线程时显式覆盖回默认审批档位（避免恢复出上次的
    on-request + user 审批策略，被 SDK 默认处理器自动 accept）。
- **测试**：新增 8 项回归（DSH 同 Router 第二轮审批 / 提问、审批泵动态读处理
  器、处理器变更关闭空闲槽位、SessionManager 未指定/None/对象语义、交互开关
  True→False→True、False→True、吞取消任务关闭限时），全量 **331 OK**。

## 1.1.1 (2026-12-17)

### 修复：用户输入（1.1.0）三项审查问题

- **同会话并发排队时审批路由被抢占（P0）**：`ConversationRunner.stream()` 改为
  成功获取会话独占租约**之后**再 `set_bridge`；此前排队中的下一轮会在等待
  租约时就覆盖会话级路由，把正在执行轮次的审批请求路由到自己（A 等审批、
  B 等租约互相干等）。同时路由随最后一条活跃轮次结束回收（避免 `_ui_routers`
  随历史会话无限累积）。
- **审批等待期间取消的循环等待（P1）**：`_TurnEventPump.next()` 收到取消信号
  时先 `bridge.abort()` 唤醒阻塞在 handler 上的 SDK 线程，再关闭事件泵任务；
  此前 abort 排在外层 `finally`，当 SDK 收尾又依赖审批线程退出时形成
  「pump 等流收尾 → 流等审批线程 → 审批线程等 abort → abort 等 pump」死锁。
  `_TurnEventPump.aclose()` 同步加入 `close_timeout` 限时保护。
- **审批参数严格类型校验（P1）**：`codex_decision` / `dsh_approval_response`
  对 `approved` 只认 bool（或 None + 文本回答），`"false"` / `1` / `[]` 等
  非布尔值一律按拒绝（`decline` / `rejected`），不再因真值判断被误当允许；
  `UserInputBridge.answer()` 入口对非 bool 的 `approved` 抛 `ValueError`。
- **测试**：新增 6 项回归（同会话排队不抢桥、排队轮次取消不影响活动审批、
  SDK 清理依赖审批线程时的取消不死锁、事件泵关闭限时、非布尔审批值、
  路由回收），全量 323 OK。

## 1.1.0 (2026-12-17)

### 新增：用户输入（权限申请 / 提问）

- **统一事件协议新增两个事件类型**：
  - `user.input.request`：Agent 需要权限或有问题要问用户，事件流**暂停等待**
    回答（`data` 含 `request_id` / `kind=approval|question` / `question` /
    `detail` / `options` / `questions` / `tool` / `allow_session`）。
  - `user.input.resolved`：用户已提交回答（`request_id` / `approved` /
    `answer` / `answers`）。两者均写入 TurnJournal，可回放。
- **`TurnRequest.allow_user_input`（默认 False）**：仅显式开启时才向基座注入
  用户输入桥；无人值守任务保持关闭，行为与旧版逐字一致。
- **新增 `agent_harness.user_input` 模块**：
  - `UserInputBridge`：每轮一个，SDK 线程阻塞 `request()` 等回答，事件循环线程
    （或 HTTP 线程）用 `answer()` 提交，轮次结束/取消 `abort()` 唤醒；
  - `UserInputRouter`：挂到 runtime 上的稳定回调，按当前轮查找桥；无桥时
    fail-closed（审批拒绝 / 提问驳回）；
  - 归一化函数：`codex_approval_payload` / `codex_decision` /
    `codex_question_payload` / `codex_question_response` /
    `dsh_question_payload` / `dsh_question_response` /
    `dsh_approval_payload` / `dsh_approval_response`。
- **`ConversationRunner`**：
  - `stream()` 在 `allow_user_input=True` 时创建桥并经 `SessionManager` 把
    路由传给 runtime；新增 `_TurnEventPump` 合并 SDK 事件流与用户输入队列
    （可取消；等待用户期间不打断上游事件流）；
  - 新增 `answer_user_input(turn_id, request_id, approved=?, answer=?, answers=?,
    owner=?, key=?)`（线程安全）与 `has_pending_user_input(turn_id)`；
  - `SessionManager.resume_detailed(..., user_input_handler=?)` 把处理器随
    runtime 构建下发 / 动态同步，并传 `allow_user_input` 给 `runtime.session`。
- **codex 基座**：交互式会话以 `approval_policy=on-request` +
  `approvals_reviewer=user` 创建/恢复线程（新建与续接都覆盖）；审批请求
  （commandExecution / fileChange）与 `item/tool/requestUserInput` 都经桥
  提问，支持「允许一次 / 本会话允许 / 拒绝」（`acceptForSession`）。
  `CodexAgent.set_user_input_handler()` 支持运行中动态挂载 / 恢复默认处理器。
- **dsh 基座**：处理器存在时以 `on_user_question` + `approval_requests=True`
  启动子进程，并启动 `dsh-approval-pump` 线程消费 `approval/request` 队列；
  提问/审批都经桥；中止时按原生语义返回 `{"cancelled": true}` /
  `{"outcome": "cancelled"}`。`DshRuntime.set_user_input_handler()` 在处理器
  有无变化时重建空闲槽位。

### 测试

- 317 OK（新增 `tests/test_user_input.py`：负载/回答归一化、桥与路由的
  阻塞/取消/fail-closed、ConversationRunner 回答后继续、等待中取消、
  默认关闭不下发处理器、dsh 审批泵）。

## 1.0.2 (2026-12-17)

### 修复

- **dsh 后端补齐 `usage.model_context_window`**：dsh 运行时 usage 事件不带
  上下文窗口字段，`DshCallRecord` 也没有该属性 → `normalize_usage` 后
  usage 缺少 `model_context_window`，平台对话页只能回落档位当分母（与 codex
  基座口径不一致）。现在 `DshBackend.ask()` 按路由声明的同一口径（模型目录
  条目 `context_window` 优先，回落顶层 `model_context_window`，都没有则不填）
  写入 `DshCallRecord.model_context_window`，随 `usage.updated` /
  `turn.completed` / checkpoint 的 usage 一起下发。
- 新增 `_resolve_context_window(cfg, model)` 辅助函数（与
  `_render_route_patch` 写 `contextWindow` 的取值口径一致）。

### 测试

- 308 OK（新增 `TestDshUsageContextWindow` / `TestDshUsageContextWindowAsync`：
  目录优先与顶层回落、`normalize_usage` 透传、`stream_events` 的
  `usage.updated` 带窗口）。

## 1.0.1 (2026-12-17)

1.0.0 发布后自查发现的缺陷修复，公共 API 与承诺范围不变。

### 修复

- **`TerminalPolicy.resolve()` 外部取消时漏掉显式关闭**：`_drain` 在外部任务
  取消时直接抛 `CancelledError`，`close()` 不在 `finally` 里就被跳过，上游
  生成器的 `finally`（释放锁 / 后台任务 / SDK 资源）只能等 GC——与 1.0 承诺的
  「显式关闭上游流」相悖。改为 `try/finally` 保证一定关闭。
- **`TerminalStream` 在 `GeneratorExit` 期间可能再抛新异常**：所在异步生成器被
  关闭时若终态是失败/取消，`__aexit__` 会走 `resolve()` 抛异常，导致
  "async generator ignored GeneratorExit"。改为 `exc_type is not None` 一律只
  关闭、不抛。
- **契约测试遇终态后阻塞的后端会挂死**：`test_at_most_one_terminal_event` /
  `test_events_follow_protocol` / `test_strict_contract_rejects_missing_terminal`
  直读原始流且无超时。新增 `raw_stream_timeout`（默认 30s）与
  `_with_raw_timeout()`，阻塞后端现在**快速失败**并给出明确原因。
- **契约自测存在假绿灯**：`_problems()` 只取用例名，断言 `any("xxx" in p)` 会
  因「因别的原因失败」而误判通过。改为带上完整失败原因，并把阻塞用例的断言
  收紧到「必须是超时原因」。
- **`test_early_exit_closes_upstream` 形同虚设**：原来只验证再 `aclose()` 不抛
  异常。改为断言异步生成器的 `ag_frame is None`（真正被关闭）。
- 清理 `conversation.py` 中已不再使用的 `HarnessTurnFailedError` 导入。

### 测试

296 → 300 全过（新增：外部取消时仍显式关闭上游、`GeneratorExit` 不再抛新异常、
阻塞后端快速失败、提前退出关闭断言）。

## 1.0.0 (2026-12-17)

首个稳定版。**自本版起公共 API 纳入兼容性承诺**：同一主版本内不破坏签名与已
文档化的行为语义；确需变更时走「新增 + 弃用期」，不直接删除。

### 兼容性承诺

- README 新增「公共 API 稳定性（1.0 起）」章节，明确 Stable / Internal 分级：
  `AgentRuntime` / `AgentSession` / `AgentEvent` / `EventType` /
  `ConversationRunner` / `TurnRequest` / `StepRunner` / `StepRequest` /
  `StepOutcome` / `TurnJournal` / `RuntimePool` / `ExecutionPhase` /
  `TerminalPolicy` / `TerminalStream` / 异常层级与 `classify_error()` 返回值 /
  事件序号规则 / 终态语义 均为 **Stable**；SDK 适配与 `_` 前缀实现为 **Internal**。
- **不纳入承诺**：底层 SDK 行为与异常、模型输出内容、性能数值、Journal 容量
  上限、回放结果里的 `owner` / `key` 内部字段。
- 新增 `tests/test_public_api.py`（20 项）：把承诺变成可执行守卫——Stable 导出
  必须存在且列入 `__all__`、异常层级与 `kind` 不得漂移、`classify_error()` 返回
  值不得超出承诺集合、事件 wire 往返无损、事件类型 wire 值固定、协议版本钉死、
  回放字段集合固定、首个终态生效、失败终态绝不判成功、Runner 公共方法与签名
  不得缺失。破坏任意一条即测试变红。

### 修正

- `classify_error()` 文档补全：此前只列了 `cancelled / timeout / not_started /
  config / parse / harness / fatal`，遗漏了实际会返回的 `failed` /
  `incomplete` / `duplicate`。1.0 承诺前把文档改准，避免调用方按文档写分支
  漏判。

### 已知限制（1.0 范围外）

- 真实 Codex / DSH 双基座的长时间运行与并发压测**尚未执行**；本版的正确性
  建立在 296 项单测 / 故障矩阵 / 契约自测之上。第三方后端可用
  `agent_harness.testing.BackendContract` 自验。
- 平台侧（`mydjangovue`）尚未同步 1.0.0 wheel，执行器镜像需手动重建。

## 0.9.1 (2026-12-17)

### 第三方后端契约测试工具 + 公共 API 稳定性声明

- 新增 `agent_harness.testing.BackendContract`（unittest 基类）：第三方后端只需
  实现 `create_backend()` 即可自验。覆盖运行时启停、会话异步上下文管理器、事件
  协议（类型合法 / 序号递增）、**至多一个终态**、缺失终态被 strict 契约拒绝、
  首个终态处停止消费、提前退出后显式关闭上游流、usage 可解析、工具事件结构、
  `cancel()` 可用。可覆盖 `prompt` / `session_kwargs` / `check_ask` /
  `check_cancel`。
- `TerminalStream` 语义修正：消费方**主动**提前退出（上游未耗尽）时只负责显式
  关闭，不再抛「缺失终态」——放弃本轮是消费方的选择，不该被当成契约违反；
  只有上游流自然耗尽却无终态才判为 `HarnessIncompleteTurnError`。
- README 新增「公共 API 稳定性（1.0 起）」章节：明确 Stable / Internal 分级与
  承诺范围（签名、事件字段、异常层级、序号规则、终态语义），并列出**不纳入
  承诺**的部分（底层 SDK 行为、模型输出、性能数值、Journal 容量上限）。
- **测试**：270 → 276 全过（新增 `tests/test_testing_contract.py`：合规后端全绿，
  多终态 / 序号倒退 / usage 不可解析 / 缺 cancel 四类违规均被对应用例抓出）。

## 0.9.0 (2026-12-17)

### 终态策略统一（TerminalPolicy）

0.8.x 时终态处理分散在 `events.py`（以**最后一个**终态为准）、`conversation.py`
（首个终态 + 异常恢复）、`steps.py`（结果提取 + 成功截断）三处，改一处另一处
就漏。本版把规则收进新模块 `terminal.py`，两个 Runner 共用同一套实现。

新增 `agent_harness.terminal`：

- `TerminalPolicy`——终态策略核心：首个终态生效 / 事件过滤 / 一致异常 /
  缺失终态 / 限时 drain / 显式关闭。需要自定义取数方式（如可取消取数）的
  消费方直接用它。
- `TerminalStream`——即用封装：`async with TerminalStream(source) as events`，
  `async for` 只产出首个终态及其之前的事件，退出时完成 drain + 一致异常 +
  显式关闭。
- `TERMINAL_EVENT_TYPES` / `DEFAULT_DRAIN_TIMEOUT`（有测试防与事件层漂移）。

### 修复（0.8.4 独立包评审的三个问题）

- **StepRunner 不再把失败执行当成功返回**：底层先 `turn.failed` /
  `turn.cancelled` 又补发 `turn.completed` 时，此前 `iter_session_events` 以最后
  一个终态为准不抛异常，`run_chat` 又在 `completed` 处 `break`，于是失败执行
  返回了成功 outcome。现在失败 / 取消终态一定抛异常，不返回 outcome。
- **异常类型与已提交终态一致**：`failed → cancelled` / `cancelled → failed`
  这类矛盾终态下，抛出的异常类型必须与 Journal / 指标一致（此前 Journal 记
  `failed` 却抛 `HarnessCancelledError`）。类型一致时**原样抛出**上游异常
  （保留 `TimeoutError` / `HarnessIncompleteTurnError` 等原始分类），冲突时抛
  「与终态一致的异常」并用 `raise ... from` 异常链保留原始诊断信息。
- **返回前显式关闭上游流**：不再依赖 GC 时机，`run_chat` 返回时上游生成器的
  `finally` 已执行完（释放锁 / 后台任务 / SDK 资源），避免下一次调用撞上未
  完成的清理。
- **失败后上游阻塞及时失败**：`StepRunner.run_chat` 新增 `drain_timeout`
  参数，终态后阻塞按宽限超时兜底，不再无限期等待。

### 测试

248 → 270 全过。新增 `tests/test_terminal.py`（15 项策略单测）+ 两个 Runner 的
接入回归（StepRunner 失败/取消后补 completed、失败后阻塞、返回前关闭流；
ConversationRunner 两种矛盾终态的异常一致性；两个 Runner 规则一致性防漂移）。

## 0.8.4 (2026-12-17)

### 修复（0.8.3 独立包评审：终态策略 / 异常分类 / 阶段化失败 / 指标守恒）

- `ConversationRunner`：
  - **终态后不再接受事件**：收到 `turn.completed` 即停止消费底层流，行为异常的
    SDK 在 done 之后补发的 `text.delta` / 工具事件 / 重复终态一律丢弃，不再污染
    最终正文与 Journal（此前 `hellolate` 式的正文污染）。成功、失败、取消三条
    终态路径策略统一：首个终态生效。
  - **保留原始异常类型**：终态事件交付后把上游流走完（丢弃事件）以取回它自己的
    终态异常并原样抛出，调用方 `except TimeoutError` /
    `except HarnessIncompleteTurnError` 不再拿到被统一重构成的
    `HarnessTurnFailedError` 壳。新增 `TERMINAL_DRAIN_GRACE`（默认 5s）与
    `terminal_drain_grace` 构造参数：上游在终态后阻塞时超时兜底，绝不挂死本轮。
  - **阶段化失败事件**：新增 `ExecutionPhase`（acquire / startup / resume /
    skills / streaming / checkpoint / cleanup）。流外阶段（acquire / resume /
    skills / checkpoint 等）失败现在也补发 `turn.failed` / `turn.cancelled`
    终态事件，`data["phase"]` 标明阶段、`data["error_type"]` 标明原始异常类型，
    原始异常随后原样抛出。此前 checkpoint 写入失败只有 Journal 状态、没有事件。
  - **中断计入指标**：新增 `turns_interrupted`（消费方提前关闭生成器时计入），
    `stats()` 新增 `turns_running`，满足
    `turns_started == completed + failed + cancelled + interrupted + running`。
- `StepRunner`：
  - **终态策略与 `ConversationRunner` 统一**：收到 `turn.completed` 即停止消费，
    行为异常的 SDK 在 done 之后补发的 delta / 工具事件 / 重复终态不再污染
    `outcome.content` / `reply` / `usage`，也不再外发给 `on_event`。
- **测试**：237 → 248 全过（新增 completed 后 delta / 重复 completed /
  completed 后 failed / 保留 TimeoutError / 保留 IncompleteTurnError /
  checkpoint 失败带 phase / interrupted 指标 / 指标守恒 / 终态后会话清理 /
  终态后上游阻塞不挂死 / StepRunner 终态策略）；`DoubleTerminalChat` /
  `LateEventChat` 补齐 `__aexit__`，消除「关闭会话失败」日志噪音。

## 0.8.3 (2026-12-16)

### 修复（0.8.2 复查：轮次内部状态一致性）

- `ConversationRunner`：
  - **事件规范化**：所有对外产出（含 `session.checkpointed` / `turn.completed`
    / `turn.cancelled`）统一使用请求的 `turn_id` 与从 1 连续递增的 `sequence`
    （不再透出底层 SDK 的空/外部 turn_id 或不连续序号）。
  - **最终正文兜底**：底层 `turn.completed` 未带正文时，用已收到的 `text.delta`
    拼接作为最终回复，写入 `session.checkpointed.reply`、上下文摘要、Journal
    `result.reply` 与最终 `turn.completed.data.text`。
  - **终态承诺前移 / 取消闭环**：收到完成终态后立即移出活跃表（checkpoint 期间
    及 `turn.completed` 事件内调用 `cancel()` 返回 `False`）；取消/失败终态的
    Metrics 与 Journal 在交付终态事件之前完成，消费方收到 `turn.cancelled` /
    `turn.failed` 后立即 `aclose()` 也不会漏记或改写终态。
  - **重复 turn_id 拒绝**：新增 `DuplicateTurnError(HarnessError)`；活跃轮次或
    Journal 已留存的 `turn_id` 再次执行时直接拒绝，不污染原记录。
  - **终态唯一（复查修复）**：底层先发 `turn.failed` / `turn.cancelled` 又发
    `turn.completed` 时，收到第一个终态事件即停止消费后续事件并按该终态抛异常。
    修复前一轮会被计两次（failed + completed）、Journal 终态被静默改写成
    `completed`，且失败轮次的上下文仍会照常 checkpoint 落盘。
- `TurnJournal`：
  - **快照隔离**：写入（事件/结果）与读取（summary/events/result）均深拷贝，
    调用方修改返回值不会影响内部保存的数据。
  - **序号缺口识别**：`get(after_seq>0)` 除容量截断外，也会识别返回事件未从
    `after_seq+1` 连续递增的缺口并置 `reset_required=True`；新增 `has(turn_id)`。
  - **深拷贝兜底（复查修复）**：字段不可 `deepcopy` 时退化为浅拷贝——旁路日志
    不得因某个字段不可拷贝而打断主流程或让回放接口 500（0.8.3 初版会抛
    `TypeError`，属回归）。
  - **淘汰后 finish 不抛错（复查修复）**：`finish()` 目标记录已被淘汰时补建空
    归属记录，不再因 `TurnRecord` 缺 `owner` / `key` 抛 `TypeError`。
  - **游标超前识别（复查修复）**：`after_seq` 超出日志已知最大序号时置
    `reset_required=True`，客户端不再把「游标错乱」误判成「没有新事件」。
- **测试**：224 → 237 全过（新增 turn_id 统一、delta-only 回复兜底、完成事件内
  取消、取消事件后立即关闭统计、重复 turn_id 拒绝、终态指标/事件 exactly-once、
  Journal 快照隔离、序号缺口、游标超前、不可拷贝负载、淘汰后 finish、双终态与
  取消后迟到事件用例）。

## 0.8.2 (2026-12-16)

### 增量回放与故障测试

- `journal.TurnJournal`：
  - 回放结果新增 `first_sequence`（当前保留事件的最小序号）与
    `reset_required`（客户端 `after_seq` 已落在被截断淘汰的区间、必须重新
    拉取完整快照的标记），供平台做 `afterSeq` 增量续传与截断自愈。
  - 首次完整快照（`after_seq=0`）即使发生截断也不置 `reset_required`，
    由调用方按 `truncated` + 终态 `reply` 兜底。
- **故障矩阵测试**（`tests/test_fault_matrix.py`）：
  - 运行时：异常退出补失败终态并恢复、空闲回收与新请求竞争、容量等待超时、
    重建过程取消不泄漏槽位；
  - 聊天通信：连续取消幂等、完成后取消不降级、收到 done 后提前关闭仍记成功；
  - 数据一致性：双增量读者序号连续不重叠、截断后要求重置、journal 并发读写；
  - 工作流：步骤中途取消关闭上游、超时参数透传、中途切换基座/模型、
    失败后用新线程重试、空回复完成由平台产物守卫判定。

## 0.8.1 (2026-12-16)

### 修复（0.8.0 复查）

- `ConversationRunner`：
  - **排队/获取租约阶段取消或外部任务被取消时回收租约**：`_acquire_session`
    失败路径检查 `__aenter__` 是否已拿到租约，已拿到则调用 `__aexit__` 释放
    池槽位，避免会话永久卡在 busy；不再吞掉外层任务的取消信号（辅助等待任务
    改为取消 + 回调消费异常）。
- `events.iter_session_events`：
  - 原生 `stream_events()` 自身抛错且未产出终态时，先补发 `turn.failed` 事件
    （保留原异常类型与消息）再上抛，保证严格终态契约与事件回放一致。
- `journal.TurnJournal`：
  - `owner` / `key` 查询改为严格匹配：未记录归属的条目不再被带归属条件的
    查询命中。

## 0.8.0 (2026-12-16)

### 新增：执行可靠性 · 取消闭环 · 回放 · StepRunner

- **未知终态状态严格失败兜底**（`events.py`）：`done` 的 `status` 只接受
  `completed / success / succeeded`（缺省/空按 completed，兼容 DSH 不带 status）；
  `unknown / incomplete / aborted / expired / rejected` 等未知值产出 `turn.failed`
  （`error_type=unknown_status:<status>`，保留原始 `status`），严格模式抛
  `HarnessTurnFailedError`；原生 `stream_events` 缺失终态时也补发 `turn.failed`。
- **`TurnJournal`（`journal.py`）**：有界内存轮次日志（200 轮 / 每轮 2000 事件），
  记录 owner/key/status/events/result；支持 `after_seq` 增量回放、owner/key 校验、
  超限截断标记、只淘汰已结束轮次；`ConversationRunner.stats()` 暴露 journal 统计。
- **`ConversationRunner`**：
  - `TurnRequest.turn_id`（空则自动生成）；`cancel(turn_id, owner=, key=)` 线程安全
    请求取消活跃轮次（产出 `turn.cancelled` 后抛 `HarnessCancelledError`，不 checkpoint）；
  - `turn_events(turn_id, after_seq=, owner=, key=)` 回放；`active_turns()`；
  - 全轮次事件/终态写入 journal；`session.checkpointed` 携带 `turn_id`。
- **`StepRunner`（`steps.py`）**：工作流单轮执行统一内核
  `StepRequest / StepOutcome / StepRunner`；`run_chat()` 供已建会话的容器执行器与
  Django 工作流共用（事件消费、终态、结果/usage/工具汇总、TaskContext 注入、可选技能），
  `StepRunner(scope).run()` 供 `TaskAgentScope` 调用方直接使用。
- **测试**：188 → 207 全过（新增 `test_journal.py`、`test_steps.py`、`test_matrix.py`
  兼容性矩阵，以及未知状态 / 取消 / 回放回归用例）。

## 0.7.1 (2026-12-16)

### 修复（0.7.0 复查）

- `ConversationRunner`：
  - **提前关闭 / 取消时显式关闭底层事件流**：`stream()` 在 `finally` 中先
    `aclose()` 本轮事件迭代器再关闭 chat；`events.iter_session_events` 同样在
    `finally` 关闭原生 `stream_events()` / 兜底 `iter_agent_events()` 迭代器，
    避免消费方中途断开后后台轮次继续跑。
  - **成功指标结算时机**：checkpoint 成功后先记 `turns_completed` / 耗时 / 首 token
    指标，再产出 `session.checkpointed` / `turn.completed`；消费方收到终态事件即停止
    迭代时不再漏记成功或误记为失败。
  - `apply_skills` / `enforce_skill_selection` 返回非 dict 时降级为
    `supported=False`（不再在后续 `.get()` 处抛 `AttributeError` 打断整轮）。
- `handoff.TaskContext`：`from_dict()` / 构造时对非法或非正 `version` 容错回落
  `TASK_CONTEXT_VERSION`（兑现「永不抛」约定，坏状态不会让 `checkpoint` 失败）。
- 测试：185 → 188 单测全过（新增提前关闭事件流关闭/指标结算、非 dict 技能结果、
  TaskContext 非法版本用例）。

## 0.7.0 (2026-12-16)

### 新增：ConversationRunner · 结构化任务上下文 · 可观测性

- **`conversation.py`（核心）**：新增 `ConversationRunner` / `TurnRequest` 统一对话轮次
  编排（本地 Django 与容器 `executor_server` 共用同一实现）：
  - 池租约（含获取超时）→ `resume_detailed` → 任务上下文 / 历史回放 / 滚动摘要注入
    → 技能注入与逐轮收敛 → 统一事件流（strict 终态）→ checkpoint → 事件顺序；
  - **结构化输入**：`TurnRequest(prompt, history, skills, timeout, task_context)`；
    `prompt` 始终是用户原文，`history` 独立传入（不再用中文字符串标记猜测是否含历史）；
  - **done 顺序**：checkpoint 成功后才产出新事件 `session.checkpointed`，随后才产出
    `turn.completed`（业务层据此发前端 done）；失败 / 取消 / 缺失终态不落 checkpoint；
  - **会话 checkpoint 确认**：`session.checkpointed.data` 带 `history_applied`
    （历史回放已接收并处理）、`resumed` / `resume_reason`、`usage`、`chars`、`skills`、
    `duration_ms` / `first_token_ms` 等；
  - **技能收敛**收进包内（空列表也下发 `apply_skills` 清残留；`enforce_skill_selection`）；
  - **指标**：`ConversationRunner.stats()` 返回池快照 + 对话指标
    （turns / 恢复成功率 / 交接次数 / checkpoint 失败率 / 首 token 耗时 / 取消次数）。
- **`handoff.TaskContext`（0.7.0）**：结构化任务上下文（`objective` / `stage` /
  `notes` / `completed` / `artifacts` / `decisions` / `constraints` / `next_action`），
  `render()` 生成提示词块，`merge()` / `to_dict()` / `from_dict()`；
  `SessionState.task_context` 持久化、`ResumeResult.task_context` 返回、
  `checkpoint(..., task_context=...)` 传入（不传保留旧值）。
- **`events.py`**：新增 `EventType.SESSION_CHECKPOINTED = "session.checkpointed"`。
- **`pool.RuntimePool`**：
  - `pool.session(..., timeout=秒)` 租约获取超时（超时抛 `HarnessTimeoutError`，不残留 busy）；
  - `stats()` 新增 `idle` / `waiting` 与 `metrics`（acquires / acquire_timeouts /
    avg/max_acquire_wait_ms / factory 耗时统计 / rebuilds / evictions / idle_releases /
    unhealthy / stale_releases / created / factory_failures）；`stats(include_owners=False)`
    供健康接口脱敏展示。
- 测试：185 单测全过（0.6.2 为 160；新增 `tests/test_conversation.py` 与池超时/指标、
  TaskContext / SessionManager.task_context 用例）。

## 0.6.2 (2026-12-16)

### 修复（可靠性 · P0/P1）

- `pool.RuntimePool`：**修复重建期间取消导致槽位永久 busy 的卡死**。重建流程
  （含关闭旧 manager、建新 manager、写回槽位）整体纳入异常清理：任何失败/取消
  都复位 `busy`、摘除指向旧 manager 的槽位并唤醒等待者；新建未交付的 manager
  一并关闭，不再泄漏。
- `events`：统一**终态契约**（`iter_agent_events` / `iter_session_events` 默认
  `strict=True`）：只有 `turn.completed` 算成功；`turn.failed` /
  `turn.cancelled` 在事件下发后抛 `HarnessTurnFailedError` /
  `HarnessCancelledError`；流结束却没有任何终态事件时补发 `turn.failed` 并抛
  `HarnessIncompleteTurnError`。第三方/原生 `stream_events` 同样受约束。
- `errors`：新增 `HarnessTurnFailedError`（kind=failed）与
  `HarnessIncompleteTurnError`（kind=incomplete），导出到包顶层与
  `classify_error`。
- 测试：149 → 160 单测全过（新增重建取消卡死回归、失败/取消终态抛错、缺失终态、
  strict=False 兼容、原生 stream_events 终态校验，以及 `tests/test_contract.py` 契约测试）。

## 0.6.1 (2026-12-16)

### 修复（0.5.0 / 0.6.0 复查）

- `registry`：codex 的 `resume_requires` 补上 `model` —— resume 不透传 model，
  不比对会让「换模型」静默沿用旧线程的旧模型，也避免平台换模型后注入的历史
  回放被重复喂进旧线程。
- `session.resume_detailed`：指纹比对对 `skills` 做**严格元组比对**（空元组是
  「本轮不选技能」的有效值）。此前「空值不参与比对」导致 dsh 取消全部技能后
  仍续接带旧 `customSkillDirs` 的会话。
- `session.checkpoint`：`state.skills` 记调用方**传入**的技能根，而非适配器
  归一化后的 `chat._skill_roots` —— 否则下一轮指纹拿归一化值比原始入参永远
  不一致，同会话每轮都会新建。
- `pool.RuntimePool`：配置变更重建 manager 期间若池被 `close_all()`，关闭新
  manager 并抛错，避免泄漏一个不在池里的基座进程。
- `handoff.append_turn`：`max_chars=1` 时输出长度不再超限。
- 测试：146 → 149 单测全过（新增 skills 指纹 / checkpoint 入参 / 截断边界）。

## 0.6.0 (2026-12-16)

### 新增（P2 · 跨基座上下文恢复 / 全新会话可带上下文）

- `session_state.SessionState` 新增 `context: str = ""`：随会话状态持久化的
  业务上下文摘要（旧 `state.json` 缺该字段时回落空串，兼容存量）。
- `session.resume_detailed(...) -> ResumeResult`：返回 `chat` / `resumed` /
  `reason` / `previous_backend` / `previous_session_id` / `context`；原
  `resume()` 内部委托并仍返回 chat（旧调用零改动）。新建会话（换基座 / 换模型 /
  home 丢失 / import 失败）时 `context` 带回上一会话保存的摘要，供调用方作为
  首轮提示词前置上下文，实现跨基座 / 上下文丢失后继续。
- `session.checkpoint(..., context=None)`：`context` 传字符串=覆盖保存；
  不传/None=**保留**旧摘要（旧调用不会把摘要清空）。
- 新增 `handoff.append_turn(previous, user_text, assistant_text, max_chars=4000)`：
  滚动摘要纯函数（空白折叠、单条过长保留首尾、总量超限保留尾部）。
- 导出 `ResumeResult` / `append_turn` / `CONTEXT_DEFAULT_MAX_CHARS`。
- 测试：130 → 146 单测全过（新增 `tests/test_handoff.py`）。

## 0.5.0 (2026-12-16)

### 新增（P2 · 多会话并发池 RuntimePool）

- `pool`：新增 `RuntimePool` / `SessionLease`（导出到包顶层）。
  - 池化粒度 = **(owner, session key)**：每个会话独立 `SessionManager` →
    独立 `TaskAgentScope` / 基座进程；同会话串行，不同会话（同用户亦然）并行。
    解决此前「按用户一把锁」导致同用户多会话窗口排队的问题，同时隔离 codex
    `skills/extraRoots` 等进程级状态。
  - `pool.session(owner=..., key=..., config_fp=...)` 异步上下文：返回 `SessionLease`
    （`manager` / `rebuilt` / `config_fp`）；`config_fp` 变化时关闭旧 manager 并重建
    （磁盘 `SessionState` 与原生上下文保留，下次 resume 快路径）。
  - 容量：`max_per_owner` / `max_entries`（0 = 不限）；满了先淘汰空闲 LRU 槽位
    （关闭其 runtime），无空闲可淘汰则等待，绝不强杀正在跑的会话。
  - `release_idle()` 回收空闲超时槽位（跳过在跑的）；`invalidate(owner, key=None)`
    显式失效（空闲立即关闭，在跑的标 stale 于释放时回收）。
  - lease 体内抛出基座崩溃类异常（`TransportClosedError` 等名称特征 /
    `HarnessNotStartedError`）→ 释放时自动回收该 runtime，下次请求重建。
  - 可选同步 `health_check(manager) -> bool`：复用空闲槽位前校验，False/异常按失效处理。
  - `touch(owner, key=None)` 刷新活跃时间；`stats()` 返回可观测快照；`close_all()` 收尾。
- `backends.dsh`：DSH_HOME 级启动锁改为**模块级按 home 共享**（0.5.0 起
  RuntimePool 会为每个会话各建一个 `DshRuntime`，共享同一个 `DSH_HOME`；
  实例级锁挡不住跨 runtime 并发启动 `profiles/` 的竞态）。
- 测试：112 → 130 单测全过（新增 `tests/test_pool.py` 18 项）。

## 0.4.0 (2026-12-16)

### 新增 / 变更（P1 · 业务链路迁到统一事件，SDK 差异收回包内）

- `events`：`iter_session_events(chat, prompt, ...)` 会话级唯一入口 —— 优先走
  `chat.stream_events()`，第三方只实现旧 `stream()` 也能自动归一化；工具事件
  `data` 增加展示用 `title`（`运行命令 · …` / `修改文件 · …` / `调用工具 · …`，
  与旧 `summarize_thread_item` 同口径）与 `command` 字段。
- `skills`：新增 `enforce_skill_selection()`（纯回调，零 SDK 依赖）；`CodexSession`
  新增 `enforce_skill_selection(roots, keep_system_skills=...)` 方法（原先散在
  `executor_server/chat_service.py` 的私有 RPC 钻取整体收进包内）；`DshSession`
  同名方法返回 `supported=False`，业务侧不再 `if agent == "codex"`。
- `backends.dsh`：公开 `merge_endpoint_config`（`_merge_endpoint_config` 保留为别名）。
- `config`：新增 `config_fingerprint()` / `FINGERPRINT_FIELDS`（消除业务侧两份重复实现）。
- `errors`：统一基类 `HarnessError` + 子类 + `classify_error()`；`CodexServiceError`
  / `DshError` 改为继承它（旧捕获方式不变）。
- `capabilities`：新增 `event_stream` / `skills_at_session_start`；
  `SessionManager` 按后者决定技能根是否随会话创建传入（dsh=True / codex=False）。
- `TaskAgentScope.get()`：同一 scope 内收到**不同的显式 config** 时关闭旧基座并重建
  （config=None 仍沿用已有实例，不破坏旧调用）。
- 业务迁移：本地聊天、容器聊天、工作流步骤、Docker 执行器全部改走
  `iter_session_events()`；容器聊天 codex 工具事件由 `item` 改为与前端一致的 `tool`。
- 测试：97 → 112 单测全过（新增 `tests/test_v040.py`）。

## 0.3.0 (2026-12-16)

### 新增（P0 · 统一事件协议 v1）

- `events`：`EventType` / `AgentEvent`（含 `sequence` / `timestamp` / `backend` /
  `data` / `raw` / `protocol_version`）+ `to_wire()` / `from_wire()`（可直接推 SSE / 回放）。
- `iter_agent_events()`：把 codex（`StreamChunk` + RootModel `ThreadItem` + 嵌套
  `ThreadTokenUsage`）与 dsh（dict 块 + `DshCallRecord`）归一为同一套事件：
  `turn.started` / `text.delta` / `tool.completed` / `tool.failed` / `usage.updated` /
  `turn.completed` / `turn.failed` / `turn.cancelled`（`reasoning.delta`、`tool.started`
  先占位，legacy 流不伪造）。
- `CodexSession.stream_events()` / `DshSession.stream_events()`：与旧 `stream()`
  同源的双轨旁路（旧流与旧调用方零改动）；异常/取消先补事件再原样上抛。
- `item_to_dict()` / `normalize_usage()` 进包：业务层不再重复处理 SDK 形状差异
  （`_item_dict` / `_usage_dict`）。
- 契约测试：`tests/test_events.py` + `tests/fixtures/events_golden.json` 黄金样本，
  覆盖 RootModel 扁平化、老版 pydantic、usage 嵌套/平铺、失败/取消/提前退出关闭上游。

### 约束

- 新增符号带默认值；`AgentSession` / `AgentRuntime` 契约与旧 `stream()` 行为不变，
  零 SDK / 零 Django 依赖，81 → 97 单测全过。

## 0.2.1 (2026-12-16)

- codex：`_config_overrides` 支持从配置顶层键透传 `model_context_window` /
  `model_max_output_tokens`（映射为 codex config.toml 的同名键）——修复平台
  模型目录里填的上下文窗口对 codex 基座不生效的问题（SDK 按内置元数据自报）。
- dsh：`_merge_endpoint_config` 支持顶层键透传；`_render_route_patch` 在模型
  目录缺失（远端容器模式）时回落顶层键填写 `contextWindow` / `maxTokens`。

# 变更记录

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本遵循语义化版本。

## [0.2.0] - 2026-12-07

### 新增（P0 · 会话状态抽象层）

- `session_state`：`SessionState`（跨基座可序列化的会话身份）、`SessionEvent` 统一事件
- `session_store`：`SessionStore` Protocol + 三档默认（InMemory / FileSystem / Null），
  `create_default_session_store()`；文件系统版原子写 + per-key 锁 + opaque key
- `session`：`SessionManager`，包内编排恢复快慢路径、指纹校验、home 丢失检测
- `session_home`：适配器专用 home 打包/检测工具（zip slip 防线）
- `capabilities`：新增 `resume` / `resume_scope` / `resume_requires` / `portable_export`
  四个能力字段（默认保守 False，不改现有行为）
- 两家适配器新增 `session_home_exists` / `export_session` / `import_session`

### 约束

- 新增字段/方法全部带默认值；现有 `build_agent` / `TaskAgentScope` / `services.py` 零改动
- 45 → 81 单测全过（新增 36 项，零 SDK / 零 Django 依赖）

## [0.1.0] - 2026-12-03

首个独立发布版本。此前该包内嵌在 CodeForge 平台的 `django-master/core/agent` 下，
本版抽出为独立库，行为与抽取前逐字等价。

### 新增

- `contracts`：`AgentRuntime` / `AgentSession` 两个 Protocol（别名 `HarnessRuntime` / `HarnessSession`）
- `registry`：`HarnessRegistry` / `HarnessSpec`，替代硬编码 if/else；重复注册同名报错
- `scope`：`TaskAgentScope` 任务级 agent 池、`build_agent()`、`resolve_backend()`
- `capabilities`：`SandboxLevel` / `HarnessCapabilities` / `StreamChunkSpec` / `UsageRecord`
  / `SkillReport` / `UserInputRequest` / `UserInputAnswer` / `ExecutionReport`
- `backends.codex`：接入点配置翻译、MCP 注入、思考档位归一、沙盒档位映射、问答回调注入
- `backends.dsh`：运行时槽位池、路由 patch、技能注入、事件映射、沙盒映射、问答回调注入
- `codex.service` / `codex.consumer`：codex 单次调用与多轮会话封装
- `effort` / `mcp` / `text`：两个基座共用的公共工具

### 约束

- 零核心依赖（仅 stdlib）；SDK 通过 extras 按需安装，且惰性 import
- Python `>=3.12,<3.13`
- `openai-codex==0.172.0`、`deepseek-harness-sdk==0.2.2rc2` 硬钉

### 已知限制

- dsh 的 `cancel()` 是降级实现（wire 未暴露 per-turn cancel），`capabilities.interrupt=False`
- dsh 的沙盒是 session 级（进程级参数），换档会换子进程
