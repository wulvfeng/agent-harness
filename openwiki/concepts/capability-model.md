---
type: concept
title: 能力模型与沙盒档位：声明代替分支
description: agent-harness 如何用 HarnessCapabilities 与 SandboxLevel 把 codex / dsh / 第三方基座的能力差异与降级策略「声明」出来，而不是让调用方按厂商写 if——含各能力位语义、SandboxScope 与两家 SDK 沙盒参数翻译、保守默认 False 原则、注册表与 SessionManager（resume_requires 指纹校验）的消费链路，以及 StreamChunkSpec / UsageRecord / SkillReport / UserInputRequest / ExecutionReport 的字段口径与 1.0 起的稳定性承诺。
tags: [capabilities, sandbox, registry, session-resume, harness, contracts, public-api]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
---

# 能力模型与沙盒档位：声明代替分支

`src/agent_harness/capabilities.py` 是 agent-harness 的统一能力模型：对外一套稳定接口，
底层基座（codex / dsh / 第三方 SDK）的差异全部在适配层消化。它回答两个问题——

- **声明**（`HarnessCapabilities`）：这个基座能做什么？
- **报告**（`ExecutionReport` / `SkillReport` / `UsageRecord`）：这一轮实际发生了什么？

有了这两层，平台代码不必对基座名做 `if backend == "codex"`，能力差异变成可读、可测、
可被调用方安全降级的数据。README 把这套定位写成一句话：每家 harness SDK 的会话、流式、
沙盒、中断、问答接口都不一样，差异吃在适配器里，上层只认一套契约；同一能力在不同基座上的
强度差异（例如沙盒是 per-turn 还是 per-session）写在声明里，不隐藏。

## 能力清单：能力位 → 声明字段 → 消费方

README「能力模型」一节列出的类型是 `SandboxLevel` / `HarnessCapabilities` / `StreamChunkSpec` /
`UsageRecord` / `SkillReport` / `UserInputRequest` / `UserInputAnswer` / `ExecutionReport`；
`src/agent_harness/__init__.py` 从 `capabilities.py` 逐个 re-export 这些名字并列入 `__all__`。
能力位（能不能）与数据结构（实际发生了什么）的对应关系如下——**这是本页的主索引**，后续
小节展开语义：

| 能力 | 声明位（`HarnessCapabilities`） | 统一数据结构 | 平台里的消费方 |
|---|---|---|---|
| 流式输出 | `stream_items`（item 级块） | `StreamChunkSpec` / `AgentEvent` | `events.py::iter_session_events()`，被 `ConversationRunner` / `StepRunner` 消费 |
| 事件通道 | `event_stream`（原生 `stream_events()`） | `AgentEvent` | `iter_session_events()` 用 `getattr` 探测，未实现则从 `stream()` 归一化 |
| 中断 | `interrupt` | `ExecutionReport.interrupt_mode` | 契约可选方法 `AgentSession.cancel()`，降级语义写在适配层 |
| 转向 | `steer` | — | 目前无包内消费方，纯声明位 |
| 问答 / 审批 | `user_input` | `UserInputRequest` / `UserInputAnswer` | 适配层按需注入 handler 接通道 |
| 技能注入 | `apply_skills` + `skills_at_session_start` | `SkillReport`（实际产出是 dict） | `ConversationRunner._apply_skills()` / `StepRunner.run_chat()` 与 `SessionManager` 建会话 |
| 结构化输出 | `structured_output` | — | codex-only 扩展（`response_model` / `output_schema`） |
| 沙盒 | `sandbox_levels` + `sandbox_scope` | `SandboxLevel` | 两家适配层各自翻译成 SDK 参数 |
| 会话恢复 | `resume` / `resume_scope` / `resume_requires` / `portable_export` | `SessionState` / `ResumeResult` | `session.py::SessionManager` |
| 用量与终态 | — | `UsageRecord` / `ExecutionReport` | 统一事件的 `turn.completed` 载荷 |

## 四条设计原则（模块文件头，2026-12-01 定稿）

`capabilities.py` 的 docstring 把整个机制的约束写成了四条，理解后续所有字段前先看它们：

1. **只新增数据结构与可选方法，不改现有默认行为**——codex 仍默认 `Sandbox.full_access`，
   dsh 仍默认 `permission_mode=danger-full-access`。
2. **能力差异通过「声明 + 执行报告」可见**，不给调用方增加分支负担。
3. **布尔能力保守默认 False，适配器主动声明 True**。
4. **零 Django 依赖、零 SDK 依赖**——模块只用标准库 `dataclasses` / `enum` / `typing`。

第 4 条与 README「特性」里的**零核心依赖**、**惰性加载**是同一件事的两种说法：契约、注册表、
生命周期、能力模型只依赖 stdlib，不装某家 SDK 也能 `import` 本包，只有真正构造/启动那家基座时
才需要它。第 1、3 条则决定了下面所有字段的默认值都不可当作「随手可改的初值」——它们是兼容
承诺的一部分（见「默认值约束」一节）。

这些原则合起来构成一套可操作的规则，改动能力模型时应当照着它自检：

- **布尔字段默认 `False`，由适配器主动声明 `True`**。新增一个能力位不会让任何未适配的
  基座突然「宣称自己支持」，只会让它继续走既有的保守路径。
- **未声明 = 什么都不支持**。`HarnessRegistry.capabilities()` 对没有 `capabilities` 的注册项
  返回一个 `HarnessCapabilities()` 而不是 `None`（见下文），语义是「调用方据此走安全降级
  路径」；若返回 `None`，调用方的 `.supports(...)` 会直接 `AttributeError`。
- **差异要显式，不要藏起来**。`sandbox_scope` 的 `per_turn` / `per_session` 不是「dsh 少了
  个功能」，而是沙盒在 dsh 里的真实作用域；dsh 的 `interrupt=False` 是 wire 缺口（内核其实有
  `agent.cancel`），不是架构永久缺陷。把这些写进声明，调用方才能做出正确决策而不是猜。
- **枚举只有一份**。`SandboxLevel` 统一定义在 `capabilities.py`，`contracts.py` 刻意不重复
  定义，避免两份枚举导致身份比较失败。

## 统一沙盒档位：SandboxLevel 与 SandboxScope

```python
class SandboxLevel(str, Enum):
    READ_ONLY = "read-only"
    WORKSPACE_WRITE = "workspace-write"
    FULL_ACCESS = "full-access"

SandboxScope = Literal["per_turn", "per_session"]
```

`SandboxLevel` 是不带厂商前缀的统一档位。它是 `str` 枚举，可直接与纯字符串比较
（`SandboxLevel.FULL_ACCESS == "full-access"` 为真），第三方适配器常直接传字符串即可——
`tests/test_capabilities.py::test_string_enum_accepts_plain_value` 固化了这一点。

`SandboxScope` 描述档位的作用域，**是差异声明而不是缺失**：

- `per_turn`（codex）：sandbox 可以挂在单次 turn 上，逐轮切换；
- `per_session`（dsh）：沙盒是 session 状态。dsh 侧 `DSH_PERMISSION_MODE` 是**进程级**参数，
  因此换档必须换子进程——`backends/dsh.py` 的运行时槽位 key 就是
  `(cwd, model, skill_roots, permission_mode)`，权限档进 key 正是为了让「换档」真的换进程，
  而不是复用了旧进程后静默沿用旧档。

两家适配层各自把统一档位翻译成自家 SDK 的参数，**翻译函数的默认值都指向现行行为**：

| 基座 | 翻译函数 | `None` / 未知值的回落 |
|---|---|---|
| codex | `backends/codex.py::sandbox_level_to_codex()` | `Sandbox.full_access`（与平台现行默认一致） |
| dsh | `backends/dsh.py::_sandbox_to_permission_mode()` | 空串（= 沿用配置默认 `danger-full-access`） |

codex 侧的翻译显式放行了「调用方直接传 SDK 枚举」的情形，不依赖 value 字符串碰巧与统一枚举
同名（源码注释指出：SDK 一旦把 `full_access` 改名就会静默退化）；`codex/service.py` 的
`session()` 也会先经 `sandbox_level_to_codex()` 把字符串枚举归一成 SDK `Sandbox`，`None` 仍走
agent 默认（full_access），不改变任何现有调用行为。dsh 侧的映射表把统一命名 `full-access`
翻成 dsh 内部命名 `danger-full-access`，其余两档原样透传，未知值与空串同样回落空串。

`HarnessCapabilities.supports(level)` 只对**声明过**的档位返回 `True`；`sandbox_levels`
默认是空元组，所以未声明任何档位的基座对所有档位都不支持。

## HarnessCapabilities：基座能力声明

`HarnessCapabilities` 是 `frozen=True` dataclass（声明后不可改，`test_frozen` 有断言）。
字段按用途分四组。

### 沙盒

| 字段 | 默认 | 含义 |
|---|---|---|
| `sandbox_levels` | `()` | 支持的档位元组，配合 `supports(level)` 查询 |
| `sandbox_scope` | `"per_session"` | 档位作用域：`per_turn` / `per_session` |

### 基础布尔能力（全部默认 `False`）

| 字段 | 含义 |
|---|---|
| `interrupt` | 能否中断正在跑的一轮 |
| `steer` | 能否在 turn 进行中转向 / 追加指令 |
| `user_input` | 是否支持统一问答 / 审批入口 |
| `apply_skills` | 能否注入技能 |
| `stream_items` | 流式输出是否产出 item 级块 |
| `structured_output` | 是否支持结构化输出 |

这六个位与 `sandbox_levels` 都是**声明出来的事实，不是包内被读取的开关**：`supports()` 是
`HarnessCapabilities` 唯一的方法，`SessionManager` 只读 `resume` / `resume_requires` /
`portable_export` / `skills_at_session_start` 四个字段（见下文消费链路），包内没有任何代码去
读 `interrupt` / `steer` / `user_input` / `apply_skills` / `stream_items` / `structured_output`
做分支。它们的价值在于让接入方与运维一眼看出两家的真实能力边界，并让调用方据此决定是否走降级
路径。真正决定行为的仍然是适配层实现本身——例如 `AgentSession.cancel()` 是契约里的可选方法，
dsh 未实现优雅中断时的降级动作写在适配层里（`backends/dsh.py::DshSession.cancel` 关闭运行时
槽位），而不是由 `interrupt` 位驱动。

### 事件通道与技能生效时机（0.4.0）

- `event_stream`：是否**原生**支持统一事件协议 `stream_events()`。为 `False` 的第三方适配器
  并不会不可用——`events.py::iter_session_events()` 用 `getattr(chat, "stream_events", None)`
  探测，没有原生实现时自动从旧 `stream()`（`StreamChunkSpec` 口径）归一化出 `AgentEvent`。
  内置 codex / dsh 两家都声明 `True`。
- `skills_at_session_start`：技能根是否**必须在创建 / 恢复会话时就确定**。
  dsh=True：技能根是进程级 `customSkillDirs` 插件配置，子进程起来后改不了；
  codex=False：会话内逐轮 `apply_skills()`（走 `skills/extraRoots/set`）。
  这个位直接改变 `SessionManager` 建会话时是否把 `skills=` 传下去（见下文消费链路）。

### 会话恢复（P0，2026-12-07）

| 字段 | 默认 | 含义 |
|---|---|---|
| `resume` | `False` | 是否支持恢复既有会话 |
| `resume_scope` | `"none"` | 恢复粒度：`thread`（codex）/ `session`（dsh）/ `none` |
| `resume_requires` | `()` | 恢复时必须一致的指纹字段名（对应 `SessionState` 字段） |
| `portable_export` | `False` | 能否把 home 打包进 payload 跨机迁移；`False` = 只支持就地引用 |

默认全 `False` 的含义很直接：**第三方未声明恢复能力，`SessionManager` 就走新会话路径**。

## 保守默认：不变量与它的守护测试

`tests/test_capabilities.py::test_conservative_defaults` 锁死了这条不变量：
`HarnessCapabilities()` 的 `sandbox_levels` 为空元组，`interrupt` / `user_input` /
`apply_skills` / `stream_items` / `structured_output` / `steer` 全为 `False`。
`test_supports_only_declared_levels` 验证 `supports()` 只对声明过的档位为真。

注册表侧与之配套（`tests/test_registry.py::test_undeclared_capabilities_returns_defaults`）：
未声明 `capabilities` 的注册项，`HarnessRegistry.capabilities()` 返回的必须是
`HarnessCapabilities` 实例且布尔位全 `False`、`supports(SandboxLevel.READ_ONLY)` 为假——
**绝不是 `None`**。

`tests/test_lazy_import.py::test_registry_works_without_sdks` 用独立子进程验证：在没装任何
SDK 的环境下，`create_default_registry()` 仍返回 `("codex", "dsh")`、`reg.capabilities("codex")`
仍可用、`cap.supports(SandboxLevel.FULL_ACCESS)` 仍为真。也就是说能力查询属于核心层，
**不拉入任何 SDK**（同批测试还断言 `import agent_harness` 不会带进 SDK 与 `django`）。

## codex 与 dsh 的支持矩阵与降级策略

README 先用一张简表给出内置两家的支持口径：沙盒档位两家都是三档；沙盒作用域 codex 是
`per_turn`、dsh 是 `per_session`；中断 codex ✅、dsh ⚠️ **降级为关进程**；steer codex ✅、
dsh ❌；用户问答两家都 ✅；stream_items 与结构化输出只有 codex ✅。README「已知限制」把
其中两条讲得更直白：dsh 中断是**降级实现**（wire 协议未暴露 per-turn cancel，`cancel()` 退化
为关闭运行时子进程，记录在 `capabilities.interrupt=False` 里，「不是 bug」）；沙盒强度不同
（dsh 权限进程级、换档要换子进程，codex turn 级），「二者语义都正确，但代价不同」。

下面是 `registry.py::create_default_registry()` 里的逐字段完整矩阵（简表之外还有 0.4.0 与
P0 新增的能力位）。再强调一次：**差异是声明出来的可见事实，不是待修的缺陷**，每一行的右列
就是调用方应当采用的降级策略。

| 能力 | codex | dsh | 说明与降级策略 |
|---|---|---|---|
| `sandbox_levels` | 三档 | 三档 | `read-only` / `workspace-write` / `full-access` |
| `sandbox_scope` | `per_turn` | `per_session` | dsh 的 `DSH_PERMISSION_MODE` 是进程级，换档换进程（进槽位 key） |
| `interrupt` | `True`（turn_interrupt 原生） | `False` | dsh wire 未暴露 cancel；内核有 `agent.cancel`，属 **wire 缺口而非架构缺陷** |
| `steer` | `True`（turn_steer 原生） | `False` | dsh 无 turn 内转向通道，要改指令只能等本轮结束再发 |
| `user_input` | `True`（裸 request，仅 Plan 模式） | `True` | dsh 自 0.2.2rc2 起经 `on_user_question` 在独立线程应答，不阻塞 reader；两家都**要求注入 handler** 才真的会问 |
| `apply_skills` | `True` | `True` | 生效方式不同：codex 会话内逐轮，dsh 进程级启动参数 |
| `stream_items` | `True` | `False` | dsh 只产 `delta` / `tool` / `done`，`stream()` 的 `yield_items` 形参被忽略（仅为契约对齐保留） |
| `structured_output` | `True` | `False` | codex 侧对应 `response_model` / `output_schema`（codex-only 扩展）；dsh 侧要结构化结果只能自行解析正文 |
| `event_stream` | `True` | `True` | 两家都原生实现 `stream_events()` |
| `skills_at_session_start` | `False` | `True` | 决定 `SessionManager` 建会话时是否传 `skills=`；dsh 改技能集必须重建会话 |
| `resume` / `resume_scope` | `True` / `thread` | `True` / `session` | codex thread 归档在 `CODEX_HOME`，恢复走 unarchive→resume；dsh session 持久化在 `DSH_HOME` |
| `resume_requires` | `("session_id", "model")` | `("session_id", "cwd", "model", "skills", "sandbox")` | 指纹不符一律新建会话（见下文 SessionManager 一节） |
| `portable_export` | `True` | `True` | 两家都实现 `export_session` / `import_session`；第三方未声明时 home 丢失只能 `state_missing` + 新建 |

两处值得单独说明：

**dsh 的 `interrupt=False` 是 wire 缺口。** `AgentSession.cancel()` 在契约里是 best-effort 的
可选方法，语义由适配层消化：codex 优雅中断当前 turn，dsh 因 SDK wire 明写
「no per-session close or prompt-cancel」，只能关闭运行时子进程（`HarnessClient.close()` 会向
订阅者投递 `TransportClosedError`，解开卡在工作线程里的那一轮）。调用方无需分支，接口一致。

**dsh 的 `user_input=True` 有附加条件。** 声明是真的（运行时具备 `on_user_question` 通道），
但实际是否启用取决于有没有注入 handler（`build_dsh_agent(user_input_handler=...)` 或
`config["user_input_handler"]`）。不传 handler 时连那个 kwarg 都不会出现在 `initialize` 调用里，
以便旧版 SDK（< 0.2.2，无该字段）照常工作；codex 侧同样只在 handler 非 `None` 时才替换
SDK 默认的问答处理器。这是「声明能力 + 运行时按需装配」的典型例子。

## 消费方一：HarnessRegistry 承载声明

`registry.py` 的 `HarnessSpec` 是 frozen dataclass，三个字段：`name` / `factory` /
`capabilities`。关键设计是**能力声明由注册表承载，适配器实例无需改动**——对现有 codex / dsh
零侵入（`capabilities` 默认 `None`，就是为了让老写法不断）。

`HarnessRegistry.capabilities(name)` 的取值逻辑：

```python
declared = self.get(name).capabilities
if declared is not None:
    return declared
from .capabilities import HarnessCapabilities
return HarnessCapabilities()   # 保守默认，而不是 None
```

配套规则（详见 [架构总览](../architecture/overview.md) 的注册表与契约分层一节）：名字做
`strip().lower()` 规范化；重复注册同名要显式 `replace=True`，防止第三方包覆盖内置基座；
`get()` 未命中抛 `ValueError` 并列出已注册名。`create_default_registry()` 惰性 import SDK，
避免装 codex 时被 dsh 依赖拖累。

`tests/test_registry.py::test_builtin_capabilities_declared` 把两家声明的关键字段逐条断言
（含 `resume_requires` 里的 `session_id` 与 `model`），`test_both_declare_three_sandbox_levels`
保证两家都声明三档；`tests/test_v040.py::TestCapabilitiesV040` 守 `event_stream` /
`skills_at_session_start` 两家取值与 `HarnessCapabilities()` 的保守默认。

## 消费方二：SessionManager 的恢复决策

`session.py::SessionManager` 是能力声明最主要的消费者，它**只按声明决策、不认基座名**：

- `_capabilities(backend)` 经注册表查询；连注册表查询都失败（`ValueError`，例如第三方未注册）
  时也回退 `HarnessCapabilities()`——保守默认为「不支持恢复」。
- 恢复入口 `resume_detailed()` 的第一道判定就是声明：

```python
if not cap.resume or state is None or not state.session_id:
    reason = "no_state" if state is None else "resume_unsupported"
    return await _fresh(reason)
```

- 第二道是指纹校验 `_fingerprint_mismatch()`：按 `cap.resume_requires` 列出的字段名逐个比对
  supplied 与 stored 的 `backend` / `model` / `cwd` / `skills` / `sandbox` / `session_id`
  （字段名取自 `SessionState`）。**`resume_requires` 为空元组时这一道等于不比对**——声明里
  列了哪些字段，就只有那些字段参与判定。规则里有两条刻意的例外：
  - `skills` 走**严格元组比对**，空元组是「本轮不选任何技能」的有效值，不能按「空值不参与
    比对」跳过——否则 dsh 取消全部技能后仍会命中带旧 `customSkillDirs` 的会话；
  - 其余字段任一侧为空则跳过比对，与平台「`thread_model` 为空不丢弃」的存量兼容一致。
- **codex 把 `model` 纳入 `resume_requires` 是刻意设计，不是遗漏。** `registry.py` 的注释与
  `codex/service.py::session()` 的 docstring 互为印证：codex resume 时 `model` / `cwd` /
  sandbox 等参数**不透传**、一律沿用原线程自己的设置，因此「换模型」在原生层面根本不会生效；
  不把 `model` 放进指纹，换模型就会静默沿用旧模型。纳入之后，平台换模型时会重建会话并走历史
  回放（与工作流 `_reusable_thread_id` 的规则一致）。`tests/test_contract.py::
  test_model_switch_with_real_codex_capabilities_rebuilds_session` 用真实默认声明断言
  `model` 在 `resume_requires` 里且换模型必新建线程；`tests/test_registry.py` 也钉住
  `session_id` 与 `model` 必须在列。dsh 侧 `resume_requires` 多带 `cwd` / `skills` /
  `sandbox`，因为它的这三项都是**进程级**参数（各占一个运行时槽位），一致性要求更高。
- 第三道是 home 检测：`session_home_exists` 是运行时**可选方法**，未实现时按「在」处理
  （fail-open，避免第三方基座因为没实现可选方法就被误判成 `state_missing`）。
- `cap.skills_at_session_start` 决定建会话时是否把技能根传下去（快路径 `_new_session` 与
  resume 快路径两处同一规则）：

```python
chat = runtime.session(
    thread_id=None, cwd=cwd or None, model=model or None,
    skills=(skills or None) if cap.skills_at_session_start else None,
    sandbox=sandbox or None,
)
```

  注释解释了为什么 codex 不能传：它的对应能力是会话内逐轮 `apply_skills`，建会话阶段传进去
  反而让不同技能组合互相冲突（`codex/service.py` 的 `session()` 也明写 skills 参数「收了但
  不用」）。
- `cap.portable_export` 决定 home 丢失且 payload 里有数据时能否走慢路径
  （`import_session`）；否则发 `state_missing` 事件并新建会话，**不静默降级**。

`tests/test_v040.py::TestSessionSkillsTiming` 分别用 `skills_at_session_start=True/False`
两个假基座断言 `session()` 收到的 `skills` 是清单还是 `None`；换基座保留 `context`、
`resume_unsupported` / `no_state` / 快慢路径 / `state_missing` 等分支由
`tests/test_session_manager.py` 与 `tests/test_contract.py` 覆盖。

```mermaid
flowchart TD
    A["create_default_registry()"] --> B["HarnessSpec(name, factory, capabilities)"]
    B --> C["HarnessRegistry.capabilities(name)"]
    C -->|已声明| D["返回声明的 HarnessCapabilities"]
    C -->|未声明| E["返回保守默认 HarnessCapabilities()"]
    D --> F["SessionManager._capabilities(backend)"]
    E --> F
    F --> G{"cap.resume 为真且已有 session_id"}
    G -->|否| N["新建会话：resume_unsupported 或 no_state"]
    G -->|是| H{"按 resume_requires 逐字段比对指纹"}
    H -->|不一致| N
    H -->|一致| I{"home 状态"}
    I -->|在，或可选方法未实现时 fail-open| J["快路径：session(thread_id=...)"]
    J --> R["skills= 仅在 skills_at_session_start 为真时传入"]
    I -->|不在，payload 非空且 portable_export| K["慢路径：import_session 后恢复"]
    K --> R
    I -->|不在，无 payload 或不支持导出| M["state_missing 事件后新建会话"]
    M --> N
    R --> S["resumed 事件 + 返回已打开的会话"]
```

*图：能力声明从注册表出发，驱动 SessionManager 的恢复 / 新建决策与技能传入时机。*

## 跨基座数据结构

能力声明回答「能不能」，下面这些结构回答「实际发生了什么」。全部是 frozen dataclass，
从 `agent_harness` 顶层导出。共同约定是**鸭子类型 + 缺失即 `None`**：契约层
（`contracts.py` 的 `AgentSession` docstring）明写「鸭子类型取值，缺失指标返回 `None`」，
`UsageRecord` / `ExecutionReport` 的 `from_record()` 正是这条约定在能力模型里的落点。

### StreamChunkSpec：流式块最小契约

```python
@dataclass(frozen=True)
class StreamChunkSpec:
    type: Literal["delta", "tool", "item", "done"]
    text: str = ""
    item: Any = None
```

四种 type：`delta`（增量文本）/ `tool`（在跑什么命令）/ `item`（一个 thread item 完成）/
`done`（收尾块）。第三方适配器**只要按这个契约产出块**，平台就能消费：统一事件协议的归一化层
对 dict 与对象双分支取值，缺失字段一律按默认走（`done` 块的 `status` 取不到就是
`"completed"`）。

⚠️ **务必与 `codex.service.StreamChunk` 消歧**（`capabilities.py` 的类 docstring 专门写了这段）：

| | `StreamChunkSpec` | `codex.service.StreamChunk` |
|---|---|---|
| 角色 | 跨基座的**契约** | codex **运行时实际类型** |
| 字段 | `type` / `text` / `item` | 契约三字段之外还有 `result` / `status` / `duration_ms` / `usage` |
| 产出方 | 任何适配器（第三方按此实现即可） | `CodexAgent.stream()` |
| 位置 | `agent_harness` 顶层导出 | `agent_harness.codex` 包内，codex-only |

二者同名不同物；平台若要消费 codex 的结构化结果与指标，应以 codex 的 `StreamChunk` 为准。
兼容别名 `StreamChunk = StreamChunkSpec` 保留旧引用不断，但**新代码请用 `StreamChunkSpec`**
消歧。注意这两个符号同名不同物、靠模块路径区分：`agent_harness.StreamChunk` 是契约别名，
`agent_harness.codex.StreamChunk` 才是运行时类型。基座不产出 `status`——那是编排层消息，
由平台发布。

### UsageRecord：token 指标最小字段集

```python
@dataclass(frozen=True)
class UsageRecord:
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
```

`from_record(record)` 做鸭子类型归一，兼容各基座的 `last_record`（`CallRecord`）而无需知道
其具体类型：每个字段依次尝试 snake_case、camelCase、OpenAI 风格别名
（`input_tokens` / `inputTokens` / `prompt_tokens`，输出侧 `output_tokens` / `outputTokens` /
`completion_tokens`，总量 `total_tokens` / `totalTokens`），取第一个非 `None` 且能转成 `int`
的值；`TypeError` / `ValueError` 或字段缺失都留 `None`；`record=None` 直接返回全 `None`。
`tests/test_capabilities.py` 对这四种情形各有断言。

### SkillReport：技能注入结果的统一结构

| 字段 | 默认 | 含义 |
|---|---|---|
| `supported` | 必填 | 该基座是否支持技能注入 |
| `requested` | `()` | 调用方请求了哪些技能 |
| `visible` | `()` | 实际可见的技能 |
| `missing` | `()` | 请求了但没生效的 |
| `duplicates` | `()` | 重复的 |
| `visible_scope` | `"all"` | `"all"` 或 `"injected"` |
| `reason` | `""` | 附加说明 |

这个 dataclass 是**契约形状**，两家适配层实际产出的是字段同口径的 dict（`SkillReport` 本身
在包内没有构造点）。dsh 的 `apply_skills()` 返回带 `visibleScope="injected"` 的报告：codex 报的是
「该进程当前能看见的全部技能」（含默认发现），dsh 只能报「本次通过 `customSkillDirs` 追加的技能」
——默认根里的技能是插件内部行为、没有对等 RPC 可查，所以 dsh 额外标 `injected`，避免被误读成
「整个进程只看见这几个」。当请求的技能根与会话启动时不一致，dsh 直接返回 `supported=False`
并给出可操作的 reason（技能根只能在启动时给定，需重建会话）。

### UserInputRequest / UserInputAnswer：问答与审批的统一入口

```python
@dataclass(frozen=True)
class UserInputRequest:
    id: str
    question: str
    options: tuple[str, ...] = ()
    kind: Literal["approval", "question"] = "question"
    raw: Any = None

@dataclass(frozen=True)
class UserInputAnswer:
    id: str
    answer: str
    approved: bool | None = None
```

`raw` 是逃生口，保留归一化前的原始请求对象；`approved` 只在审批场景有值。注意这两个结构与
`capabilities.py` 里的 `user_input` 能力位是**分离**的：能力位说明基座有没有问答通道，实际
通道由适配层在注入 handler 时接上（见前文「dsh 的 `user_input=True` 有附加条件」）。

### ExecutionReport：一轮执行的可观测报告

- `usage: UsageRecord`——token 用量；
- `sandbox_level: SandboxLevel | None`——实际使用的档位；
- `sandbox_enforced: "hard" | "soft" | "none"`——沙盒实际 enforced 强度；
- `interrupt_mode: "graceful" | "process_kill" | "none"`——中断方式的档位定义，与两家的实际
  中断语义对应（codex 优雅中断 turn；dsh 只能关子进程）。注意这是**声明层面的档位定义**，
  包内没有代码去填它；
- `finish_reason: str`——结束原因。

`from_record(record, **kwargs)` 先用 `UsageRecord.from_record(record)` 构造基础报告，再用
`dataclasses.replace` 覆盖传入的观测字段；不传 kwargs 时只填用量。

> **实现现状提醒**：`ExecutionReport` / `SkillReport` / `UserInputRequest` / `UserInputAnswer`
> 目前是**对外导出的数据结构**，包内没有代码构造它们。运行时的等价信息走的是别条路：
> 技能报告是 dict（`ConversationRunner._apply_skills()` / `StepRunner.run_chat()` 直接读
> `chat.apply_skills()` 的返回值），用量与终态走统一事件协议的 `turn.completed` 事件。
> 把它们当契约用没问题，但别指望包内已有消费方。

## 1.0 起的稳定性承诺：哪些名字不能改

自 1.0.0 起 README「公共 API 稳定性（1.0 起）」把公共接口分成 **Stable** 与 **Internal** 两级：
同一主版本内不破坏签名与已文档化的行为语义，确需变更时走「新增 + 弃用期」，不直接删除。

能力模型这一侧的口径是：

- **`HarnessCapabilities` / `SandboxLevel`（以及 `SandboxScope`）是 1.0 起对外稳定的导出名**，
  列入 `src/agent_harness/__init__.py` 的 `__all__`。第三方适配器按这些名字声明能力、调用方按
  这些名字查询，因此**字段名、字段语义与保守默认值属于对外承诺**：删除字段、改默认值或改
  `resume_requires` 的比对口径都会被已接入的调用方感知。
- 新增能力位不算破坏性变更（保守默认 `False` 让未适配基座自动走旧路径）；改语义、改默认才是
  破坏。
- 与能力模型相关的 Stable 承诺还包括 `AgentRuntime` / `AgentSession` 的 Protocol 成员签名、
  可选方法（`cancel` / `stream_events` / `apply_skills` / `session_home_exists` /
  `export_session` / `import_session`）的降级语义，以及 `agent_harness.testing.BackendContract`
  的用例集合（新增用例不算破坏性变更）。
- **Internal**：`backends/` 与 `codex/` 下的 SDK 适配、`_` 前缀私有实现——随上游 SDK 升级调整，
  不保证跨版本稳定。

`tests/test_public_api.py` 把承诺变成可执行守卫（`StableExportTests` 断言 Stable 导出存在且
列入 `__all__`，另有异常层级 / 事件 wire 往返 / 终态语义等用例）。需要说明的是，它的
`STABLE_EXPORTS` 元组当前只枚举 `AgentRuntime` / `AgentSession` / `AgentEvent` / `EventType` /
`ConversationRunner` / `TurnRequest` / `StepRunner` / `StepRequest` / `StepOutcome` /
`TurnJournal` / `RuntimePool` / `ExecutionPhase` / `TerminalPolicy` / `TerminalStream` /
`HarnessError`，**尚未把 `HarnessCapabilities` / `SandboxLevel` 列入**——也就是说这两个名字
「承诺稳定但暂无自动化守卫」，改动它们不会被测试拦下，只能靠 review。

## 扩展边界：接入第三方基座

能力模型的意义在接入第三方时最明显。README「接入一个第三方 harness」一节给出**三步**
（示例见 `examples/custom_backend.py` 与 `examples/custom_backend_session.py`）：

1. **实现两个 Protocol**——`AgentRuntime`（`start()` / `close()` /
   `session(thread_id=..., cwd=..., skills=..., sandbox=..., **kw)`）与 `AgentSession`
   （`thread_id` / `last_record`、异步上下文管理器、`ask()` / `stream()` / `cancel()`）。
   `contracts.py` 里两者都是 `@runtime_checkable` 的 `Protocol`；`cancel()` 带默认空实现，
   属**可选方法**，`stream_events` / `apply_skills` / `session_home_exists` /
   `export_session` / `import_session` 同样靠 `getattr` 探测，不实现就走降级路径。
2. **声明能力**——`HarnessCapabilities(...)`，README 在这一步的标题就写明「保守默认：
   没声明的能力视为不支持」，因此**只报真实具备的**。README 示例里的假基座声明三档沙盒、
   `sandbox_scope="per_turn"`、`interrupt=True`、`user_input=True`，并把 `apply_skills` /
   `stream_items` 显式写 `False`；`examples/custom_backend.py` 的 echo 基座只声明两档沙盒
   （`READ_ONLY` / `WORKSPACE_WRITE`）+ `interrupt=True`，`user_input` / `apply_skills` /
   `stream_items` 全 `False`；`examples/custom_backend_session.py` 则只声明会话恢复四项
   （`resume=True` / `resume_scope="thread"` / `resume_requires=("session_id",)` /
   `portable_export=True`）。
3. **注册**——`registry.register(HarnessSpec("my-agent", my_factory, capabilities=cap))`。

之后业务代码用 `scope.get("my-agent", config=...)` 调用，写法与内置基座完全一致。不声明的
能力保守视为不支持：不声明 `resume` 就走新会话路径；`stream_events` 走的是 `getattr` 探测而
**不是**读 `event_stream` 位，未实现原生事件通道时会自动从 `stream()` 归一化；不实现
`session_home_exists` 就 fail-open 按「home 在」处理。平台代码不对基座名做 if/else，一切差异
走声明查询。

README 还列了**第 4 步（0.9.1）：跑一遍契约测试**——继承 `agent_harness.testing.BackendContract`
并实现 `create_backend()`，`python -m unittest test_my_backend.py` 即可自验。它把「接入到底要
满足哪些行为」变成可执行断言，而不是靠读内置基座源码抄：

- 运行时正常启停、会话是异步上下文管理器且 `thread_id` 是 `str`（可为空串）；
- 每条事件是 `AgentEvent`、`type` 是合法 `EventType`、`sequence` 为正且递增、`data` 是 dict；
- **至多一个终态事件**；strict 契约下缺失终态必须被拒（要么产出终态，要么抛 `HarnessError`
  子类，不能静默成功）；`TerminalStream` 只交付首个终态及其之前的事件；
- 消费方提前退出后上游异步生成器被**显式** `aclose()`（断言 `ag_frame` 变 `None`，不靠 GC 时机）；
- `usage` 可被 `normalize_usage()` 解析成正整数扁平 dict（本轮无 usage 时 skip；原始 dict 里
  出现已知 token 字段却解析不出任何字段则判失败）；工具事件结构合法（`tool.failed` 的
  `data.ok` 必须 `False`，无工具事件时 skip）；
- `cancel()` 存在且调用不抛（`check_cancel` 默认开启；`check_ask` 默认 `False`，因为会多一次
  真实调用）。

`raw_stream_timeout`（默认 30 秒）分别限制启动、会话进入、流读取、ask、取消与清理，让「终态后
仍阻塞」的基座**快速失败**而不是挂死。README 同时提醒这些时限依赖后端配合 asyncio 取消，
无法强制中断同步阻塞或拒绝取消的代码。契约测试校验的是协议与资源，不校验模型输出内容
（`prompt` 只要求后端能正常完成一轮）。

## 默认值约束：改动不得破坏既有行为

能力模型是「只加不改」演进出来的，以下默认值被多处依赖，改动任一项都视为破坏兼容
（`__init__.py` 的包文档里也逐字登记了它们）：

- **codex 默认 `Sandbox.full_access`**：`backends/codex.py` 的
  `CODEX_SANDBOX_OVERRIDE = "sandbox_mode=danger-full-access"` 让 codex 在初始化时就按无沙箱
  模式启动（Windows 上避免每次 shell 命令前的沙箱重建弹 UAC），`_full_access_sandbox()` 惰性
  取 `openai_codex.Sandbox.full_access`；`config=None` 时这条 override 也照常注入，
  `sandbox_level_to_codex(None)` 也回落 `full_access`。
- **dsh 默认 `permission_mode=danger-full-access`**：`backends/dsh.py` 的
  `DEFAULT_PERMISSION_MODE`，且 `_sandbox_to_permission_mode(None)` 返回空串沿用配置默认——
  不传 sandbox 时行为与抽取前逐字一致。
- **effort 默认 `low`**：`effort.py` 的 `DEFAULT_EFFORT = "low"`，无法识别的配置值一律
  回退 low，不让一处配置拼错拖垮整批任务。
- **`CLOSE_TIMEOUT=30.0`**：`scope.py` 的基座关闭超时，逐字保留。

## 聚焦测试

| 测试 | 守住的不变量 |
|---|---|
| `tests/test_capabilities.py` | `SandboxLevel` 三档取值与顺序、str 枚举可与纯字符串比较；`HarnessCapabilities` 保守默认、`supports` 只对声明档位为真、frozen 不可变；`StreamChunkSpec` 四种 type 与字段默认值；`UsageRecord.from_record` 对 None / snake_case / camelCase / 缺失字段的行为；`ExecutionReport.from_record` 的用量提取与 kwargs 覆盖；`SkillReport` 字段默认值 |
| `tests/test_registry.py` | 内置两家的声明字段逐条断言（含 `resume_requires` 的 `session_id` / `model` / `sandbox`）；两家都声明三档；未声明能力返回保守默认而非 `None`；名字规范化、重复注册报错、`replace=True` 覆盖、未知名字报错并列出清单 |
| `tests/test_v040.py` | `event_stream` / `skills_at_session_start` 的两家取值与默认值；`skills_at_session_start` 真/假时 `SessionManager` 传给 `session()` 的 `skills` 是清单还是 `None` |
| `tests/test_session_manager.py` | `resume=False` → `resume_unsupported`；无状态 → `no_state`；快路径 / 慢路径 import / `state_missing` / import 失败 `fallback`；指纹不符（backend / model）新建会话 |
| `tests/test_contract.py` | 用**真实** codex 声明断言 `model` 在 `resume_requires` 内且换模型必新建线程；跨基座切换保留 `context`；`skills` 严格比对 |
| `tests/test_public_api.py` | Stable 导出存在且列入 `__all__`；异常层级与 `kind`、事件 wire 往返、终态语义等 1.0 承诺 |
| `tests/test_lazy_import.py` | 无 SDK 环境下注册表与能力查询全部可用；`import agent_harness` 不拉入 SDK / Django |

这些测试都不依赖 SDK，可在干净环境里直接跑通——README「开发」一节把「测试不依赖任何 SDK、
可在干净环境里跑通」本身当作核心层零依赖的回归验证，并提醒 `python -m unittest discover -s tests -t .`
的 `-t .` 不可省：否则 `tests/__init__.py` 不执行、`src/` 不在 `sys.path` 最前，测试会 import 到
环境里已安装的其它副本，「看起来全绿但测错了对象」（`tests/test_lazy_import.py` 有专门断言守这个坑）。

第三方基座接入后还有一层可移植的自验：`agent_harness.testing.BackendContract` 的用例集合本身
就是「能力声明承诺的语义」的可执行形式（见上文扩展边界一节），新增用例不算破坏性变更。

## 相关页面

- [架构总览](../architecture/overview.md)：分层 Harness 抽象、模块职责地图与 `capabilities.py`
  在核心层的位置。
- [核心契约](contracts.md)：`AgentRuntime` / `AgentSession` 协议成员、可选方法与鸭子类型约定。
- [配置体系](configuration.md)：能力声明背后的接入点配置键与两家消费方式。
- [codex 基座](../integrations/codex-backend.md)、[dsh 基座](../integrations/dsh-backend.md)：
  能力声明背后的适配层实现（沙盒翻译、技能根语义、中断降级）。
- [会话恢复与交接](../workflows/session-resume-and-handoff.md)：`resume` / `resume_requires`
  指纹校验与快慢路径的端到端流程。
- [会话状态抽象](session-state.md)：`SessionState` 的字段口径（指纹字段的来源）与 home 打包。
- [统一事件协议](event-protocol.md)：`event_stream` / `stream_items` 声明位背后的 `AgentEvent`
  归一化与终态严格契约。