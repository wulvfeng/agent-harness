# agent-harness 兼容升级实施计划

> 基线为 1.3.0（e3fced8）。本文只规划独立 Python 包。所有未勾选条目均待实施，新增接口名为建议设计。执行前核对当前 HEAD、AGENTS.md、README 的稳定 API 清单和工作区已有改动。

## 1. 交付目标

老用户升级后继续用原来的安装方式、配置、会话和调用代码。新用户可显式启用 DeepSeek Harness ACP、Codex ACP、自定义 ACP Agent 和通用 LLM 直连。所有后端遵守同一套会话、事件、取消和终态契约，能力差异可查询、可测试。

按阶段 A → B → C → D → E 实施，每阶段独立验证、记录结果。版本号用于划分里程碑，实际发版另行决定。范围仅限本仓库。不要修改宿主应用、替换外部项目 wheel、发布包或推送远端。CLI/PTY、对外 ACP Server、桌面 UI、群聊调度、角色协作、竞技评审、Git Worktree 和自研工具循环留到后续项目。

## 2. 现状与目标

| 层次 | 1.3.0 实现 | 目标变化 |
|---|---|---|
| 调用入口 | build_agent、TaskAgentScope、ConversationRunner、StepRunner | 保留旧签名和默认行为，新增显式扩展入口 |
| 会话与资源 | RuntimePool、SessionManager、SessionState、SessionStore | 保持同会话串行、不同会话并行，增加扩展实例身份校验 |
| 事件与结果 | AgentEvent、TextAccumulator、TerminalPolicy、TurnJournal | 复用归一化、修正、回放和终态处理 |
| 注册与契约 | HarnessRegistry、HarnessSpec、AgentRuntime、AgentSession | 一套注册机制，多种实现，无需按基座复制 Runner |
| 原生后端 | codex、dsh，均走 Python SDK | 保留 SDK 默认路径和 DSH 流式 Patch |
| 标准协议 | 尚无 | 一个通用 ACP Client，多个启动预设 |
| 模型接入 | 通过 Harness 的 provider 配置访问模型 | 保留现有路径，独立增加纯 LLM 直连 |

~~~text
调用方
  ├─ ConversationRunner → RuntimePool → SessionManager → TaskAgentScope
  ├─ StepRunner.run → TaskAgentScope    或 run_chat → 已有 Session
  └─ build_agent → 调用方管理生命周期
             ↓ 构建时统一使用 HarnessRegistry
       AgentRuntime → AgentSession
          ├─ codex / dsh                   原生 SDK → Harness → 模型
          ├─ codex-acp / dsh-acp / acp     ACP Client → Agent 或适配器 → 模型
          └─ llm                           Provider → 模型 API
             ↓ 经现有事件归一化与终态处理
       调用方收到统一事件和执行结果
~~~

### 路由规则

| 用户意图 | 规范注册名 | 实际路径 |
|---|---|---|
| codex，省略接入方式或显式 sdk | codex | 原有 Codex SDK |
| dsh，省略接入方式或显式 sdk | dsh | 原有 DSH SDK + 现有流式桥接 |
| codex + acp | codex-acp | 通用 ACP 客户端 + Codex ACP 适配器 |
| dsh + acp | dsh-acp | 通用 ACP 客户端 + dsh --profile acp |
| 自定义 ACP | acp | 受信任的程序、参数和环境配置 |
| 通用模型直连 | llm | openai-chat、openai-responses 或 anthropic |

区分三个概念。backend 标识基座或注册名，transport 表示调用方选择的接入方式，protocol 继续表示模型 API 协议。ACP 子进程通信方式由 ACP 模块单独管理。首版显式选择，旧调用永远走原默认值。后续若提供 auto，只在创建会话前选择。提交 prompt 后禁止自动换后端重跑，尤其是有文件写入或工具副作用的任务。

## 3. 实施步骤

### A. 建立升级基线

- [x] 记录 HEAD、Python 版本、依赖和现有测试结果，保留失败输出。使用项目要求的 Python 3.12。
- [x] 阅读 src/agent_harness 下的 contracts.py、registry.py、scope.py、session.py、pool.py、conversation.py、steps.py、events.py、terminal.py、testing.py。以当前测试和公开契约校准计划。
- [x] 固化旧行为测试。覆盖默认注册表、原有配置指纹、历史 SessionState 样本、原生恢复、事件序列化、取消、终态、MCP 凭据和 DSH 文本修正。样本使用假凭据。
- [x] 在只装基础包的环境验证 import agent_harness。记录旧版仅安装 codex、dsh、all 的依赖行为。

### B. 兼容扩展基础（建议 1.4）

#### B1. 注册表和配置入口

- [x] 保留 create_default_registry().names() == ("codex", "dsh") 以及 AgentBackend、resolve_backend() 的既有语义。旧入口不隐式增加注册项。
- [x] 新增 create_extended_registry(*, acp=False, llm=False)，从默认表创建独立实例。按需注册新工厂，沿用重复注册保护和延迟导入。不要修改全局共享表。
- [x] 增加独立解析函数，将 backend + transport 解析到唯一注册名。直接使用注册名也可工作。未知名称、冲突配置、未启用的后端提前报错，禁止静默改走默认基座。
- [x] 贯通 build_agent、TaskAgentScope、SessionManager、RuntimePool.manager_factory、ConversationRunner 和 StepRunner。检查构建后端和查询能力时是否使用同一注册表，尤其是仅注入 scope 的路径。
- [x] 提供最小示例和测试，覆盖显式传 registry、按名称解析、仅安装基础依赖时的清晰错误。不要给已有第三方工厂强塞新增关键字参数。

拟议调用外观如下，旧调用保持不变。

~~~python
from agent_harness import build_agent, create_extended_registry

legacy = build_agent("dsh", config=legacy_config)
registry = create_extended_registry(acp=True, llm=True)
candidate = build_agent("dsh-acp", registry=registry, config=acp_config)
reviewer = build_agent("llm", registry=registry, config=llm_config)
~~~

build_agent 返回未启动实例。示例文档需另外展示 start、session 和 finally close，或使用 TaskAgentScope 托管。

#### B2. 运行时身份和会话恢复

- [x] 保持 config.py 现有 SDK 配置指纹输出不变。新增后端独立计算确定性指纹，覆盖规范注册名、程序身份、参数、影响运行时的环境与权限、模型、地址、协议、凭据变化。敏感内容只参与受控指纹计算，不进入日志、事件或公开状态。
- [x] 检查 scope.py 的运行时缓存和 conversation.py 的外部 config_fp 覆盖路径。扩展后端即使收到相同的外部指纹，也要识别不同命令、目标和接入方式。保留 RuntimePool 的 (owner, key) 串行边界，不通过换池键绕开同会话互斥。
- [x] 区分运行时重建和原生会话能否恢复。SessionState.backend 使用规范注册名。通用 acp 还需持久化可安全比较的目标身份，llm 需区分 provider 与模型。必要时加带默认值的可选字段，测试读取 1.3.0 存档，禁止持久化密钥或完整环境变量。
- [x] 后端、账号或工作区不兼容时禁止误用原生 ID。按现有 resume_detailed 机制返回新建原因，在同一授权边界内按需交接 context、TaskContext 或显式历史。保留旧会话可回退的路径，验证同 key 切换后的存档覆盖行为。

#### B3. 能力、权限与依赖

- [x] 保持 HarnessCapabilities 现有构造参数和位置兼容。按需要追加默认值保守的能力，如实时文本、工具事件、详细用量、MCP。区分注册时声明与握手后的实例实际能力，禁止跨实例污染。
- [x] 检查 mcp.py 中按 codex 与其他后端二分的逻辑。保留原 SDK 的 header/query/env 行为，扩展后端按显式能力处理。未知后端拒绝未声明的凭据承载方式。
- [x] 在 pyproject.toml 增加独立 acp、llm extras，保留基础零强制依赖和现有 codex、dsh、all 行为。评估新依赖与旧 SDK 的版本冲突。未安装时仅在启用对应功能时给出安装提示。

**阶段验收**　使用假后端跑通两类 Runner。相同 owner/key 切换 SDK、ACP、不同自定义程序均不会误复用。默认注册表、旧指纹和旧会话回归通过。

### C. 通用 ACP 后端（建议 1.5）

建议放在 src/agent_harness/backends/acp/，按职责拆分 runtime、session、client、events、permissions、config 和 presets。先验证 Python ACP SDK 的版本和异步接口，优先复用协议库。

- [x] 首版实现 stdio 子进程、初始化握手、认证需求提示、创建会话、发送 prompt、接收更新、取消、关闭及超时。使用参数数组启动，限制环境继承，分离协议 stdout 和诊断 stderr。覆盖 Windows 子进程与后代清理。
- [x] 按连接和 sessionId 路由更新。对同一会话限制并发 prompt，处理迟到事件、子进程异常退出、断流和调用方提前关闭。
- [x] 通过运行时协商区分恢复、加载历史、列举和关闭。不要将 resume 成功等同于历史已重放。未支持时走可解释的新建路径。
- [x] 映射正文、思考、工具生命周期、用量、停止原因和错误。复用现有 iter_session_events、TerminalPolicy 与 TextAccumulator，避免二次归一化或重复终态。取消、异常不得包装成正常完成。
- [x] 权限审批与普通用户问答分别处理。无授权、超时或宿主未声明支持时拒绝敏感操作，不能自动扩大沙盒权限。仅协商实际实现的文件、终端和 MCP 能力。
- [ ] 实现 dsh-acp 预设。验证当前目标版本的 dsh --profile acp。区分已提交正文与原始模型增量，记录首段到达时机。保留 SDK Patch，不向 ACP stdout 注入现有私有消息。（实测状态：预设与 `dsh --profile acp` 进程启动/握手/能力协商已验证；Windows 上 dsh 0.2.1rc2、0.2.2rc2 与 0.3.0rc2 的 `new_session` 均因运行时缺少 `koffi.node` 失败，会话级首段时机与增量区分未验证，保留未勾选。第四轮 2026-12-21 复验本机 `dsh.exe` 0.2.1-rc.2：握手/协商通过，`new_session`（绝对 cwd、临时 DSH_HOME）仍复现 `E:\snapshot\node\node_modules\@koromix\koffi-win32-x64\win32_x64\koffi.node` 找不到，保留阻塞证据。第五轮 2026-12-21 再次复验同样结果：握手通过、`new_session` 上游 koffi.node 阻塞。第六轮 2026-12-21 复验一致：握手/协商通过，`new_session` 仍复现 `E:\snapshot\node\node_modules\@koromix\koffi-win32-x64\win32_x64\koffi.node` 缺失，保留未勾选。第七轮 2026-12-21：本机 `D:/Py312` 的 `deepseek-harness-sdk/runtime-bin` 0.2.1rc2 握手/协商复验通过（load=False、resume/list/close=True、mcp=('http',)），临时 DSH_HOME、独立 cwd、本地不可达网关 `127.0.0.1:9/v1` 与虚构 key 的 `new_session` 仍失败于上游 `koffi.node` 缺失（`ACP session teardown failed ... koffi.node`，错误已脱敏），会话级未验证，保持未勾选。第八轮 2026-12-21：再次复验一致——本机 dsh 0.2.1-rc.2 握手/协商通过（load=False、resume/list/close=True、mcp=('http',)），`new_session` 仍因上游 `E:\snapshot\node\...\koffi.node` 缺失失败（错误已脱敏、无付费调用），会话级首段/增量未验证，继续保持未勾选。第九轮 2026-12-21：再次复验 `RealDshAcpHandshakeTests` 通过（load=False、resume/list/close=True、mcp=('http',)），临时 DSH_HOME/cwd + 本地不可达网关 + 虚构 key 的 `new_session` 仍失败于上游 `E:\snapshot\node\node_modules\@koromix\koffi-win32-x64\win32_x64\koffi.node` 缺失（错误已脱敏、无付费调用），会话级未验证，保持未勾选。）
- [x] 实现 codex-acp 预设。选定并记录适配器、Codex 二进制和兼容版本。缺少适配器给出安装提示，不在启动时自行下载或静默切换到 SDK。
- [x] 实现自定义 acp 预设。命令由可信宿主配置，禁止从模型回复或非可信会话消息直接构造可执行命令。
- [x] 输出实测能力矩阵。逐项检查模型切换、推理强度、Skills、MCP、审批、steer、结构化结果、上下文用量与计费用量。缺失字段标为不可用，不伪造零费用。

**阶段验收**　假 ACP 服务可稳定复现并发、取消、重连和错误。两个真实预设分别完成创建、连续两轮、工具调用、取消、关闭和能力允许的恢复测试。受环境限制的项目写明版本、错误与未验收项，不能用模拟通过代替真实验证。

### D. 通用 LLM 直连（建议 1.6）

建议放在 src/agent_harness/backends/llm/，使用 LlmRuntime、LlmSession 和独立 provider 适配器。首版用于聊天、评审、总结、分类等纯文本任务。

- [x] 首先实现 OpenAI Chat Completions，跑通两类 Runner 后再增加 OpenAI Responses 和 Anthropic Messages。每个 provider 独立完成请求序列化、流解析、结束条件与用量映射。
- [x] 复用已有模型协议名称。明确 base_url、model、api_key、超时、输出限制和上下文策略。避免重复拼接版本路径，不向无关地址转发认证信息。
- [x] 定义历史所有权。区分宿主传入历史、会话内消息和换基座时的摘要，避免恢复时重复注入。无原生线程时使用本地逻辑会话标识，明确标记恢复能力。
- [x] 支持 ask、stream、cancel、异常分类和资源释放。覆盖空响应、无 usage、流截断、限流、认证失败、部分输出后取消。已交付增量后禁止静默重试拼接。
- [x] 首版不执行 Shell、文件写入、MCP、Skills 或模型工具请求。调用方明确要求未支持能力时给出清晰错误。收到工具请求时不得伪造执行成功。

**阶段验收**　三种协议分别用本地模拟服务验证流式和非流式、上下文连续性、取消和计量。真实模型调用单独记录。纯 LLM 运行无需安装 Codex 或 DSH。

### E. 兼容回归、文档和交付（建议 1.7 或随各阶段完成）

- [ ] 扩展 testing.BackendContract，覆盖每个后端。保留旧断言，新增场景按能力测试，不放宽原 SDK 契约来迁就新后端。（实测状态：ACP 三预设 `acp` / `codex-acp` / `dsh-acp` 与 LLM 三协议 `openai-chat` / `openai-responses` / `anthropic` 已各跑 BackendContract；原生 `codex` / `dsh` 的 BackendContract 需对应 SDK 与模型凭据，本机 `openai_codex` 未安装、`dsh` 无可用模型凭据，未执行，保留未勾选；原生路径由既有 `tests/` 全量回归与真实 DSH 握手验证覆盖。第四轮 2026-12-21：完整依赖环境 743 项（16 跳过）与无扩展依赖 venv 743 项（174 跳过）均通过；本项仍因缺原生 SDK 与凭据未验证，不勾选。第五轮 2026-12-21：完整依赖环境 763 项（16 跳过）与无扩展依赖 venv 763 项（184 跳过）均通过；`openai_codex` 仍未安装、DSH 无可用模型凭据，本项继续不勾选。第六轮 2026-12-21：完整依赖环境 777 项（16 跳过）与无扩展依赖 venv 777 项（192 跳过）均通过；`openai_codex` 仍未安装、DSH 无可用模型凭据，本项继续不勾选。第七轮 2026-12-21：完整依赖环境 798 项（16 跳过）与无扩展依赖 venv 798 项（208 跳过）均通过；`D:/Py312` 仍无 `openai_codex` 与可用模型凭据，隔离安装矩阵 `codex,dsh` venv 仅验证 extras 安装（openai-codex 0.179.0 / deepseek-harness-sdk 0.3.0rc2 `pip check` 通过），未执行原生 BackendContract 真实验证，本项继续保持未勾选。第八轮 2026-12-21：完整依赖环境 815 项（16 跳过）与无扩展依赖 venv 815 项（220 跳过）均通过；`D:/Py312` 仍无 `openai_codex`、无可用模型凭据，未执行原生 `codex`/`dsh` BackendContract 真实契约测试，继续保持未勾选。第九轮 2026-12-21：完整依赖环境 829 项（16 跳过）与无扩展依赖 venv 829 项（228 跳过）均通过；`openai_codex` 仍未安装、无可用模型凭据，隔离 `codex,dsh` venv 仅证明 extras 安装（`openai-codex 0.179.0` / `deepseek-harness-sdk/runtime-bin 0.3.0rc2`，`pip check` 通过），未执行原生 BackendContract 真实契约测试，保持未勾选。）
- [x] 统一验证每轮序号从 1 连续递增、turn_id 正确、首个终态生效、异常与取消语义一致、回放与最终正文一致。验证空串 text.replace、重复片段、工具事件穿插和计量缺失。
- [x] 构建 wheel，在干净环境分别验证基础包、原 SDK extras、ACP、LLM、组合安装。确认 DSH JS 资源随包发布，导入不拉起进程。
- [x] 更新 README、CHANGELOG、examples 和能力矩阵，注明验证环境、命令、依赖版本、缺失能力与回退方法。按仓库流程处理生成文档，勿直接编辑 OpenWiki。
- [x] 提供按阶段的变更摘要、测试统计、失败输出、残余风险和未验证项。标记实际完成的检查框，未完成项保留。

## 4. 最小验证矩阵

| 场景 | 必须满足 |
|---|---|
| 老用户不传 registry 或 transport | 仍走原 SDK，默认表、历史存档、指纹和输出不变 |
| 同一调用方选择 SDK 与 ACP | 不串运行时、不串会话、不交叉路由事件 |
| 通用 ACP 更换程序或账号 | 原生 ID 不误恢复，外部传旧 config_fp 也能识别切换 |
| 两个会话并行，一个取消 | 另一个正常执行，资源最终释放 |
| 运行中进程崩溃 | 返回确定失败，不自动重放有副作用的任务 |
| 不同能力的 ACP Agent 同时运行 | 实例能力独立，未授权回调不执行 |
| LLM 纯对话 | 无文件和命令执行，历史不重复，终态不重复 |
| 回退至 SDK | 取消扩展注册即可继续使用旧入口，原有 SDK 存档可读 |

在独立包仓库根目录使用 PowerShell，按 README 保留 unittest 的 -t . 参数。

~~~powershell
$env:PYTHONPATH = "src"
python -B -m unittest -v tests.test_registry tests.test_scope tests.test_pool tests.test_session_manager
python -B -m unittest discover -s tests -t . -v
git diff --check
~~~

真实联调使用临时工作目录、独立测试会话和最小权限，优先用本地模拟模型网关，不写入用户项目。对 DSH 真流式记录模型首个片段、调用方首个片段、完整消息提交和最终完成的时序。只凭事件名不能认定是真流式。

## 5. 交付决策

- 默认 SDK 消费者发现行为回归时，先修复兼容问题，再启用扩展。
- ACP 缺少原生能力时，记录差异，保留 SDK 深度路径。不要为追求功能表全绿而隐藏失败。
- 新能力启用与回退由调用方显式控制。若必须改变既有稳定契约、存档格式或默认运行方式，单列迁移提案与恢复方案，不混入本轮兼容升级。
