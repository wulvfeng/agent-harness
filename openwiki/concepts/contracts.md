---
type: concept
title: 核心契约：AgentRuntime / AgentSession / AgentBackend
description: agent-harness 对外稳定接口面的成员清单与兼容性语义——AgentRuntime / AgentSession 两个 runtime_checkable Protocol 的成员、Harness* 新别名、AgentBackend 枚举与 parse 语义、鸭子类型与「缺失指标返回 None」约定、可选成员与 getattr 降级、实现新基座的最小成员清单，以及 1.0 起「哪些名字不可改」的判定口径。
tags: [contracts, protocol, compatibility, backend, public-api, duck-typing]
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
---

# 核心契约：AgentRuntime / AgentSession / AgentBackend

`src/agent_harness/contracts.py` 是本包对外的**接口面**：它只定义「一个可切换的基座长什么样」，
不含任何实现。模块文件头把两条约束写得很直白——**零 Django 依赖、零 SDK 依赖，只依赖 stdlib**
（实际 import 仅 `enum` / `typing` / `__future__`），以及 `AgentRuntime` / `AgentSession` /
`AgentBackend` 是平台既有 `core.agent` 契约的名字，本包**原样保留名字与语义**，确保平台把
`core/agent` 切成 re-export 时业务代码零改动。

本页聚焦**接口成员与兼容性语义**（谁必须实现什么、哪些名字不能改、可选成员怎么降级）；
契约实例的**组装与生命周期**（`build_agent` / `TaskAgentScope` 缓存与关闭 / 注册表）见
[注册表与任务级作用域](registry-and-scope.md) 与[架构总览](../architecture/overview.md)。

## 三个名字，两种角色

| 名字 | 类型 | 角色 |
|---|---|---|
| `AgentRuntime` | `@runtime_checkable Protocol` | 一个可切换的基座运行时；任务级生命周期，由 `TaskAgentScope` 持有 |
| `AgentSession` | `@runtime_checkable Protocol` | 一次生成任务的工作会话：可多轮追问、可按 `thread_id` 续接 |
| `AgentBackend` | `str, Enum` | 支持的基座标识，取值即 `settings.GEN_AGENT_BACKEND` 的取值 |

`HarnessRuntime = AgentRuntime` 与 `HarnessSession = AgentSession` 是**别名而非子类**——
两者指向同一个对象（`tests/test_contracts.py::TestAliases::test_harness_aliases_point_to_same_protocols`
用 `assertIs` 钉住），供新代码使用，语义与旧名完全相同。五个名字都从包顶层
`src/agent_harness/__init__.py` 显式导入并列入 `__all__`。

`SandboxLevel` 刻意**不在** `contracts.py` 重复定义，统一放在 `capabilities.py`——注释说明理由是
「避免两份枚举导致 `is` 比较失败」；契约方法上的 `sandbox: Any` 因此接受统一档位
（`SandboxLevel` 或等价字符串），详见[能力模型](capabilities.md)。

## AgentRuntime：任务级运行时

```python
@runtime_checkable
class AgentRuntime(Protocol):
    async def start(self) -> None: ...
    async def close(self) -> None: ...

    def session(
        self,
        *,
        thread_id: str | None = None,
        cwd: str | None = None,
        skills: Any = None,
        sandbox: Any = None,
        **kwargs: Any,
    ) -> AgentSession: ...
```

三个成员都是**必需**的，且语义在两家内置基座上一致：

- `start()` / `close()`：幂等的启停。codex 的 `start()` 惰性创建启动锁、双检 `_codex`，
  并刻意只在 `__aenter__` 成功后才把客户端挂到实例上（避免留下「非 None 但从未启动过」的僵尸客户端）；
  dsh 的 `start()` 几乎是空操作——它只做环境校验，真正子进程等到 `session(cwd=...)` 才按
  `(cwd, model, skills, permission_mode)` 槽位惰性拉起，因为 cwd 是运行时级参数。
- `session(...)`：`thread_id` 有值表示**续接**既有会话（codex 恢复 thread，dsh 走
  `session/resume`），无值表示新建；其余参数是各家可选的基座级覆盖，`**kwargs` 用来承接
  「为兼容契约而存在的基座特有参数」——dsh 对不支持的非 None 关键字参数静默丢弃并记 debug 日志。
  契约返回 `AgentSession`，但实际实现的 `__aenter__` 可以返回别的对象（`CodexSession.__aenter__`
  返回 `self`，dsh 同理；`BackendContract._enter_session` 因此写成
  `return entered if entered is not None else chat`）。

内置两家的形状差异被适配器吃掉了：codex 是「一个进程级实例 + 多个会话」，dsh 因 cwd/model 是
运行时级参数而变成「每个 `(cwd, model)` 组合一个子进程」的小池子，但对外仍只暴露
`start()` / `close()` / `session()` 这三件套。

## AgentSession：会话与轮次

```python
@runtime_checkable
class AgentSession(Protocol):
    thread_id: str
    last_record: Any

    async def __aenter__(self) -> "AgentSession": ...
    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...

    async def ask(self, prompt: str, *, timeout: float | None = None,
                  skills: Any = None) -> Any: ...

    async def stream(self, prompt: str, *, timeout: float | None = None,
                     skills: Any = None, yield_items: bool = False) -> Any: ...

    async def cancel(self, reason: str = "user") -> None: ...
```

会话是**异步上下文管理器**：资源（线程 / 子进程槽位）在 `__aenter__` 获取、`__aexit__` 释放。
codex 的 `__aenter__` 拒绝同一 session 重复进入；dsh 的 `__aenter__` 从运行时取槽位、
`__aexit__` 归还。`ask()` 与 `stream()` 的语义在两家逐字对齐——`stream()` 与 `ask()` 的差别
**只在产出时机**，超时、取消、落账全部复用同一套路径。

`yield_items` 是一个「为跨基座对齐而存在的参数」：codex 用它控制是否产出 ThreadItem
（`item` 块），dsh 恒产工具事件、该参数被忽略。统一事件入口
`events.iter_session_events()` 在归一化旧 `stream()` 时会剥掉调用方传的 `yield_items`
并强制置 `True`，因此业务层不需要知道这个细节。

`last_record` 的类型是 `Any`，这是刻意的：契约只要求「有一个可鸭子类型读取的调用记录」，
codex 给 `CallRecord`、dsh 给 `DshCallRecord`，字段名对齐调用方实际读的那几个属性。
codex 刻意把它挂在**会话**上而不是 agent 上，注释写明理由是 agent 为进程级单例，
多会话并发时会让指标串号（A 任务记到 B 任务的 token）。

## 鸭子类型与「缺失指标返回 None」

`AgentSession` 的 docstring 把取值方式定为一句约定：**鸭子类型取值，缺失指标返回 `None`**。
它在包内有三个落点：

1. `capabilities.UsageRecord.from_record(record)` 是这条约定的标准化实现——`record is None`
   直接返回全 `None` 的空记录；每个字段按候选名列表逐个 `getattr`，取不到或非整数就留 `None`。
   dsh 的 `stream_events()` 正是通过 `usage_provider=lambda: getattr(self, "last_record", None)`
   把这条记录接进 `usage.updated` 事件。
2. dsh 的 `DshCallRecord` 注释写明了同一条约定的反面：**拿不到就保持 `None`，不填 0**
   ——「0 会被误读成『真的用了 0』」。
3. `last_record` 挂在会话而非进程单例上，保证并发会话之间指标不串号。

对契约实现者的含义很直接：**不要为了凑字段而填哨兵值**；不确定就给 `None`，让上层按
「未知」而不是「零」处理。

## AgentBackend 与 parse 语义

```python
class AgentBackend(str, Enum):
    CODEX = "codex"
    DSH = "dsh"

    @classmethod
    def parse(cls, raw: str | None) -> "AgentBackend": ...
```

`parse()` 的行为有三条可测的语义（`tests/test_contracts.py::TestAgentBackendParse`）：

- **空值回落默认 codex**：`parse(None)` 与 `parse("")` 都返回 `CODEX`，注释给出的理由是
  「老部署 `.env` 无此变量」；实现上先 `(raw or "").strip().lower()`。
- **大小写与空白不敏感**：`parse("CODEX")` / `parse("  Dsh  ")` 都能解析。
- **未知值报错并列出可选项**：抛 `ValueError`，消息同时包含原始输入与全部合法取值
  （`未知的基座 backend='bogus'；可选：codex, dsh`），便于运维直接照抄修正配置。

`parse()` 是**严格**解析，只认内置两家。第三方基座名字不能走它——`scope._as_backend()`
的注释明确写了这一点，并把内部路径统一指向 `scope._resolve_target()`：内置名字仍走枚举校验
（保留「拼错就报错」的严格性），其它名字原样作为注册表键交给 `HarnessRegistry`，
这样第三方基座才能通过标准入口使用。默认基座的取值优先级由 `resolve_backend()` 决定：
显式注入的 settings → Django settings → 环境变量 `GEN_AGENT_BACKEND` → 默认 codex
（见[配置与指纹](configuration-and-fingerprints.md)）。

## 契约图：从运行时到会话到块

```mermaid
sequenceDiagram
    participant SCOPE as TaskAgentScope
    participant RT as AgentRuntime
    participant SESS as AgentSession
    participant EV as iter_session_events

    SCOPE->>RT: start()
    SCOPE->>RT: session(thread_id, cwd, skills, sandbox)
    RT-->>SCOPE: 会话对象
    SCOPE->>SESS: __aenter__()
    SESS-->>SCOPE: thread_id 就绪
    SESS->>SESS: stream(prompt, timeout, skills)
    SESS-->>EV: delta / tool / item / done 块
    EV-->>SCOPE: 归一化 AgentEvent
    SCOPE->>SESS: __aexit__()
    SCOPE->>RT: close()
```

*图：契约的最小调用序——scope 负责 start/close，会话自己管 `__aenter__`/`__aexit__`，
块流经统一事件入口归一化。生命周期细节见[注册表与任务级作用域](registry-and-scope.md)。*

## 可选成员：getattr 探测 + 降级，不加分支

`contracts.py` 里**只有** `cancel()` 出现在 Protocol 声明中，而它带默认空实现、被 docstring
标为「best-effort，可选实现」；其余可选能力全部不在契约里，由调用方 `getattr` 探测：

| 可选成员 | 探测方式 | 未实现时的降级 |
|---|---|---|
| `cancel(reason=...)` | `AgentSession` 成员；`BackendContract` 用 `getattr` + `callable` 断言其存在 | 业务层可用 `hasattr` 兜底 |
| `stream_events(prompt, ...)` | `iter_session_events()` / `BackendContract._raw_stream()` | 从旧 `stream()` 经 `iter_agent_events()` 归一化 |
| `apply_skills(...)` / `enforce_skill_selection(...)` | 直接调用会话方法（两家都实现，返回同形状 dict） | 能力位 `apply_skills` 声明为不支持 |
| `session_home_exists(session_id)` | `SessionManager._runtime_method()` | **fail-open**，按「home 在」处理，避免第三方因没实现可选方法被误判成 state_missing |
| `export_session(...)` / `import_session(...)` | 同上 | 跳过便携导出/导入，回落新会话 |
| `session(...)` 的基座特有参数 | 各家自行消化 | dsh 对不支持的非 None 参数记 debug 后丢弃 |

`cancel()` 的语义差异**由适配层消化，调用方无需分支**（docstring 明写）：codex 优雅中断当前
turn（`handle.interrupt()`，无进行中 turn 时是安全空操作）；dsh 的 wire 没有 turn 级 cancel，
降级为关闭运行时槽位子进程并标记该槽位不再归还（退出时不重复 release）。这条差异同时记录在
能力声明里（codex `interrupt=True`，dsh `interrupt=False`），详见[能力模型](capabilities.md)。

## 实现一个新基座的最小成员清单

要满足契约、能被 `TaskAgentScope` / `SessionManager` / 统一事件入口消费，最少需要：

1. **运行时**：`async start()`、`async close()`、`session(*, thread_id=None, cwd=None,
   skills=None, sandbox=None, **kwargs) -> AgentSession`。
2. **会话**：`thread_id: str` 属性、`last_record` 属性（缺失指标给 `None`）、
   `__aenter__` / `__aexit__`、`async ask(prompt, *, timeout=None, skills=None)`、
   `async stream(prompt, *, timeout=None, skills=None, yield_items=False)`。
3. **建议实现** `async cancel(reason="user")`——`BackendContract.check_cancel` 默认开启，
   缺失会让契约测试失败。
4. **声明能力**并 `registry.register(HarnessSpec(name, factory, capabilities=...))`：
   未声明的能力保守视为不支持。

接入步骤、能力位写法与示例见[能力模型](capabilities.md)「扩展边界：接入第三方基座」一节。
写完后可继承 `agent_harness.testing.BackendContract` 并实现 `create_backend()` 自验协议行为
（启停、会话是异步上下文管理器、`thread_id` 是 `str`、事件合法、至多一个终态、提前退出后上游
流被显式关闭、usage 可解析、`cancel()` 可调用）；`BackendContract` 本身也是 Stable 导出之一。

```python
# 最小形状（对照 tests/test_contracts.py 里的 FakeRuntime）
class MySession:                      # 满足 AgentSession
    thread_id: str = ""
    last_record = None
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return None
    async def ask(self, prompt, *, timeout=None, skills=None): ...
    async def stream(self, prompt, *, timeout=None, skills=None,
                     yield_items=False): ...
    async def cancel(self, reason="user"): ...

class MyRuntime:                      # 满足 AgentRuntime
    async def start(self): ...
    async def close(self): ...
    def session(self, *, thread_id=None, cwd=None, skills=None,
                sandbox=None, **kwargs): return MySession()
```

## 哪些名字不可改：1.0 兼容性承诺

`README.md` 的「公共 API 稳定性（1.0 起）」表格是**承诺**，`tests/test_public_api.py`
把它变成可执行断言（文件 docstring 写明：「新增 API 不算破坏性变更；删除 / 改签名 / 改语义才算」）。
就契约面而言，判定口径是：

- **`AgentRuntime` / `AgentSession` 标为 Stable**，承诺范围是「Protocol 方法签名与语义」。
  两个名字必须继续存在于 `agent_harness` 顶层且列入 `__all__`
  （`StableExportTests.test_stable_exports_exist` / `test_stable_exports_are_in_dunder_all`
  分别检查这两点），成员名与关键字参数不可删、不可改名、语义不可变。
- **`AgentBackend` 不在 `STABLE_EXPORTS` 元组里**，但它是 `__all__` 成员、被
  `resolve_backend()` / `build_agent()` 的公开签名消费、且枚举值 `codex` / `dsh` 就是
  `GEN_AGENT_BACKEND` 的配置取值（测试 `test_values_match_config_strings` 钉住）。
  因此实际上按「不可改」对待：删成员或改 wire 值等于改配置协议。
- **`HarnessRuntime` / `HarnessSession` 是别名**，不在承诺表里；新增别名不算破坏性变更，
  但既然它们指向同一对象，改动会同时影响两个名字。
- `backends/` / `codex/` 下的 SDK 适配标为 **Internal**，随上游 SDK 升级调整，不保证跨版本稳定。

改动契约面时的自检顺序：先跑 `python -m unittest discover -s tests -t . -v`（`-t .` 不可省，
否则可能 import 到环境里已安装的其它副本），再看是否需要走「新增 + 弃用期」而不是直接替换。