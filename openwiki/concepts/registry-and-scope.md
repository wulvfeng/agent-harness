---
type: concept
title: 注册表与生命周期：HarnessRegistry、TaskAgentScope、build_agent
description: agent-harness 核心层的「基座从哪里来、何时构建、何时关闭」——HarnessSpec/HarnessRegistry 的名字归一、重复注册保护与能力保守默认，TaskAgentScope 按基座分锁缓存、配置指纹重建与 CLOSE_TIMEOUT=30 的关闭兜底，以及 build_agent / resolve_backend 的配置优先级与第三方基座接入流程。
tags: [registry, lifecycle, task-agent-scope, build-agent, lazy-import, third-party-backend]
---

# 注册表与生命周期：HarnessRegistry、TaskAgentScope、build_agent

本页讲**机制与生命周期**：`src/agent_harness/registry.py` 怎么登记一个基座、
`src/agent_harness/scope.py` 怎么在一个任务内持有/关闭它的实例、第三方基座走哪条路接进来。
分层定位（这两块在包里的位置、依赖方向）见[架构总览](../architecture/overview.md)，
接口成员清单见[核心契约](contracts.md)，`config` 里各键的语义与指纹字段集见
[配置体系](configuration.md) 与[配置指纹与基座默认值](configuration-and-fingerprints.md)。

## 一、HarnessSpec 与 HarnessRegistry：登记规则

`HarnessSpec` 是一个 `@dataclass(frozen=True)`，只装三样东西：`name`、`factory`、
可选的 `capabilities`（[src/agent_harness/registry.py](../../src/agent_harness/registry.py)）。
`factory` 的约定是关键字调用 `factory(config=..., logger=...)`，并且**返回未启动的实例**
——启动统一由 `TaskAgentScope` 负责，两家内置适配器的 docstring 都写明这点
（`build_codex_agent` / `build_dsh_agent` 的「只构造不启动」），以保证「启动路径只有一处实现」。

`HarnessSpec.build()` 有个刻意的小分支：**没有额外 kwargs 时只传 `config` 与 `logger`**，
有 kwargs 时才一并透传（如 `user_input_handler=`）。这是为了让工厂保持最小签名兼容——
第三方工厂只要写 `def f(*, config=None, logger=None, **kwargs)` 就能被默认路径调用。

`HarnessRegistry` 本身只是一个 `dict[str, HarnessSpec]`，四条规则：

| 方法 | 行为 |
|---|---|
| `register(spec, *, replace=False)` | 键 = `spec.name.strip().lower()`；**同名已存在且未 `replace=True` → 抛 `ValueError`** |
| `get(name)` | 同样做 `strip().lower()` 归一；未注册时抛 `ValueError`，消息里**列出已注册的名字**便于排查 |
| `names()` | 排序后的键元组（默认注册表为 `("codex", "dsh")`） |
| `capabilities(name)` | 声明了就返回声明；**未声明返回 `HarnessCapabilities()` 保守默认**（全 False、无沙盒档位），绝不返回 `None` |

重复注册保护是安全边界而不是洁癖：第三方包若能在 `import` 时悄悄覆盖 `codex`，
内置基座的行为会被无声替换；确需覆盖必须显式 `replace=True`（README「注册表」一节同口径）。
`capabilities()` 的保守默认同样是安全降级路径：未声明 = 什么都不支持，
调用方（如 `SessionManager._capabilities`）据此走新会话/降级分支，而不会在 `.supports(...)` 上炸 `AttributeError`。

`tests/test_registry.py` 把这些口径钉死：`test_name_is_normalized`（`"  My-Agent  "` → `my-agent`，
且能用 `"MY-AGENT"` 取回）、`test_duplicate_raises`、`test_replace_allows_override`、
`test_unknown_name_raises_with_list`、`test_undeclared_capabilities_returns_defaults`、
`test_build_forwards_config_and_kwargs`。

## 二、默认注册表与惰性 SDK import

`create_default_registry()` 每次**新建一个** `HarnessRegistry` 实例并注册内置两家。
关键点在工厂闭包：`_codex` / `_dsh` 内部才 `from .backends.codex import build_codex_agent` /
`from .backends.dsh import build_dsh_agent`（[src/agent_harness/registry.py](../../src/agent_harness/registry.py)
的 `create_default_registry`）。因此：

- **注册动作本身零 SDK 依赖**：装 codex 的部署不会因为 dsh 被注册而拖进 deepseek 依赖链；
- 真正构造某家基座时才 import 对应适配器，`build_codex_agent` / `build_dsh_agent` 内部再 import 各自 SDK。

`tests/test_lazy_import.py` 用**子进程**跑断言（避免同进程其它测试已 import 过 SDK 造成误判，
并显式清掉 `DJANGO_SETTINGS_MODULE`），三条断言仍然成立：
`test_import_does_not_pull_sdks`（`openai_codex` / `deepseek_harness` 不在 `sys.modules`）、
`test_import_does_not_require_django`（`django` 也不在）、
`test_registry_works_without_sdks`（**未装 SDK 也能** `create_default_registry()`、
`reg.names() == ("codex", "dsh")`、查 `capabilities("codex")` 并调 `resolve_backend()`）。
`TestPackageIdentity.test_imported_package_comes_from_this_project` 再补一道防线：
断言 `agent_harness.__file__` 落在本仓库 `src/` 下，防止测试静默跑在环境里另一份 editable 副本上。

两家在默认注册表里附带的**能力声明**（Phase 5，只声明不改默认行为）摘要如下，
字段含义见[能力模型](capability-model.md)，逐项差异见[integrations/codex-backend.md](../integrations/codex-backend.md)
与 [integrations/dsh-backend.md](../integrations/dsh-backend.md)：

| 声明项 | codex | dsh |
|---|---|---|
| `sandbox_levels` | 三档全支持 | 三档全支持 |
| `sandbox_scope` | `per_turn` | `per_session`（`DSH_PERMISSION_MODE` 进程级，换档换进程） |
| `interrupt` / `steer` | True / True | False / False（wire 未暴露 cancel） |
| `stream_items` / `structured_output` | True / True | False / False |
| `event_stream` | True | True |
| `skills_at_session_start` | False（会话内逐轮 apply） | True（进程级启动参数） |
| `resume` / `resume_scope` | True / `thread` | True / `session` |
| `resume_requires` | `("session_id", "model")` | `("session_id", "cwd", "model", "skills", "sandbox")` |
| `portable_export` | True | True |

`model` 进 codex 的 `resume_requires` 是有意的坑位修补：codex resume 不透传 model（沿用旧线程设置），
不比对就会让「换模型」静默失效。`tests/test_registry.py::test_builtin_capabilities_declared`
与 `test_both_declare_three_sandbox_levels` 断言了上表关键字段。

## 三、resolve_backend 与 _resolve_target：基座名怎么定

`resolve_backend(settings_obj=None)` 决定**默认**基座，优先级逐级回落
（[src/agent_harness/scope.py](../../src/agent_harness/scope.py)）：

1. 显式注入的 `settings_obj`（平台可选调用方式）；
2. Django `settings.GEN_AGENT_BACKEND`——**这一步不可省**：平台的该值虽然是 `env_str`
   从环境变量读的，但 `override_settings(GEN_AGENT_BACKEND=...)`（测试）与 settings 里硬编码
   两种场景都只改 settings、不改环境变量，少了这步会静默失效；
3. 环境变量 `GEN_AGENT_BACKEND`（无 Django 的独立使用）；
4. 默认 `codex`——由 `AgentBackend.parse()` 对空值回落（兼容老部署 `.env` 没这个变量）。

第 2 步的 `getattr` 包在 `try/except Exception` 里：未配置 Django 时 `LazySettings` 会抛
`ImproperlyConfigured`，与 `ImportError` 一样回落到环境变量分支，所以本函数在纯独立环境下也可用。

`_resolve_target(backend)` 把任意入参归一成**注册表键（字符串）**，这是第三方基座能走标准入口的关键：

- `None` → `resolve_backend().value`（按配置默认）；
- `AgentBackend` 枚举 → `.value`；
- 其它字符串 → `strip().lower()` 后先试 `AgentBackend(text)` 枚举校验，**失败则原样返回该文本**，
  交给注册表 `get()` 去查——内置两家保留「拼错就报错」的严格性，第三方名字不被枚举卡死。

模块里另有一个 `_as_backend()`：只用于内置两家的严格解析，docstring 明确警告内部路径不要用它。

## 四、build_agent：构造，不启动

```python
agent = build_agent("codex", config=cfg)              # 未启动，需自己 await agent.start()
agent = build_agent("my-agent", registry=reg, config=cfg, user_input_handler=h)
```

`build_agent(backend, *, config=None, logger=None, registry=None, **kwargs)` 只有三件事：
`_resolve_target()` 归一名字 → `registry or create_default_registry()` 选注册表 → `reg.build(...)`
（[src/agent_harness/scope.py](../../src/agent_harness/scope.py)）。返回的实例**未启动**，
启动、加锁、超时与失败回滚是调用方的责任（`TaskAgentScope.get()` 就是那个唯一实现）。
`**kwargs` 原样透传给工厂，因此 `user_input_handler=` 这类可选回调只在构建期给一次。

注意 `registry=None` 时用的是 `create_default_registry()`——**只有内置两家**。
含第三方基座的调用必须显式传 `registry`，否则注册表 `get()` 会以 `ValueError: 未知基座` 失败
（消息里列出已注册名字）。`tests/test_scope.py` 的 `TestBuildAgent` 覆盖了四条：
自定义注册表覆盖内置名、第三方名透传（`"my-agent"`）、未知名抛错、`config` 与 kwargs 转发。

## 五、TaskAgentScope：任务级基座池

`TaskAgentScope` 是「一个生成任务期间的 agent 池」，推荐用 `async with`（`__aexit__` 调 `close()`），
也可手动 `try/finally` 管理。构造参数 `logger` 与 `registry` 都可注入（`registry=None` = 内置两家）。
内部状态三张表：

- `_agents: dict[str, Any]` —— 按注册表键缓存的**已启动**实例；
- `_locks: dict[str, asyncio.Lock]` —— **每基座一把锁**，codex 与 dsh 可并行启动、互不等待；
- `_config_fps: dict[str, str]` —— 每个基座构建时的配置指纹（0.4.0 引入）。

```mermaid
flowchart TD
    A["get(backend, config=...)"] --> B["_resolve_target 归一为注册表键"]
    B --> C{"该键有 Lock 吗"}
    C -->|无| D["新建 asyncio.Lock 并记入 _locks"]
    C -->|有| E
    D --> E["async with lock"]
    E --> F{"_agents 里有实例吗"}
    F -->|有| G{"两次 config 指纹都非空且不同"}
    G -->|否| H["直接返回缓存实例"]
    G -->|是| I["出表并从缓存弹出，带 30s 超时关旧实例"]
    I --> J["关闭超时或失败：只记日志，继续重建"]
    J --> K
    F -->|无| K["build_agent 构造未启动实例"]
    K --> L["await instance.start()"]
    L --> M["写入 _agents，指纹非空则记入 _config_fps"]
    M --> N["返回已启动实例"]
    H --> N
```

*图：`TaskAgentScope.get()` 的控制流——按基座分锁、命中缓存、指纹变更重建、首次构建后启动。*

几个不变量与边界：

- **一任务一基座一实例**：同一基座只会有一个实例（一个任务 = 一个用户 = 每基座一个激活 key）。
  因此 `config` 里的 `model` 只是**构建默认**，实际模型按会话传入
  （codex 线程级生效；dsh 由适配层按 `(cwd, model)` 分槽拉子进程）。
- **并发安全**：锁的创建与赋值之间没有 `await`，单线程事件循环里天然原子；
  同一基座的并发首次调用不会各起一个子进程
  （`test_concurrent_get_starts_once` 用 5 个并发 `get` 断言只有一个实例、只 `start` 一次）。
- **配置变更才重建，且口径保守**：只有**两边指纹都非空且不同**才重建
  （`if not (fp and old_fp and fp != old_fp): return current`）。`config=None` 或首次无配置的
  调用**沿用已有实例**，不会把已建好的基座顶掉。重建时先出表、再带 `CLOSE_TIMEOUT` 关旧实例，
  关闭超时只告警「子进程可能残留」、关闭失败只记日志，**都不阻断重建**。
  指纹算法与字段集见[配置指纹与基座默认值](configuration-and-fingerprints.md)；
  池级（`RuntimePool` 的 `config_fp`）与本级的口径一致，分工见[池化调度](../workflows/pool-scheduling.md)。
- **关闭是收尾路径，绝不向上抛**：`close()` 幂等（先 `pop` 再关，二次调用无对象可关），
  逐个实例带 `CLOSE_TIMEOUT = 30.0` 超时关闭，`TimeoutError` 只告警、其它异常只记日志，
  最后清空 `_locks` 与 `_config_fps`。理由写在 docstring 里：收尾抛异常会让「优雅退出」变成
  「带错误退出」，而调用方此时已无事可做。`tests/test_scope.py` 的
  `test_close_closes_pool` / `test_close_is_idempotent` / `test_close_swallows_agent_errors`
  分别断言了这三条。

注意 `get()` 里的 `logger.info(...)` 直接用了模块级 `logger`（`scope.py` 顶部 `logging.getLogger(__name__)`），
而不是构造函数注入的 `self._logger`——后者只透传给基座工厂。

## 六、谁在持有 TaskAgentScope

- `SessionManager.__init__(scope=None)` 未注入时自建 `TaskAgentScope(registry=registry)`，
  并用 `_owns_scope` 记住所有权：只有自建的 scope 才会在 `close_all()` 里被关
  （[src/agent_harness/session.py](../../src/agent_harness/session.py)）。
  `resume` 路径通过 `self._scope.get(backend, config=config)` 取运行时。
- `StepRunner.run()` 面向持有 scope 的调用方（Django 工作流），`scope is None` 时直接
  `RuntimeError("StepRunner.run 需要 scope（TaskAgentScope）")`；
  `run_chat()` 面向已建好会话的调用方（容器执行器）。
- `RuntimePool` 把池化粒度下沉到 `(owner, session key)`，每个槽位一个 `SessionManager`
  （→ 独立 `TaskAgentScope` → 独立基座进程），从而隔离进程级共享状态、让不同会话真正并行
  （[src/agent_harness/pool.py](../../src/agent_harness/pool.py) 模块说明）。

```mermaid
sequenceDiagram
    participant W as 工作流 / 池
    participant SM as SessionManager
    participant SC as TaskAgentScope
    participant RG as HarnessRegistry
    participant AD as 适配器与 SDK

    W->>SM: resume(key, backend, config)
    SM->>SC: get(backend, config=cfg)
    SC->>RG: build(key, config, logger_)
    RG->>AD: 工厂闭包内惰性 import 并构造（未启动）
    AD-->>SC: 实例
    SC->>AD: await instance.start()
    SC-->>SM: 已启动实例
    W->>SC: async with 退出 / close_all()
    SC->>AD: close()，每个实例带 30s 超时
    Note over SC: 超时或失败只记日志，不向上抛
```

*图：从工作流取运行时到收尾关闭的调用顺序——注册表只负责构造，启动与关闭都由 scope 收口。*

## 七、第三方基座接入流程

1. 写适配器：实现 `AgentRuntime` 契约的 `start()` / `close()` / `session(...)`
   （成员清单见[核心契约](contracts.md)），提供一个签名兼容的工厂
   `def factory(*, config=None, logger=None, **kwargs)`，**返回未启动实例**。
2. 注册：`reg.register(HarnessSpec("my-agent", factory, capabilities=HarnessCapabilities(...)))`
   一行即可，不改注册表工厂、不改业务代码。不声明 `capabilities` 也可以，
   但会拿到「全 False」的保守默认（不支持中断/恢复/结构化输出等）。
3. 使用：`build_agent("my-agent", registry=reg, config=cfg)` 或
   `TaskAgentScope(registry=reg).get("my-agent", config=cfg)`。**名字解析已支持第三方**，
   未知名会交给注册表；但 `resolve_backend()` 仍只认内置枚举（它返回 `AgentBackend`），
   所以第三方基座不能靠 `GEN_AGENT_BACKEND` 环境变量当默认，需显式传名。
4. 自验：`agent_harness.testing.BackendContract`（`src/agent_harness/testing.py`）把
   事件协议、终态唯一、资源关闭、usage 可解析、`cancel()` 存在等隐含要求变成可执行断言——
   子类实现 `create_backend()` 后跑一遍 unittest 即可，不必先抄内置基座的测试。

改动本层的安全提醒：`build_agent` / `TaskAgentScope` / `resolve_backend` / `HarnessRegistry` /
`HarnessSpec` / `create_default_registry` / `CLOSE_TIMEOUT` 都在包顶层 `__all__` 中导出，
1.0 起公共 API 纳入兼容性承诺（见[架构总览](../architecture/overview.md)）；
注册表键的归一规则（`strip().lower()`）、重复注册的 `ValueError`、
`close()` 不抛异常、指纹「双方非空且不同才重建」都是已被测试与文档化的语义，不是实现细节。