---
type: integration
title: 集成：dsh 基座（同步 SDK 异步桥接与运行时池）
description: backends/dsh.py 适配层：(cwd, model, 技能根, 权限档) 运行时池、asyncio.wait_for 整轮超时、to_thread 不可取消时的关进程回收、provider 路由 --patch 声明、共享 DSH_HOME 启动串行化、session home export/import、on_user_question 问答与审批泵、流式桥接安装入口，以及 0.2.2rc2→0.3.0rc2 SDK 升级口径。
tags: [dsh, integration, backend-adapter, runtime-pool, timeout, skills, provider-routing, sdk, session-home, user-input, stream-bridge]
verified:
  - by: openwiki/0.10.0
    at: 2026-12-16T16:17:32.625Z
sources:
  - id: openwiki-source-ca6cb4b1a14fd7969dfae3ec
    resource: repo://CHANGELOG.md
  - id: openwiki-source-05ccef8d4cf1698187f20464
    resource: repo://pyproject.toml
  - id: openwiki-source-c0fd7a7089969408a2aaedfd
    resource: repo://src/agent_harness/backends/dsh.py
  - id: openwiki-source-d79fb00a32f972119eb9814f
    resource: repo://src/agent_harness/mcp.py
  - id: openwiki-source-e9dd9dbbfe900147a9176dea
    resource: repo://src/agent_harness/registry.py
  - id: openwiki-source-277d08e594ed162fa4069881
    resource: repo://tests/test_mcp_carrier.py
generated: { by: "openwiki/0.10.0", at: "2026-12-16T16:17:32.625Z" }
---

# 集成：dsh 基座（同步 SDK 异步桥接与运行时池）

`src/agent_harness/backends/dsh.py`（约 2500 行）把**同步阻塞**的 deepseek-harness SDK
桥接到平台的 async 基座契约上。与 codex 基座「一个进程级实例 + 多个会话」不同，
dsh 的 `cwd` / `model` 都是运行时级参数，所以它实际维护的是一个**按
(cwd, model, 技能根, 权限档) 分槽的运行时池**。本页按「坑与对策」组织——五个坑
全部在实测中确认过，不是推测（源码内标注了实测日期）。

## ⚠️ 依赖混淆警示（先看这里）

官方包名是 **`deepseek-harness-sdk`**（模块名 `deepseek_harness`），平台原生二进制
由 **`deepseek-harness-runtime-bin`** 提供，`pyproject.toml` 的 `dsh` extra 把两者
用 `==` **硬钉同版本**（`deepseek-harness-sdk==0.3.0rc2` +
`deepseek-harness-runtime-bin==0.3.0rc2`——运行时二进制必须与 SDK 同版本，
SDK 会自行钉住，显式列出是为了排查装错版本）。**版本漂移是真实风险**：这是两个
独立发布的构件，一旦版本错配，本层依赖的 config 字段与 wire 行为都可能对不上——
例如 `on_user_question` / `approval_requests` 就是自
`deepseek-harness-sdk==0.2.2rc2` 起才提供的、0.3.0rc2 保留的用户问答能力
（见文末「on_user_question 问答与审批」一节与 pyproject `dsh` extra 注释），
旧版 SDK 下连这两个 kwarg 都不存在；0.3.0rc2 另新增
`ResumeSessionOptions(permission_mode)` 与 `time_zone` 等可选能力（见下文
「0.3.x 依赖升级的复查点」）。**绝不能安装 PyPI 上的 `deepseek-harness`**——那是第三方
同名个人包，会顶替 `deepseek_harness` 模块名（依赖混淆攻击），后果可能是加载到完全
不相干的代码。`_validate_environment()` 在缺包时报错文案里也专门点名了这个坑：

```text
未安装 DeepSeek Harness 官方 SDK。请执行 `uv sync` 或
pip install deepseek-harness-sdk（注意：不是 PyPI 上的 deepseek-harness，那是第三方同名包）
```

另外本模块**不 import** 仓库根目录的 `dsh_sdk_runner.py`——那份脚本属于另一个项目，
其配置回退链最后一步会静默 ImportError 并回落到写死的默认 API Key（真实隐患），且它是
针对旧版 SDK（含 `stream()`）写的；本模块直接读 Django settings / 环境变量。

SDK import 全程**惰性**且只出现在本适配层内部：`deepseek_harness` 只在
`_validate_environment()` / `_spawn_blocking()` 函数体内 import，模块顶层不碰任何
SDK；注册表 `create_default_registry()` 对 dsh 也是工厂闭包惰性 import（同一条规则也
约束 codex 侧，见[集成：codex 基座](codex-backend.md)）。`tests/test_lazy_import.py`
用子进程实证：只 `import agent_harness` 不会拉进 `deepseek_harness` / Django，无 SDK
环境下注册表与能力查询照常可用。

## 五个坑与对策

### 坑 1｜cwd 与 model 是运行时级参数 → (cwd, model, …) 运行时池

SDK 只在 `client.initialize(cwd=...)` 设定工作目录、构造 config 时设定模型，
`Session.run()` 的载荷里两者都没有；而平台的 workspace 是**按步骤**切的、模型也是
步骤级解析的 → 同一任务相邻两步 cwd 就可能不同。不处理会导致产物写错目录、模型
静默用错。对策：`_Slot` 以 `(cwd, model, skill_roots, permission_mode)` 四元组为
key 维护 `OrderedDict` 槽位池（`DshRuntime._acquire` / `_evict_locked`）：

- 每个槽位 = 一个 dsh 子进程；`session(cwd=..., model=...)` 首次用到某组合时惰性
  拉起（`start()` 刻意几乎为空，只做配置与环境校验）。
- 池上限默认 3（`DEFAULT_MAX_RUNTIMES`，`GEN_DSH_MAX_RUNTIMES` 可覆盖）；LRU 淘汰
  只挑 `inflight == 0` 的空闲槽位，全忙时容忍临时超限——宁可变多占内存也不让任务排队。
- `close()` 之后 `_acquire` 抛 `DshError`：任务级 scope 已结束，再 spawn 的子进程
  没人回收。
- 启动失败会归还 `inflight` 占用，否则槽位永远无法被淘汰（inflight 泄漏）。
- 技能根与权限档也进槽位 key（见坑 5 与沙盒一节）：它们是进程级参数，复用旧进程
  会静默失效。
- **处理器切换触发槽位失效**：`set_user_input_handler()` 检测到处理器身份变化时，空闲槽位
  立刻摘除并关闭；正在跑的槽位标记 `stale`（不打断），`_acquire` 遇到 stale 槽位绝不复用、
  另建新槽位，旧槽位进入 `_retired_slots` 退役登记——最后一个会话释放或 `close()` 时关闭
  （1.1.3 / 1.1.5，动机见「on_user_question 与审批」一节）。

### 坑 2｜Session.run 等待循环不受 request_timeout 约束 → asyncio.wait_for 接管

SDK 的 `request_timeout_seconds` 只作用于 `session/prompt` 这条 JSON-RPC 的**回执**；
真正等整轮跑完的是 `while True: subscription.next()`，**没有任何超时**。只设
`request_timeout_seconds` 等于把 worker 变成「卡住只能人工介入」。对策：

- `DshSession.ask()` 在 async 侧用 `asyncio.wait_for(asyncio.shield(task), timeout=…)`
  做真正的整轮上限。`timeout=None` 时**不是**真的不限时，落到
  `GEN_DSH_TURN_TIMEOUT` 兜底（默认 `DEFAULT_TURN_TIMEOUT = 43200.0`，即 12 小时——
  渲染类步骤动辄数小时，给一个「实际碰不到」的上限；真卡死靠用户取消收场）。
- 超时后必须强制关闭运行时回收子进程（坑 3），否则工作线程永远挂着。
- 超时/取消的收口抽在 `_run_guarded` / `_resume_guarded` 一层：首跑、resume 后续跑、
  降级重跑**三条路径**都必须经过它，任何一条漏掉都会让工作线程与子进程不回收。

### 坑 3｜asyncio.to_thread 的阻塞调用无法取消 → 关运行时解线程

`to_thread` 里跑的 `Session.run()` 阻塞在 `subscription.next()` 上，`wait_for` 超时
只取消等待方，**工作线程照旧在跑**、还占着子进程。唯一的回收手段：`HarnessClient.close()`
内部会显式 `_fail_waiters()`，向所有阻塞的订阅者投递 `TransportClosedError` 把它们
唤醒。因此超时的正确路径是「关掉运行时 → 线程被解开 → 回收」，即
`DshRuntime.force_reset()`（= `_close_slot()`，关单槽子进程）。配套细节：

- 孤儿任务先经 `_swallow_orphan()` 吞掉异常再上抛，避免 asyncio 打
  「exception was never retrieved」告警。
- `_close_slot` 自身的 `wait_for` 超时（shutdown_timeout + 5s 余量）只能放弃等待并
  告警——线程同样取消不掉，close 内部还有 terminate/kill 兜底。
- `DshSession.cancel()` 是这套机制的直接用户：dsh 的 wire **没有 turn 级 cancel**
  （server/README 明写 "no per-session close or prompt-cancel"），无法优雅中断单轮，
  只能**关闭运行时子进程**来解开当前这一轮——同一槽位上的其他会话不受影响，只是
  各自重建子进程。

### 坑 4｜provider 不是枚举而是「已声明路由」注册表 → --patch 声明

运行时 `initialize` 会校验 provider：`hasAdapterFor(p) = llm.listProviders().some(
e => e.id === p)`，未命中且非 `deepseek-official` 就抛
`LlmError: no adapter registered for provider "p"`（NO_ADAPTER）。而自带的 sdk 组合
只注册了内置的 `deepseek-official` 一条（`@deepseek-ai/dsh-llm-deepseek` 提供的通用
OpenAI 兼容适配器）；`@deepseek-ai/dsh-llm-pi-ai` 虽已挂载但没有声明任何路由——
anthropic / openai / kimi-coding / moonshotai / minimax / xai / google / openrouter
直接传名全部报 no adapter。**把平台 provider_id 直传给运行时必然在启动握手阶段就
失败落库**，看起来像模型侧问题，其实与 key/网络无关。对策：

- `merge_endpoint_config`（公开别名，私有原名 `_merge_endpoint_config`；容器侧曾直接
  import 私有名，0.4.0 起走公开名）把平台 provider_id 校验成路由名形态
  （`^[a-z][a-z0-9-]{0,62}$`，非法即 fail fast），协议经 `_DSH_API_BY_PROTOCOL`
  映射成 wire：`openai-chat → openai-completions`、
  `openai-responses → openai-responses`、`anthropic → anthropic-messages`；未知协议
  直接抛 `DshError`（静默换路由会让请求发往不相干端点，错误指向上游 4xx，极难定位）。
- `_route_patch_path()` 按槽位生成一份 `--patch` 覆盖文件（`_render_route_patch`），
  给 llm-pi-ai 声明一条以 provider_id 命名的路由。**必须列 models**（不列会被拒
  `provider "X" resolves no models`）、**必须显式给 api**；`contextWindow`/`maxTokens`
  优先取平台模型目录、回落顶层透传键（远端容器模式下目录不下发），都没有就不写
  （不猜数字）。provider_id 未配置或显式配成 `deepseek-official` 时不生成声明文件。
- 声明文件写进 `DSH_HOME/patches/route-<provider>-<digest>.yml`：纯声明不含 key，
  按内容 SHA1 指纹去重复用，写盘走临时文件 + `os.replace` 防半截内容；写盘失败只
  告警并当作没有声明，让运行时以 NO_ADAPTER 贴近事实地报错。
- **key 绝不进配置文件**：声明只写 `apiKeyEnv: GEN_ENDPOINT_API_KEY`
  （`ENDPOINT_API_KEY_ENV`），真实 key 由 `_spawn_blocking` 注入子进程环境变量。
  自定义变量刻意不用 `DSH_` 前缀——那是 dsh bootstrap 的保留前缀。
- 声明式路由**不能**继承系统默认 base_url：用户没填地址时清空，让路由用 provider
  自己的默认地址（否则 anthropic 等请求会静默发往 DeepSeek 官方端点报 404）。
- 路由声明按**槽位**生成而非按 runtime：声明必须列出本槽位实际模型，而模型是运行时级
  参数、`--patch` 又是进程级启动参数，只能一槽一份。

### 坑 5｜技能根是启动期插件 config → 进槽位 key + 独立 provider 声明

`@deepseek-ai/dsh-skill-filesystem` 的 `customSkillDirs` 是插件配置项，插件在子进程
**装配时**读一次，起来后改无效——与 codex 的会话期 `skills/extraRoots/set`（可热改）
相反。根优先级：100 `<project>/.dsh/skills`、200 `<project>/.agents/skills`、
300 custom、400 `<dshHome>/skills`、500 `<agentsHome>/skills`（projectRoot = 最近含
`.git` 的祖先）。对策：

- **归一成根清单**（`_normalize_skill_roots`）：业务层给的是单个技能目录（内含
  SKILL.md），而 dsh 扫 `<root>/<技能名>/SKILL.md`——直接塞技能目录会**一个都扫不到
  且无任何报错**（全静默失效）。归一规则：目录里有 SKILL.md 就取父目录，否则当作
  已经是根；去重 + 排序保证同一组技能永远算出同一个槽位 key。
- 技能根**进槽位 key**：换一组技能就换一个子进程，绝不复用旧配置。
- 写成**新增 provider**（`id: skill-filesystem-platform`、`providerName: platform`）
  的独立 `--patch` 条目而不是同 id 覆盖默认条目：同 id 覆盖时深合并还是整块替换
  取决于运行时实现，一旦是替换就丢掉 schema 必填的 `dshHome`/`agentsHome`（新条目
  必须写全，缺了直接校验失败、子进程起不来），插件加载直接失败。
  `includeDefaultRoots: false` 让新 provider 只扫 custom 根，与默认 provider 严格
  分工——默认 provider 已经在扫项目根与用户根，本 provider 若也带默认根，同一技能
  会被两个 provider 各报一次（浪费 catalog 预算、可能选到不同版本）。
- 声明文件同样按内容指纹写进 `DSH_HOME/patches/skills-<digest>.yml`；本步没有技能
  时不生成。
- `apply_skills()` 因此**不执行注入、只报告**：走到它时技能在 `session(skills=...)`
  阶段就已随启动 patch 生效。返回结构与 codex 侧同形状（业务层无分支），但
  `visible` 只报「本次追加的技能」（扫根下含 SKILL.md 的子目录），用
  `visibleScope="injected"` 说明口径；传入的清单与启动时不一致则 `supported=False` +
  可操作的 reason。
- `enforce_skill_selection()` 恒返回 `supported=False`：技能根是启动期参数，dsh
  不支持逐轮收敛开关（codex 侧的逐轮收敛见
  [集成：codex 基座](codex-backend.md)）。
- `ask(skills=...)` 对 dsh 恒为冗余参数（调用方传的是 codex 语义的 SkillInput），
  `warn_skills_unsupported()` 只记一次 **debug**——降 debug 是因为 info 级日志读起来
  像「技能没生效」，实际一切正常，反而干扰排障。

## 共享 DSH_HOME 的启动串行化

`RuntimePool` 会为每个会话各建一个 `DshRuntime` 实例，但它们共享同一个 `DSH_HOME`；
dsh 启动时会往 `$DSH_HOME/profiles/` 下写/维护内容，并发初始化同一个 home 有竞态
风险。对策：模块级 `_HOME_START_LOCKS` 按 **(home 路径, 事件循环 id)** 维护进程内
共享的 `asyncio.Lock`——0.5.0 起从「每 runtime 一把」升级为「每 home 一把」，
实例级锁挡不住跨 runtime 的并发启动。key 带 loop id 是因为 `asyncio.Lock` 绑定
首次等待的 loop，测试里每个 `asyncio.run` 是独立 loop。`_ensure_started()` 在槽位锁内
再拿 home 锁并做双重检查：**启动阶段串行，启动完成后各槽位可真正并行跑**。

### 启动 / 关闭 / 取消的并发竞态收口（1.1.6 / 1.1.7）

home 锁只解决串行化，不解决「启动进行中生命周期事件插进来」的竞态。1.1.6/1.1.7
逐项收口（`DshRuntime._ensure_started` / `_spawn_harness` / `close`，回归测试见
`tests/test_user_input.py` 的 `test_close_during_spawn` 等生命周期用例）：

- **启动任务受追踪（`_spawn_tasks`）**：`_ensure_started` 创建
  `asyncio.create_task(_spawn_harness(slot, abandoned))` 并登记进 `_spawn_tasks`
  （done 回调取走异常）。启动落地后**在池锁内复查** `_closed` / `slot.stale`：
  命中则关闭刚拉起的实例并抛 `DshError`，绝不把已脱离池的实例赋给槽位——修复
  「启动中 `close()` 导致子进程泄漏」。
- **`close()` 限时等待启动落地（`spawn_close_wait`）**：`close()` 在池锁内快照
  全部启动任务，`asyncio.wait(starting, timeout=spawn_close_wait)`（默认
  `DEFAULT_SPAWN_CLOSE_WAIT = 1.0` 秒）；等待超时或外层被取消都**不取消**后台
  回收任务——启动线程完成后仍会复查 `_closed` 并自行关闭刚拉起的实例，关闭
  返回前不残留存活实例（超时返回时可能仍有未完成的启动线程，只记 warning）。
- **排队取消不启动子进程**：`abandoned` 事件随槽位传给 `_spawn_harness`；等待方
  被取消（调用方已离开）时置位，启动任务在**拿到 home 锁后**先检查——已放弃则
  直接返回，不再 spawn；排队期间已取消的请求不会留下孤儿进程。启动任务本身
  持有 home 锁直到实际启动完成或迟到实例被回收，所以取消后重试只会等待原启动
  结束，不会并发撞同一个 home。
- **迟到实例回收**：`_spawn_harness` 用 `asyncio.shield(future)` 等 `run_in_executor`
  里的后台线程；任务被取消（如 `asyncio.run` 退出）时再 shield 等一次线程落地，
  拿到未交付的实例立即经 `_close_harness()` 回收后再传播取消——`to_thread` 不可
  取消的约束在启动路径上的同款解法（坑 3）。
- **启动中处理器切换**：忙槽位标 `stale`（坑 1 的退役机制），启动完成时被识别
  并关闭旧实例；`_acquire` 的失败清理路径同时移除未启动的 stale 槽位。

## 0.3.x 依赖升级的复查点

1.1.8 把 dsh 依赖从 **0.2.2rc2（历史口径）升到 0.3.0rc2**（CHANGELOG 记录了独立环境验证：
启动、流式回复、用量事件、重启续聊、旧版会话恢复与自定义 OpenAI 兼容路由均实测）。
适配原则是**保留现有调用方式**——上游新增可选字段本身不触发适配；当前代码未依赖
新增的 `time_zone` 与 `ResumeSessionOptions(permission_mode)`（全仓库无引用）。
适配注意点：恢复会话可经 `ResumeSessionOptions(permission_mode)` 指定权限档
（0.3.0rc2 新增）；**省略则保留历史会话的权限**——平台沙盒档位是进程级参数、
换档换进程（见「沙盒与审批模式」），若发现恢复后的实际权限与请求档位不符，
优先复现并修正 resume 路径（必要时显式传 `permission_mode`）。

## 一轮 ask 的完整流程（含会话恢复）

`ask()` 跑在 `to_thread` worker 线程上的 `Session.run()`，同步 SDK 与 async 契约的
桥接、超时收口、会话冲突降级都在其中：

```mermaid
flowchart TD
    A["ask(prompt)"] --> B["_run_guarded(session_id)"]
    B --> C{"run 抛异常"}
    C -- "无异常" --> H{"finish_reason"}
    H -- "error / aborted / interrupted" --> F["DshTurnError 落账上抛"]
    H -- "max-tokens" --> G["warning 后按 success 收尾"]
    H -- "其它" --> S["success，返回 final_response"]
    C -- "超时 / 取消" --> T["force_reset 关槽位子进程，原样上抛"]
    C -- "already exists" --> R["_resume_guarded(session_id)"]
    R -- "resume 成功" --> B2["同会话续跑本轮，失败按普通失败上抛，不二次降级"]
    R -- "resume 被拒" --> D["降级：_run_guarded 空 session_id 新会话重跑"]
    R -- "resume 超时 / 取消" --> T
```

*一轮 ask 的控制流：超时/取消一律 force_reset 收口；create 冲突先 resume、被拒才降级新会话。*

要点：

- **超时/取消分支必须排在 `except Exception` 之前**：`CancelledError` 继承
  BaseException、`TimeoutError` 是 Exception——不显式接住会绕过收口或被误当普通失败。
- **resume 与续跑分离**：捆在一起时「resume 成功、但本轮中途崩溃」会被误判成
  resume 失败而再次降级——同一次 ask 提示词被执行两遍、半成品与第二遍混写产物目录。
  分开后 resume 阶段的异常只来自 resume 本身；resume 超时后**不降级**（harness 已被
  force_reset，新会话必死在死客户端上），直接按步骤超时上抛让 worker 用新槽位重跑。
- **降级不是死代码**：0.1.5rc1 留下的 v0 旧会话迁移时会踩官方打包缺陷
  （worker.cjs 无法从快照加载），resume 被拒是真实路径。
- `finish_reason` 为 `aborted` / `interrupted` 也按失败落库（本轮没跑完、产物不可信），
  不能沿用旧口径「非 error 即成功」。失败详情从 `turn/end` 事件的 `reason.error`
  提取（`_turn_error_detail`）——SDK 的 `RunResult` 没有 error 字段、运行时 stderr
  被收进内存 deque 不外泄，真正的错误码（RATE_LIMIT / 鉴权失败等）只在这里。
- `start_session` 只是无 RPC 的构造器，真正的 create/冲突发生在 `run()` →
  `session/prompt`；resume 成功后同 id 再 `run()` 会命中运行时里已打开的会话记录
  （getOrCreateSession），不会再冲突。
- token 指标：`RunResult` 无 usage 字段，`_fill_usage` 倒序从事件里尽力挖
  （input/output/total_tokens + duration_ms 四个属性），挖不到记 **None 而不是 0**
  ——0 会被误读成「真的用了 0」；调用方 getattr 鸭子类型取值，None 是合法值。
  窗口字段另走 `_resolve_context_window`（见下节）。

## session home 布局与 export/import 迁移

dsh 的会话状态全部在 `DSH_HOME` 下（session 元数据 + profiles + patches），这套
私有布局**只存在于本适配层**：`DshRuntime` 把它收敛为三个契约可选方法
（`session_home_exists` / `export_session` / `import_session`），通用层
（`agent_harness/session.py` 的恢复流程）与业务侧永远看不到路径与文件格式。

- `session_home_exists()` 委托 `session_home.home_has_session()`，在
  `sessions` / `session` / `sessions_store` 三个子目录下按「文件名含 session_id」
  匹配；文件名没命中时回落「内容首 64KB 命中」的轻量扫描（SDK 改名也不误判丢失）。
- `export_session(portable=True)` 用 `session_home.pack_home()` 只打
  `sessions` / `session` / `sessions_store` / `profiles` / `patches` 五类子目录成
  zip——`config.toml` / installation_id / skills 等一概不打，避免凭据与机器绑定
  信息跨机搬运；非 portable 返回空 bytes（就地引用）。
- `import_session()` 用 `unpack_home()` 解回 `DSH_HOME`，解包时逐条校验 zip member：
  绝对路径、`..` 分量一律 `ValueError`（zip slip 防线，`tests/test_session_home.py`
  实证逃逸文件不落盘）。
- 调用方（SessionManager 恢复流程）的容错：`session_home_exists` 未实现按「在」
  处理（fail-open，第三方基座不因缺可选方法被误判）；检测抛异常按丢失处理；
  home 缺失且带 payload 时走 `import_session` 再恢复，import 失败降级新建会话。
  恢复能否快路径命中还受 `resume_requires` 指纹约束（session_id / cwd / model /
  skills / sandbox 五元组一致，声明在 `registry.py`），编排见
<!-- openwiki: broken internal link [../concepts/context-handoff.md] file "../concepts/context-handoff.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  [上下文交接](../concepts/context-handoff.md) 的 resume 判定链一节。

## usage 的上下文窗口补齐（model_context_window）

dsh 运行时的 usage **不上报**模型上下文窗口，而前端「上下文占用」需要真实窗口而不是
回落档位。对策：`ask()` 落账时经 `_resolve_context_window()` 按与路由声明**完全相同**
的口径（模型目录条目优先、回落顶层 `model_context_window` 键、都没有为 None——
不猜数字）把窗口补进 `DshCallRecord.model_context_window`，`stream_events()` 经
`usage_provider` 归一成 `usage.updated` 时随之带出（与 codex 的
`usage.model_context_window` 同口径；`tests/test_events.py` 的
`TestDshUsageContextWindow` 实证目录优先、回落与「无窗口不出现该键」）。

## 沙盒与审批模式

dsh 从环境变量 `DSH_PERMISSION_MODE` 读沙盒档位，平台默认
`danger-full-access`（`DEFAULT_PERMISSION_MODE`）：worker 是**无人值守**的，默认的
`workspace-write`（审批策略 ask）下模型的升级申请只会得到 `outcome=unavailable`，
表现为任务莫名失败；且交付物目录在工作目录的父级、跑脚本的步骤在该档下也会失败。
`danger-full-access` 让审批策略切成 `never`。统一沙盒档位与 dsh 的映射
（`_sandbox_to_permission_mode`）：

| 统一档位 | dsh permission_mode |
| --- | --- |
| read-only | read-only |
| workspace-write | workspace-write |
| full-access | danger-full-access |

不传 sandbox 返回 `""`（沿用配置默认），保证行为与抽取前逐字一致。`DSH_PERMISSION_MODE`
是**进程级**参数 → 权限档进槽位 key，换档必须换子进程。注意 `DSH_PERMISSION_MODE`
是 dsh 官方定义的配置名必须原样使用，与「自定义环境变量避开 DSH_ 前缀」（坑 4）不冲突。

## 流式输出与统一事件协议（概述）

`stream()` 的数据源是 `Session.run(on_notification=...)`——运行时每产生一条会话事件
同步回调一次（`RunResult.events` 要等整轮跑完才有，不能用作实时输出）。本页只记
桥接入口与两条硬约束；事件对账、重试修正、分段/合并语义等内部细节全部拆在
<!-- openwiki: broken internal link [../workflows/dsh-stream-bridging.md] file "../workflows/dsh-stream-bridging.md" does not exist. Fix the href or restore the target, then delete this comment. -->
[dsh 流式桥接](../workflows/dsh-stream-bridging.md) 页（对应模块
`dsh_stream_bridge.py` / `dsh_stream_state.py` / `resources/dsh_stream_bridge.js`）：

- **跨线程约束**：`on_notification` 回调在 **worker 线程**里触发，必须经
  `loop.call_soon_threadsafe` 把事件送回事件循环再 yield，**不能在回调里直接
  yield**。事件循环侧用固定间隔轮询队列（`_EVENT_POLL_INTERVAL`）取件：轮询被
  超时取消的 `Queue.get` 元素仍留在队列里，不丢事件。
- **真 token 级增量来自启动期桥接插件**：dsh 运行时内部有瞬态帧
  `agent/assistant-stream`，官方 SDK 的 `sdk` profile 只转发持久 `session.event`、
  不转发该帧。`DshRuntime._stream_bridge_patch_path()` 按 `stream_mode` 决定：
  `off` 不注入（保持旧行为：step 结束整段输出）；`auto` / `bridge` 调
  `install_stream_bridge(dsh_home, log=...)` 安装内容寻址的插件与 patch
  （`codeforge-stream-bridge-<sha1[:12]>.mjs` + `stream-bridge-<sha1[:12]>.yml`），
  当前 `auto` 因 SDK 尚无原生增量通道而等价于 `bridge`。写盘/加载失败一律降级为
  非流式整段输出，**不阻断对话**。并发安全（Windows 尤其重要，1.2.0 P1）：
  内容寻址不可变文件 + 进程内按 `dsh_home` 加 `threading.RLock` + 唯一临时文件名 +
  `os.replace` 有限次重试（6 次），竞争方写好同内容时直接复用
  （`tests/test_dsh_stream_bridge.py` 实证）——修复 Windows 并发初始化时流式
  静默降级。`stream()` 侧记 `_stream_bridge_installed` / `_stream_bridge_observed`
  两个观测标志：本轮装了桥却没收到任何增量时记一条 debug，提示「可能无文本步骤
  或插件未生效，已按完整消息输出」。
- **正文真相与工具事件**：桥接插件把增量包装成 `codeforge/assistant-chunk` 通知
  （走同一条 session.event 通道）；step 结束的 `assistant/message` 作为该 step
  正文的最终真相做对账修正。工具摘要走 `_tool_summary` 压成一行「工具名 · 要点」
  （兜底只列参数键名，绝不把整坨 JSON 倒给界面）；`reasoning` 刻意不透传
  （量大噪音多）。高频增量另有可选合并窗口 `stream_coalesce_ms`（默认 30ms，
  首片立即发送，工具 / `text_replace` / done 前强制刷新）。
- 超时、取消、降级、落账全部复用 `ask()`，语义逐字一致；`stream_events()` 把
  delta/tool/done 归一成统一 `AgentEvent` 协议（v1，轮次 id 形如
  `<session_id>:turn-<n>`，done 不带 usage、经 `usage_provider` 补成
  `usage.updated`；`tests/test_events.py` 的 `TestDshSessionWiring` 验证事件序列
  与 usage 补齐时机）。

## 能力声明与中断降级（声明而非 bug）

`registry.py` 的 `create_default_registry()` 以**惰性 import** 注册 dsh（用 codex 时
不会被拖进 dsh 依赖链），工厂即 `build_dsh_agent`（只构造不启动，启动统一由任务级
scope 负责）。注册的 `HarnessCapabilities` 里 **`interrupt=False`**：dsh 的 wire
未暴露 cancel（内核有 agent.cancel），这是**wire 缺口声明、不是架构永久缺陷，也不是
bug**。对应的运行时行为：`DshSession.cancel()` 降级为关闭运行时子进程（见坑 3），
调用方无需分支——codex 是优雅中断，dsh 是杀进程，接口一致。其余关键声明：

| 能力 | dsh 取值 | 说明 |
| --- | --- | --- |
| sandbox_scope | per_session | DSH_PERMISSION_MODE 进程级，换档换进程（codex 为 per_turn） |
| interrupt / steer | False / False | wire 未暴露 cancel；降级为关进程 |
| stream_items | False | 不走 codex 的 ThreadItem 通道；实时输出走 stream/stream_events |
| user_input | True | 0.2.2rc2 起提供、0.3.0rc2 保留的 `DeepSeekHarnessConfig.on_user_question`；不注入 handler 时连该 kwarg 都不出现（兼容旧 SDK） |
| apply_skills | True | 但为启动期语义（skills_at_session_start=True） |
| structured_output | False | dsh 不支持 output_schema，本层不实现（codex 支持） |
| event_stream | True | 原生统一事件协议 stream_events() |
| resume | True，scope=session | 持久化在 DSH_HOME；`resume_requires` = (session_id, cwd, model, skills, sandbox) 一致 |
| portable_export | True | `export_session(portable=True)` 打包 home（排除 skills 与凭据类文件） |

## 配置与运维

系统默认从 Django settings 的 `GEN_DSH_*` 读（独立包场景回落同名环境变量 + 当前目录），
`build_dsh_agent(config=...)` 再经 `merge_endpoint_config` 把用户接入点**叠加**在系统
默认之上（只填 key 就行，超时/池上限等沿用系统默认；空串/0 一律视为未填）。关键项：

- `GEN_DSH_HOME`：默认 `<BASE_DIR>/.dsh`（SDK 明确拒绝隐式使用 `~/.dsh`）；session
  持久化、profiles、patches 都在这里。
- `GEN_DSH_PROVIDER`：默认内置路由 `deepseek-official`；provider_id 为空（老数据）才
  回落它，显式配成 deepseek-official 也不需要生成声明（pi-ai 再认领同名会
  DUPLICATE_ADAPTER 失败）。
- `GEN_DSH_MODEL`（默认 `deepseek-v4-flash`）/ `GEN_DSH_PROFILE`（默认 `sdk`）/
  `GEN_DSH_API_KEY` / `GEN_DSH_BASE_URL` / `GEN_DSH_BIN`。
- 超时与池：`GEN_DSH_INITIALIZE_TIMEOUT`（30s，只保护握手）、`GEN_DSH_TURN_TIMEOUT`
  （43200s，整轮兜底）、`GEN_DSH_SHUTDOWN_TIMEOUT`（5s）、`GEN_DSH_MAX_RUNTIMES`（3，
  8C16G 建议 3~4）。`_blank_to_none` 把空串/0 归一成 None——否则空串 api_key 会把
  环境里真实的 Key 覆盖成空、0 的 request_timeout 会让请求立即超时。
- 接入点 extra 白名单：profile / dsh_home / dsh_bin 原样透传；reasoning_effort 经
  `effort.normalize_effort` 映射成 dsh 原生档位；数值类容错（非法/非正忽略、沿用系统
  默认——用户配错一条不该让任务在构建阶段崩掉）；permission_mode 刻意不进 extra
  白名单（平台级取舍，不该由单个用户的供应商配置决定）。
- 流式桥接开关（平台级取舍，**不进接入点 extra**）：`GEN_DSH_STREAM_MODE`
  （`auto` / `bridge` / `off`，非法值经 `normalize_stream_mode` 回落 `auto`）与
  `GEN_DSH_STREAM_COALESCE_MS`（合并窗口毫秒，默认 30、`0` 关闭、上限 1000）。
  ⚠️ coalesce 值**刻意不过 `_blank_to_none`**——数字 `0` 是合法取值（关闭合并
  窗口），被归一成 None 会静默回落 30ms（1.2.1 修复）。
- 内置 MCP：`mcp_servers` 键显式出现才启用，经 `--patch` 的 insert 在启动期装配
  （`mcp-<digest>.yml`）；patch 文件里只有 `!!js process.env.X` 变量名，真实凭据经
  `MCP_ENV_KEY` 在启动那一刻注入子进程 env——落盘内容永不含机密，凭据轮换不需要改
  文件名。**四层** patch（流式桥接 + 路由 + 技能根 + MCP）id 互不相同（插入条目都是
  新 id），顺序不影响结果；insert 层放最后便于排查 dump-config。MCP 清单
  是 **runtime 实例级**配置（每任务新建实例），不进槽位 key——与技能根（会话级、
  每步可变）不同。
  - **凭据承载 `auth` 字典（1.3.0）**：每个服务项可带可选
    `auth={location,name,prefix,env_var,value_env}`，经 `_normalize_auth` 归一
    （location 只认 header/query/env，各字段按正则校验）；**不传 `auth` 时与旧版
    逐字一致**（http/sse 只认 `env_ref` → 派生 `DSH_MCP_AUTH_*` 变量的
    `Authorization: Bearer` 通道）。dsh 三种承载位置全部支持
    （`placement_supported("dsh", …)` 皆 True）：
    - `header`：patch 写 `headers.<name>: !!js process.env.<value_env>`——变量
      指向**完整头值**（含前缀），真实值经 `mcp_env` 启动期注入；
    - `query`：patch 用 `!!js` 表达式在**运行时**拼 URL 查询参数
      `url + sep + name= + encodeURIComponent(process.env.<value_env>)`
      （`sep` 按 URL 是否已含 `?` 选 `&`/`?`），token 不进 patch 文件；
    - `env`（stdio 端点）：`env` 数组按变量名逐条引用
      `VAR: !!js process.env.VAR`，`value_env` 缺省回填为 `name`，与 `env_ref`
      合并不重复。
    - **不匹配与非法一律跳过并告警**：远端（http/sse）端点配 `env` 承载、
      stdio 端点配 header/query 承载、显式 `auth` 不合校验（如 header 缺
      `value_env`、头名/变量名不合正则、prefix 超 16 字符或含换行）时，
      `render_dsh_mcp_patch` 跳过该服务并记 warning，**绝不静默降级为无鉴权
      挂载**。口径与 codex 侧及 [技能收敛与 MCP 清单注入](skills-and-mcp.md)
      页一致；实测与回归守护见 `CHANGELOG` 1.3.0 与
      `tests/test_mcp_carrier.py`。
- `_route_patch_path` 里「路由未填接入地址」的告警按 provider 名去重，每个 provider
  只提醒一次（子进程按槽位拉起，不节流会刷屏）。

## on_user_question 问答与审批（扩展点）

dsh 支持运行时向用户提问：`DeepSeekHarnessConfig` 提供 `on_user_question` 回调
（自 `deepseek-harness-sdk==0.2.2rc2` 起提供、钉版的 0.3.0rc2 保留，见 pyproject
`dsh` extra 注释；更早版本没有这个 kwarg），运行时把 `user-question/ask` 交给
**独立线程**应答（不阻塞 reader 线程，回调里可以安全阻塞）。注入链路：

- `build_dsh_agent(user_input_handler=...)`（或 `config["user_input_handler"]`）
  把回调存进 `DshRuntime._user_input_handler`；`_spawn_blocking()` 构造 config 时
  **只在 handler 非 None 时**才带上 `on_user_question` 与 `approval_requests=True`
  两个 kwarg——不传 handler 时连这两个 kwarg 都不出现，无人值守任务与旧版 SDK
  的行为逐字不变。
- 回调签名 `Callable[[UserQuestionRequest, threading.Event], UserQuestionAnswer | dict]`，
  在 SDK 的独立线程里执行。平台的 `UserInputRouter` 同时提供
  `dsh_question_handler`（问答，优先取它作为回调）与 `dsh_approval_handler`（审批）。
- **审批泵线程**：`approval_requests=True` 后运行时的 `approval/request` 服务端请求进入
  `client.next_request()` 队列，`_start_approval_pump()` 起一个守护线程持续取走并应答，
  否则运行时会一直等回执（表现为轮次卡死）。审批回执经 `user_input.dsh_approval_response`
  归一：`allowed-once`（唯一授予）/ `rejected` / `cancelled`，非布尔的 approved 值严格
  拒绝（绝不把 `"false"` 当允许）。
- **审批必须绑定启动期处理器**（1.1.5）：泵线程只能用**进程启动时**的 handler 应答，
  不能在每次请求时读全局 `_user_input_handler`——否则旧进程发出的审批请求会被切换后的
  新处理器接管（跨会话/跨用户的错误授权）；启动期处理器已无桥（未启用）时 fail-closed
  回 `{"outcome": "cancelled"}`。处理器身份变化时旧槽位走坑 1 的 stale 退役机制关闭。
- 注册表的能力声明 `user_input=True` 是**无条件**的（不比对 handler 是否注入）：
  「实际是否启用」由运行时按 handler 存在与否分发，能力表只描述基座有这个通道
  （`tests/test_user_input.py` 实证跨轮次复用同一 Router、泵绑定启动期处理器）。

## 相关页面

- [架构总览](../architecture/overview.md)：分层结构、惰性 SDK 加载规则与 `HarnessCapabilities` 能力模型地图。
<!-- openwiki: broken internal link [../concepts/context-handoff.md] file "../concepts/context-handoff.md" does not exist. Fix the href or restore the target, then delete this comment. -->
- [上下文交接](../concepts/context-handoff.md)：SessionManager 的 resume 判定链与 home 丢失后的交接材料。
<!-- openwiki: broken internal link [../concepts/event-protocol.md] file "../concepts/event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
- [统一事件协议](../concepts/event-protocol.md)：`stream_events()` 归一到的 AgentEvent v1 协议。
<!-- openwiki: broken internal link [../workflows/dsh-stream-bridging.md] file "../workflows/dsh-stream-bridging.md" does not exist. Fix the href or restore the target, then delete this comment. -->
- [dsh 流式桥接](../workflows/dsh-stream-bridging.md)：启动期桥接插件、事件对账/重试修正与合并窗口的完整实现细节。
- [集成：codex 基座](codex-backend.md)：会话期技能热改、逐轮技能收敛、结构化输出等 dsh 缺失能力的对照面。
