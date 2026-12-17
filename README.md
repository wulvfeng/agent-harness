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

## 安装

```bash
pip install agent-harness                # 只有核心层（接口/注册表/能力模型）
pip install "agent-harness[codex]"       # 加 codex 基座
pip install "agent-harness[dsh]"         # 加 deepseek-harness 基座
pip install "agent-harness[all]"         # 两套都装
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

## 许可

MIT，见 [LICENSE](LICENSE)。

### 异步收尾与测试超时

- `ConversationRunner`、`StepRunner.run_chat`、`TerminalStream` 和 `TerminalPolicy` 接受 `close_timeout`（默认 5 秒）。流和会话分别计时。已确认的终态保持不变，聊天会话清理失败时淘汰本轮池实例。
- 失败或取消终态后，为保留 SDK 的原始异常，最多再读取 256 个事件，受 `drain_timeout`（聊天层为 `terminal_drain_grace`）限制。
- `BackendContract.raw_stream_timeout`（默认 30 秒）分别限制启动、会话进入、流读取、ask、取消和清理。以上时限依赖后端配合 asyncio 取消，不能强制中断同步阻塞或拒绝取消的代码。
