---
type: testing-guide
title: 测试：BackendContract 契约守卫（给新基座写契约测试）
description: agent_harness.testing.BackendContract 的用法与不变量清单：运行时启停、会话异步上下文管理器、事件协议（类型合法/序号递增）、至多一个终态、缺失终态 strict 拒绝、首个终态后停止消费、提前退出显式关闭上游流、usage 可解析、cancel() 可用，以及 raw_stream_timeout 默认 30 秒覆盖的各阶段超时点。
tags: [contract-testing, third-party-backend, terminal-policy, event-protocol, resource-cleanup]
verified:
  - by: openwiki/0.10.0
    at: 2026-12-16T16:17:32.625Z
---

# 测试：BackendContract 契约守卫（给新基座写契约测试）

`agent_harness` 在元数据上支持第三方后端扩展（`HarnessRegistry` / `HarnessSpec`），
但「接入一个自己的 Agent SDK」到底要满足哪些行为，此前只能靠读源码 + 抄内置基座
的测试。行为漂移往往要到线上才暴露——例如终态发两条、事件流没关、usage 解析不
出来。`src/agent_harness/testing.py` 的 `BackendContract` 把这些隐含要求变成可执行
断言：**第三方只需实现 `create_backend()`，继承后跑一遍 unittest 即可自验**，不必
连真实模型，也不需要任何 SDK。

本页展开每条不变量对应的断言场景与超时机制；接入步骤（适配器成员清单、能力保守
声明、注册一行）见 [集成：第三方基座接入](../integrations/third-party-backend.md)。

## 最小用法

```python
from agent_harness.testing import BackendContract

class TestMyBackend(BackendContract):
    backend_name = "my-backend"

    def create_backend(self):
        return MyRuntime()   # 满足 AgentRuntime 协议的新实例

# python -m unittest test_my_backend.py
```

`BackendContract` 继承自 `unittest.IsolatedAsyncioTestCase`，所有用例都是异步用例。
子类**必须**实现 `create_backend()`（未实现时抛 `NotImplementedError`——
`tests/test_testing_contract.py` 对此有专门守卫）。

> ⚠️ 契约子类要在**工厂函数里动态创建**：模块级的 `TestCase` 子类会被 unittest
> 自动收集并直接执行，此时 `create_backend` 未实现 → 全红。自测套件
> `tests/test_testing_contract.py` 就是按这个模式组织的。

## 可覆盖钩子一览

| 钩子 | 类型 / 默认值 | 作用 |
|---|---|---|
| `create_backend()` | 方法，必须实现 | 返回一个**新的**运行时实例（需满足 `AgentRuntime` 协议：`start` / `close` / `session`） |
| `backend_name` | `str`，默认 `"custom"` | 写入事件的 `backend` 字段（归一化旧 `stream()` 时传给 `iter_session_events`），同时用于日志 |
| `prompt` | `str`，默认 `"Reply with exactly one word: pong"` | 契约测试用的提示词。**只要求后端能对它正常完成一轮**——契约只校验协议，不校验模型输出内容 |
| `session_kwargs` | `dict`，默认 `{}` | 传给 `backend.session(**session_kwargs)` 的参数 |
| `raw_stream_timeout` | `float`，默认 `30.0`（秒） | 各阶段调用与事件流读取的超时，见下文「超时覆盖点」 |
| `check_ask` | `bool`，默认 `False` | 是否额外校验 `AgentSession.ask()`（会多一次真实调用，默认关闭） |
| `check_cancel` | `bool`，默认 `True` | 是否校验 `cancel()` 存在且可调用；置 `False` 时 `test_cancel_is_available` 直接 skip |

## 事件流口径：`_raw_stream` 的双通道

契约断言统一经 `_raw_stream(chat)` 取数：

1. 会话对象上有可调用的 `stream_events()` → 直接用它（第三方原生事件通道）；
2. 否则回落到 `iter_session_events(chat, prompt, backend=backend_name)`——后者
   在会话只有旧式 `stream()`（`StreamChunkSpec` 口径，`yield_items=True`）时自动
   经 `iter_agent_events` 归一化成 `AgentEvent`。

也就是说，**只实现了最小 `StreamChunkSpec` 口径的第三方适配器也能跑契约测试**，
不需要实现 `stream_events()`。

## 不变量与断言场景

每条不变量对应一个（或一组）测试用例；括号内是 `tests/test_testing_contract.py`
里用于验证「契约真能抓出违规」的假后端。

- **运行时正常启停** → `test_runtime_starts_and_closes`：`start()` 后 `close()`
  不超时不抛。
- **会话是异步上下文管理器** → `test_session_is_async_context_manager`：
  `__aenter__()` / `__aexit__()` 成对可用；若 `__aenter__` 返回非 `None`，后续按
  返回值消费（兼容代理式会话）。同时断言 `thread_id` 是 `str`（可为空串）。
- **事件协议合法** → `test_events_follow_protocol`：每条事件必须是 `AgentEvent`
  实例、`type` 必须是 `EventType` 枚举成员、`data` 必须是 dict、`sequence` 是
  `int` 且（为正时）严格递增；事件流不能为空。
  *违规假后端：`_RegressedSequenceSession`（序号 5 → 2 倒退）。*
- **至多一个终态事件** → `test_at_most_one_terminal_event`：直读原始流，
  `TERMINAL_EVENT_TYPES`（`turn.completed` / `turn.failed` / `turn.cancelled`，
  定义在 `src/agent_harness/terminal.py`）里的类型累计不得超过 1 条——多终态会
  让「首个终态生效」之外的语义产生歧义。
  *违规假后端：`_MultiTerminalSession`（先 `turn.completed` 再 `turn.failed`）。*
- **缺失终态被 strict 拒绝** → `test_strict_contract_rejects_missing_terminal`：
  经 `iter_session_events(..., strict=True)` 消费，流正常结束则**必须**见过终态
  事件；若中途抛异常，只允许是 `HarnessError` 子类（类名以 `Harness` 开头），
  不允许静默无终态。（strict 实现见 `src/agent_harness/events.py`：缺终态补发
  `turn.failed` 并抛 `HarnessIncompleteTurnError`。）
- **首个终态后停止消费** → `test_terminal_policy_stops_at_first_terminal`：经
  `TerminalStream(stream, drain_timeout=1.0)` 消费，只应见到首个终态及其之前的
  事件，且终态必须是**最后一条**（其后不得再有事件交付）。这是
  `TerminalPolicy.accept()` 的语义：首个终态定案，之后的事件一律拒收。
- **提前退出显式关闭上游流** → `test_early_exit_closes_upstream`：`break` 退出
  `TerminalStream` 的迭代后，断言上游异步生成器的 `ag_frame` 为 `None`——即已被
  `aclose()` 显式关闭，清理时机**不依赖 GC**。
  （`TerminalStream.__aexit__` 对主动提前退出只关闭、不抛「缺失终态」：放弃本轮
  是消费方的选择，不算契约违反。）
- **usage 可解析** → `test_usage_is_parseable`：`turn.completed` 事件
  `data["usage"]` 经 `normalize_usage()` 解析后必须是扁平整数 dict，字段名全为
  `str`、值为 `> 0` 的 `int`；若原始 usage dict 里出现了已知 token 字段
  （`input_tokens` / `output_tokens` / `total_tokens` / `cached_input_tokens` /
  `model_context_window`）却解析不出任何字段，判失败（字段名或类型不对）。
  本轮未产出 usage 时 skip（部分基座不提供）。
  *违规假后端：`_BadUsageSession`（`total_tokens` 是字符串）。*
- **工具事件结构合法** → `test_tool_events_are_well_formed`：`tool.completed` /
  `tool.failed` 事件的 `data` 必须是 dict；`tool.failed` 的 `data["ok"]` 必须是
  `False`。无工具事件时自动 skip。
- **cancel() 可用** → `test_cancel_is_available`（受 `check_cancel` 控制）：
  `AgentSession` 必须有可调用的 `cancel(reason=...)`，且调用不抛。契约只校验
  「存在且可调用」——**取消后的续用语义各基座不同**（codex 优雅中断 turn，dsh
  无 wire cancel 降级为关闭运行时），不在此校验。
  *违规假后端：`_NoCancelSession`（`cancel = None`）。*
- **ask() 可用** → `test_ask_returns_result`（默认关闭，受 `check_ask` 控制）：
  `ask(prompt)` 必须可调用且返回非 `None`。

### 一次合规会话的断言流水线

```mermaid
flowchart TD
    A["create_backend()"] --> B["backend.start()（受 raw_stream_timeout 约束）"]
    B --> C["backend.session(**session_kwargs)"]
    C --> D["chat.__aenter__()"]
    D --> E["_raw_stream(chat)：优先 stream_events，否则 iter_session_events 归一化"]
    E --> F{"按用例消费"}
    F --> G["协议断言：AgentEvent / EventType / sequence 递增"]
    F --> H["原始流直读：终态计数 ≤ 1"]
    F --> I["TerminalStream：首个终态定案后停读"]
    G --> J["addAsyncCleanup：__aexit__ 与 backend.close()"]
    H --> J
    I --> J
```

图注：`_open_session` 夹具建立会话后，各用例经 `_raw_stream` 取数断言，
收尾由 `addAsyncCleanup` 注册的 `__aexit__` / `close()` 兜底（同样受超时约束）。

## 超时覆盖点：`raw_stream_timeout`

契约的每个「外部等待」都被 `_with_raw_timeout(coro, what)` 包住：内部用
`asyncio.timeout(self.raw_stream_timeout)`，超时即 `self.fail("{what}超过 Ns 未结束")`。
默认 30 秒。覆盖的阶段有：

1. `backend.start()`（"启动基座"）
2. `backend.session(...)` 返回后的 `chat.__aenter__()`（"进入会话"）
3. 清理路径 `chat.__aexit__()`（"退出会话"）与 `backend.close()`（"关闭基座"）
4. 所有用例内的整段事件流读取（含 `TerminalStream` 的 drain）与
   `cancel()` / `ask()` 调用

意义在于**快速失败而不是挂死**：终态后阻塞的后端（例如发完
`turn.completed` 就 `await asyncio.sleep(3600)`）会让契约测试在超时点报错，
而不是让 CI 永远等下去。自测里 `_BlockingAfterTerminalSession` 配
`raw_stream_timeout=0.3` 验证整套契约测试耗时 < 10s；`test_no_first_event_respects_timeout_in_all_policy_tests`
则验证「迟迟不发第一条事件」的静默后端在四个策略类用例里同样以「超时未结束」
被抓出。

## 与 `TerminalPolicy` / `TerminalStream` 的关系

契约测试复用了运行时的**唯一终态真相源**（`src/agent_harness/terminal.py`），
因此断言的行为与线上消费路径一致，而不是另立一套规则：

- `TERMINAL_EVENT_TYPES` 定义了三种终态（`turn.completed` / `turn.failed` /
  `turn.cancelled`）；
- `TerminalPolicy.accept()`：首个终态定案，之后的事件一律拒收——对应
  「首个终态后停止消费」用例；
- `TerminalStream` 是即用封装：`__anext__` 在终态定案后直接
  `StopAsyncIteration`；`__aexit__` 区分三种退出——消费方抛异常/生成器被关闭时
  只显式关闭不覆盖原异常；**主动**提前退出（上游未耗尽）只关闭不抛缺失终态；
  正常读完则 `resolve()` 走 drain + 一致性异常 + 显式关闭（`aclose()`，默认
  `close_timeout=5s`）。契约用例用 `drain_timeout=1.0` 压缩收尾时间。

## 回链：接入步骤

给新基座写契约测试是接入流程的**验证环节**。完整接入步骤——`AgentRuntime` /
`AgentSession` 成员清单、`HarnessCapabilities` 保守声明（没声明 = 不支持）、
`registry.register()` 一行注册——见
[集成：第三方基座接入](../integrations/third-party-backend.md)；示例骨架
`EchoRuntime` / `EchoSession` 见仓库 `examples/custom_backend.py`。事件协议字段的
详细口径见[统一事件协议](../concepts/event-protocol.md)页。