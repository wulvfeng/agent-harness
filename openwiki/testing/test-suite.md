---
type: testing-guide
title: 测试体系：分层测试地图与契约自验
description: tests/ 的分层路由地图——改动哪个模块该跑哪些测试、test_fault_matrix.py 的四组故障回归、test_public_api.py 的 1.0 API 稳定性守卫，以及用 BackendContract 自验第三方基座的流程与运行方式。
tags: [testing, unittest, backend-contract, fault-matrix, public-api, regression]
sources:
  - id: openwiki-source-05ccef8d4cf1698187f20464
    resource: repo://pyproject.toml
  - id: openwiki-source-23775c3de52f3ab95a13cb8b
    resource: repo://README.md
  - id: openwiki-source-578cccd7b0c7b66dd1c2a3c3
    resource: repo://src/agent_harness/testing.py
  - id: openwiki-source-6e74af83798eaa995f0676d2
    resource: repo://tests/__init__.py
  - id: openwiki-source-631fedd033aa8e75060835bd
    resource: repo://tests/test_conversation.py
  - id: openwiki-source-8ae01425a4ed7de397d0fabf
    resource: repo://tests/test_events.py
  - id: openwiki-source-844b0c61648534bfab5dfe60
    resource: repo://tests/test_fault_matrix.py
  - id: openwiki-source-0786a713333709c8a98e0cf0
    resource: repo://tests/test_handoff.py
  - id: openwiki-source-fedd8e7044407c7c5053e7d3
    resource: repo://tests/test_journal.py
  - id: openwiki-source-f65ca95c20c9a2ee4b472617
    resource: repo://tests/test_lazy_import.py
  - id: openwiki-source-04bd42d13652df0726ce38dc
    resource: repo://tests/test_pool.py
  - id: openwiki-source-e57c0cc30106f6c130e549d1
    resource: repo://tests/test_public_api.py
  - id: openwiki-source-7c0a71fb8199967e13f16f71
    resource: repo://tests/test_session_home.py
  - id: openwiki-source-ca6e3dc6cbe3cb4ae1e553aa
    resource: repo://tests/test_session_state.py
  - id: openwiki-source-859e92497f5aca89da9cc850
    resource: repo://tests/test_session_store.py
  - id: openwiki-source-e510e56888bda49e28e3d969
    resource: repo://tests/test_steps.py
  - id: openwiki-source-8f460e1eedbebdd045e3801b
    resource: repo://tests/test_terminal.py
  - id: openwiki-source-b4f3e9b16b0500a539ce6e06
    resource: repo://tests/test_testing_contract.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
---

# 测试体系：分层测试地图与契约自验

本仓库的测试全部基于标准库 `unittest`，**零第三方测试框架**：`pyproject.toml`
没有 `[tool.pytest.ini_options]`、也没有 pytest/tox 依赖或配置文件，`tests/` 下的
测试模块用 `unittest.TestCase` / `unittest.IsolatedAsyncioTestCase` 编写并以
`if __name__ == "__main__": unittest.main()` 收尾。因此运行测试的权威方式是
`python -m unittest`（见文末「如何运行」）。

整套测试的设计目标是：**不依赖任何真实 SDK、不产生 Token 成本**即可在干净环境
跑通全量——这本身就是「核心层零依赖」承诺的回归验证（见
[test_lazy_import.py](../../../tests/test_lazy_import.py)，它用子进程验证
`import agent_harness` 不会拉入 openai_codex / deepseek_harness / django）。

测试分四层，各自回答不同的问题：

| 层 | 回答的问题 | 代表文件 |
|---|---|---|
| 模块单元测试 | 「这个模块的逻辑对不对」 | `test_conversation.py`、`test_pool.py`、`test_events.py` … |
| 故障矩阵 | 「已修过的坑会不会被改回来」 | `test_fault_matrix.py` |
| API 稳定性守卫 | 「1.0 兼容性承诺有没有被破坏」 | `test_public_api.py` |
| 契约自验 | 「第三方接入的基座合规吗」 | `agent_harness/testing.py` + `test_testing_contract.py` |

## 一、改动 A 模块该跑哪些测试（路由表）

`tests/` 的单元测试文件与源码模块大致一一对应；编排层与概念层的划分如下。
下表第一列是「你改了什么」，最后一列是「至少要跑什么」。

### 编排层（编排与执行逻辑）

| 改动的源码模块 | 对应测试文件 | 覆盖要点 |
|---|---|---|
| `conversation.py`（ConversationRunner） | [test_conversation.py](../../../tests/test_conversation.py) | 结构化提示词、上下文交接、终态与指标 |
| `pool.py`（RuntimePool） | [test_pool.py](../../../tests/test_pool.py) | 多会话并发池语义、断流重建、重建期间取消不遗留 busy 槽位 |
| `journal.py`（TurnJournal） | [test_journal.py](../../../tests/test_journal.py) | 有界留存、owner 校验、after_seq 回放、字段不可 deepcopy 也不打断主流程 |
| `steps.py`（StepRunner） | [test_steps.py](../../../tests/test_steps.py) | 单轮执行结果归集、TaskContext 注入、错误传播、done 之后事件不污染 outcome |
| `terminal.py`（TerminalPolicy / TerminalStream） | [test_terminal.py](../../../tests/test_terminal.py) | 首个终态生效、一致异常、缺失终态、显式关闭 |
| `session.py` + 后端编排（SessionManager） | [test_session_manager.py](../../../tests/test_session_manager.py) | 新会话/恢复/指纹不符/能力缺失等 plan P0 分支（fake runtime） |
| 跨模块契约（终态、模型切换、上下文保留） | [test_contract.py](../../../tests/test_contract.py) | FakeBackend/FakeRuntime 固化跨基座行为，不调真实 SDK |
| 兼容性矩阵（原生 `stream_events` / 旧 `stream` 归一化 × 终态状态） | [test_matrix.py](../../../tests/test_matrix.py) | 新旧流接口归一化后的终态行为 |
| 历史能力回归（0.4.0：`iter_session_events`、技能收敛、配置指纹、错误分类） | [test_v040.py](../../../tests/test_v040.py) | 新增能力的历史回归 |

### 概念层（协议与状态模型）

| 改动的源码模块 | 对应测试文件 | 覆盖要点 |
|---|---|---|
| `events.py`（AgentEvent / EventType / 归一化） | [test_events.py](../../../tests/test_events.py) | 黄金样本 + codex/dsh 形状坑 + 异常/取消语义（dict/SimpleNamespace 模拟，零 SDK） |
| `handoff.py` + `session_state.py`（上下文交接） | [test_handoff.py](../../../tests/test_handoff.py) | `SessionState.context` / `resume_detailed` / `append_turn` |
| `session_store.py`（三档存储） | [test_session_store.py](../../../tests/test_session_store.py) | 文件系统档用临时目录；文件名必须是 hash、不含明文 key |
| `session_state.py`（状态数据结构） | [test_session_state.py](../../../tests/test_session_state.py) | 会话状态数据结构单测（零 SDK / 零 Django 依赖） |
| `session_home.py`（home 打包/检测） | [test_session_home.py](../../../tests/test_session_home.py) | home 打包/检测（zip slip 防线 + 内容扫描回落） |
| `registry.py` / `contracts.py` / `capabilities.py` | [test_registry.py](../../../tests/test_registry.py)、[test_contracts.py](../../../tests/test_contracts.py)、[test_capabilities.py](../../../tests/test_capabilities.py) | 第三方注册、契约面、能力模型（未声明能力必须给保守默认值） |
| `scope.py` | [test_scope.py](../../../tests/test_scope.py) | scope.get 编排 |
| `user_input.py`（提问/权限申请） | [test_user_input.py](../../../tests/test_user_input.py) | 用户输入桥（体量最大的单测之一） |
| 惰性导入 / 零依赖 | [test_lazy_import.py](../../../tests/test_lazy_import.py) | 子进程验证 import 不拉 SDK、不需要 Django |

两条实用经验：

1. **改了概念层（events/terminal/错误类型），编排层的对应测试大概率也会红**
   ——因为编排层测试全部消费同一套 `AgentEvent` 协议与终态语义。先跑概念层
   单测确认协议没漂，再跑编排层。
2. **改了 `pool.py` 或 `conversation.py` 的并发/取消路径**，除了各自单测，
   必须跑 `test_fault_matrix.py` 的对应分组（见下节）——那里集中固化了
   「取消/断流/并发/切换基座」这些最容易回归的行为。

## 二、故障矩阵：test_fault_matrix.py 的四组回归

[test_fault_matrix.py](../../../tests/test_fault_matrix.py)（0.8.2 / 0.8.3）
与模块单测互补：它不按模块组织，而是按**评审列出的故障场景**集中回归，确保后续
改动不会把已知修好的坑重新弄坏。四组对应四个测试类：

1. **运行时**（`RuntimeFaultMatrixTests`）：异常退出后恢复、空闲回收与新请求
   竞争、池饱和时容量等待超时、重建（换 config 指纹）过程取消不泄漏槽位。
2. **聊天通信**（`ChatCommunicationFaultTests`）：原生流中途抛错补终态、连续
   取消幂等、完成后再取消无效、提前关闭、drain 上限内事件立即可读、
   `close_timeout` 下保留已完成回复 / 淘汰租约、重复 turn_id 拒绝、
   迟到事件不降级终态等三十余个用例。
3. **数据一致性**（`DataConsistencyFaultTests`）：两个增量读者拿到互不重叠且
   连续的序号段、journal 截断后对过期游标要求重置。
4. **工作流**（`WorkflowFaultMatrixTests`）：步骤中途取消关闭上游流、超时参数
   透传到底层 `stream_events`、中途切换基座使用新 agent/model、原生失败后用
   新线程/新会话重试、无产物成功也报告为 completed。

这些测试全部用脚本化的假会话（`_FlakyChat` / `_SlowCloseManager` 等）模拟
崩溃、阻塞与慢关闭，不触碰真实运行时。

## 三、公共 API 稳定性守卫：test_public_api.py

[test_public_api.py](../../../tests/test_public_api.py)（1.0.0）把 README 的
「公共 API 稳定性（1.0 起）」表格变成可执行断言。破坏其中任何一条都会让本测试
变红；**新增 API 不算破坏性变更，删除 / 改签名 / 改语义才算**。守卫范围：

- `STABLE_EXPORTS`：README 稳定性表标为 Stable 的顶层导出必须存在且列入
  `__all__`（`AgentRuntime`、`ConversationRunner`、`TerminalPolicy` 等 15 项）。
- `ERROR_KINDS`：八个异常类的继承层级与 `kind` 取值不得漂移；
  `classify_error()` 返回值不得超出 `CLASSIFY_VALUES` 承诺集合；
  `HarnessError` 必须仍是 `RuntimeError` 子类（历史兼容点）。
- 事件协议：`to_wire()` / `from_wire()` 往返无损；九个事件类型的 wire 值
  （如 `turn.completed`）钉死；`EVENT_PROTOCOL_VERSION == 1`。
- 终态语义：`ExecutionPhase` 与 `TERMINAL_EVENT_TYPES` 枚举值稳定；
  `TerminalPolicy` 首个终态生效；failed 终态永不解析为成功。
- `TurnJournal` 回放字段：承诺字段（`JOURNAL_FIELDS`）齐全，且除已文档化的
  内部字段 `owner` / `key` 外不得出现新字段；满快照不得要求 reset。
- `ConversationRunner.stream()` 签名参数与公共方法集合、`StepRunner` 公共方法、
  `StepOutcome` 字段。

所以：**改动任何标为 Stable 的 API（签名、枚举值、异常 kind、回放字段）时，
这个文件必须同步更新，否则它就是你有意破坏兼容性的报警灯。**

## 四、第三方基座自验：BackendContract 契约流程

`agent_harness/testing.py` 提供 `BackendContract`（0.9.1 起，公共 API 承诺
Stable，用例集合只增不减）。元数据上第三方可以经 `HarnessRegistry` /
`HarnessSpec` 接入自己的 Agent SDK，但「接入要满足哪些行为」此前只能靠读源码
+ 抄内置基座的测试；行为漂移（终态发两条、事件流没关、usage 解析不出来）往往
要到线上才暴露。`BackendContract` 把这些隐含要求变成可执行断言：第三方只需
实现 `create_backend()`，继承后跑一遍 unittest 即可自验。

用法（与模块头文档一致）：

```python
from agent_harness.testing import BackendContract

class TestMyBackend(BackendContract):
    backend_name = "my-backend"

    def create_backend(self):
        return MyRuntime()

# python -m unittest test_my_backend.py
```

可覆盖的类属性：`prompt`（要求后端能正常完成一轮，契约只校验协议不校验模型
输出）、`session_kwargs`、`raw_stream_timeout`（默认 30s，终态后阻塞的后端会让
契约测试**快速失败**而不是挂死）、`check_ask`（默认关闭，避免多一次真实调用）、
`check_cancel`（默认开启）。

契约用例的校验范围（模块头「覆盖范围」一节）：

- **运行时**：正常启动与关闭、会话是异步上下文管理器（`thread_id` 必须是 str）。
- **事件协议**：每条事件是 `AgentEvent`、`type` 是合法 `EventType`、`sequence`
  为正且递增、事件流非空。
- **终态**：原始流至多一个终态事件；strict 契约下缺失终态必须被拒绝（要么正常
  完成，要么抛 `Harness` 前缀异常，不能静默）；经 `TerminalStream` 消费时在
  首个终态处停止且之后无事件。
- **资源**：消费方提前 `break` 后，上游异步生成器被**显式**关闭
  （断言 `ag_frame` 为 None，不依赖 GC 时机）。
- **用量**：成功终态的 `usage` 可被 `normalize_usage` 解析成扁平正整数 dict；
  原始 usage 含已知 token 字段却解析不出任何字段即失败（本轮无 usage 则跳过）。
- **工具**：`TOOL_COMPLETED` / `TOOL_FAILED` 事件结构合法，`tool.failed` 的
  `data.ok` 必须是 False（无工具事件自动跳过）。
- **取消 / ask**：`cancel()` 存在且调用不抛（本包不校验取消后的续用语义，各基座
  降级方式不同）；`ask()` 可用且返回非 None（默认关闭）。

契约工具本身由 [test_testing_contract.py](../../../tests/test_testing_contract.py)
自测：用一个合规假后端（`_CompliantSession`）应当全绿，用违规假后端
（多终态 / 序号倒退 / usage 不可解析 / 无 cancel / 终态后阻塞）应当被对应用例
抓出；并断言阻塞后端的契约测试在 10 秒内以超时原因失败、绝不挂死。注意该文件
的一个约定：**契约子类一律在工厂函数里动态创建**——模块级的 `BackendContract`
子类会被 unittest 自动收集并直接跑（此时 `create_backend` 未实现 → 全红）。

```mermaid
sequenceDiagram
    participant Dev as 第三方开发者
    participant Case as TestMyBackend(BackendContract)
    participant RT as 自研 Runtime/Session
    participant U as unittest

    Dev->>Case: 实现 create_backend 返回 MyRuntime
    U->>Case: 收集并逐个运行 test_* 用例
    Case->>RT: start / session(**kwargs) 进入会话
    Case->>RT: 读取原始事件流（受 raw_stream_timeout 约束）
    RT-->>Case: AgentEvent 序列
    Case->>Case: 校验类型合法 / 序号递增 / 单终态 / usage 可解析 / cancel 可用
    Case->>RT: 提前退出后检查上游已显式关闭
    Case-->>U: 全绿=合规；红=对应用例指出的协议违规
```

第三方基座自验流程：继承契约 → 本地跑 `python -m unittest test_my_backend.py`
→ 按失败用例修正后端行为 → 全绿后注册进 `HarnessRegistry`。内置基座
（`backends/`、`codex/`）属于 Internal，不适用此承诺。

## 五、如何运行

仓库没有 tox/pytest 配置（已核对 `pyproject.toml` 与 `tests/__init__.py`），
以 `python -m unittest` 为准：

```bash
# 全量（推荐从项目根目录运行）
python -m unittest discover -s tests -t . -v

# 单个模块
python -m unittest tests.test_conversation

# 单个用例
python -m unittest tests.test_fault_matrix.RuntimeFaultMatrixTests.test_acquire_timeout_when_pool_saturated
```

两个关键点：

- **`-t .` 不可省**。`tests/__init__.py` 负责把 `src/` 插到 `sys.path` 前面
  （这样无需 `pip install -e .` 也能跑测试）；discover 时若不指定顶层目录，
  `tests/__init__.py` 不会被执行，测试会 import 到环境里已安装的其它副本，
  「看起来全绿但测错了对象」。`tests/test_lazy_import.py` 里有一道断言专门
  守这个坑。
- **测试不依赖任何 SDK**，可在干净环境跑通全量；SDK 相关 extras
  （`codex` / `dsh`）不装也不影响。
