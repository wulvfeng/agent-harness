---
type: integration
title: 集成：codex 基座（backends/codex 与 codex/ 引擎包）
description: codex 适配链路全解：backends/codex.py 的接入点配置注入（config_overrides/env、协议→wire_api 映射、沙盒/web_search 覆盖、MCP overrides 与 v1.3.0 auth 凭据承载三分支、effort 归一、惰性 SDK import），codex/ 执行引擎包的 RPC 会话管理、事件流消费归一化与归档-恢复语义，SDK 硬钉 0.179.0 的升级适配原则与复查点，以及 skills.py 逐轮技能收敛与 mcp.py 凭据边界。
tags: [codex, integration, backend-adapter, mcp, session, sandbox, effort, skills, sdk-pinning]
verified:
  - by: openwiki/0.10.0
    at: 2026-12-16T16:17:32.625Z
sources:
  - id: openwiki-source-ca6cb4b1a14fd7969dfae3ec
    resource: repo://CHANGELOG.md
  - id: openwiki-source-05ccef8d4cf1698187f20464
    resource: repo://pyproject.toml
  - id: openwiki-source-a255bd6ba6812a1aa2440a24
    resource: repo://src/agent_harness/backends/codex.py
  - id: openwiki-source-711db65cdcfcb9a8deac5371
    resource: repo://src/agent_harness/codex/__init__.py
  - id: openwiki-source-77a82505041e31c63fa90e52
    resource: repo://src/agent_harness/codex/consumer.py
  - id: openwiki-source-a6fffa38aeed357d72644704
    resource: repo://src/agent_harness/codex/service.py
  - id: openwiki-source-771bca798630166790e4078d
    resource: repo://src/agent_harness/events.py
  - id: openwiki-source-d79fb00a32f972119eb9814f
    resource: repo://src/agent_harness/mcp.py
  - id: openwiki-source-e9dd9dbbfe900147a9176dea
    resource: repo://src/agent_harness/registry.py
  - id: openwiki-source-713a3c1614256d77398f1f66
    resource: repo://src/agent_harness/session.py
  - id: openwiki-source-f65ca95c20c9a2ee4b472617
    resource: repo://tests/test_lazy_import.py
  - id: openwiki-source-277d08e594ed162fa4069881
    resource: repo://tests/test_mcp_carrier.py
  - id: openwiki-source-e57c0cc30106f6c130e549d1
    resource: repo://tests/test_public_api.py
  - id: openwiki-source-a4705dd60ff1ea0de46fa087
    resource: repo://tests/test_v040.py
generated: { by: "openwiki/0.10.0", at: "2026-12-16T16:17:32.625Z" }
---

# 集成：codex 基座（backends/codex 与 codex/ 引擎包）

codex 基座由两层组成，职责单向依赖：

- **`src/agent_harness/backends/codex.py`（适配层）**：把业务的接入点配置（纯 dict）翻译成 `openai_codex.CodexConfig` 的 `config_overrides` / `env`，并构造一个**未启动**的 `CodexAgent`。不做形状转换——`CodexAgent`/`CodexSession` 的接口本来就和平台契约一致。**对 `openai_codex` 的所有 import 都只出现在本适配层内部且全部是函数内惰性 import**（`Sandbox`/`CodexConfig`/`ReasoningEffort` 三处，`tests/test_lazy_import.py` 守护）：`import agent_harness` 不得拉进任何 SDK，也不得要求 Django 存在——注册表、能力查询、`resolve_backend` 在无 SDK 环境下必须可用。
- **`src/agent_harness/codex/`（执行引擎包）**：平台调用 openai-codex SDK 的**唯一出口**。`service.py` 提供 `CodexAgent`/`CodexSession`（RPC 会话管理：单次调用与多轮会话的异步封装），`consumer.py` 提供 `CodexConversationHub`（事件流消费归一化：并发对话会话中心）。本包零 Django 依赖、零业务耦合，只依赖 stdlib + `openai_codex`（+ 可选 pydantic）；依赖方向单向 `apps.* → codex/ → openai_codex`，永不反向 import 业务层（见 `codex/__init__.py` 的分层约定）。

注册表路径：`registry.py` 的 `create_default_registry()` 注册 `"codex"` 规格，`build()` 时惰性 import `backends.codex.build_codex_agent(config=..., logger=...)`，避免装 codex 时被 dsh 依赖拖累（无 SDK 环境下注册表 / 能力查询 / `resolve_backend` 均可用，见 `tests/test_lazy_import.py`）。能力声明（`HarnessCapabilities`）同时声明 `resume=True, resume_scope="thread", resume_requires=("session_id", "model")`——model 必须进恢复指纹，因为 resume 不透传 model（沿用旧线程设置），不比对会让「换模型」静默沿用旧模型。

## 默认值与 SDK 版本硬钉

平台默认逐字保留（`src/agent_harness/__init__.py` 模块头声明）：**codex 默认 `Sandbox.full_access` + `sandbox_mode=danger-full-access`**——适配层构造 `CodexAgent` 时固定传 `_full_access_sandbox()`，`_config_overrides` 即使 `config=None` 也带上沙盒覆盖；`sandbox_level_to_codex()` 的 None/未知回退同样是 full_access。

`pyproject.toml` 把 SDK 与二进制**逐字硬钉**（`codex` extra 与 `all` extra 同；当前钉 0.179.0，CHANGELOG 1.1.8 起自 0.172.0 升级）：

```
openai-codex==0.179.0
openai-codex-cli-bin==0.179.0
pydantic==2.13.5
```

### 0.172.0 → 0.179.0 升级的适配结论（CHANGELOG 1.1.8）

适配原则是**保留现有调用方式**：只有确认 SDK 变化影响现有对接时才调整适配代码，并为受影响路径补回归测试；上游新增可选字段或参数本身不触发适配。新版已在独立 Python 3.12 环境通过依赖检查与单元测试，并用真实 CLI + 本地模拟模型接口验证了两个基座的启动、流式回复、用量事件、重启续聊和旧版会话恢复（未验证真实模型触发的工具调用、审批和用户提问）。

后续复查点（当前代码均未依赖，升级后若报错优先核对这三处）：

- **`client_turn_id`**：新版 Codex SDK 新增的字段——全仓 `src/` 无引用，本基座的 turn 归一仍以 SDK 返回的 handle/thread 标识为准（`consumer.py`/`service.py` 均不感知它）；
- **`thread/sample/textDelta`**：新版新增的通知类型——适配层只消费 `AgentMessageDeltaNotification` / `ItemCompletedNotification` / `ThreadTokenUsageUpdatedNotification` / `TurnCompletedNotification`（`service.py::_stream_iter` 的 isinstance 分支），未知通知类型天然跳过，不依赖也不消费 sample/textDelta；
- **`WebSearchProvider` 已移除**：适配层源码中无任何引用（`grep` 全仓无命中）；web_search 的关闭走 `CODEX_WEB_SEARCH_OVERRIDE`（`-c web_search=disabled`）配置覆盖而非 SDK Provider API，所以移除不影响本链路。

风险不止是版本漂移——适配器多处**依赖 SDK 内部结构**，升级时可能静默或显式失效：

- `CodexAgent.start()` 挂载用户问答处理器时替换 `client._client._sync._approval_handler`（私有路径，`AttributeError` 时仅记警告并忽略）；
- `CodexSession.apply_skills()` / `enforce_skill_selection()` 调用 `skills/extraRoots/set`、`skills/list`、`skills/config/write` 等 RPC——SDK 未为它们生成包装，只能走 `_client()._client._sync._request_raw` 私有透传；SDK 改名时降级为 `supported=False`，不扩散到业务代码；
- `service.py` 的错误信息提取依赖 `TurnError.codex_error_info` 的 `RootModel` 包装结构（必须经 `.root` 取值）；流式结果还原函数 `final_response_from_items` 刻意不 import SDK 私有的 `_run._final_assistant_response_from_items`，而是等价重写（约十几行），避免 SDK 私有函数改名即崩；
- `_execute_turn` 对 `RuntimeError` 的识别（SDK 在 `turn.status == failed` 时经 `_raise_for_failed_turn` 抛错）也绑定 SDK 具体行为。

`backends/codex.py` 中的多个键名（`model_providers.<id>.name/wire_api/base_url/env_key`）在源码注释里标注「待真 key 验证」——键名沿用 codex `config.toml` 规范，但 codex 侧此前未用过多 provider。硬钉版本正是为了把这类未验证面锁死。

## 适配层：build_codex_agent 的注入语义

`build_codex_agent(*, logger, config, user_input_handler, **overrides)` 返回已构造、**尚未 start** 的 `CodexAgent`；启动（含锁、超时、失败回滚）统一由上层 scope 负责。`config=None` 时完全走 `~/.codex/config.toml` 系统默认（冒烟/无接入点链路），向后兼容。`**overrides` 透传给 `CodexAgent` 的其余参数，优先级最高（供测试/特殊场景）。

### 常量级覆盖（与供应商无关，永远注入）

两条覆盖即使 `config=None` 也会带上：

- `CODEX_SANDBOX_OVERRIDE = "sandbox_mode=danger-full-access"`——Windows 上 codex 每次执行 shell 命令前检查沙箱环境，状态不符就尝试重建（需管理员权限 → 弹 UAC 死循环）；该覆盖只作用于 SDK 启动的子进程（等价 CLI `-c key=value`），不写 `~/.codex/config.toml`，不影响用户终端使用。
- `CODEX_WEB_SEARCH_OVERRIDE = "web_search=disabled"`——codex 默认把 `{"type": "web_search"}` 写进 responses 请求的 tools 数组，多数网关不支持该 server-side tool，整轮对话在第一个 turn 即失败；且本地好、服务器炸的根因就是宿主机 `config.toml` 里有没有手工写 `web_search = "disabled"`，所以把开关固化进 override，与宿主机无关。

### 协议 → wire_api 映射（实证校准）

`_WIRE_API_BY_PROTOCOL` 把 `openai-chat` 与 `openai-responses` **都映射为 `"responses"`**。这是用 openai-codex 0.147 的 codex.exe 二进制内错误信息实证校准过的结论：

> `wire_api = "chat"` is no longer supported. How to fix: set `wire_api = "responses"` in your provider config.

即 0.147 起注入 `"chat"` 会在**加载自定义供应商时直接配置报错**（任务还没跑就挂）。两种协议实际都按 Responses wire 发出，差异由上游网关消化；只支持 `/chat/completions` 的网关应改用 dsh 基座。映射表刻意本地定义而不 import 业务常量：适配层是零耦合公共层，不能反向 import apps（会成环）；映射的事实源就在这里，业务层只保留协议取值/标签/允许基座，改协议时两边一起改并互查。

### 供应商字段注入（`_config_overrides`）

config 顶层键：`provider_id` / `protocol` / `base_url` / `api_key` / `model`，另有 `model_context_window` / `model_max_output_tokens`（正整数归一，非法当没填）。各字段缺省/空白一律不注入。要点：

- `model_providers.<id>.name` **必填**（用 provider_id 的 ASCII 值）：codex 校验 name 非空，缺失直接 `error loading default config`，子进程起不来，表现为 `TransportClosedError: Codex process closed stdout`。用 provider_id 而非显示名是因为它受正则约束（`^[a-z][a-z0-9-]*$`），纯 ASCII 恒安全。
- 模型只是**构建默认**：agent 由任务级 scope 按基座缓存，而模型是步骤级解析的——实际模型由调用方在 `session(model=...)` 按会话传入（codex 线程级生效）。
- context_window / max_output_tokens 显式覆盖，否则 codex CLI 对目录外自定义模型会用内置元数据自报窗口，平台配置不生效。

### API key 与 MCP 凭据（`_env`）

`api_key` 注入子进程环境变量 `CODEX_USER_API_KEY`（固定名，避免撞车），配合 `model_providers.<id>.env_key` 指向它——codex 官方「自定义 provider 用环境变量存 key」的标准做法。该赋值放最后，不允许 MCP 同名变量覆盖模型 key。内置 MCP 的 `env_vars`/`bearer_token_env_var`/`env_http_headers` 只声明**变量名**，真实值经 `config["mcp_env"]` 在启动那一刻注入，不落盘、不进 job 包、不进日志。没有任何值时 `env` 返回 `None`，走系统默认。

### MCP overrides（`mcp.py`）

`mcp.py` 是纯翻译层（主机 worker 与容器 executor_server 共用同一份实现，避免键名漂移）。管控**只在调用方显式带上 `mcp_servers` 键时启用**——不传时行为逐字不变（零回归）。关键实测约束（openai-codex 0.147 + `mcp get --json` 验证）：

- **凭据边界**：内置 MCP 的 `env_vars`（stdio）/ `bearer_token_env_var` / `env_http_headers`（http，旧式 `env_ref` 只取第一个变量名并告警）都只声明**环境变量名**，绝不接收值本身；真实值经 `config["mcp_env"]` 由 `_env()` 在启动 agent 那一刻注入子进程环境变量——不落配置文件、不进 job 包、不进日志。`mcp_audit()` 同样只含标识与传输方式，绝不带 command / url / env_ref。
- `-c mcp_servers.<id>.command/args/env_vars` → stdio transport；`.url` → `streamable_http`（`transport="http"` 且缺 url 的条目跳过并告警）；`enabled=false` 正常生效。值用 `json.dumps`（`toml_value`）生成 TOML 字面量。清单里完整性不足的条目（标识非法/重复、缺启动命令）一律跳过并告警——宁可少挂一个，也不要让 codex 因「只有 enabled=true、没有 transport」的配置直接起不来。
- ⚠️ `-c mcp_servers={}` **不能清空宿主继承表**（配置是 merge 语义）。而 codex 会隐式继承 `~/.codex/config.toml` 里的 MCP，所以「只让内置清单生效」只能靠 `inherited_mcp_names()` 枚举宿主项、逐个 `enabled=false`（`mcp_disable_inherited` 键控制），同名项以内置配置为准不禁用。宿主配置读不到/解析失败一律返回空集合——容器镜像里没有这份文件，不该因可选文件让任务失败。
- 旧式 SSE 端点（transport=`"sse"`）在 codex 基座**不可用**，翻译时跳过并告警——静默把 `/sse` 当 `/mcp` 连会 405 且极难排查；这类端点由 dsh 基座承接。
- 注入层的标识校验只要求点路径安全（ASCII 字母数字 `-_`，长度 1~64），刻意不套业务表单的严格正则——宿主继承来的 MCP 可能是单字符或含大写，套表单正则会让它们漏掉 `enabled=false`，隔离出现缺口。

#### 凭据承载 auth 字典（v1.3.0）

每个服务项可携带可选的 `auth` 字典（`{"location", "name", "prefix", "env_var", "value_env"}`，经 `_normalize_auth` 校验规范化；location 只认 `header` / `query` / `env`）。**不传 `auth` 时保持旧行为**（http 只认 `env_ref` → `Authorization: Bearer`），零回归。codex 方向的翻译规则：

- **header 承载的默认分支**：`Authorization` + 前缀 `"Bearer "` 且带 `env_var` 时，输出 `bearer_token_env_var=<env_var>`（裸 token 变量名，codex 会自己补 `"Bearer "` 前缀）——与旧版 `env_ref` 通道逐字一致。
- **header 承载的自定义分支**：其它头名（如 `X-Api-Key`）或非默认前缀时，输出 `env_http_headers={"<头名>" = "<value_env>"}`——环境变量指向**完整头值**（含前缀），不是裸 token。
- **query 承载**：codex 配置没有 URL query 凭据机制，整个服务**跳过并告警**（`placement_supported("codex", "query")` 为 False）；这类端点由 dsh 基座承接。
- **承载与端点类型不匹配一律跳过并告警**：HTTP 端点配 `env` 承载、stdio 端点配 header/query 承载都不翻译。
- **stdio 的 env 承载**：输出 `env_vars` 引用 auth 的 `value_env`（`location=env` 时 `_normalize_auth` 在 `value_env` 缺省后回填为 `name`，所以裸变量名直接进 `env_vars`），真实值同样只经 `mcp_env` 启动期注入。
- **显式 `auth` 不合法**（`_normalize_auth` 返回 None，如头名/变量名不合正则、prefix 超 16 字符或含换行、header 缺 `value_env`）→ 整个服务跳过并告警，**绝不静默降级成无鉴权挂载**。header 承载缺 `value_env` 时同样拼不出合法配置（`_normalize_auth` 直接判非法）。

凭据承载分支的实测口径见 `CHANGELOG` 1.3.0（codex 0.172 接受 `env_http_headers`），回归守护在 `tests/test_mcp_carrier.py`。

### 沙盒与 effort

- `default_sandbox` 固定为 `Sandbox.full_access`（适配层构造时传入；引擎包 `CodexAgent.__init__` 的独立默认仍是 `Sandbox.read_only`，两者刻意不同——引擎包直接使用时只读最安全，平台基座默认才是要落盘的 full_access）。`sandbox_level_to_codex()` 把统一 `SandboxLevel`（read-only / workspace-write / full-access）翻译成 SDK 枚举，未知/None 一律回退 full_access（与平台现行默认一致）；`CodexSession()` 建会话时也对非 SDK 枚举做同一归一，None 仍走 agent 默认。调用方直接传 SDK `Sandbox` 枚举时显式放行（容器侧 executor_server 就是这么传的），不依赖 value 字符串碰巧同名——否则 SDK 改动枚举值就会静默退化。
- 思考档位：`config["extra"]["reasoning_effort"]` 存**通用档位**（off/low/medium/high/xhigh），经 `effort.normalize_effort(raw, "codex")` 翻译成 codex 原生值（off→none，其余同名）；同时识别存量手敲的 codex 原生值（none/minimal 等），非法值回退 **low**（默认档位，为压多轮工具往返的累计 token 与墙钟）。`ReasoningEffort` 是 str 子类、构造不校验，必须先归一再构造。`config["extra"]["start_timeout"]` 同样经归一后透传为 `CodexAgent` 启动超时。`sandbox_mode`/`approval_mode` 暂不开放配置注入。

### 用户问答注入

`user_input_handler` 支持两种给法：显式形参优先，其次 `config["user_input_handler"]`（注册表路径只能传 config）。签名与 SDK 一致（`(method, params) -> dict`，同步、在 reader 线程内调用）；None 时不碰 SDK 默认处理器，行为逐字不变。

## 执行引擎：CodexAgent 生命周期

`CodexAgent` 是异步服务封装，进程级可用但**不要跨事件循环使用**（内部 `_check_loop()` 检测并抛带指引的明确错误，常见于 Django sync/async 视图混用；`close()` 重置循环记录与锁，允许新循环重新 start）。异常体系继承 `HarnessError`：`CodexServiceError` 为基类，`CodexNotStartedError`（`kind="not_started"`）/ `CodexCallError` / `CodexStructuredOutputError`（`kind="parse"`）分阶段可精确捕获。

- **start()**：幂等 + `asyncio.Lock` 双检（防并发首启泄漏子进程）。启动包在 `start_timeout`（默认 90s，`DEFAULT_START_TIMEOUT`，None = 不限时）里——子进程卡住时不能永久挂住调用方，且连启动前的日志都打不出来，表现为 worker 静默无响应；超时后尽力回收（清理失败绝不掩盖超时根因），抛 `CodexServiceError`；非超时失败则回滚循环记录以便在正确循环里重试。只有 `__aenter__` 成功后才挂 `self._codex`，避免「非 None 但从未启动过」的僵尸客户端短路幂等分支。
- **ask() / stream()**：每次调用自动创建 **ephemeral=True** 的一次性线程，结束即弃。timeout 覆盖「建线程 + 建轮 + 执行」全过程（deadline 在开线程之前统一算好，`_with_deadline` 逐段扣减）——否则 thread_start 卡住时 timeout 形同虚设，任务永久停在「进行中」。
- **调用记录**：`CallRecord`（status/duration/tokens/thread_id/error）汇入 `agent.last_record` 与 `agent.records`（上限 `max_records=1000`，超出从头截断）。配置类错误（如未装 pydantic 却用 `response_model`）在开线程前落一条 failed 记录，保证监控口径完整。`agent.ask()` 与 `CodexSession.ask()` 共用 `_execute_turn`，两条路径的指标与异常语义完全一致。
- **结构化输出**：`response_model`（Pydantic，v1/v2 均适配）与 `output_schema`（原生 JSON Schema，返回 dict/list）；前者同时给时优先。解析失败抛 `CodexStructuredOutputError` 并记 `status="parse_failed"`（与 turn 本身失败区分，避免「status=completed 却 error 非空」的自相矛盾记录）。JSON 提取容忍 markdown 代码块与前后缀噪声（整体解析 → 代码块 → 括号配对截取，括号扫描是字符串感知的），顶层对象或数组均可。
- **turn 失败识别**：SDK 只在 `turn.status == failed` 时经 `_raise_for_failed_turn` 抛 `RuntimeError`，`_execute_turn` 单独识别并转成 `CodexCallError`（不刷整段堆栈）；`interrupted` 等非 completed 状态会正常返回结果，代码显式拦截、不当成功。错误信息提取依赖 `TurnError.codex_error_info` 的 RootModel 包装（必须经 `.root` 取内层联合成员，直接取 `.message` 永远是 None）。
- **流式收尾纪律**：流式结果还原用 `final_response_from_items`——从攒下的 thread item 里倒序找 `phase=final_answer` 的 agent message，无显式标注则取最后一个未标注 phase 的；非 `completed` 状态（interrupted 等）不当成功返回；取消/提前 break 尽力 `interrupt()` 后台 turn 止损配额（取消流程中提交为独立后台任务防二次取消，`interrupt` 本身带 5s 短超时），但拿到 done 之后不再发多余 RPC；SDK 事件流显式 `aclose()`，不等 GC——它在自己的 finally 里 unregister turn 通知，拖到 GC 会让通知路由表一直挂着这一轮。
- **会话 home 导出/导入**：`session_home_exists()` / `export_session()` / `import_session()` 围绕 `CODEX_HOME/sessions` + `archived_sessions` 提供快路径（就地引用，非 portable 返回空字节）与慢路径（打包迁移、跨机恢复），供上层 `SessionManager`（`agent_harness/session.py`）使用；跨基座的会话身份模型见 `src/agent_harness/session_state.py`（`SessionState`）与 `src/agent_harness/session_store.py`（`SessionStore`），相关机制概述见 [架构总览](../architecture/overview.md)。

## 多轮会话：CodexSession 与归档-恢复语义

`agent.session(thread_id=None, ...)` 返回 `CodexSession` 上下文；`async with` 进入时建线程（`ephemeral=False`，多轮期间保留），**退出时自动 `thread_archive` 归档**——持久线程不归档会在 CLI 子进程里无限累积。agent 已关闭时跳过归档（SDK 客户端方法会静默重启子进程，反而在关闭路径上拉起新进程）。session 的 `approval_mode` 默认 `deny_all`（从不请求审批）：auto_review 在无人值守场景只会让高风险命令莫名被拒，而沙箱本身已是 full-access。

```mermaid
sequenceDiagram
    participant U as 调用方
    participant S as CodexSession
    participant A as CodexAgent
    participant C as codex CLI

    U->>S: async with agent.session()
    alt thread_id 为空
        S->>C: thread_start(ephemeral=False, sandbox/cwd/model)
    else 恢复已有会话
        S->>C: thread_resume(thread_id)
        C-->>S: 失败（归档态被拒）
        S->>C: thread_unarchive(thread_id)
        S->>C: thread_resume(thread_id)
    end
    U->>S: ask(prompt)（多轮复用同一线程）
    S->>C: thread.turn()
    U->>S: async with 退出
    S->>C: thread_archive(thread_id)
```

上图：CodexSession 的线程创建/恢复与退出归档时序——因为退出即归档，「先 unarchive 再 resume」实际是恢复主路径。

恢复语义的三条关键结论（`_resume_thread`，经探针实测）：

1. **归档态不能直接 resume**，CLI 明确拒绝（`session xxx is archived. Run codex unarchive xxx first`）。先 `thread_unarchive` 再 `thread_resume` 即恢复，上下文完整保留（跨进程、多轮反复均验证）。实现刻意**不解析错误码**（-32600 是通用 invalid request，绑错误码/文案会随升级静默失效），直接 try → unarchive → 重试；unarchive 也失败时回抛**原始**异常，不被掩盖。
2. **恢复模式下 sandbox / cwd / model 一律不生效，沿用原线程设置——这是刻意设计**。`__init__` 已把 None 解析成 agent 默认值（如 read_only），若透传给 thread_resume 会覆盖原线程的 workspace_write，返工时症状是「模型说写好了但文件不存在」，极难排查。**唯一例外是 approval_mode**：非交互恢复会显式把 `thread_resume` 的审批档位覆盖成本轮的默认值（旧版 SDK 不支持该参数时经 TypeError 回退沿用线程原设置）——否则线程上次以「用户审批」创建、这次改回非交互时，恢复出的线程仍沿用旧审批策略；交互模式（`allow_user_input=True`）则经 SDK 私有 wire 参数显式创建/恢复为「on-request + 用户审批人」。
3. `session(skills=...)` 参数**收了但忽略**：codex 的技能能力是会话内的 `apply_skills()`，建会话阶段还没有 client 句柄；收到就忽略，避免上层为两个基座写两套调用顺序。

`CodexSession` 还提供：`cancel()`（直接 `handle.interrupt()` 中断 CLI 侧在跑的 turn，与平台层「Redis 标志 + 租约」取消互补；只作用于当前 in-flight 轮，不设残留标记）；`last_record` 挂在 session 上而非 agent（agent 是单例，多会话并发会串号）；`stream()` 复用会话线程流式追问（刻意没有 model/sandbox/cwd 参数——线程创建时已固化）；`stream_events()` 把同一套流归一成统一事件协议 `AgentEvent`（双轨旁路，供业务逐步迁移）。

## 技能（skills）传递

技能有两条通道，且有一个重要实测警告：

- **逐轮 SkillInput**：`ask()`/`stream()` 支持 `skills=[SkillInput(name=..., path=...)]`，`_compose_run_input` 把文本在前、技能在后组成 InputItem 列表（无技能时原样返回字符串，历史调用方零改动）。⚠️ **实测 SDK 自带的 codex 二进制不采纳它**（探针三种形态均无效）——别把功能正确性建立在这个参数上。技能是逐轮输入项而非会话属性：同一会话的不同轮次可挂不同技能。
- **cwd 发现 + 显式注入**：codex 的技能来源只有两处——用户级 `~/.agents/skills` 与 `~/.codex/skills`，以及**最近 `.git` 祖先**下的 `.agents/skills`；cwd 的其它祖先一律不看（探针实证：临时目录只造 `.agents/skills` 不出现，补一个 `.git` 目录立刻出现）。「把技能塞进某个上级目录」不是稳定契约，显式追加靠 `apply_skills()` 经 `skills/extraRoots/set`。注意 `extraRoots` 是**覆盖式 set**（每次必须下发完整集合，不能增量——增量会导致上次注入的根被顶掉；set 本身不去重，已在默认发现里的技能再传同一目录会出现两次）；`enforce_skill_selection()` 进一步经 `skills/config/write` 按注入根收敛技能开关（`apply_skills` 排不掉系统技能默认发现——codex 会把自带系统技能 seed 到 `CODEX_HOME/skills/.system`，任何会话里都可见）。技能名以 `SKILL.md` frontmatter 的 `name` 为键，不是目录名（`_skill_name_from_dir` 读不到 frontmatter 才退回目录名）。
- **逐轮收敛（skills.py，跨基座公共逻辑）**：`skills.py::enforce_skill_selection` 是纯函数式公共层——它不持有任何 SDK 句柄，而是由调用方注入 `list_skills`（包 `skills/list` 原始结果）与 `write_skill`（包 `skills/config/write`）两个回调。codex 侧 `CodexSession.enforce_skill_selection()` 走 `_client()._client._sync._request_raw` 私有透传把这两个回调接进公共逻辑，并逐轮收敛：**本轮注入根之内的技能 = enabled，其余 = disabled**（空 `roots` 也会把非系统技能关掉；`keep_system_skills=True` 保留系统技能）。返回 `{supported, enabled, changed, reason}`，`enabled` 是本轮真正可用的技能名（比 SDK 的 `visible` 更准——后者把 disabled 的也算进去）。不变量：**技能是增强项，任何失败（RPC 抛错、`skills/list` 返回结构异常、单个开关切换失败）都降级为按现状处理或 `supported=False`，绝不抛异常拖垮整轮**；`enabled` 判定用 `item.get("enabled") is not False`——字段缺失必须按开启处理，`bool(None)` 会把「没写该字段」误判成「已经关了」而漏关。对照：dsh 的技能根是进程启动参数，不走逐轮开关，其 `enforce_skill_selection` 恒返回 `supported=False`（见 [dsh 基座](dsh-backend.md)）。

## CodexConversationHub：消费者模型的会话边界

`CodexConversationHub` 在 `CodexAgent` 之上做并发对话会话中心：一个 `task_id` = 一个对话会话，`submit()` 立即返回 conv_id，`send()` 追加追问，信号量（`max_concurrent`，默认 5）控制全局并发轮次上限。`stream()` 是普通方法（立即校验并返回异步迭代器）而非 async 生成器——后者会把参数错误推迟到首次迭代才暴露；流式块缓存在会话内、订阅者各持独立游标（`stream_cond` 条件变量唤醒），跑完再订阅也拿得到全量、多订阅者互不抢消费。

**两条路径的边界是本组件最重要的语义**：

| | 非流式会话 | 流式会话（stream=True） |
|---|---|---|
| 线程形态 | 持久 codex 线程（`agent.session()`，多轮保留上下文） | **ephemeral 单轮**（走 `agent.stream()`，跑完即关闭） |
| 追加 | `send()` 排队接续执行器 | **不支持 send**（抛错）；多轮流式需未来扩展 |
| 输出 | `history` / `result()` 取问答历史 | 块缓存 + 订阅者各自游标（`hub.stream()`），跑完再订阅也拿得到全量 |
| token 指标 | 不精确统计 | done 块携带权威 usage |

会话级参数（model/effort/sandbox/approval_mode/cwd/developer_instructions）在 `submit()` 时定下、两条路径都透传——流式路径漏传 sandbox 会让 `workspace_write` 静默退回默认，落盘任务变成「模型说写好了但文件不存在」。`_convs` 有 `max_conversations`（默认 500）上限，超限时 `_reap_oldest` 只回收 CLOSED 或空闲零排队的会话（含 reserve 预留，稳态不超上限），被回收的 conv_id 再 `send()`/`result()` 报「未知会话」。`ConversationResult.session_error` 承载**会话级**失败原因（`_session_loop` 里 session/线程建立失败时 history 为空，光看 turns 会误读成「正常但没输出」）。`close_all()` 先投 `_CLOSE` 哨兵、带兜底超时强取消卡住的执行器，防应用关闭永久挂起。

## 守护测试（现状口径）

与本链路相关的测试引用（以当前仓库为准）：

- [test_lazy_import.py](../../tests/test_lazy_import.py)：子进程隔离验证「`import agent_harness` 不拉 SDK、不要求 Django；无 SDK 环境下 `create_default_registry()` / 能力查询 / `resolve_backend()` 可用」，另有包身份检查防止测到别处副本。
- [test_v040.py](../../tests/test_v040.py)：`TestIterSessionEvents` 守护 `stream_events` 原生优先 / 旧 `stream()` 回落；`TestSkillSelection` 守护逐轮收敛语义（未选中与系统技能默认关闭、`keep_system_skills`、`enabled` 字段缺失按开启、RPC 失败与切换失败降级、dsh 恒 `supported=False`）；`TestSessionSkillsTiming` 守护 `skills_at_session_start=False` 时 SessionManager 不向 codex 下发 `session(skills=...)`。
- [test_public_api.py](../../tests/test_public_api.py)：公共 API 稳定性守卫——`AgentEvent` wire 往返无损、`EventType` wire 值稳定（`stream_events()` 归一目标的协议口径）、`HarnessError` 异常层级与 `kind` 不漂移。

## 关联页面

- [架构总览](../architecture/overview.md)：分层结构与惰性 SDK 加载规则（codex 适配层与引擎包在其中的位置）
<!-- openwiki: broken internal link [../concepts/configuration.md] file "../concepts/configuration.md" does not exist. Fix the href or restore the target, then delete this comment. -->
- [Configuration](../concepts/configuration.md)：接入点配置 dict 的字段来源与约定键（MCP 三键、extra、user_input_handler）
<!-- openwiki: broken internal link [../concepts/event-protocol.md] file "../concepts/event-protocol.md" does not exist. Fix the href or restore the target, then delete this comment. -->
- [统一事件协议 v1](../concepts/event-protocol.md)：`stream_events()` 归一目标 `AgentEvent` 的协议口径
- [dsh 基座](dsh-backend.md)：另一基座的对照实现（MCP 的 sse 端点由 dsh 承接）
