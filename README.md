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
