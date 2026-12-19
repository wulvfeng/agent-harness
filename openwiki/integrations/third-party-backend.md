---
type: integration-guide
title: 集成：第三方基座接入（写一个适配器 + 注册一行）
description: 从零接入第三方基座的最小路径：适配器需实现的 AgentRuntime/AgentSession 成员清单、能力保守声明（没声明 = 不支持）、HarnessRegistry.register() 一行注册、可选会话恢复方法，以及用零 SDK 依赖的示例脚本与 BackendContract 验证业务代码零改动。
tags: [third-party-backend, adapter, registry, capabilities, session-resume, contract-testing]
verified:
  - by: openwiki/0.10.0
    at: 2026-12-16T16:17:32.625Z
---

# 集成：第三方基座接入（写一个适配器 + 注册一行）

本页讲**最小接入路径**：把一个第三方 harness（你自己的 Agent SDK）接进
agent-harness 体系，需要写什么、注册什么、怎么验证。骨架示例是
[examples/custom_backend.py](../../examples/custom_backend.py) 与
[examples/custom_backend_session.py](../../examples/custom_backend_session.py)
——两个脚本**不需要任何 SDK 即可直接运行**（`python examples/custom_backend.py`），
这也是验证「核心层零依赖 + SDK 惰性加载」约束的最短路径。

内置 codex / dsh 的完整适配链路见
[集成：codex 基座](codex-backend.md) 与 [集成：dsh 基座](dsh-backend.md)。

## 硬约束（先记住这两条）

1. **第三方适配器不得在核心层引入 SDK import。** `agent_harness` 的契约层
   （`contracts.py`）、注册表（`registry.py`）、能力模型（`capabilities.py`）、
   会话编排（`session.py`）全部零 Django 依赖、零 SDK 依赖，只依赖 stdlib；
   SDK 只在内置 `backends/` 适配层构造对应基座时**惰性** import。第三方适配器
   同样遵守这条：自己的 SDK import 应放在适配器自己的构造路径里，核心层代码
   只认纯 dict 配置与协议成员（见 `src/agent_harness/contracts.py` 模块说明）。
2. **加一个新基座只改两处：写一个适配器 + `registry.register()` 一行。**
   不改工厂代码、不改 `TaskAgentScope`、不改 `SessionManager`、不改业务代码。
   `HarnessRegistry` 的模块注释明确：默认注册 codex/dsh 两家且行为与既有
   `build_agent()` 完全一致，「第三方基座通过 register() 加入，不改工厂代码」。

## 第一步：适配器要实现的成员清单

两个 Protocol 定义在 `src/agent_harness/contracts.py`，都是
`@runtime_checkable` 的鸭子类型（不需要显式继承）。

**运行时（AgentRuntime，任务级生命周期，由 `TaskAgentScope` 持有）：**

| 成员 | 说明 |
|---|---|
| `async start()` | 启动（如拉起子进程/连接服务）。**由 scope 统一调用**，工厂只返回未启动的实例 |
| `async close()` | 关闭并释放资源；`TaskAgentScope.close()` 带 30s 超时兜底调用 |
| `session(*, thread_id=None, cwd=None, skills=None, sandbox=None, **kwargs)` | 返回一个会话对象（同步方法） |

`HarnessSpec.factory` 的签名是 `factory(*, config=None, logger=None, **kwargs)`，
返回**未启动**的 AgentRuntime 实例（`registry.py` 中 `HarnessSpec.build()` 的说明）。

**会话（AgentSession，一次生成任务的工作会话）：**

| 成员 | 说明 |
|---|---|
| `thread_id: str` | 会话/线程标识（可为空串）；会话恢复时也用作 session_id |
| `last_record` | 鸭子类型指标取值（缺失给 None） |
| `async __aenter__()` / `async __aexit__()` | 异步上下文管理器（scope 与 SessionManager 都按 `async with` 消费） |
| `async ask(prompt, *, timeout=None, skills=None)` | 一次性调用。**注意 `ask` 是会话级方法**（契约在 AgentSession 上），不是运行时上的 |
| `async stream(prompt, *, timeout=None, skills=None, yield_items=False)` | 流式产出 `StreamChunkSpec` 块 |
| `async cancel(reason="user")` | 中断当前一轮；未实现该方法不满足本契约（业务层用 `hasattr` 兜底） |

流式块的最小契约是 `StreamChunkSpec`（`src/agent_harness/capabilities.py`）：
四种 type `delta` / `tool` / `item` / `done`，只保证 `type` / `text` / `item`
三个字段——平台消费端用 getattr/dict 双分支只读这三个，按此实现即可被平台消费。
基座不产出 `status`（那是编排层消息，由平台发布）。

`examples/custom_backend.py` 里的 `EchoSession` / `EchoRuntime` 就是按这份清单
写的最小假基座，可直接当模板抄。

## 第二步：能力保守声明（没声明 = 不支持）

能力声明用 `HarnessCapabilities`（frozen dataclass，随 `HarnessSpec` 注册，
适配器实例本身不用改——这是对 codex/dsh 零侵入的关键）。**所有布尔能力保守
默认 False**：第三方只报真实具备的能力，没声明就等于不支持，调用方据此走
安全降级路径，而不是崩溃或误开。

```python
capabilities=HarnessCapabilities(
    sandbox_levels=(SandboxLevel.READ_ONLY, SandboxLevel.WORKSPACE_WRITE),
    sandbox_scope="per_session",
    interrupt=True,
    user_input=False,
    apply_skills=False,
    stream_items=False,
)
```

主要字段语义（详见 `src/agent_harness/capabilities.py` 与
[能力模型](../concepts/capability-model.md)）：

- `sandbox_levels` / `sandbox_scope`：支持的沙盒档位（`read-only` /
  `workspace-write` / `full-access`）与作用域（`per_turn` 或 `per_session`）；
- `interrupt`：是否支持中断当前轮（codex=True；dsh 的 wire 未暴露 cancel 故 False）；
- `event_stream`：是否原生支持统一事件协议 `stream_events()`。**False 的第三方
  适配器仍可经 `iter_session_events()` 从旧 `stream()` 归一化，不会不可用**；
- `resume` / `resume_scope` / `resume_requires` / `portable_export`：会话恢复
  能力，默认全 False = 不支持恢复，`SessionManager` 走新会话路径（下节）；
- `skills_at_session_start`：技能根是否必须在创建/恢复会话时就确定
  （dsh=True 进程级启动参数；codex=False 会话内逐轮注入）。

注册表对「未声明」的兜底：`HarnessRegistry.capabilities()` 在第三方没声明
capabilities 时返回**保守默认值**（全 False、无沙盒档位）而不是 None——否则
调用方 `.supports(...)` 会 AttributeError。`tests/test_registry.py` 的
`test_undeclared_capabilities_returns_defaults` 专门守卫这条。

## 第三步：注册一行

```python
from agent_harness import HarnessRegistry, HarnessSpec

registry = HarnessRegistry()          # 或复用 create_default_registry() 的结果
registry.register(
    HarnessSpec(name="my-agent", factory=my_factory, capabilities=CAP),
)
```

`HarnessRegistry.register()` 的行为（`src/agent_harness/registry.py`）：

- 名字做 `strip().lower()` 归一（`"  My-Agent  "` 注册为 `my-agent`）；
- **重复注册同名直接抛 ValueError**，防止第三方包静默覆盖内置基座；显式覆盖需
  `register(spec, replace=True)`；
- 之后所有标准入口都认这个注册名：`build_agent("my-agent", registry=...)`、
  `scope.get("my-agent", ...)`、`SessionManager.resume(..., backend="my-agent")`。
  `_resolve_target()` 对内置 codex/dsh 保留枚举严格校验（拼错就报错），其它名字
  原样交给注册表——第三方基座因此能走标准入口，业务代码写法与内置基座完全一致。

`examples/custom_backend.py` 的注册与使用段是完整可运行示范：注册 `echo` 后，
`async with TaskAgentScope(registry=registry) as scope:` →
`await scope.get("echo", config={...})` → `agent.session(cwd=..., sandbox=...)`
→ `async for chunk in chat.stream(...)` / `await chat.ask(...)`。

```mermaid
flowchart TD
    F["工厂 my_factory(config=..., logger=...)"] -->|"返回未启动实例"| S["HarnessSpec(name, factory, capabilities)"]
    S -->|"registry.register(spec) 一行"| R["HarnessRegistry"]
    R -->|"get / build / capabilities"| T["TaskAgentScope 与 SessionManager"]
    T -->|"scope.get 时 start()，close() 时关闭"| RT["适配器运行时（满足 AgentRuntime）"]
    RT -->|"session(thread_id=..., cwd=..., ...)"| CH["会话对象（满足 AgentSession）"]
```

接入流程总览：适配器经一行注册进注册表，由 scope / SessionManager 消费，业务代码零改动。

## 运行时生命周期与并发（scope 帮你做的事）

适配器只需要实现成员，生命周期由 `TaskAgentScope`（`src/agent_harness/scope.py`）管理：

- `scope.get(backend, config=...)` 首次调用时 build + `start()`，之后命中缓存；
  一个任务内同一基座只有一个实例（config 指纹变化时会关闭旧实例并重建）；
- 每个基座一把 `asyncio.Lock`：不同基座可并行启动，同一基座的并发首次调用不会
  各起一个子进程；
- `close()` 关闭池里实际持有的所有 agent，各自带 30s 超时（`CLOSE_TIMEOUT`），
  失败/超时不向上抛（收尾路径只记日志）。

## 可选：会话恢复（或 resume=False 走新会话）

`SessionManager`（`src/agent_harness/session.py`）对第三方基座**零改动**消费：
所有基座交互都是 duck typing（`getattr` + 能力声明），第三方不实现可选方法时
按能力声明降级，不会 AttributeError。

**不声明恢复能力（默认 `resume=False`）**：`SessionManager.resume()` 直接走新会话
路径（reason=`resume_unsupported`），发 `new` 事件——什么都不用做。

**要声明恢复能力**，适配器在运行时上实现三个**可选**方法（`examples/custom_backend_session.py`
的 `MyRuntime` 是模板）：

| 可选方法 | 作用 |
|---|---|
| `session_home_exists(session_id) -> bool` | home 检测：未实现时按「在」处理（fail-open，避免第三方因没实现可选方法被误判成 state_missing） |
| `export_session(session_id, *, portable=False) -> bytes` | 仅 `checkpoint(portable=True)` 时调用，把 home 打包进 `SessionState.payload`（跨机迁移） |
| `import_session(state)` | 仅慢路径（home 丢失但 payload 有）时调用 |

配合的能力声明：`resume=True`、`resume_scope`（`thread`/`session`）、
`resume_requires`（恢复时必须一致的指纹字段，名字对应 `SessionState` 字段，
如 `("session_id",)` 或 `("session_id", "cwd", "model", ...)`）、以及需要跨机
迁移时的 `portable_export=True`。

`resume` 的编排流程（系统侧不可见，`session.py` 模块头有完整描述）：

```mermaid
flowchart TD
    A["SessionManager.resume(key, backend=..., config=..., cwd=...)"] --> B{"cap.resume 且有已存 SessionState?"}
    B -->|"否"| N1["新会话路径，发 new 事件"]
    B -->|"是"| C{"backend 与 resume_requires 指纹一致?"}
    C -->|"否"| N2["新会话路径（reason 记录不匹配字段）"]
    C -->|"是"| D{"session_home_exists(session_id)?"}
    D -->|"在"| E["快路径：session(thread_id=...) 零搬运，发 resumed 事件"]
    D -->|"不在且 payload 有且 portable_export"| G["慢路径：import_session(state) 后 resume"]
    D -->|"不在且无 payload"| H["发 state_missing 事件 + 新会话（不静默降级）"]
```

resume 判定流：能力声明、指纹校验与 home 检测共同决定走快路径、慢路径还是新会话。

`examples/custom_backend_session.py` 端到端演示了这条链：注册 `my-agent`（声明
`resume=True, resume_requires=("session_id",), portable_export=True`）→ 预置
`SessionState` → `mgr.resume("u:1", backend="my-agent", ...)` 命中快路径
（断言 `thread_id == "th-1"` 且事件含 `resumed`）→ `mgr.checkpoint(...)` 落状态
→ `mgr.close_all()`。系统/前端代码一行不用改。

另外注意 checkpoint 的上下文语义：`checkpoint(key, chat, context=...)` 不传
context 时**保留**上次已保存的业务上下文摘要；它随 `resume_detailed().context`
返回，可在跨基座/上下文丢失后注入首轮提示词。指纹比对里 `skills` 的空元组是
有意义的值（「本轮不选任何技能」），不会被当作空值跳过。

## 验证：业务代码零改动 + 契约自验

两条互补的验证路径，都不需要任何 SDK：

**1. 示例脚本回归（最短路径）。** `examples/custom_backend.py` 验证「成员清单 +
保守声明 + 注册一行 + 业务代码用法」；`examples/custom_backend_session.py`
验证「会话恢复对第三方零改动」。两者 import 的只有 `agent_harness` 自身的契约
与注册表，不 import 任何 SDK——能跑通即证明核心层零依赖与惰性约束未被破坏。
业务侧用法（`scope.get` → `session()` → `stream()`/`ask()`）与内置基座写法完全
一致，这本身就是「业务代码零改动」的演示。

**2. BackendContract 契约自验。** 给新基座写测试时继承
`agent_harness.testing.BackendContract`（`src/agent_harness/testing.py`），只需实现
`create_backend()` 返回一个满足 `AgentRuntime` 协议的实例，然后
`python -m unittest test_my_backend.py`。它把「接入自己的 SDK 到底要满足哪些
行为」变成可执行断言：启动/关闭、会话是异步上下文管理器、事件是合法 `AgentEvent`
且序号递增、`cancel()` 存在且可调用、usage 可被 `normalize_usage` 解析等。

契约不变量——**终态唯一、序号递增、提前退出显式关闭上游流、cancel 可用**——的
完整语义与故障矩阵不在本页展开，见
[测试体系：契约守卫](../testing/test-suite.md)（BackendContract 各断言的展开说明）。
`BackendContract` 的 `_raw_stream` 优先取 `stream_events()`，没有时自动用
`iter_session_events()` 从旧 `stream()` 归一化——所以只实现了最小
`StreamChunkSpec` 口径的第三方适配器也能跑契约测试。

## 常见失败模式速查

| 现象 | 原因与对策 |
|---|---|
| `ValueError: 基座已注册: xxx` | 同名重复注册；确需覆盖用 `replace=True` |
| `ValueError: 未知基座: xxx` | 名字未注册或大小写/空格拼错（注册名会归一为小写） |
| 调用 `.supports(...)` 崩 AttributeError | 不可能发生——未声明能力时注册表返回保守默认值而非 None；但若期望某能力生效，需在 `HarnessCapabilities` 里显式声明 |
| resume 后总是新会话 | `resume=False`（默认）或 `resume_requires` 指纹字段不匹配；看 `SessionEvent` 的 reason |
| resume 报 `state_missing` | home 丢失且 payload 为空：要么实现 `export_session` 并声明 `portable_export=True` 走慢路径，要么接受新会话 |
| 会话恢复被误判丢失 | 若没实现 `session_home_exists`，fail-open 按「在」处理；实现了但抛异常则按丢失处理 |