# agent-harness

可插拔的 coding-agent 能力抽象层。对外暴露**一套稳定接口**，底层 SDK（codex / deepseek-harness / 第三方）可替换。

解决的问题：每家 harness SDK 的会话、流式、沙盒、中断、问答接口都不一样。业务代码如果直接调 SDK，换一家就要改一遍调用链。这个包把差异吃在适配器里，上层只认一套契约。

```
业务代码
   ↓  只认这一套
agent-harness  ── 契约 / 注册表 / 生命周期 / 能力模型
   ↓  适配器隔离差异
openai-codex  ·  deepseek-harness  ·  你的第三方 SDK
```

## 特性

- **零核心依赖**：契约、注册表、生命周期、能力模型只依赖 stdlib，不依赖 Django，不依赖任何 SDK
- **惰性加载**：不装某家 SDK 也能 import 本包；只有真正构造/启动那家基座时才需要它
- **能力可声明**：沙盒档位、中断、问答、技能注入等能力通过 `HarnessCapabilities` 查询，而不是让调用方 `try/except` 猜
- **差异显式化**：同一能力在不同基座上的强度差异（例如沙盒是 per-turn 还是 per-session）写在声明里，不隐藏
- **加新基座只改两处**：写一个适配器 + 注册一行，业务代码不动
- **会话状态抽象**（P0）：`SessionState` 统一会话身份，`SessionManager` 包内编排恢复快慢路径；
  `SessionStore` 三档默认（内存 / 文件 / Null），系统不实现也能跑，差异止于适配器
- **统一事件协议**（v1）：`stream_events()` 把 codex / dsh 的流式块归一成 `AgentEvent`
  （带 `sequence` / `turn_id` / `protocol_version`，可 `to_wire()` 推 SSE / 回放）；
  与旧 `stream()` 双轨并行，迁移不必一次到位
- **多会话并发池**（`RuntimePool`，0.5.0）：按 `(owner, session key)` 池化
  `SessionManager`；同会话串行、不同会话并行；容量上限 / 空闲回收 / 配置重建 /
  异常重建，且各自独立基座进程（进程级技能状态不串会话）
- **跨基座上下文交接**（0.6.0）：`SessionState.context` 保存业务滚动摘要；
  `resume_detailed()` 返回本次是否续接 / 新建原因 / 上次摘要；换基座、换模型
  或 home 丢失时，调用方可用 `append_turn()` 把摘要带进新会话首轮提示词
- **对话轮次编排**（`ConversationRunner`，0.7.0）：池租约 + 会话恢复 + 结构化输入
  （prompt / history / task_context 分开）+ 技能收敛 + 统一事件 + 终态严格 +
  checkpoint 后再发完成信号；本地与容器业务共用一份实现
- **结构化任务上下文**（`TaskContext`，0.7.0）：目标 / 阶段 / 已完成 / 产物 /
  决定 / 约束 / 下一步，随 `SessionState.task_context` 持久化，新建会话时注入
- **可观测性**（0.7.0）：`RuntimePool.stats()` 与 `ConversationRunner.stats()` 提供
  排队/获取耗时、冷启动耗时、重建/淘汰/回收、恢复成功率、首 token 耗时、
  checkpoint 失败率等指标；`pool.session(timeout=...)` 支持租约获取超时
- **执行可靠性**（0.8.0）：
  - 未知终态状态严格失败兜底（只认 `completed / success / succeeded`，其余落
    `turn.failed`，保留原始 status）；
  - `ConversationRunner.cancel(turn_id)` 主动取消（含排队 / 流式阶段），产出
    `turn.cancelled` 后抛 `HarnessCancelledError`，不 checkpoint；
  - `TurnJournal` 有界内存轮次日志：按 `turn_id` / `after_seq` 回放事件，供断线
    重连与排障；`turn_events()` / `active_turns()` 对外可查；
  - `StepRunner` 单步执行内核（`StepRequest / StepOutcome / StepRunner.run_chat`），
    工作流 / 容器执行器共享同一套事件、终态与结果归集实现
- **一致性修复**（0.8.3）：`ConversationRunner` 统一事件 `turn_id` 与连续
  `sequence`、delta-only 最终正文兜底、终态承诺前移且取消/失败指标与 Journal
  在终态事件交付前落定、重复 `turn_id` 抛 `DuplicateTurnError`、收到首个失败/
  取消终态即停止消费后续事件（终态唯一）；`TurnJournal` 深拷贝快照隔离（不可
  拷贝字段退化为浅拷贝，旁路日志不打断主流程）、识别序号缺口与游标超前
  （`reset_required`）、淘汰后 `finish()` 不抛错
- **终态策略与异常分类**（0.8.4）：收到任一终态即停止消费后续事件（首个终态
  生效，成功/失败/取消策略统一）；终态后取回上游原始异常原样抛出（`TimeoutError`
  / `HarnessIncompleteTurnError` 不再被重构成 `HarnessTurnFailedError`），上游阻塞
  有 `terminal_drain_grace` 兜底不挂死；新增 `ExecutionPhase`，流外阶段
  （acquire / resume / skills / checkpoint）失败也补发带 `phase` 的终态事件；
  新增 `turns_interrupted` 与 `stats().turns_running`，轮次计数守恒
- **终态策略统一**（0.9.0）：新增 `agent_harness.terminal`——`TerminalPolicy`
  （首个终态生效 / 事件过滤 / 一致异常 / 缺失终态 / 限时 drain / 显式关闭）与
  即用封装 `TerminalStream`，`ConversationRunner` 与 `StepRunner` 共用同一套
  实现。失败 / 取消终态一定抛异常且**异常类型与 Journal 终态一致**（冲突时用
  异常链保留原始诊断），返回前显式关闭上游流，不再依赖 GC 时机
- **用户输入与权限审批**（1.1.x）：统一事件 `user.input.request` /
  `user.input.resolved`；`TurnRequest.allow_user_input=True` 时本轮可暂停等待
  用户授权或回答，`ConversationRunner.answer_user_input()` 提交回答（取消后
  迟到回答一律拒绝）；事件写入 `TurnJournal` 可回放。默认关闭，无人值守步骤
  行为不变
- **孤儿任务可观测**（1.1.4）：关闭超时仍未退出的 SDK 事件泵任务会登记为孤儿，
  `orphan_pump_stats()`（也并入 `ConversationRunner.stats()["orphan_pump"]`）
  给出当前 / 累计 / 已回收数量、关闭超时次数与任务明细（backend / turn_id /
  原因 / 存活时长）
- **兼容扩展入口**（1.4）：`create_extended_registry(acp=,llm=)` 创建独立注册表，
  `resolve_target(backend, transport=)` 把 `backend + transport` 解析到规范注册名
  （codex-acp / dsh-acp / acp / llm）；默认注册表与老调用逐字不变，未启用提前报错
- **通用 ACP 后端**（1.5）：`codex-acp` / `dsh-acp` / `acp` 走 stdio JSON-RPC
  （官方 `agent-client-protocol`）；同一套会话/事件/取消/终态契约，权限默认拒绝，
  能力按握手协商；详见 `examples/acp_backend.py`
- **通用 LLM 直连**（1.6）：`llm` 后端支持 openai-chat / openai-responses /
  anthropic，httpx 异步流式（仅 llm extra 需要，基础包仍零强制依赖）；
  有状态 SSE / 完成信号检测 / 断流失败；首版只做文本，不执行工具/Shell/文件/MCP
- **Native 原生模型配置模式**（1.8.0）：显式 `model_source="native"` 时由官方
   Agent 自己管理模型连接与认证（Codex 官方登录、DSH 自身配置、已登录的 ACP Agent），
   包内不注入 custom API Key / Base URL / Provider / 模型路由；默认仍为 custom，
   旧调用与旧指纹 / 旧会话逐字兼容。能力可声明、可查询，提供可选的认证状态检测；
   custom ↔ native 切换会重建运行时且不会互相续接。

## 安装

```bash
pip install agent-harness                # 只有核心层（接口/注册表/能力模型）
pip install "agent-harness[codex]"       # 加 codex 基座
pip install "agent-harness[dsh]"         # 加 deepseek-harness 基座
pip install "agent-harness[all]"         # codex + dsh 都装
pip install "agent-harness[acp]"         # 加通用 ACP 后端（agent-client-protocol）
pip install "agent-harness[llm]"         # 通用 LLM 直连（httpx 异步流式）
```

从源码安装：

```bash
pip install -e .
```

> 要求 Python `>=3.12,<3.13`。SDK 版本在 extras 里硬钉，因为适配器与 SDK 版本强耦合。

## 快速开始

```python
import asyncio
from agent_harness import TaskAgentScope, SandboxLevel

async def main():
    cfg = {
        "provider_id": "my-gw",
        "protocol": "openai-responses",
        "base_url": "https://api.example.com/v1",
        "api_key": "...",
        "model": "some-model",
    }

    async with TaskAgentScope() as scope:
        agent = await scope.get("codex", config=cfg)

        # sandbox=None 表示沿用该基座的默认档位
        async with agent.session(cwd="/path/to/workdir", sandbox=SandboxLevel.WORKSPACE_WRITE) as chat:
            async for chunk in chat.stream("写一个 hello world"):
                if chunk.type == "delta":
                    print(chunk.text, end="", flush=True)
                elif chunk.type == "done":
                    print("\n---")
                    print("最终全文:", chunk.text)

asyncio.run(main())
```

不需要流式、只想跑一轮：

```python
async with agent.session(cwd="/path/to/workdir") as chat:
    text = await chat.ask("解释一下这段代码", timeout=120)
```

### 会话恢复（P0）

系统侧只给 key、入口配置和事件回调；恢复路径、指纹校验、home 丢失检测都在包内：

```python
from agent_harness import SessionManager, SessionEvent

def on_event(e: SessionEvent) -> None:
    print(e.kind, e.key, e.reason)   # new / resumed / fallback / state_missing / created

async with SessionManager(on_event=on_event) as mgr:   # 默认 FileSystemSessionStore
    chat = await mgr.resume(
        "user:123", backend="codex", config=cfg, cwd="/work", model="m",
    )
    try:
        async for chunk in chat.stream("继续上一轮"):
            ...
        await mgr.checkpoint("user:123", chat)   # 落盘会话身份
    finally:
        await chat.__aexit__(None, None, None)
```

`store=None` 自动用 `FileSystemSessionStore`（根目录 `AGENT_HARNESS_SESSIONS`）；
也可注入 `InMemorySessionStore`（测试）、`NullSessionStore`（不持久化）或自定义实现。
`checkpoint(..., portable=True)` 会把基座 home 打包进 payload，供跨机恢复。

> `ask()` 是**会话级**方法。`codex` 的 `CodexAgent` 额外提供了运行时级的 `agent.ask()`
> 便利方法（内部自动开会话），但那是 codex 独有扩展，不在契约里 —— 写跨基座代码请用会话级。

### 统一事件协议（v1）

业务只认 `AgentEvent`，不再分辨 codex 的 item / dsh 的 tool / 两种 usage 结构：

```python
from agent_harness import EventType

async with agent.session(cwd="/work") as chat:
    async for ev in chat.stream_events("写一个 hello world"):
        if ev.type is EventType.TEXT_DELTA:
            print(ev.data["text"], end="", flush=True)
        elif ev.type in (EventType.TOOL_COMPLETED, EventType.TOOL_FAILED):
            print("\n[工具]", ev.data["kind"], ev.data["summary"], ev.data["ok"])
        elif ev.type is EventType.TURN_COMPLETED:
            print("\n用量:", ev.data["usage"])
        # 推 SSE / 落库：ev.to_wire()  →  {"v":1,"type":"text.delta",...}
```

- 事件类型：`turn.started` · `text.delta` · `reasoning.delta`（预留）· `tool.started`（预留）·
  `tool.completed` · `tool.failed` · `usage.updated` · `turn.completed` · `turn.failed` · `turn.cancelled`
  · `session.checkpointed`（0.7.0：会话状态已落盘，先于最终 `turn.completed`）
- 业务侧统一用 `iter_session_events(chat, prompt, **kwargs)`：原生事件通道优先，第三方只实现旧
  `stream()` 时自动归一化；工具事件 `data` 含 `title`（展示用一行）与 `summary/detail/ok/...`。
- `sequence` 每轮从 1 递增（可配合 `start_sequence` 续传），`to_wire()` 输出可 `json.dumps`，
  `AgentEvent.from_wire()` 反向还原。
- `tool.*` 的 `data` 口径：`kind`（`command` / `file` / `tool`）、`name`、`summary`、`title`、
  `detail`（≤4000 字符）、`ok`；命令另带 `command` / `exit_code` / `duration_ms`，文件变更带 `paths`。
- 技能：`chat.enforce_skill_selection(roots, keep_system_skills=...)`（codex 收敛开关，dsh 返回
  `supported=False`）；`HarnessCapabilities.event_stream` / `skills_at_session_start` 声明能力。
- 错误：统一基类 `HarnessError` + `classify_error(exc)`（`cancelled/timeout/not_started/config/parse/fatal`）。
- `usage.updated` 只是信息流；**计费/扣点以 `turn.completed.data["usage"]` 为准**（成功落库才扣）。
- `ev.raw` 保留归一化前的原始块，仅进程内调试用，`to_wire()` 默认不带；业务不要依赖它。

### 多会话并发池（`RuntimePool`，0.5.0）

```python
from agent_harness import RuntimePool, SessionManager

pool = RuntimePool(
    lambda owner, key: SessionManager(root=f"/sessions/{owner}"),
    max_per_owner=4,      # 同 owner 最多保留的会话运行时（0 = 不限）
    max_entries=32,       # 全局上限（0 = 不限）
    idle_timeout=1800,    # 空闲回收秒（<=0 关闭）
)

async with pool.session(owner=user_key, key=session_key, config_fp=fp) as lease:
    chat = await lease.manager.resume(session_key, backend="codex", config=cfg, cwd=cwd)
    ...
```

- **同会话串行、不同会话并行**：一个会话一个 `SessionManager`（→ 独立基座进程），
  codex 的 `extraRoots` / dsh 的 `customSkillDirs` 等进程级状态天然隔离。
- **容量**：超出 `max_per_owner` / `max_entries` 时先淘汰空闲 LRU 槽位（关 runtime），
  无空闲可淘汰就等待；绝不抽掉正在跑的会话。
- **配置变更**：同会话 `config_fp` 变化 → 关旧 manager 并重建（磁盘会话状态保留）。
- **空闲回收**：`release_idle()` 跳过在跑的；`touch(owner, key=None)` 刷新活跃时间。
- **异常重建**：`invalidate(owner, key=None)` 显式失效；lease 体内抛出崩溃类异常
  （如 `TransportClosedError`、`HarnessNotStartedError`）自动回收该 runtime；
  也可传 `health_check=lambda manager: bool` 在复用空闲槽位前校验。
- **获取超时（0.7.0）**：`pool.session(..., timeout=300)` 等待超时抛 `HarnessTimeoutError`；
  超时只放弃本次等待，不影响槽位与后续请求。
- **指标（0.7.0）**：`pool.stats()` 含 `entries / busy / idle / waiting / metrics`；
  `metrics` 覆盖 acquire 等待均值/最大值、超时次数、工厂创建耗时、重建/淘汰/空闲回收/
  失效次数。`stats(include_owners=False)` 用于健康接口脱敏输出。
- **边界**：隔离的是进程级状态；`CODEX_HOME` / `DSH_HOME` 仍是共享目录（按 thread_id /
  技能路径分文件），dsh 的共享 home 启动竞态已按 home 串行化。

### 上下文交接（跨基座 / 新会话可带上下文，0.6.0）

```python
from agent_harness import append_turn

result = await manager.resume_detailed(key, backend="dsh", config=cfg, cwd=work)
prompt = user_prompt
if not result.resumed and result.context:      # 换基座 / 换模型 / home 丢失
    prompt = "【上一会话摘要】\n" + result.context + "\n【新消息】\n" + user_prompt
# ... 跑完本轮 ...
new_context = append_turn(result.context, user_prompt, reply_text, max_chars=4000)
await manager.checkpoint(key, chat, context=new_context)
```

- `SessionState.context`：业务方保存的滚动摘要（旧调用 `checkpoint(key, chat)` 不传
  `context` 时**保留**原摘要，不会被清空）。
- `resume_detailed()` 返回 `ResumeResult(chat, resumed, reason, previous_backend,
  previous_session_id, context)`；`resume()` 仍只返回 `chat`（旧调用零改动）。
- 包只负责「持久化摘要 + 告诉你本次是不是新会话」，提示词怎么拼由业务层决定。

### 对话轮次编排（`ConversationRunner`，0.7.0）

业务层只组装结构化输入与转换事件，轮次生命周期全部在包内：

```python
from agent_harness import ConversationRunner, TurnRequest, TaskContext, RuntimePool

runner = ConversationRunner(
    pool, handoff_chars=4000, keep_system_skills=False,
    acquire_timeout=600,          # 租约获取等待上限（秒）；None = 不限
)

request = TurnRequest(
    prompt="继续修改第四章",
    history="",                   # 独立的历史回放正文（与用户原文分离）
    skills=("/sessions/u/.skills/xxx",),
    task_context=TaskContext(objective="毕业论文", stage="第四章修改",
                             artifacts=["论文/初稿.docx"]),
)
async for ev in runner.stream(
    owner=user_key, key=session_key, backend="codex",
    config=cfg, cwd=cwd, model=model, sandbox="workspace-write", request=request,
):
    ...  # ev.type: text.delta / tool.* / session.checkpointed / turn.completed ...
```

- **事件顺序**：`text.delta` / `tool.*` → `session.checkpointed`（已落盘）→
  `turn.completed`（最终成功）。`session.checkpointed.data` 含 `session_id`、`resumed`、
  `resume_reason`、`history_applied`、`usage`、`chars`、`skills`、`duration_ms`、
  `first_token_ms`。
- **本地与远程零重复**：上下文拼装、技能收敛、终态校验、摘要滚动、done 顺序都在这里，
  业务只需要实现 `TurnRequest` 字段来源与 wire 事件转换。
- **历史回放确认**：`history` 在续接成功时不重复注入但仍回报 `history_applied=True`
  （成功 checkpoint 后）；业务据此清除快照，失败则保留重试。
- **`TaskContext`**：`render()` 生成提示词块；新建会话时与历史 / 摘要一起前置注入
  （顺序：任务上下文 → 历史回放（优先）/ 滚动摘要 → 用户原文）。

## 核心概念

### 契约（`contracts.py`）

| 接口 | 成员 |
|---|---|
| `AgentRuntime` | `start()` / `close()` / `session(thread_id, cwd, skills, sandbox, **kwargs)` |
| `AgentSession` | `__aenter__` / `__aexit__` / `ask()` / `stream()` / `cancel()` / `thread_id` / `last_record` |

`HarnessRuntime` / `HarnessSession` 是别名，语义完全相同。

### 注册表（`registry.py`）

```python
from agent_harness import HarnessRegistry, HarnessSpec, create_default_registry

reg = create_default_registry()          # 内置 codex / dsh
reg.names()                              # ('codex', 'dsh')
reg.capabilities("codex")                # 能力声明

reg.register(HarnessSpec(
    name="my-agent",
    factory=lambda *, config=None, logger=None: MyRuntime(config),
    capabilities=HarnessCapabilities(...),
))
```

同一名字重复注册会报错（防止第三方包悄悄覆盖内置基座），确需覆盖要显式 `replace=True`。

### 生命周期（`scope.py`）

`TaskAgentScope` 是任务级 agent 池：同一任务内同一基座只起一个实例，按基座分锁可并行启动，退出时统一关闭（超时 30s，失败只记日志不抛）。

```python
async with TaskAgentScope() as scope:
    a = await scope.get("codex", config=cfg)
```

也可以不用池，直接构造：

```python
from agent_harness import build_agent
agent = build_agent("codex", config=cfg)   # 未启动，需自己 await agent.start()
```

**Scope 缓存、参数覆盖与并发身份规则（1.8.0）**：

- **custom DSH 连接参数入口与优先级**：既可放在 `config`（顶层 `api_key` / `base_url` / `model`
  / `dsh_home` / `provider_id`+`protocol` / `extra` 等），也可作为 `scope.get("dsh", ...)`、
  `build_agent` 或 `build_dsh_agent` 的工厂覆盖 kwargs（如 `api_key="..."`、`dsh_home="..."`）。
  连接参数合并优先级：**工厂覆盖 kwargs > `config.extra` > `config` 顶层 > 环境/settings 默认**。
  其中 **Home（`dsh_home`）优先级为：工厂 `kwargs.dsh_home` > `config.extra.dsh_home` >
  `config.dsh_home` > settings/默认目录**（与 1.7.0 一致；空串/`None` 工厂 Home 视为未指定，
  不覆盖低优先级 Home）。`provider_id`+`protocol` 仅在 config 合并阶段转换为 `provider`/`api`
  （kwargs override 裸写 `provider_id` 不改路由）。
- **何时重建 / 何时复用（第六、七轮方向性规则）**：最终生效的静态运行时配置（连接参数、模型、
  Home、`extra_env`、`mcp_servers` 等）变化时，Scope 先关闭旧实例再创建新实例；被高优先级
  override 覆盖的低优先级字段变化不影响身份。`user_input_handler` / `logger` 等动态参数
  变化不触发重建。方向矩阵：
  - 未指定配置 → 未指定配置：复用（即使期间系统默认环境变化，只要调用方仍未指定新配置就继续复用）；
  - 显式配置 A → 未指定配置（`config=None` 或不传 `config`）：兼容复用 A；
  - 默认实例（创建时默认配置 A）→ 显式配置 B：用新请求最终有效配置与**实例创建时的实际摘要**
    比较——一致则复用（例如默认仍是 A 时的 `{}` / 仅默认 `model_source`），不同则关闭旧实例
    重建并应用新配置。即使系统默认已从 A 变成 B，旧实例 A 也不会被误判为与 B 等价；
  - 显式 A → 相同 A：复用；显式 A → 不同 B：重建；Custom ↔ Native：重建。
- **默认 Runtime 的创建时配置快照（第七轮）**：Scope 为每个已缓存内置 DSH 实例在内部保存
  `_effective_digests`（仅 16 位十六进制摘要，不存明文 key/配置）。该摘要只在实例 `start()`
  成功且归属校验通过后，从**实际实例持有的 `_config`** 计算并登记；旧实例淘汰、启动失败/
  取消未入缓存、延迟完成的废弃任务、`Scope.close()` 时均同步清理，绝不回填。即使默认配置
  在请求进入与实例构造之间变化，缓存摘要也始终对应实例实际创建配置。
- **凭据/默认轮换的支持边界（不是自动热更新）**：本机制不做环境轮询或自动账号刷新。当系统
  默认凭据/模型轮换后，调用方需在下一次 `get` 中**显式传入新配置**才会触发比较与重建；完全
  不传新配置时仍按历史语义复用。若 SDK 在更晚的子进程启动阶段才读取的宿主环境值或外部官方
  账号文件状态发生变化，超出 Scope 配置快照识别范围，需调用方显式传入配置或使用独立 Scope。
- **`config=None` 与 `config={}` 边界**：`config=None` 表示未指定新配置（`fp` 为空），`config={}`
  表示显式空配置（`fp` 非空），两者并发初始化仍按不同身份拒绝冲突；顺序上默认配置未变时
  默认实例与 `{}` 最终运行时配置等价，允许复用；默认配置已变时 `{}` 按当前默认构造新实例。
- **Native 与 Custom 的 Home 规则区分**：Custom DSH 按上面的覆盖优先级生效；Native 继续执行
  严格规则——多个显式 Home 来源（含工厂 kw 与 config/extra）指向不同目录时早抛
  `HarnessConfigError`（只报字段名），同路径不同写法允许。
- **等价写法复用**：省略 `model_source` 与 `"custom"` / `ModelSource.CUSTOM` / `None` / `""` /
  大小写空白变体 / `acp.model_source` 等价；`native` 的枚举/嵌套/大小写写法同理；Home 的
  `str`/`Path`、等价绝对路径与后端支持的合法嵌套位置（如 native 的 `acp.dsh_home`、DSH 的
  `extra.dsh_home`）在一致时等价。非法 `model_source` 与冲突写法仍抛 `HarnessConfigError`。
- **DSH Native 完整账号身份 vs 实际配置快照（第八轮）**：内置 DSH 在 native 模式下同时维护两个
  独立的身份维度——完整原生账号身份（`scope_native_base_fp` 经 `runtime_cache_identity` 计算，
  覆盖 `runtime_identity`、`native_identity`、原生 Home、model/profile/配置与环境摘要，支持
  `ResolvedIdentity` 结构化传入）和实际实例创建时的配置快照（`_effective_digests`）。缓存复用
  必须两者同时一致：同一官方 Home 下切换 `runtime_identity` 或 `native_identity` 任一字段都会
  关闭旧 Runtime 并重建（绝不因为 Home/模型相同而复用旧账号）；两者均一致才复用。Custom 模式
  继续使用第七轮的创建时配置快照，不受 Native 规则影响。同一官方 Home 切换账号请为每次 `get`
  显式传入当前 `runtime_identity`（或通过 `SessionManager.resume(..., runtime_identity=...)` /
  `native_identity` 传递非敏感账号标识）。
- **并发限制**：同一 Scope 同一 backend 只允许同身份并发共享初始化；不同 key、不同 Home
  或 custom/native 混用的并发初始化会明确抛 `HarnessError`。多账号同时在线请使用独立
  `TaskAgentScope`（或 `RuntimePool` 不同槽位）。Scope 只存凭据摘要，异常文本只报字段名。

### 能力模型（`capabilities.py`）

| 类型 | 用途 |
|---|---|
| `SandboxLevel` | 统一沙盒档位：`READ_ONLY` / `WORKSPACE_WRITE` / `FULL_ACCESS` |
| `HarnessCapabilities` | 基座能力声明（沙盒档位、作用域、中断、steer、问答、技能、stream_items、结构化输出） |
| `StreamChunkSpec` | 流式块最小契约：`delta` / `tool` / `item` / `done` 四种 |
| `UsageRecord` | token 指标最小字段集（缺失即 None） |
| `SkillReport` | 技能注入结果（请求了哪些、实际可见哪些、缺哪些） |
| `UserInputRequest` / `UserInputAnswer` | 统一问答/审批 |
| `ExecutionReport` | 一轮执行的可观测报告（沙盒强度、中断方式、用量） |

内置基座的能力声明：

| | codex | dsh |
|---|---|---|
| 沙盒档位 | 三档 | 三档 |
| 沙盒作用域 | `per_turn` | `per_session` |
| 中断 | ✅ | ⚠️ 降级为关进程 |
| steer | ✅ | ❌ |
| 用户问答 | ✅ | ✅ |
| stream_items | ✅ | ❌ |
| 结构化输出 | ✅ | ❌ |

## 扩展后端：ACP 与 LLM 直连（1.4–1.7）

老调用完全不变：不传 `registry` / `transport` 时永远走原 SDK 默认路径。新后端显式启用。

### 安装与依赖边界

```bash
pip install agent-harness                 # 基础包：零强制外部依赖（仅 stdlib）
pip install "agent-harness[codex]"        # openai-codex + CLI 二进制
pip install "agent-harness[dsh]"          # deepseek-harness-sdk + runtime-bin
pip install "agent-harness[acp]"          # agent-client-protocol==1.1.0
pip install "agent-harness[llm]"          # httpx==0.28.1
pip install "agent-harness[codex,dsh,acp,llm]"  # 全部（[all] 仍为 codex+dsh）
```

基础包 import 不会启动任何子进程，也不会 import 任何 SDK / httpx / acp。
扩展依赖缺失时只有真正使用对应后端才给出清晰安装提示；未安装 ACP SDK 时纯模拟
测试仍可运行，依赖 SDK 的测试按契约跳过。

### SDK 与 ACP 的区别 / 如何选择

| 维度 | 原生 SDK 后端（codex / dsh） | ACP 后端（codex-acp / dsh-acp / acp） |
|---|---|---|
| 通信 | 各 SDK 自有接口（含 DSH `--patch` 真流式桥接） | 官方 ACP stdio JSON-RPC |
| 能力 | 已知、静态声明 | 握手协商（`InitializeResponse`）后确定 |
| 适用 | 追求原生特性与稳定路径 | 接入任意 ACP Agent、统一协议、跨 Agent |
| 回退 | 默认路径 | 省略 `transport` 或 `transport="sdk"` 即回退 |

默认建议继续使用原生 SDK；需要接入第三方 ACP Agent、或希望用统一协议替换
codex/dsh 时再用 ACP。显式 `transport="acp"` 未启用扩展注册表会提前报错，绝不
静默切换基座。

### Codex ACP 配置

```python
registry = create_extended_registry(acp=True)
agent = build_agent("codex-acp", registry=registry, config={"acp": {
    "codex_acp_command": "codex-acp",       # 也可指向 node 等可执行文件
    "codex_acp_args": [],                    # 例如 [".../@agentclientprotocol/codex-acp/dist/index.js"]
    "env": {"CODEX_HOME": "/tmp/codex-home", "OPENAI_API_KEY": "..."},
    "timeout": 120.0, "start_timeout": 30.0, "stop_grace": 2.0,
}})
```

适配器：`@agentclientprotocol/codex-acp`（原 `@zed-industries/codex-acp` 已弃用），
底层调用 Codex CLI；模型供应商/网关通过 Codex 自身配置（`CODEX_HOME/config.toml`
的 `model_providers`）或环境变量配置，本包不代理、不转发认证。

### DSH ACP 配置

```python
agent = build_agent("dsh-acp", registry=registry, config={"acp": {
    "dsh_command": "/path/to/dsh",           # 默认 "dsh"
    "dsh_home": "/path/to/dsh-home",         # 必须显式提供（临时目录即可）
    "env": {"DEEPSEEK_BASE_URL": "http://127.0.0.1:PORT/v1",
            "DEEPSEEK_API_KEY": "sk-..."},
}})
```

DSH ACP 走 `dsh --profile acp`；模型地址/密钥通过 `acp.env` 注入子进程，不在包内保存。

### 自定义 ACP 配置

```python
agent = build_agent("acp", registry=registry, config={"acp": {
    "command": "/trusted/agent-binary",      # 必须由可信宿主配置，缺省拒绝
    "args": ["--stdio"],
    "env": {"TOKEN": "..."},
    "env_allowlist": ["PATH", "HOME"],        # 可选：覆盖默认最小继承白名单
    "permission_handler": handler,            # 可选：返回 optionId 才放行，默认拒绝
    "permission_timeout": 30.0,
    "auth_method_id": "env-token",            # 可选：Agent 声明认证方式时显式认证
    "max_unsafe_sessions": 4096,              # 不安全会话分代隔离容量
    "update_queue_maxsize": 10000,            # 单会话 update 队列条数上限
    "update_queue_max_bytes": 1048576,        # 单会话文本/思考合并字节预算
    "session_close_policy": "auto",           # auto | close | keep（keep 仅在可恢复时保留）
}})
```

命令只能来自可信宿主配置，禁止从模型回复或非可信会话消息构造。

### 三种 LLM 协议配置

```python
cfg = {
    "protocol": "openai-chat",        # openai-chat | openai-responses | anthropic
    "base_url": "https://api.example.com/v1",
    "api_key": "...",
    "model": "some-model",
    "timeout": 120.0,                 # 单次请求 / 整体 turn 超时（秒）
    "max_tokens": 4096,
    "llm": {
        "extra_headers": {"X-Tenant": "t1"},
        "anthropic_version": "2023-06-01",
        "max_history_turns": 50,       # 历史预算（防无限增长）
        "max_history_chars": 200000,
        "max_sessions": 128,           # 会话缓存上限
        "session_idle_seconds": 1800,  # 空闲回收阈值（<=0 关闭空闲回收）
    },
}
agent = build_agent("llm", registry=registry, config=cfg)
```

`base_url` 不做版本路径自动拼接；认证头只发往配置的 URL（不跟随重定向）；
`api_key` 只进请求头与受控摘要，不落日志 / 事件 / 状态。

### 单轮、流式、多轮与取消示例

```python
agent = build_agent("llm", registry=registry, config=cfg)
await agent.start()
try:
    async with agent.session(cwd=".") as chat:
        reply = await chat.ask("单轮非流式")            # 默认走真实 httpx
        async for ev in chat.stream("流式问题", timeout=30):
            if ev.type is EventType.TEXT_DELTA:
                print(ev.data["text"], end="")
        await chat.ask("第二轮")                       # 同一会话自动携带历史
        task = asyncio.create_task(chat.ask("长任务", timeout=120))
        await asyncio.sleep(0.1)
        await chat.cancel()                            # 立即中断阻塞中的 HTTP
finally:
    await agent.close()
```

`ConversationRunner` / `StepRunner` 用法与原生 SDK 完全一致；LLM 会话缓存有界
（`llm.max_sessions` 默认 128，支持空闲回收 `session_idle_seconds`、显式
`release_session()` / `close_session()`，正在执行/仍在上下文内的会话不淘汰，容量
冲突时允许暂时超限并在退出上下文后及时回收）；空闲过期在缓存命中刷新访问时间
**之前**判断（`session_home_exists` 与实际恢复一致）；对缓存会话显式传入新的
`model` 会按契约更新**后续新发起请求**的模型（不静默发往旧模型）；已发起的
`ask` / `stream` / `stream_events` 在进入会话锁等待前固定模型快照，因此在途/已
排队请求即使同 ID 别名随后切换模型仍使用发起时模型（按同 ID 别名的调用方需在
空闲时切换后，再发起新请求以获得新模型）；同逻辑 ID 始终复用同一把会话锁，
嵌套上下文退出不误取消其他在途调用。`runtime.close()` 立即阻止新请求，有界
清理在途/等锁任务并使旧 Session 永久失效（Runtime 重新 `start()` 后旧句柄仍
不可复活）；`release_session` / `close_session` / LRU 淘汰同样使旧句柄失效，绝不
出现同 ID 两把可执行锁；旧会话不可复活，走新建 + 宿主 `history` / 上下文摘要注入。
流式建流（`async def transport` 返回前）与 SSE 读取共用同一绝对截止时间与取消
信号，`chat.cancel()` / `release_session()` / `runtime.close()` / 超时 / 外层任务
取消均可中止等待并及时关闭资源；注入的同步 transport 在线程中运行，其内部同步
阻塞无法被 asyncio 强制中断（调用方任务可及时返回，但后台线程需自行结束）。
`start()` / `close()` 串行化，并发启动不重复创建共享 HTTP client、关闭后不会被
早先启动任务复活，取消启动会关闭线程稍后产出的孤儿 client。

### RuntimePool 与 Session 生命周期

- `RuntimePool(manager_factory)` 按 `(owner, key)` 池化 `SessionManager`：同会话
  串行、不同会话并行；`config_fp`（可传 `backend`+`config` 自动计算）变化会重建
  manager；`close_all()` / `release_idle()` 释放运行时。
- ACP `AcpRuntime.start()` 并发安全、`close()` 幂等；`close()` 在生命周期锁内
  推进实例代际并第一时间设置关停闸门：`_closing` 期间 `session()` / `new_session`
  / `load_session` / `resume_session` / `list_sessions` 等新业务一律拒绝，且清理由
  独立任务执行、抵抗调用方取消（清理完成后仍会把取消通知调用方），并发
  `close()`/`start()` 由生命周期锁串行化，关停期间不会产生下一代可用对象。所有
  旧 `AcpSession` 本地句柄永久失效（旧句柄的 ask/stream/stream_events/cancel/
  close_native 均拒绝，延迟退出/旧轮清理不会触碰新连接的缓存、锁、路由队列，
  也不会向新连接发 cancel/close）；同 Runtime 重启后新对象仍按正常
  `load/resume` 流程恢复可持久化的远端会话。会话 `async with` 退出时：
  支持原生恢复（load/resume）且安全的会话**保留远端原生会话**，只释放本地包装、
  锁与路由队列；不支持恢复、不可复用或 `session_close_policy="close"` 时关闭
  原生会话。`session_close_policy="keep"` 仅在 Agent 声明原生恢复能力时保留；
  无恢复能力时修正为关闭，避免留下无法复用的远端泄漏。`chat.close_native()` 可
  显式销毁持久会话；显式关闭后该包装对象永久退役，重入在发出 RPC 前拒绝；若
  仍有其他活动持有者（上下文或在途轮次）共享同一原生会话则拒绝关闭，避免单方
  关闭伤害其他持有者；无其他持有者时保留退出后显式关闭契约。`close()` 清理全部
  会话、锁、路由队列并结束子进程树（Windows 在父进程存活时执行
  `taskkill /F /T` 并验证后代退出）。同一活动会话禁止重复
  `async with`（在任何状态变更与 RPC 前抛 `AcpSessionConflictError`，外层上下文
  保持可用）；同一 `thread_id` 不同 `cwd` 不允许静默复用；远端 `new_session`
  返回已被其他活动会话占用的重复 ID 时拒绝覆盖、不误关原对象。同一 Runtime 内
  按原生 sessionId 管理活动上下文与在途轮次引用：两个包装对象可合法重入、串行
  并共享安全状态，退出/失败清理仅移除自身引用；最后持有者清理按原生 ID 与当前
  持有者核定，不依赖退出顺序（`b→a` 或 `a→b`、延迟结束的轮次、正常/不安全会话
  均清理缓存与空闲锁，不安全会话远端只关闭一次），且不会误删清理期间刚接管的
  新包装对象缓存；已退出或已转交对象的 `cancel()` / `close_native()` 明确拒绝且
  不影响当前持有者。最外层上下文退出立即撤销尚未拿锁的旧等待请求，锁内与跨
  `await` 复查进入令牌；已开始的旧轮次继续交付其缓冲事件/终态且不计作新 RPC；
  退出后立即重进产生新令牌，旧等待者不能借用。真实原生 ID 之间切换（如无恢复
  能力的 Agent 重新进入产生新 ID）前若旧轮次仍在途或仍持锁则抛出
  `AcpSessionConflictError` 且不发出新建 RPC；切换后重置新 ID 的本地 closed/
  unsafe 状态，但不洗掉旧 ID 在 Runtime 中的隔离标记，也绝不迁移仍被旧轮次
  持有的会话锁。  `AcpRuntime.close()` 在递增代际后用关停中的原连接对不安全 /
  不可恢复 / `session_close_policy="close"` 会话执行有界、幂等、去重的远端
  `close_session`（失败不阻断），安全可恢复会话保留；旧句柄 stale 保护不变。
  `start()` 若已观察到关停开始会先在锁外等待所有关停任务与 `_closing` 结束，
  再重启并正常创建/使用会话；`close()` 的闸门/计数在调用方取消或内部任务失败后
  仍会归零复位。ACP RPC 绑定发起时的连接与 Runtime 代际：`new_session` /
  `load_session` / `resume_session` / `list_sessions` 的成功、错误与超时结果在
  跨 `await` 返回后都复核归属，旧连接的迟到响应不会写入 `_record_safe_session`、
  隔离记录、缓存或返回给调用方，而是按句柄失效失败；`close_session` 的
  `router.drop` 在 router 锁内按连接代际 guard 复核，旧 finally 的
  `end_session_close` 仅在归属令牌匹配时清除关闭标记，不污染新一代同 ID 清理态。
  同一物理连接生命周期内同一 `sessionId` 只发起一次远端 `close_session` 尝试：
  记录状态明确区分 `inflight` / `succeeded` / `failed` / `skipped_stale`，并发
  调用等待同一个受 shield 保护的共享任务（取消等待方不取消共享 RPC），成功或
  失败后不再自动重试（新连接重启才重置），显式关闭进行中/失败/取消与
  `Runtime.close` 并发时也不会重复发送。关闭状态同时由共享关闭任务判定
  （`is_session_closing`）：取消显式关闭/上下文退出等待者时共享 RPC 继续，且
  到共享任务完成（含队列清理）前同连接同 ID 均拒绝 `load/resume`/进入；在途
  记录与终态去重信息分离，完成后释放 Task/conn/spawned 引用，终态表有界
  （`max(64, min(4096, max_sessions*4))` 条）并以固定 64KB 布隆记住历史已关闭
  ID（被淘汰旧 ID 再次关闭不无条件重发）；新建/加载/恢复的新会话生命周期清除
  旧终态并强制发送，避免误跳必要关闭；启停/新连接重置全部记录。退出上下文且
  不在活动表的旧句柄显式关闭若在 `Runtime.close()` 时仍 inflight，关停不无限
  等待：旧任务自身受 `close_timeout` 约束并由连接代际守卫隔离，可能短暂留存但不
  触碰新连接状态/队列/标记。
- ACP 不安全会话采用**有限内存 + 分代隔离**（`acp.max_unsafe_sessions`，默认
  4096）：标记 `mark_unsafe()` 的会话容量溢出后提升代际，旧代/未知 ID 保守禁止
  自动 `load/resume`；另有固定 64KB 布隆过滤器跨代记住已隔离 ID，`new_session`
  返回重复 ID 时绝不清除风险标记。会话语义：只支持同一连接内多轮的 Agent 在同一
  上下文内连续多轮保留历史，跨上下文/跨 Runner 轮次明确新建（Runner 通过上下文
  摘要注入衔接，不谎称原生恢复）；`SessionState.resume_invalidated` 持久化失效
  状态，重启/换 Runtime 后也不会向远端发送旧 ID 的 `load/resume`。
- ACP 显式能力需求（`sandbox` / `model` / `skills` / `mcp_servers`）在创建会话前
  校验：标准 ACP 无法保证的沙盒/模型/技能要求一律 fail-closed 抛
  `HarnessUnsupportedCapabilityError`；逐轮 `ask` / `stream` / `stream_events`
  的显式不支持能力（如 `skills`、`model`、`sandbox`、`mcp_servers`、`effort`）同样
  在提交前拒绝，远端 prompt 次数为 0；上层正常默认参数（`allow_user_input`、
  `yield_items`、`drain_timeout` 等）放行，避免 **kwargs 静默吞能力。MCP 按握手
  协商的传输类型校验并实际传给 `new_session` / `load_session` / `resume_session`。
- ACP 单会话 update 队列有界（`acp.update_queue_maxsize`，默认 10000）：正文/思考
  增量在队满时保序合并（不丢字），usage 快照取最新；文本/思考合并另有单会话
  UTF-8 字节预算（`acp.update_queue_max_bytes`，默认 1 MiB），超限与无法合并的
  关键事件溢出时明确终止该轮为 `HarnessIncompleteTurnError`，绝不以残缺正文成功。
  未知会话预注册缓存、按会话溢出统计、已关闭会话集合均有界，淘汰/关闭时同步
  清理关联状态，重复关闭不会无限增长。
- LLM 同会话并发调用串行；不同会话并行；每轮独立 `cancel_event`，不覆盖其他请求。
  最外层上下文退出会撤销尚未拿锁的旧等待请求（令牌失效，`HarnessCancelledError`），
  重进同一对象产生新令牌、旧等待者不能借用；嵌套内层退出不改变令牌、不取消外层
  在途调用；已完成轮次的历史/结果保留，重进不会重复发起 RPC。提前关闭/取消/异常
  结束流时先在 finally 中有界关闭内部流（默认 1.0s，取消恶意阻塞清理），再释放
  会话锁；正常/异常/取消/提前关闭均只关闭一次且不覆盖原始错误。自定义异步迭代器
  的非流式路径（`send_nonstream` 消费与 `_call_nonstream` 备用消费）复用同一
  有界清理机制：超时/主动取消/release/关闭/外层任务取消/正常结束时均在宽限期内
  关闭一次迭代器、释放会话锁且失败不写历史。异步可迭代对象与其迭代器不是同一
  对象时（如带 `aclose` 的 Body 配合 `__aiter__` 异步生成器），先有界关闭迭代器
  再关闭外层可迭代对象，两者互不短路；同一对象只关闭一次；`__aiter__` 抛错也会
  关闭外层资源；清理异常不覆盖正文/超时/取消原始错误。自定义同步 transport
  返回的可关闭对象同样统一清理：`iter`/`next`/`close` 均在线程执行，iterable 与
  iterator 身份去重、独立资源分别关闭一次；若线程中的 `next` 尚未返回，`close`
  延后至该 `next` 返回后在同一线程执行（不与 `next` 并发），超时/取消及时返回
  并释放会话锁；同步阻塞调用无法被强制中断，阻塞 `close` 最多等待 1.0s 宽限。
  Responses 流式/
  非流式均要求事件类型与内部 `status` 共同校验：`status=completed`
  才算正常完成；`queued` / `in_progress` / 未知 / 缺失 `status` / 事件与状态矛盾
  （含 completed + incomplete_details）一律不成功；`response.incomplete` 事件即使
  缺少内部 `status` 也按其 `incomplete_details.reason` 归类（如输出长度限制），
  不得回落为成功；空对象响应仍按空响应不完整失败；失败不写历史、不自动重试。

### 身份隔离规则

- 原生 `codex` / `dsh`：沿用旧 `config_fingerprint`（输出逐字不变）；旧存档
  （`runtime_identity` 为空）按旧行为续接。
- 扩展后端：`resolve_runtime_identity(backend, config)` 对整份有效配置做结构化
  规范化摘要（命令 / 参数 / 环境变量值 / DSH_HOME / env_allowlist / 权限字典值 /
  回调身份 / LLM 协议 / 模型 / URL / 凭据 / extra_headers 等），并把**实际启动
  会继承/注入的有效环境**（`CODEX_HOME`、`DSH_HOME`、`HOME`/`USERPROFILE`、
  显式允许的认证类环境变量、非本机 LLM 代理变量）纳入受控摘要；敏感值不落明文，
  `PATH`/`TEMP` 等噪声变量不触发重建。
- `effective_runtime_identity(backend, config, extra)` 统一收敛自动身份与调用方
  附加身份（幂等合并，外部身份不能覆盖自动身份）；`SessionManager.resume()` /
  `resume_detailed()` 直接调用也会自动计算，不依赖宿主手填；`checkpoint` 保存
  实际有效身份。
- 扩展后端旧存档缺少身份时保守新建（`runtime_identity_missing`），绝不加载旧
  原生 ID；身份变化（换程序 / 参数 / 账号 / 环境 / 权限 / 回调 / 模型）返回
  `resumed=False` 且不向新账号发送旧 ID 的 `load`。
- 身份自动贯穿 `TaskAgentScope` → `RuntimePool` → `ConversationRunner` →
  `SessionManager` → `SessionState` → 恢复流程；原生后端空身份旧存档兼容不变。

### 能力矩阵

| 能力 | codex | dsh | ACP（静态 / 协商） | LLM |
|---|---|---|---|---|
| 事件通道 `event_stream` | ✅ | ✅ | ✅ / 协商确定 | ✅ |
| 中断 `interrupt` | ✅ | ❌（降级杀进程） | ✅（`session/cancel`） | ❌ |
| 会话恢复 | ✅ thread | ✅ session | ✅ 协议声明，协商收窄 | ✅ 同进程内存会话 |
| MCP 凭据承载 | header/env | header/query/env | 默认 fail-closed（不伪造） | ❌ |
| 工具执行 | ✅ | ✅ | 由 Agent 决定（权限默认拒绝） | ❌（首版纯文本） |
| 结构化输出 / 技能 | ✅ | 部分 | 不声明 | ❌ |
| 模型来源 `model_source` | custom / native | custom / native | custom / native | 仅 custom |
| native 显式 `model` | ✅ | ✅ | ❌（无标准接口） | — |
| 认证状态 `check_auth` | ✅ 官方 `account/read` | ❌ unsupported | ❌ unsupported | ❌ unsupported |

`runtime.effective_capabilities` = 静态声明 ∩ 握手协商 ∩ 宿主允许；实例协商结果
独立保存，不回写全局注册表。`usage_update` 的上下文窗口占用与
`PromptResponse.usage` 的本轮 token 用量分开上报。ACP 显式 sandbox / model /
skills 需求 fail-closed 拒绝；LLM 显式 sandbox / skills 需求拒绝（model 支持
会话级覆盖）；MCP 需 Agent 协商对应传输类型后才传递。

ACP 停止原因语义：`end_turn` 正常完成；`cancelled` 取消；`max_tokens` /
`max_turn_requests` / `refusal` / 缺失或未知原因一律失败终态（保留原始
`stop_reason` 与 `error_type`，聊天流仍可展示已收到的部分输出，但工作流能识别
产物不完整）。

LLM 完成判定（三协议流式与非流式一致）：必须收到协议原生完成信号（OpenAI Chat
`finish_reason`、Responses `response.completed` 有效状态、Anthropic
`message_delta.stop_reason` + `message_stop`）；`[DONE]` 只是传输结束，不替代
业务完成；空正文 / 纯空白 / 仅元数据 / 仅结束标志均为不完整失败；工具请求 /
长度限制 / 内容过滤 / 拒绝明确失败且不写历史。

### 权限、安全与环境变量

- ACP 权限回调默认拒绝；未授权、超时、回调异常、返回未知 optionId 一律拒绝；
  回调在线程执行并带超时；返回官方 `RequestPermissionResponse` 包装。
- 自定义 ACP 命令必须由可信宿主配置（默认关闭）；环境继承使用最小白名单
  （`PATH/SystemRoot/TEMP/TMP/HOME/USERPROFILE/CODEX_HOME/DSH_HOME/LANG/LC_ALL/
  PYTHONIOENCODING`，可用 `env_allowlist` 收紧），凭据经 `acp.env` 显式注入。
- 密钥 / 凭据不进入日志、事件、Journal、SessionState 明文；HTTP 错误不暴露响应体；
  不跟随重定向以免向无关 URL 转发认证头。ACP 统一脱敏集合覆盖启动环境、MCP URL
  查询参数与 userinfo、URL 编码变体、MCP headers/env 及嵌套错误详情；通用 URL
  查询/userinfo/令牌模式兜底；脱敏过程失败直接返回固定占位符，绝不回退明文。
  公开异常消息、`error`/`data`、异常链格式化、日志、stderr 诊断尾与事件统一收口，
  保留错误类型、原因分类与可排障的安全上下文。
- ACP stderr 用于诊断（有界缓冲、敏感值脱敏）；stdout 仅协议帧。

### 实际验证版本与测试范围

- 测试环境：Python 3.12.10；agent-client-protocol 1.1.0；httpx 0.28.1；
  `@agentclientprotocol/codex-acp` 2.16.1 + Codex CLI 0.178.0（Node 22.23.4）；
  DSH 0.2.1rc2（本机已装）及历史验证 0.2.2rc2 / 0.3.0rc2；codex extra
  `openai-codex==0.179.0`、dsh extra `deepseek-harness-sdk==0.3.0rc2` 安装矩阵通过。
  详细记录见 `VALIDATION.md`。
- 自动化测试：完整依赖环境 829 项（813 通过，16 依赖/可选跳过，0 失败/错误）；
  无扩展依赖 venv 829 项（601 通过，228 跳过，0 失败/错误）；含真实本地 HTTP
  Mock Server 三协议矩阵、ACP 故障注入与真实假 agent 子进程、队列溢出/取消/能力/
  生命周期/身份/稳定性回归、第五轮句柄代际/重复进入/建流取消/模型快照/启停竞态/
  文本类型校验回归、第六轮包装对象归属/跨重启取消清理/上下文退出等待者/关停远端
  清理/提前关闭流有界清理回归、第七轮关停闸门/原生 ID 切换/最后持有者清理顺序/
  非流式迭代器有界清理回归、第八轮迟到 RPC 归属/关停前 start 等待/远端关闭去重/
  可迭代对象外层资源清理回归、第九轮取消关闭等待者标记保持/关闭终态有界去重/
  同步 transport 可关闭对象清理回归；`git diff --check` 通过。
- 真实 Codex ACP（第四轮重跑）：本地 Responses Mock 网关（无付费调用）跑通
  initialize 握手（动态协商 load/resume/list/close、MCP http/acp、auth api-key/
  chat-gpt）、new_session、连续两轮（历史携带）、`load_session` 恢复、取消
  （`turn.cancelled`、标记不可复用）、真实工具调用（`exec_command` 在隔离临时目录
  创建文件，工具生命周期事件）、权限允许（审批回调被调用并执行）与拒绝（未执行、
  轮次 cancelled）、进程异常退出与清理，3 项可选联调用例全部通过。
- 真实 DSH ACP：已跑通 `dsh --profile acp` 进程启动、initialize 握手与能力协商
  （0.2.1rc2 本次复验一致：load=false、resume/list/close=true、MCP http）；
  `new_session` 因 DSH 运行时自身缺少打包的 `koffi.node`（快照路径
  `E:\\snapshot\\node\\...\\koffi.node`）失败，**会话级联调仍未完成**，按未验证
  记录，不视为已通过；错误信息已带可诊断详情且 URL 凭据脱敏。
- 未验证：真实付费模型调用与计费；DSH ACP 会话级能力（受上述上游二进制缺陷
  阻塞，当前环境无可用 WSL/Linux 交叉验证）；原生 `codex` / `dsh` 的
  BackendContract（本机未安装 `openai_codex`、无 DSH 可用模型凭据）；Codex ACP
  拒绝选项在 codex-acp 2.16.1 中仅有 allow_once / accept_execpolicy_amendment /
  cancel，拒绝即取消轮次（已验证不执行命令）。

### 如何回退到旧 SDK 路径

- 不传 `registry` / `transport`（或 `transport="sdk"`）即走原生 SDK 默认路径；
  默认注册表永远只有 `codex` / `dsh`。
- 自定义 `acp` 默认关闭；删掉 `acp` 配置或改用 `build_agent("codex")` 即可回退。
- 扩展后端失败不影响已安装的原生 SDK 后端；SessionState 旧存档仍可读取——
  原生后端 `runtime_identity` 为空时按旧行为续接，扩展后端旧存档缺少身份时
  保守新建，不加载旧原生 ID。

## Native 原生模型配置模式（1.8.0）


默认仍然是 **custom**。`model_source` 只决定「模型连接配置和认证由谁提供」，
不是新 backend、也不是 transport；调用方显式选择 native 后，官方 Agent 自己管理
模型连接与认证，agent-harness 负责启动、调用和管理 Agent。
完整可运行示例：`examples/native_model_source.py`（`capabilities` / `auth` / `identity` /
`native` / `custom` 子命令；只有带 prompt 的运行命令会真正调用模型）。

```python
from agent_harness import ModelSource, build_agent, create_extended_registry

# 1) 原有调用：不传 model_source，行为与 1.7.0 一致（默认 custom）
codex = build_agent("codex", config=cfg)

# 2) 显式 custom：与不传等价
codex_custom = build_agent("codex", config={"model_source": "custom", **cfg})

# 3) Codex native：复用官方登录与 CODEX_HOME / ~/.codex 配置
codex_native = build_agent("codex", config={"model_source": "native"})

# 4) DSH native：复用官方 DSH_HOME 与 DSH 自己的认证
dsh_native = build_agent("dsh", config={"model_source": "native"})

# 5) 通用 ACP native：接入已登录的第三方 Agent（命令来自可信宿主配置）
reg = create_extended_registry(acp=True)
gemini = build_agent("acp", registry=reg, config={
    "model_source": "native",
    "acp": {"command": "gemini", "args": ["--experimental-acp"]},
})

# 6) 同一系统混用：每个会话各自用 config 选择模式，互不影响
reviewer = build_agent("llm", registry=create_extended_registry(llm=True), config=llm_cfg)
worker = build_agent("codex", config={"model_source": "native"})
```

> native 需要用户**提前完成官方配置/登录**；native 不等于免费使用模型，也不保证
> 一定使用官方服务器（最终取决于用户的原生 Agent 配置，例如自定义 provider 或网关）。
> 不同 Agent 的认证方式不同（ChatGPT 登录、OAuth、API Key、配置文件、系统凭据等），
> 本包不统一管理第三方官方账号登录。

### 各后端行为与支持矩阵

| 后端 | custom | native | native 显式 model | native 认证状态检测 |
|---|---|---|---|---|
| `codex` | 原有逻辑 | 官方登录 + CODEX_HOME/config.toml | ✅ 只选择原生 provider 下的模型 | ✅ `AsyncCodex.account()` |
| `dsh` | 原有逻辑 | 官方 DSH_HOME + DSH 认证 | ✅ 作为原生模型 id 传入 | ❌ unsupported |
| `acp` / `codex-acp` / `dsh-acp` | 原有逻辑 | Agent 自己的登录/配置 | ❌（标准 ACP 无模型选择接口） | ❌ unsupported |
| `llm` | 原有逻辑 | ❌ 提前报错 | — | ❌ unsupported |
| 第三方适配器（未声明） | ✅ 默认 | ❌ unsupported | — | ❌ unsupported |

能力可查询，不需要靠捕获异常猜测：

```python
caps = create_extended_registry(acp=True).capabilities("codex")
caps.supported_model_sources   # ('custom', 'native')
caps.supports_model_source("native")
caps.native_model_override     # native 模式是否允许指定 model
caps.auth_status_check         # 是否实现 check_auth()
```

`HarnessCapabilities` 新增字段全部带默认值：`supported_model_sources=('custom',)`、
`native_model_override=False`、`auth_status_check=False`。第三方适配器不改代码仍然
按 custom 工作；要支持 native 需显式声明并实现，不能只改声明不实现。

### native 模式下各后端不做什么

- **Codex**：不注入 `model_provider` / `model_providers.*` / `CODEX_USER_API_KEY` /
  `base_url` / `model_context_window` / `model_max_output_tokens`。保留沙箱、
  `web_search`、MCP 与 `extra.reasoning_effort`；`model` 可选（只改原生模型 id）。
  可选 `codex_home` 只给本次子进程注入 `CODEX_HOME`，不改 `os.environ`，用于
  多用户/多运行时并发隔离不同官方配置目录；不显式给则尊重环境 `CODEX_HOME` 或 `~/.codex`。
- **DSH**：不读包内 `GEN_DSH_MODEL/PROVIDER/API_KEY/BASE_URL` 作为 native 配置，
  不向 SDK 传 provider / api_key / base_url，不注入 `DEEPSEEK_API_KEY` /
  `DEEPSEEK_BASE_URL`。DSH_HOME 取「显式 `dsh_home` > 环境 `DSH_HOME` > `~/.dsh`」，
  不再默认 `cwd/.dsh`；保留 profile、权限、Skills、MCP、流式桥接与超时。自动生成的
  stream-bridge / skills / MCP patch 写到 `AGENT_HARNESS_CACHE_DIR` 或
  `~/.agent-harness/dsh-patches/<home摘要>`，不写官方 DSH_HOME。
- **ACP**：不注入 custom 模型连接；`codex-acp` / `dsh-acp` 的 `acp.env` 中属于对应官方
  保留集合（Home / 认证 / 模型路由变量）的项在配置校验阶段明确报错，只报告字段名、不回显
  值（不误删 MCP 等无关配置；通用 `acp` 第三方 Agent 的正常启动配置照常放行）。native
  默认额外继承 APPDATA / LOCALAPPDATA / XDG_* / GEMINI_CLI_HOME 等官方配置目录，
  但不继承 OPENAI_API_KEY 等 API Key；`acp.env_allowlist` 显式给出时仍按调用方白名单。
  `dsh-acp` 未给 `acp.dsh_home` 且宿主无 DSH_HOME 时默认 `~/.dsh`；`auth_method_id`
  继续用于 Agent 官方认证握手。native 不允许指定 `model`（标准 ACP 无法保证模型选择）。
- **LLM**：纯 API 直连没有独立 Agent 登录环境，`model_source='native'` 抛
  `HarnessUnsupportedCapabilityError`，不静默回退 custom。

> **DSH 的真实限制**：项目依赖锁定 `deepseek-harness-sdk==0.3.0rc2` 与
> `deepseek-harness-runtime-bin==0.3.0rc2`（本机曾安装 0.2.1rc2，历史验证也覆盖
> 0.2.2rc2 / 0.3.0rc2）。锁定版本的 `DeepSeekHarnessConfig` 仍默认
> `provider="deepseek-official"`、`model="deepseek-v4-flash"`，没有查询 profile 默认模型
> 的公开接口。因此 DSH native 未指定 `model` 时使用 SDK 自身的默认 provider/model，
> **不会解析** profile 里的 `agent-default-model` 配置；需要与 profile 默认一致时请显式
> 传 `model`，或继续用 custom。native 仍复用 DSH_HOME 与 DSH 自身的认证；这不是「读取了
> 用户所有官方配置」的承诺。

### 认证状态检测（可选）

```python
from agent_harness import AuthStatus, check_auth

result = await agent.check_auth()          # 运行时方法（可选）
result = await check_auth(agent, timeout=10)  # 顶层 helper：未实现 → unsupported
print(result.to_dict())
# {'backend': 'codex', 'model_source': 'native', 'status': 'authenticated',
#  'auth_method': 'chatgpt', 'message': None}
if result.status is AuthStatus.AUTHENTICATED:
    ...
```

- 状态值：`authenticated` / `unauthenticated` / `unknown` / `unsupported`。
- Codex 用官方 `AsyncCodex.account()`（`account/read`）判断账号类型，不发起模型请求，
  不登录、不退出、不刷新 Token；返回只含 `chatgpt` / `api_key` / `amazon_bedrock` / `gcp`
  等方法名，不含邮箱、Token、Cookie 或凭据文件内容。
- DSH / ACP / LLM 没有可靠的官方认证状态查询 → `unsupported`；检测失败 / 超时 →
  `unknown`；顶层 `check_auth(runtime)` 对没有 `check_auth()` 的第三方运行时返回
  `unsupported`，不向 Protocol 添加必选方法。
- 正常调用不需要先做认证检测；不默认弹浏览器或进入交互式登录。

### 身份、运行时池与会话恢复

- **custom 指纹不变**：`config_fingerprint()` / `resolve_runtime_identity()` 在 custom
  下的输出与 1.7.0 逐字一致（`model_source='custom'` 不参与旧指纹）。
- **native 自动身份**：包含 model_source、有效原生 home（显式配置 / 环境 / 官方默认）、
  显式 model、profile（dsh）、整份配置摘要与认证相关环境摘要；只回 16 位摘要，不含明文。
  不读取/散列 OAuth Token 或凭据文件。
- **不跨模式续接**：`SessionState` 新增 `model_source` 字段（旧存档缺字段按 custom 读）；
  custom ↔ native 互相新建（reason 含 `model_source`），native 还要求 `runtime_identity`
  一致；旧 native 存档缺身份 → `runtime_identity_missing`。
- **池/Scope 重建**：`RuntimePool` 与 `TaskAgentScope` 跟踪槽位的 model_source；
  custom ↔ native 切换即使 config_fp 为空（默认 custom）也会关闭旧运行时并重建；
  native 同配置正确复用。`SessionManager` 模式切换后按原有上下文交接机制返回
  `context` / `task_context`，由调用方注入新会话。
- **显式账号切换失效**：同一原生 home 内换账号无法在「不读凭据文件」的前提下自动
  识别。可传非敏感显式身份：`SessionManager.resume(..., runtime_identity='account-b')`、
  `TurnRequest(runtime_identity='account-b')`、`RuntimePool.session(..., config_fp='account-b')`
  （native 下自动身份始终保留，外部值只能追加），或 native config 里放
  `native_identity='account-b'`（参与身份摘要）触发重建 / 新建。不传时同一 home 的
  换账号需要调用方自行让旧运行时失效（如新建 SessionManager / Pool 槽位）。
- **portable 安全边界**：Codex / DSH native 的 `export_session(portable=True)` 返回空、
  `import_session` 拒绝，避免把官方 home 的配置 / 凭据 / 会话打包或解包覆盖。native
  会话不跨机迁移（依赖官方 Agent 自己的持久化）；custom 的既有 portable 行为不变。
- **结构化池身份（第二轮审核）**：`RuntimePool` 的 native / 扩展后端指纹采用
  `pool2:<摘要>`，把自动身份、外部 `config_fp` 与显式 `runtime_identity` 作为独立字段
  做确定性 JSON 摘要；相同字符串出现在不同字段不再被误合并，字段值含 `|` 也不会破坏
  边界。调用链内用 `ResolvedIdentity` 传递已计算结果，不重复拼接；custom codex/dsh 的
  1.7.0 外部 `config_fp` 语义逐字不变。历史兼容边界：六后端的
  `resolve_runtime_identity` 与 1.7.0 逐字一致，codex/dsh custom 的
  `resolve_pool_fingerprint` 也与 1.7.0 一致；ACP 系列与 LLM 的池指纹为 `pool2:`
  结构化摘要，与 1.7.0 旧拼接值不同（旧格式存在字段碰撞）。
- **启动失败清理（第二轮审核）**：`TaskAgentScope` 在 Runtime 构造成功但 `start()`
  抛异常 / 超时 / 取消时，会给未入缓存的实例一次带超时的 `close()` 清理机会，保留
  原始异常与取消语义，失败实例不进入缓存、不回退复用旧账号 Runtime，允许后续重试。
  清理任务自身抛出 `CancelledError` 不被误判为外部取消；后台清理任务由强引用集合持有、
  完成后移除并消费异常（第三轮审核）。
- **有界初始化与关闭（第三轮审核）**：各 backend 的初始化作为独立任务跟踪，
  `TaskAgentScope.close()` 主动取消并有界等待初始化任务，不再等待初始化锁；已关闭的
  Scope 不会回填延迟完成的 Runtime。若第三方 SDK 完全忽略取消，Scope 的等待仍受
  `CLOSE_TIMEOUT` 约束，但无法强制终止不合作的 Python 协程，该任务由后台集合可靠持有。
- **Scope 并发所有权（第四轮审核）**：每个 backend 的活跃初始化任务由 Scope 统一拥有，
  并关联创建时的**有效身份**（model_source、有效配置全字段摘要、缓存身份）。同 backend
  同身份并发 `get()` 共享一次初始化；同 backend 不同身份**并发初始化**时明确抛
  `HarnessError`（提示等待完成或为不同账号使用独立 Scope），绝不静默返回错误账号实例。
  顺序调用的身份切换仍按既有语义关闭旧实例并重建，不破坏 1.7.0 兼容性。
  单个等待者取消通过 `asyncio.shield` 隔离，不影响其他有效等待者；所有等待者都取消后
  Scope 主动取消并回收未完成的初始化任务；废弃任务即使延迟完成也不会回填缓存。
  `close()` 由唯一共享关闭任务执行，所有调用方等待该任务，单个调用方取消不中断整体
  清理，后续再次 `close()` 可继续等待同一流程，已启动实例不会残留。

### 服务端 / 多用户部署注意

- **`model_source` 正式入口与冲突处理（第二轮审核）**：`model_source` 只能通过
  `config`（顶层，或兼容 `acp.model_source`）指定；工厂额外参数（`build_agent` /
  `build_dsh_agent` 的 `**overrides`）不得单方面决定或覆盖它。重复给出但语义一致允许，
  冲突或非法值一律抛 `HarnessConfigError`（只报字段名，不回显值）；native 下
  `dsh_home` / 认证字段 / 保留环境变量的 overrides 冲突同样拒绝，确保身份、能力校验、
  最终 Runtime 模式与 portable 保护始终一致。校验通过后，框架会消费重复的 `model_source`
  参数，不再透传给不接受该参数的底层 SDK / Runtime（六内置后端行为一致，第三方 kwargs
  原样透传；第三轮审核）。
- **Native Home 优先级（第二轮审核）**：显式 `codex_home` / `dsh_home`（含
  `extra.dsh_home`、合法 ACP 显式 Home） > 宿主官方环境变量 `CODEX_HOME` /
  `DSH_HOME` > `~/.codex` / `~/.dsh`。宿主环境变量属于默认配置发现，显式 Home 可覆盖
  它且不修改 `os.environ`；被覆盖的宿主 Home 不再影响身份计算。多个显式来源指向不同
  目录仍报配置冲突；同目录（含 Windows 大小写/分隔符等价写法）正常接受。多账号并发
  时为每个 Runtime 单独指定 `codex_home` / `dsh_home` 即可，无需改动进程级环境。
  `codex_home` / `dsh_home` 也可作为工厂参数（`build_agent` / `build_dsh_agent` /
  `TaskAgentScope.get`）传入：公共入口会合入有效配置并参与身份与缓存判断，不会静默
  忽略，也不会错误透传给 SDK 构造函数；`llm` 明确拒绝 Home 参数（第三轮审核）。
  多账号**同时**运行时，请为每个账号使用独立 `TaskAgentScope`（或独立
  `RuntimePool` 槽位）；同一 Scope 的同一 backend 仅支持顺序身份切换，不支持不同身份
  的并发初始化。

- native 不是天然的用户账号隔离机制：同一进程/同一 home 的并发 Agent 共享官方认证。
  多用户部署应为每个隔离边界使用独立的官方 home（如 per-user `CODEX_HOME` /
  `DSH_HOME` 或 native `codex_home` / `dsh_home`），并配合操作系统文件权限隔离。
- 本包不复制官方凭据到普通会话目录、不修改进程级全局环境变量、不主动改写用户
  已有官方配置文件；native 的 `codex_home` 只通过子进程 env 传入。
- native 模式下显式传入冲突的 custom 连接配置（`api_key` / `base_url` /
  `provider_id` / `protocol` / 窗口覆盖等，或 ACP 的凭据 env）会在配置校验阶段报
  `HarnessConfigError`（只列字段名，不回显值）。

### 已知限制与未验证

- DSH native 不解析 profile 的 `agent-default-model`（锁定 SDK 的
  `DeepSeekHarnessConfig` 默认 `deepseek-official` / `deepseek-v4-flash`，见上）；
  未指定 model 时使用 SDK 默认值。
- DSH / ACP / LLM 的 `check_auth()` 是 `unsupported`；Codex 认证状态依赖官方
  `account/read` 返回值。
- 自动化测试使用假 SDK / 假 runtime，不依赖真实账号、网络或模型费用。真实 Codex
  SDK / ChatGPT 登录、DSH 原生登录、Gemini CLI 等第三方 ACP 的端到端调用未验证
  （本机无 openai-codex / codex CLI；未获授权进行真实登录或付费请求）。
- 官方 SDK / 第三方 Agent 自身的认证方式、刷新与失效策略由它们决定；本包只做
  启动、调用、管理与会声明的状态查询。


## 接入一个第三方 harness

三步：

**1. 实现两个 Protocol**

```python
class MySession:
    thread_id: str = ""
    last_record = None

    async def __aenter__(self): return self
    async def __aexit__(self, *exc): ...

    async def ask(self, prompt, *, timeout=None, skills=None) -> str: ...
    async def stream(self, prompt, *, timeout=None, skills=None, yield_items=False):
        yield StreamChunkSpec(type="delta", text="...")
        yield StreamChunkSpec(type="done", text="完整结果")
    async def cancel(self, reason="user") -> None: ...


class MyRuntime:
    async def start(self) -> None: ...
    async def close(self) -> None: ...
    def session(self, *, thread_id=None, cwd=None, skills=None, sandbox=None, **kw) -> MySession: ...
```

**2. 声明能力**（保守默认：没声明的能力视为不支持）

```python
cap = HarnessCapabilities(
    sandbox_levels=(SandboxLevel.READ_ONLY, SandboxLevel.WORKSPACE_WRITE, SandboxLevel.FULL_ACCESS),
    sandbox_scope="per_turn",
    interrupt=True,
    user_input=True,
    apply_skills=False,
    stream_items=False,
)
```

**3. 注册**

```python
registry.register(HarnessSpec("my-agent", my_factory, capabilities=cap))
```

之后业务代码用 `scope.get("my-agent", config=...)` 即可，调用写法与内置基座完全一致。

**4. 跑一遍契约测试**（0.9.1）

```python
from agent_harness.testing import BackendContract

class TestMyBackend(BackendContract):
    backend_name = "my-agent"

    def create_backend(self):
        return MyRuntime()
```

```bash
python -m unittest test_my_backend.py
```

自动校验：运行时启停、会话是异步上下文管理器、事件符合协议（类型合法 /
序号递增）、**至多一个终态**、缺失终态被 strict 契约拒绝、首个终态处停止消费、
提前退出后上游流被显式关闭、usage 可被 `normalize_usage` 解析、工具事件结构
合法、`cancel()` 存在且可调用。可按需覆盖 `prompt` / `session_kwargs` /
`check_ask` / `check_cancel`。

## 用户输入（提问 / 权限申请）

- **运行时级处理器 vs 会话级开关**（二者独立）：
  - `SessionManager.resume_detailed(..., user_input_handler=...)`：未指定 = 保持
    运行时现有处理器配置；显式 `None` = 关闭；对象 = 启用/更新（`UserInputRouter`
    生命周期随 `SessionManager` / RuntimePool 槽位）。它决定运行时是否保留
    交互处理能力（如 dsh 子进程启动握手参数）。
  - 同一调用的 `allow_user_input`（由是否传入 handler 推导）：决定**本会话**
    是否允许触发交互；未指定 handler 时按 `False` 处理，**不继承**上一轮的
    开启状态，需要开启请显式传入 handler 对象。
- **取消语义**：`ConversationRunner.cancel(turn_id)` 接受取消时立即中止本轮
  输入桥，取消返回后的任何回答都返回 `False`（不会出现“显示已取消但 SDK 收到
  允许”）；取消前已提交给 SDK 的审批无法事后撤销。
- **孤儿事件泵任务**：关闭阶段若 SDK 任务在 `close_timeout` 内不退出，调用方
  放弃等待并废弃对应运行时；任务被登记为孤儿，可通过
  `orphan_pump_stats()` 或 `ConversationRunner.stats()["orphan_pump"]` 查看
  数量与明细。

## 公共 API 稳定性（1.0 起）

自 1.0.0 起，下列公共接口纳入**兼容性承诺**：同一主版本内不破坏签名与已文档化
的行为语义；确需变更时走「新增 + 弃用期」，不直接删除。

| API | 稳定性 | 承诺范围 |
|---|---|---|
| `AgentRuntime` / `AgentSession` | **Stable** | Protocol 方法签名与语义 |
| `AgentEvent` / `EventType` | **Stable** | 字段名、事件类型枚举值、`to_wire()` / `from_wire()` 往返 |
| `ConversationRunner` / `TurnRequest` | **Stable** | 构造参数、`stream()` / `cancel()` / `turn_events()` / `stats()` 语义 |
| `StepRunner` / `StepRequest` / `StepOutcome` | **Stable** | 构造参数、`run()` / `run_chat()` 语义与结果字段 |
| `TurnJournal` | **Stable** | 回放字段（`status` / `events` / `first_sequence` / `last_sequence` / `truncated` / `reset_required` / `result` / `error` / `active` / `event_count`） |
| `RuntimePool` | **Stable** | `session()` / `stats()` / `release_idle()` / `close_all()` |
| `ExecutionPhase` | **Stable** | 枚举值与失败事件 `data["phase"]` 口径 |
| 异常类型 | **Stable** | `HarnessError` 及其子类层级、各自 `kind` 取值、`classify_error()` 返回值 |
| 事件序号规则 | **Stable** | 每轮从 1 连续递增；对外事件统一使用请求 `turn_id` |
| 终态语义 | **Stable** | **首个终态生效**；失败 / 取消一定抛异常；异常类型与已提交终态一致 |
| `TerminalPolicy` / `TerminalStream` | **Stable** | 终态规则的唯一真相源；`accept()` / `resolve()` / `close()` 语义 |
| `agent_harness.testing.BackendContract` | **Stable** | 契约用例集合（新增用例不算破坏性变更） |
| `create_extended_registry` / `resolve_target` | **Stable**（1.4 起） | 扩展注册表独立实例、backend+transport 解析；老入口不变 |
| `runtime_fingerprint` | **Stable**（1.4 起） | 扩展后端确定性指纹；`config_fingerprint` 输出逐字不变 |
| `resolve_runtime_identity` | **Stable**（1.7 起） | 按 backend 自动计算运行时身份（含程序/凭据值与有效环境摘要）；原生后端沿用旧指纹 |
| `effective_runtime_identity` / `resolve_pool_fingerprint` | **Stable**（1.7 起） | 自动身份与外部附加身份幂等合并；Pool 槽位指纹统一口径（native/扩展后端自第二轮起为 `pool2:` 结构化摘要，custom 旧口径不变） |
| `HarnessUnsupportedCapabilityError` | **Stable**（1.7 起） | 显式能力需求不被后端支持时 fail-closed 抛错（`capability` / `backend`） |
| `effective_capabilities` | **Stable**（1.7 起） | 静态声明 ∩ 握手协商 ∩ 宿主允许的有效能力 |
| `HarnessCapabilities.mcp_carrier_locations` / `capabilities_negotiated` | **Stable**（1.4 起） | 带默认值新字段，位置参数兼容 |
| `SessionState.runtime_identity` / `provider` | **Stable**（1.4 起） | 带默认值新字段，1.3.0 存档可读 |
| `ModelSource` / `config['model_source']` | **Stable**（1.8.0 起） | 默认 custom；native 显式选择；非法值抛 `HarnessConfigError` |
| `HarnessCapabilities.supported_model_sources` / `native_model_override` / `auth_status_check` | **Stable**（1.8.0 起） | 带默认值新字段，位置参数兼容 |
| `AuthStatus` / `AuthCheckResult` / `check_auth()` | **Stable**（1.8.0 起） | 可选运行时方法 + 顶层 helper；不加入 AgentRuntime Protocol |
| `SessionState.model_source` | **Stable**（1.8.0 起） | 带默认值 "custom"，旧存档可读 |
| `backends/` / `codex/` 下的 SDK 适配 | **Internal** | 随上游 SDK 升级调整，不保证跨版本稳定 |
| `_` 前缀的私有实现 | **Internal** | 随时可能变化 |

**不纳入承诺**的：底层 SDK 自身的行为与异常、具体模型的输出内容、性能指标数值、
`TurnJournal` 的留存条数与事件条数上限（属容量配置，可通过构造参数调整）、
回放结果里的 `owner` / `key` 归属字段（内部字段，传输层通常会剥离）。

## 开发

```bash
pip install -e .                              # 装到当前环境（可选，测试不装也能跑）
python -m unittest discover -s tests -t . -v  # -t . 不可省，见下方说明
```

> `-t .` 指定顶层目录为项目根，这样 `tests/__init__.py` 才会被执行、把 `src/` 插到
> `sys.path` 前面。否则测试会 import 到环境里**已安装的其它副本**，看起来全绿但测错了对象。
> `tests/test_lazy_import.py` 里有一道断言专门守这个坑。

测试不依赖任何 SDK，可在干净环境里跑通 —— 这本身就是「核心层零依赖」的回归验证。

## 已知限制

- **Python 版本锁在 3.12**：`>=3.12,<3.13`。放宽需要实测各 SDK 兼容性，不是改一行配置的事。
- **SDK 版本硬钉**：适配器依赖 SDK 内部结构（如 `_sync._approval_handler`），版本漂移会静默失效，因此按 `==` 锁定。
- **dsh 中断是降级实现**：其 wire 协议未暴露 per-turn cancel，`cancel()` 退化为关闭运行时子进程。这记录在 `capabilities.interrupt=False` 里，不是 bug。
- **沙盒强度不同**：dsh 的权限是进程级（换档要换子进程），codex 是 turn 级。二者语义都正确，但代价不同。
- **ACP 能力按 Agent 协商**：不同 ACP Agent 的 `loadSession` / `resume` / `list` /
  `close` / MCP 传输支持不同；未声明即按不支持处理，不伪造能力。
- **LLM 直连首版纯文本**：不执行工具 / Shell / 文件 / MCP / Skills；工具请求、
  长度限制、内容过滤、拒绝均明确失败；无原生持久化，Runtime 关闭或缓存淘汰后
  内存会话不可恢复；`[DONE]` 不替代协议原生完成事件；文本字段仅接受字符串
  （Chat 支持合法文本分块数组），对象/数字/混合非法块按 `llm_invalid_text_type`
  失败且不写历史。
- **LLM 同步注入 transport 限制**：建流取消/超时对外层任务与 `async def`
  transport 协程立即生效；同步 transport 在线程执行，其内部阻塞调用不可被强制
  中断，需由该线程自行返回。自定义异步迭代器的 `aclose()` 清理宽限默认 1.0s；
  若外部实现吞掉取消并永久阻塞清理，宽限到期后会取消清理任务并释放会话锁，但
  不保证该外部协程自身已终止（需外部实现配合响应取消）。
- **DSH ACP Windows 运行时缺陷**：0.2.1rc2、0.2.2rc2 与 0.3.0rc2 的
  `new_session` 均因运行时缺少打包的 `koffi.node` 失败（上游二进制问题）；
  握手/能力协商可用，会话级联调需等待上游修复或在其它平台验证。
- **真实付费模型未联调**：自动化与真实联调均使用本地 Mock 网关，未消耗付费额度，
  也未验证真实模型计费数据。

## 许可

MIT，见 [LICENSE](LICENSE)。

### 异步收尾与测试超时

- `ConversationRunner`、`StepRunner.run_chat`、`TerminalStream` 和 `TerminalPolicy` 接受 `close_timeout`（默认 5 秒）。流和会话分别计时。已确认的终态保持不变，聊天会话清理失败时淘汰本轮池实例。
- 失败或取消终态后，为保留 SDK 的原始异常，最多再读取 256 个事件，受 `drain_timeout`（聊天层为 `terminal_drain_grace`）限制。
- `BackendContract.raw_stream_timeout`（默认 30 秒）分别限制启动、会话进入、流读取、ask、取消和清理。以上时限依赖后端配合 asyncio 取消，不能强制中断同步阻塞或拒绝取消的代码。
