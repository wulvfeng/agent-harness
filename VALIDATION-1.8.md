# agent-harness 1.8.0 Native 模型来源验收记录

- 日期：2026-12-25
- 范围：`E:/Desktop/GitHub/agent-harness`（未修改外部项目、全局配置或正式账号，未执行 Git 提交/推送/发布）
- 版本：`pyproject.toml` / `agent_harness.__version__` / CHANGELOG 均为 `1.8.0`（未发布工作版本）
- 本次未手工修改 `openwiki/` 生成页面；工作区原有 openwiki 改动保持原样。

**SDK 版本口径（勿混淆）**：

| 口径 | 版本 |
|---|---|
| 项目依赖锁定（`pyproject.toml`） | `openai-codex==0.179.0`、`openai-codex-cli-bin==0.179.0`、`deepseek-harness-sdk==0.3.0rc2`、`deepseek-harness-runtime-bin==0.3.0rc2` |
| 本机全局实际安装（首次验收时） | `deepseek-harness-sdk` / `runtime-bin` 0.2.1rc2；未安装 `openai-codex` |
| 历史验证版本 | DSH 0.2.1rc2 / 0.2.2rc2 / 0.3.0rc2；Codex 0.179.0 |
| 第一轮审核复核契约验证版本 | `openai-codex==0.179.0`、`deepseek-harness-sdk==0.3.0rc2`（仅构造真实配置对象，未启动真实账号/模型请求） |
| 第一轮审核复核运行时验证 | 本地 fake SDK + 真实 `DeepSeekHarnessConfig` 构造（mock `start`）；无真实官方账号端到端 |

## 1. 环境

| 项目 | 版本/路径 |
|---|---|
| Python | 3.12.10（`D:/Py312/python.exe`） |
| 已安装扩展 | agent-client-protocol 1.1.0、httpx 0.28.1、deepseek-harness-sdk / runtime-bin 0.2.1rc2、pydantic 2.14.1 |
| Codex SDK | 本机未安装 `openai-codex`；下载 `openai-codex==0.179.0` wheel 仅用于只读源码核对与 `CodexConfig` 构造验证（未执行登录/模型调用） |
| 真实 DSH | 0.2.1rc2（SDK + 运行时；握手探针使用临时 DSH_HOME） |
| 网络/账号 | 测试不访问网络、不登录、不发送真实模型请求 |

## 2. 自动化测试

修改前基线（完整环境）：

```powershell
$env:PYTHONPATH = "src"
& D:/Py312/python.exe -B -m unittest discover -s tests -t .
# Ran 835 tests — OK (skipped=16)
```

修改后（完整环境）：

```powershell
$env:PYTHONPATH = "src"
& D:/Py312/python.exe -B -m unittest discover -s tests -t .
# Ran 883 tests in 270.477s — OK (skipped=16)
```

新增 48 项（`tests/test_native_model_source.py` 34 + `tests/test_native_model_source_lifecycle.py` 14）：
model_source 解析 / 非法值 / 能力查询 / 第三方兼容；native Codex 配置过滤、MCP 保留、
check_auth 映射与超时/脱敏；DSH native 清理包内默认值、显式 model、冲突、patch 缓存目录、
spawn 参数捕获、portable 防护；ACP 原生 env 白名单、dsh-acp 默认 home、冲突拒绝；
SessionState 序列化；SessionManager 模式切换与身份校验；RuntimePool / TaskAgentScope 重建。

## 3. 真实 SDK 的无副作用探针

### Codex SDK 0.179.0（仅构造，不启动 app-server）

- 读取真实 `CodexConfig` / `AsyncCodex.account()` / `GetAccountResponse` 源码，确认字段名。
- 用真实 `openai_codex.client.CodexConfig` 构造 native agent：`config_overrides` 中只有
  `sandbox_mode`、`web_search`、可选 `model=...` 与 MCP 覆盖；没有 `model_provider` /
  `model_providers.*` / API key env；`env` 只有显式 `CODEX_HOME` 与 MCP env。
- `account()` 调用需要真实 Codex CLI / 登录态，本机未安装 CLI，未执行；由假 SDK 单测覆盖映射。

### DSH SDK 0.2.1rc2（真实 initialize 握手，无模型请求）

- 使用临时 DSH_HOME、临时 cwd、无 DEEPSEEK_API_KEY / DEEPSEEK_BASE_URL 环境；
  `build_dsh_agent(config={'model_source':'native','dsh_home':...})` 的 `_spawn_blocking`
  真实启动并完成 initialize 握手：`NATIVE_DSH_HANDSHAKE_OK`。
- 临时 DSH_HOME 下未生成 `patches/`；stream-bridge 等 patch 写入
  `AGENT_HARNESS_CACHE_DIR/dsh-patches/<home摘要>`。
- 未发送 prompt，因此真实账号可用性与计费未验证。

## 4. Wheel

```powershell
& D:/Py312/python.exe -m build --wheel --outdir dist
# Successfully built agent_harness-1.8.0-py3-none-any.whl  (62 entries)
```

在临时 venv 中 `pip install --no-deps dist/agent_harness-1.8.0-py3-none-any.whl` 后：
`import agent_harness` 成功（`__version__ == '1.8.0'`，来源为 site-packages），
`openai_codex / deepseek_harness / acp / httpx` 均未被强制加载；默认 / 扩展注册表
能力查询与 `ModelSource` / `AuthStatus` 导出正常。wheel 含 `agent_harness/auth.py`、
`agent_harness/model_source.py` 与 DSH JS 资源。

## 5. 文档 / 示例

- README 新增「Native 原生模型配置模式（1.8.0）」章节、能力矩阵行、稳定性表行。
- CHANGELOG 新增 1.8.0 条目；pyproject / `__version__` 同步。
- `examples/native_model_source.py`：已执行 `capabilities`、`identity`、`auth dsh`、`auth acp`；
  `auth codex` / 实际 `native ... --prompt` 因本机无 Codex SDK 或涉及真实模型调用，未执行。

## 6. 未验证 / 已知限制

- 未授权且未执行：真实 ChatGPT / Codex 账号登录态端到端、DSH 真实账号端到端、Gemini CLI
  等第三方 ACP 端到端、真实 LLM 付费调用。
- DSH 锁定 SDK 0.3.0rc2 的 `DeepSeekHarnessConfig` 仍默认
  `provider="deepseek-official"` / `model="deepseek-v4-flash"`，没有 profile 默认模型查询
  接口；probe 使用 SDK 自身默认值，不解析 profile 的 `agent-default-model`。
- DSH / ACP / LLM 的 check_auth 返回 unsupported（无可靠官方状态查询）；Codex 依赖
  `account/read` 的如实返回。
- 同一原生 home 内切换账号不会自动读取凭据文件来识别；使用显式 `runtime_identity` /
  `config_fp` / `native_identity` 或隔离 home。

## 7. 第一轮审核问题修复复核（本轮）

- **测试基线**：审核基线 `883 tests OK (skipped=16)` → 本轮 `926 tests OK (skipped=16)`，
  新增 43 项回归（上一轮审核修复 39 项 + 本轮补充 4 项），无删除/放宽/新增跳过。
- **P1-1**：`SessionManager` / `TaskAgentScope` / `RuntimePool` / `ConversationRunner` /
  `TurnRequest.runtime_identity` 统一走 `identity.effective_runtime_identity` /
  `runtime_cache_identity` / `resolve_pool_fingerprint` 幂等合并。account-a → account-b 的
  Runtime 创建/关闭次数 `1 → 1 → 2`（旧 Runtime 关闭 1 次，新 Runtime 启动 1 次）。
- **P1-2**：按后端保留变量集合校验 `mcp_env` / `extra_env` / `acp.env`，按大写比较兼容
  Windows 大小写；仅报字段名不回显值；`DOCS_TOKEN` / `GITHUB_PAT` /
  `DATABASE_PASSWORD` / `SEARCH_SERVICE_API_KEY` 正常传递。
- **P1-3**：`effective_native_codex_home` / `effective_native_dsh_home` 统一解析 str / Path /
  os.PathLike / 相对路径 / 环境变量 / 官方默认，多来源不同目录报配置冲突；本轮修复直接
  构造 `DshRuntime` 时 `_session_home` / `_validate_environment` / `_patch_dir` / spawn
  参数与统一 Home 不一致的问题。
- **P2-1**：`_without_custom_model_source` 在身份规范化层等价化「省略」与「显式 custom」，
  六后端 `resolve_runtime_identity` 与 `resolve_pool_fingerprint` 与 Git HEAD 1.7.0 基准
  逐项一致，且不修改原始 config。
- **P3-1**：README / CHANGELOG / 本记录已区分项目锁定版本（0.3.0rc2 / 0.179.0）、本机实际
  安装（曾为 0.2.1rc2）、历史验证版本与本轮契约验证版本。
- **锁定 SDK 契约验证**：`openai-codex==0.179.0` 的真实 `CodexConfig` 与
  `deepseek-harness-sdk==0.3.0rc2` 的真实 `DeepSeekHarnessConfig` 均通过构造验证：
  native 下 `CODEX_HOME` / `DSH_HOME` 与身份解析一致，正常 MCP env 保留，保留变量冲突
  拒绝且不泄露值；`DeepSeekHarnessConfig()` 默认 `deepseek-official` /
  `deepseek-v4-flash`。未启动真实子进程、未登录、未发送模型请求。

## 8. 第二轮审核问题修复复核（本轮）

- **测试基线**：第一轮修复后 `926 tests OK (skipped=16)` → 本轮
  `955 tests OK (skipped=16)`，新增 29 项回归（`tests/test_native_round2_review.py`），
  并更新 2 处因本轮规范明确改变行为的旧断言（池指纹结构化格式、显式 Home 优先级），
  无删除测试、无放宽覆盖、无新增跳过。
- **P1-1 工厂 overrides 覆盖 Native**：统一 `resolve_factory_model_source` /
  `validate_factory_overrides`；`model_source` 正式入口是 `config`，工厂参数冲突或非法值
  抛 `HarnessConfigError`（不回显值），native 下 `dsh_home` / `model_catalog` / 认证字段 /
  保留 env 冲突拒绝；`build_agent` 与 `build_dsh_agent` 均无法绕过，官方目录 portable
  导出返回空、导入拒绝。
- **P2-1 Native Home 优先级**：显式 Home > 宿主官方环境变量 > 官方默认；宿主环境变量
  属于默认配置发现，可被显式配置覆盖且不修改 `os.environ`；多个显式来源不同目录仍报
  配置冲突；被覆盖的宿主 Home 不再影响身份计算（含 CODEX_HOME / DSH_HOME 互串修复）。
- **P2-2 启动失败清理**：`TaskAgentScope` 对构造成功但 start 失败/超时/取消的实例执行
  带超时的 `close()`（shield + detach + 异常消费），保留原始异常与取消语义；`close()`
  与进行中的 `start()` 持锁互斥；账号切换时旧 Runtime 仍按生命周期关闭，失败实例不进
  缓存、不回退旧账号；Codex 半启动 client 就地回收。
- **P2-3 池身份字段语义**：native / 扩展后端池指纹改为 `pool2:<结构化JSON摘要>`，调用链
  内以 `ResolvedIdentity` 传递已计算身份；custom codex/dsh 的 1.7.0 指纹与外部 `config_fp`
  语义逐字不变；六后端 `resolve_runtime_identity` 与 Git HEAD 1.7.0 基准逐项一致。
- **锁定 SDK 契约验证**：`openai-codex==0.179.0`（`CodexConfig`）与
  `deepseek-harness-sdk==0.3.0rc2`（`DeepSeekHarnessConfig`）通过最终配置对象构造验证：
  显式 Home 优先于宿主环境变量且身份一致，正常 MCP env 保留，工厂冲突拒绝且不泄露值，
  native portable 导出为空、官方 Profile 文件未被改动。仍为契约验证，非真实账号端到端。
- **Wheel**：`dist/agent_harness-1.8.0-py3-none-any.whl`（58 entries 与源码逐字节一致），
  独立导入并验证关键行为通过。

## 9. 第三轮审核问题修复复核（本轮）

- **测试基线**：第二轮 `926 tests OK (skipped=16)` → 第三轮 `955 tests OK (skipped=16)`
  → 本轮 `980 tests OK (skipped=16)`，新增 25 项回归
  （`tests/test_native_round3_review.py`）；并发与取消测试连续 5 次复跑全部 OK。
- **P1-1 工厂 Home 参数**：`consume_framework_kwargs` 统一合并 config / 工厂 kwargs /
  嵌套显式 Home，显式 Home 优先于宿主环境变量；`TaskAgentScope` 用有效配置计算身份，
  工厂参数切换 Home 时旧 Runtime 关闭 1 次、新 Runtime 创建 1 次；native portable 导出
  为空、导入拒绝；真实 `DeepSeekHarnessConfig.dsh_home` 与有效 Home 一致。
- **P2-1 有界关闭**：`start()` 永久等待 Event 时 `close()` 在 0.5s 内完成且
  `runtime.closed=1`、`_initializing=0`、`_bg_tasks=0`；忽略取消的 SDK 也不阻塞关闭，
  由后台集合可靠持有；`close()` 与 `start()` 并发、多 backend 并发、多 `close()` 并发、
  Pool 回收初始化中的 manager 均通过。
- **P2-2 取消来源**：`start()` ValueError + `close()` 自身 `CancelledError` 时上层收到
  `ValueError` 且 `cancelling()==0`；外部取消正常传播；超时/再次取消均保留异常链，
  无重复关闭、无未管理后台任务。
- **P2-3 六后端重复 model_source**：六内置后端对省略、显式 custom、custom+custom、
  native+native、冲突值、非法值、枚举、acp.model_source 等组合行为一致，无下层 TypeError；
  llm 拒绝 native；第三方适配器合法 kwargs 不受影响。
- **锁定 SDK 契约验证**：`openai-codex==0.179.0` 真实 `CodexConfig.env` 与
  `deepseek-harness-sdk==0.3.0rc2` 真实 `DeepSeekHarnessConfig` 通过工厂 Home 参数、
  重复 model_source、正常 MCP env、portable 保护与冲突拒绝验证；未启动真实子进程、
  未登录、未发送模型请求。
- **历史兼容边界**：六后端 `resolve_runtime_identity` 与 Git HEAD 1.7.0 逐字一致；
  codex/dsh custom 的 `resolve_pool_fingerprint` 与 1.7.0 一致；ACP 系列与 LLM 的
  `pool2:` 指纹自第二轮起为结构化摘要，与 1.7.0 旧拼接值不同。
- **技术限制**：完全忽略取消的第三方 Python 协程无法被强制终止；`close()` 的有界等待
  仅保证自身返回并可靠托管后台任务，不保证该 SDK 立即释放底层资源。

## 10. 第四轮审核问题修复复核（本轮）

- **测试基线**：第三轮 `980 tests OK (skipped=16)` → 本轮
  `1008 tests OK (skipped=16)`，新增 28 项回归
  （`tests/test_native_round4_review.py`）；核心并发测试连续 20 轮 0 失败。
- **P1-1 并发身份隔离**：`_InitState` 关联有效身份（model_source、
  `canonical_config_digest(effective_config)`、`runtime_cache_identity`）；同身份共享
  初始化，不同身份并发初始化明确抛 `HarnessError`，真实 DshRuntime 工厂回归验证
  `requested A B → actual A + HarnessError`，不再出现 `A A same=True`。
- **P1-2 等待者取消隔离**：共享任务通过 `asyncio.shield` 等待并维护 `waiters` 计数；
  取消第 2/第 1/3 取 2/全部等待者均通过，存活等待者正常获得 Runtime，全部取消后
  Scope 主动取消并托管初始化，废弃任务不回填缓存。
- **P2-1 关闭生命周期**：`_close_task` 唯一共享关闭任务，所有 `close()` 等待该任务；
  审核复现场景（Codex 初始化延迟清理 + DSH 已缓存 + close 被取消 + 重试 close）实测
  `dsh closed=1, scope._agents=[]`；三个并发 close 与全部 close 等待者取消均通过。
- **跨层集成**：SessionManager、RuntimePool、ConversationRunner 的初始化取消、失败
  回收、租约等待取消、不同 owner 并发与相同 key 串行均通过。
- **历史兼容与 SDK 契约**：1.7.0 六后端 Custom 身份/指纹矩阵与锁定 SDK
  `openai-codex==0.179.0` / `deepseek-harness-sdk==0.3.0rc2` 配置契约验证通过。
- **设计边界**：同一 TaskAgentScope 同一 backend 仅支持顺序身份切换和同身份并发共享；
  多账号同时运行必须使用独立 Scope 或独立 RuntimePool 槽位。完全忽略取消的第三方
  协程无法强制终止，仍受 `CLOSE_TIMEOUT` 与后台强引用集合约束。

## 11. 第五轮审核问题修复复核（本轮）

复核日期：2026-12-26。本轮聚焦 `TaskAgentScope` 的 DSH custom 工厂 kwargs 身份（P1）与
`model_source` / Home 等价规范化在并发身份中的应用（P2）。全程未提交/推送/发布，未改
调用方原始 `config`/`kwargs`，未改全局 `os.environ`，只用虚构凭据 `dummy-A` / `dummy-B`。

- **P1 修复前复现与根因**：
  - 新增 `tests/test_native_round5_review.py`（首版 29 个测试方法，不引用任何新增内部
    函数），修复前运行结果：`Ran 29 tests — FAILED (failures=20, errors=10)`。
  - 复现现象：`scope.get("dsh", config={"model": "m"}, api_key="dummy-A")` 后改传
    `api_key="dummy-B"`，顺序调用返回同一 `DshRuntime` 且 `_config["api_key"]` 仍为
    `dummy-A`；并发时不同 key 共享同一初始化任务而非冲突；config 与 kwargs 混合同有效
    key 反而并发冲突。Codex `api_key` kwargs 也被旧缓存静默吞掉。
  - 根因：custom codex/dsh 的 Scope 缓存 `fp` 只取 `config_fingerprint(effective_config)`，
    完全忽略工厂 kwargs；`init_identity` 中的 `canonical_config_digest(effective_config)`
    又未规范化 `model_source` / Home 等价形式。用 `git archive HEAD` 提取的 1.7.0 源码在
    独立子进程同样复现：1.7.0 中 A→B 两次 `get` 返回 `same_instance=True, start_calls=1,
    a2_key="dummy-A"`，证明为 1.7.0 历史遗留缺陷。
- **设计修复（不改公共解析口径）**：
  1. `backends/dsh.py`：将 `build_dsh_agent` 合并逻辑原样抽为纯计算函数
     `_resolve_dsh_factory_config`（不构造/启动 Runtime、不 import SDK），工厂本身调用它，
     保证“身份看到的合并结果”与“运行时实际使用的配置”同源。
  2. `registry.py`：给默认注册表内置闭包打 `_builtin_backend = "codex" / "dsh"` 标记。
     Scope 仅对内置 DSH 工厂（默认 registry 或标记工厂）使用真实合并投影；第三方用
     `"dsh"` 名注册的自定义工厂不套用内置合并。
  3. `identity.py`：新增 `normalize_identity_config` 与 `compute_scope_identities`；
     `scope.py` 统一通过它计算 `fp`（缓存复用）与 `cfg_digest`（并发 `init_identity` 一部分）。
     第 4 轮 `_InitState` / `asyncio.shield` / waiters 计数 / `_close_task` 机制原样保留。
- **参与身份的参数与优先级**：
  - DSH 内置工厂按最终 `merged` 投影参与：`api_key`、`base_url`、`provider`、`api`、
    `model`、`provider_name`、`model_catalog`、`model_context_window`、
    `model_max_output_tokens`、`dsh_home`、`dsh_bin`、`profile`、`reasoning_effort`、
    `max_tokens`、`extra_env`、`mcp_env`、`mcp_servers`、超时/权限/stream/patch_dir 等
    28 个静态运行时键，外加 `model_source` 与宿主 `DEEPSEEK_API_KEY`/`DEEPSEEK_BASE_URL`
    的哈希摘要 `host_auth_env`。
  - 合并优先级与真实工厂一致：kwargs override > `config.extra`（`dsh_home`/`profile`/
    `dsh_bin` 等）> `config` 顶层 > settings/环境默认。`provider_id + protocol` 仅在 config
    转换阶段生成 `provider`/`api`/`model_catalog`；override kwargs 里单独写
    `provider_id`/`protocol` 不会触发转换，对最终路由 inert，故不触发重建。被高优先级
    override 覆盖的低优先级 config 字段变化不进入最终投影，因此不误重建。
  - **不参与身份**：`user_input_handler` / `logger` / `logger_` / `callback` /
    `on_event` / `event_callback` 等动态回调，以及所有 callable 对象；第三方适配器的
    kwargs 不参与身份且原样透传（不吞 `dsh_home` 等参数）。内置非 DSH 五后端的非
    callable 稳定 kwargs 纳入补充摘要，避免未知连接 kwargs 被缓存静默吞掉。
  - **安全**：凭据只进入 SHA-256 摘要，Scope 指纹、`fp`、公共身份与冲突异常文本均不含
    明文 key（冲突异常只报 backend 名与提示，安全校验错误只报字段名）。
- **model_source 与 Home 规范化范围**：
  - 仅处理已知槽位：顶层 `model_source` 与 `acp.model_source`（不递归删除第三方同名业务键）。
    custom 省略与 `"custom"` / `ModelSource.CUSTOM` / `None` / `""` / `"  CuStOm  "` /
    `acp.model_source` 全部等价；native 的 `"native"` / `ModelSource.NATIVE` /
    `"  NaTiVe  "` / 嵌套 string 或 enum 也等价。native 统一收敛为顶层 `"native"`。
  - Home：规范化 `os.fspath`/`Path`、相对路径转绝对路径并统一分隔符、`normcase` 大小写。
    native 已确认一致的显式 Home 来源（顶层、`extra.dsh_home`、后端支持的 `acp` 槽位）
    折叠到单一顶层规范槽位；custom 或来源冲突时只归一各槽位值、绝不合并不同目录。
    `config=None`（非 dict）原样返回，与 `config={}` 并发身份仍区分；非法值/冲突仍抛
    `HarnessConfigError`（在创建实例前失败）。
- **六后端等价矩阵**：`tests/test_native_round5_review.py::SixBackendEquivalenceMatrixTests`
  覆盖 `codex` / `dsh` / `codex-acp` / `dsh-acp` / `acp` / `llm` 的 custom 变体矩阵与五后端
  native 变体矩阵，每对变体验证：正向顺序复用、反向顺序复用、第 1 个初始化中第 2 个进入
  （共享同一任务/实例）、第 2 个初始化中第 1 个进入（两种交错）、RuntimePool 指纹、
  Runtime Identity、不修改输入 config。Home 矩阵覆盖 `str`/`Path`、大小写/分隔符、顶层/
  合法嵌套/工厂 kw；`llm` 对 `"native"` / `ModelSource.NATIVE` / `" NATIVE "` 均抛
  `HarnessUnsupportedCapabilityError`；`model_source` 不支持 native 的能力错误也覆盖。
- **生命周期与失败恢复计数**（真实 `DshRuntime` 工厂，仅 mock `start`）：
  - 同有效配置顺序/并发复用：创建 1、start 1；key A→B→A：创建 3、每次旧实例关闭 1 次、
    累计 close 3（Scope 退出再兜底校验无重复关闭）；动态参数变更：创建 1、close 仅退出时 1。
  - 切换新 key 的 `start` 失败：不回退旧实例、不污染缓存；随后合法请求可新建成功。
    取消其中一个并发等待者不影响存活等待者拿到新实例；并发切换与 `Scope.close()` 竞争
    后无残留任务/后台清理悬挂。敏感 key 不出现在异常文本。
- **锁定 SDK 契约验证**：独立子进程把 uv 缓存中锁定版本的 `site-packages` 放到
  `PYTHONPATH` 最前（可用 `AH_LOCKED_DSH_SITE` 指定），断言
  `importlib.metadata.version("deepseek-harness-sdk") == "0.3.0rc2"`，仅 mock
  `DeepSeekHarness.start`（不拉起子进程）：
  - 内置路由：工厂 kw `api_key="dummy-B"` 最终落到 `DeepSeekHarnessConfig.api_key == "dummy-B"`，
    且 `harness.client.config.env` 中 `DEEPSEEK_API_KEY` 与 `GEN_ENDPOINT_API_KEY` 均为 `dummy-B`；
  - 自定义声明式路由（`provider_id="my-gw"`, `protocol="openai-chat"`）：`config.provider`
    为 `"my-gw"`，凭据通过 `GEN_ENDPOINT_API_KEY == "dummy-A"` 传给子进程环境；
  - config `api_key="dummy-A"` + kw `api_key="dummy-B"`：`DeepSeekHarnessConfig.api_key` 与
    `DEEPSEEK_API_KEY` 均为 `"dummy-B"`。测试子进程临时目录已通过 `TemporaryDirectory`
    + `atexit` 自动清理。
- **测试统计与全量回归**：
  - 基线（第四轮后）：`1008 tests OK (skipped=16)`；本轮新增 30 项 → 最终全量：
    `Ran 1038 tests in 338.041s` → **`OK (skipped=16)`，`FULL_EXIT=0`**
    （`PYTHONPATH=src D:/Py312/python.exe -B -m unittest discover -s tests -t .`）。
    0 慢任务告警、0 unclosed 告警、0 Task was destroyed 告警。跳过数与基线一致。
  - Native 相关：第 1～4 轮 Native 测试套件合计 **173** 项（与基线 173 完全一致）；
    第 5 轮 30 项亦全部围绕 custom/native `model_source` 与连接身份，相关合计 203 项。
  - 并发重复：第 4 轮 `ConcurrentIdentityIsolationTests`、
    `WaiterCancellationIsolationTests`、`ScopeCloseLifecycleTests` 与第 5 轮
    `DshKwargsConcurrentTests` 每轮 30 项，独立重复 **20 轮 = 600 次执行，0 失败、
    0 错误、0 残留存活非当前线程**（耗时约 13.0s）。
  - 首轮全量曾出现 1 个测试自身 error（`test_codex_connection_kwargs_fail_fast...` 在
    补路径前导入 `agent_harness.codex.service`，而 `D:/Py312` 未装 `openai_codex`）；
    已改写为不依赖可选 SDK 的同签名假工厂测试，并消除了硬编码 uv 缓存路径与全局
    `sys.modules` 污染风险。
- **1.7.0（`git archive HEAD`）历史对照**（独立子进程只读对比，解压目录用后已删除）：
  - Git HEAD 确认为 `1.7.0`（无 `agent_harness.model_source` 模块，`Scope` 缓存用
    `resolve_runtime_identity` 故忽略 kwargs）。
  - 48 组无 `model_source` 传统配置的 `resolve_runtime_identity` 与 `config_fingerprint`
    两版 **0 差异**；其中 codex/dsh custom 的 32 个 `resolve_pool_fingerprint`（含外部
    `config_fp` / `runtime_identity` 组合）与 1.7.0 **0 差异**；扩展后端 64 个池指纹均为
    第二轮起既定 `pool2:` 结构化格式（README/CHANGELOG 已声明的兼容边界）。
  - 1.8.0 内部 native 5 后端 × 4 种等价变体（enum/空白大小写/嵌套 string/嵌套 enum）与
    canonical native 公共 `resolve_runtime_identity` 全部相等；custom 6 种等价写法也全部
    等于省略 `model_source` 时的身份。
- **交付物 wheel 复核**：用本地 hatchling 无隔离构建
  `dist/agent_harness-1.8.0-py3-none-any.whl`（大小 `380163` 字节，SHA256
  `ed18a8f827b78c271c71387fab25565416a2556c6dede9695989690ee876c7a7`）：
  - 包内 **57 个 `.py` 与 `src/agent_harness` 逐字节一致**（0 差异、双向 0 缺失）；
  - 解压到临时目录并在隔离子进程（不含仓库 `src`）中导入：`__version__ == "1.8.0"`、
    路径来自该 wheel、`sys.modules` 中无 `openai_codex` / `deepseek_harness`；
    针对 wheel 执行 `TestLazyImports` + `test_native_review_identity` +
    `test_native_round4_review` + `test_native_round5_review` 共 **75 项 OK**。
    （`TestPackageIdentity.test_imported_package_comes_from_this_project` 专用于断言
    源码树测试来自 `src/`，对安装包不适用，故刻意测试 wheel 时未纳入。）
- **未验证路径与限制**：
  - 未做真实官方账号登录、真实付费模型请求或真实子进程拉起的账号切换端到端验证；
    凭据传递位置通过锁定 SDK `DeepSeekHarnessConfig` 与 `HarnessClient` env 构造验证。
  - 动态 kwargs 参数（如自定义非名单回调对象、非内置后端对象参数）不参与缓存身份，
    沿用 1.7.0 兼容语义；同一 Scope 不同身份并发初始化仍拒绝（`HarnessError`），
    多账号并行需使用独立 Scope。
  - `openwiki/` 页面未手工改动；版本保持 `1.8.0`（未发布）；未执行任何 Git 提交/推送。

## 12. 第六轮审核问题修复复核（本轮）

复核日期：2026-12-26。本轮严格限定为两个确认问题：P1-1 默认实例（首次 `config=None`
无身份参数创建，`old_fp=""`）错误复用到后续显式配置；P1-2 DSH Custom 工厂 `dsh_home`
优先级被 `consume_framework_kwargs` 提前并入顶层后被 `config.extra.dsh_home` 反压。

- **修复前独立复现**：
  - 新增 `tests/test_native_round6_review.py`（35 个测试方法，仅引用已有公开/内部接口），
    在未修改任何源码状态下运行（临时目录均在仓库根下自动清理，无跨盘 relpath 问题）：
    `Ran 35 tests in 7.113s — FAILED (failures=29, errors=3)`。
  - P1-1 实际表现：`scope.get("dsh")` 后再 `scope.get("dsh", api_key="dummy-B")`，
    `agent_a is agent_b == True`、`b._config["api_key"]` 未变成 `"dummy-B"`、`start` 未对新
    key 调用；`config={"api_key":"dummy-B"}`、`model`、`base_url`、`provider` 同理被忽略；
    `codex`/`codex-acp`/`dsh-acp`/`acp`/`llm` 及第三方假工厂在通用 Scope 分支同样存在
    `None → 显式 config` 被吞问题。`scope.get("dsh", api_key="dummy-B")` 启动失败的测试
    因从未切换到新 key 而报 `RuntimeError not raised`；3 个并发/取消/关闭测试因新 key 的
    `start` 从未进入而在等待 `entered_b` 处超时（TimeoutError，记录为 error），属同一根因。
  - P1-2 实际表现：`config={"extra":{"dsh_home":A}}` + kw `dsh_home=C` 实际落到 A
    （`Path('.../home-b') != Path('.../home-c')` 断言失败）；9 宫格中第 7、8 行（工厂 kw
    与 extra 同时给出且不同）全部失败；低优先级变化触发误重建、跨入口等价 Home 不共享。
  - 锁定 `0.3.0rc2` 子进程同步复现 SDK `DeepSeekHarnessConfig.dsh_home` 落在 `home-b` 而非
    工厂指定的 `home-c`。测试编写中两处脚本自身问题（Windows 下 chdir 锁住临时目录导致
    清理权限错、Codex 夹具 registry 漏注册 dsh）已在复现基线记录前修正，最终修复前干净
    基线即上述 `failures=29, errors=3`（3 个 error 均为等待新 key `start` 超时）。
- **根因与最小修复方式**：
  1. P1-1 根因：`Scope.get` 复用条件 `not (fp and old_fp and fp != old_fp)` 把“新请求有显式
     配置（`fp` 非空）但旧实例未指定配置（`old_fp=""`）”误判为可复用。修复：新增内部函数
     `identity.scope_request_reuses_cached`（未加入 `__all__`，非公共 API），仅改 `Scope.get`
     缓存命中判断，不动 `fp`/`cfg_digest` 计算与并发 `init_identity`：
     - 新请求 `fp` 为空（未指定配置或仅动态回调）→ 兼容复用；
     - 新旧 `fp` 均非空 → 相等才复用；
     - `old_fp` 为空且新 `fp` 非空 → 仅在与默认实例最终运行时配置可证等价时复用：
       内置 Custom DSH 比较最终 merged 投影摘要与 `config=None` 默认投影摘要（因此 `{}`、
       仅默认 `model_source` 复用，而任何不同连接/模型/Home/env 配置重建）；通用分支仅当
       规范化配置为空字典且无 `kw_digest`/`runtime_identity` 时复用，否则重建。
     - 上层检查：`SessionManager` 直接调用 `TaskAgentScope.get`（`session.py`），自动继承
       本修复；`RuntimePool` 的 `config_fp` 是调用方显式传入的槽位维度，契约不同，未改动；
       `ConversationRunner` 经 Pool/Session 链路使用，未改其逻辑。
  2. P1-2 根因：`consume_framework_kwargs` 把 `kwargs["dsh_home"]` 弹出并合入顶层
     `config["dsh_home"]`，丢失了“工厂最高优先级”来源信息，随后 `_merge_endpoint_config`
     用 `extra.dsh_home` 覆盖顶层 `dsh_home`；且 `build_agent`/`build_dsh_agent` 会二次调用，
     第一次后无法恢复来源优先级。修复：在 `consume_framework_kwargs` 的 `key == "dsh"`
     且非 native 分支，当工厂 `dsh_home` 非空（`_present`）时，保留顶层为工厂值（`PathLike`
     转 `os.fsdecode(os.fspath(...))` 的 `str`），并从拷贝的 `extra` 中 `pop("dsh_home")`。
     `extra` 其余键（如 `profile`）保留；空串/`None` 工厂 Home 走原 `_blank_to_none` 忽略逻辑，
     不产生空目录覆盖；Native 分支完全未动。
- **源码与测试文件清单（本轮）**：
  - 修改源码：`src/agent_harness/scope.py`、`src/agent_harness/identity.py`、
    `src/agent_harness/model_source.py`。
  - 新增测试：`tests/test_native_round6_review.py`（35 项）。
  - 修改文档：`README.md`、`CHANGELOG.md`、`VALIDATION-1.8.md`。
  - 未修改任何已有测试的预期或数量，未新增 skip；`pyproject.toml` 版本仍为 `1.8.0`。
- **测试与验证汇总**：
  - 第 6 轮新增测试：修复后 **35/35 OK**（约 1.05s）；分别以 `tests.test_native_round6_review`
    包模式与 `test_native_round6_review` 顶层模块模式运行均 OK。
  - 前 1～5 轮 Native 基线口径单独运行：**`Ran 203 tests in 7.386s — OK`**（全量中也全部包含）。
    第 6 轮 35 项亦全部涉及 custom/native model_source 或 Home 身份语义。
  - 相邻 Scope/生命周期回归（第 1～5 轮 Native + `test_lazy_import` + `test_v040`）：
    **`Ran 222 tests — OK`**。
  - 完整测试基线（第 5 轮后）：`1038 OK (skipped=16)`；本轮 +35 后最终全量：
    **`Ran 1073 tests in 305.767s — OK (skipped=16)`，`FULL_EXIT=0`**（无减少测试、无新增跳过；
    日志无慢任务、无 unclosed、无 Task was destroyed 告警；该次运行对应最终定稿文件字节）。
  - 并发重复：第 6 轮并发切换/方向兼容/有效 Home 并发 + 第 5 轮 `DshKwargsConcurrentTests`
    + 第 4 轮 `ConcurrentIdentityIsolationTests`、`WaiterCancellationIsolationTests`，
    每轮 38 项连续 **20 轮 = 760 次执行，0 失败、0 错误、0 残留存活非当前线程**（约 54.7s）。
  - **1.7.0（`git archive HEAD`）历史对照**（独立临时目录，用后已删除）：
    - 9 组 Home 组合中 8 组（含工厂 kw 或 extra Home 的全部组合）与 1.7.0 完全相同；
      仅“只有顶层 `config.dsh_home`”一行在 1.7.0 不识别顶层 Home 而回落默认目录，而
      1.8.0 前几轮已新增顶层 `config.dsh_home` 支持（本轮 4.4 情况四要求为 A），符合预期。
    - `build_agent` 与直接 `build_dsh_agent` 的 `_session_home()` 9/9 一致。
    - 相同路径字符串的 36 组传统配置（6 后端 × 6 配置）：`resolve_runtime_identity` 与
      `config_fingerprint` 全部 **0 差异**，codex/dsh custom 的 `resolve_pool_fingerprint`
      全部 **0 差异**，ACP/LLM 池指纹为既定 `pool2:`。
    - 默认目录选择：`build_dsh_agent` 无 Home 时 `_session_home()` 名称与 `GEN_DSH_HOME`/
      settings 默认发现逻辑在 1.7.0 与 1.8.0 一致（`_read_settings` 未改动）。
    - 1.7.0 对照复现 P1-1：`config=None` → kw `api_key=dummy-B` 在 1.7.0 返回
      `same=True, b_key=None, start_calls=1`（历史缺陷实证）；1.8.0 返回
      `same=False, b_key="dummy-B", start_calls=2`（已修复）。
  - **锁定 SDK `deepseek-harness-sdk==0.3.0rc2` 配置契约**（独立子进程，`importlib.metadata`
    断言精确版本，仅 mock `DeepSeekHarness.start`）：
    - 9 宫格 Home 组合逐一验证 `DeepSeekHarnessConfig.dsh_home`、`DshRuntime._session_home()`、
      `build_agent` / `build_dsh_agent` 实际 Home 一致；
    - 组合配置（config `api_key="dummy-A"` + extra Home A + kw `api_key="dummy-B"` + kw Home C）：
      `config.api_key == "dummy-B"`，`client.config.env` 中 `DEEPSEEK_API_KEY` 与
      `GEN_ENDPOINT_API_KEY` 均为 `"dummy-B"`，`dsh_home` 为 C；
    - Scope 层 `extra.dsh_home` A→B（kw C 不变）复用同一实例且 `dsh_home` 为 C。
    - 临时目录在 `with tempfile.TemporaryDirectory` 内使用（子进程内环境变量仅作用于子进程，
      未改父进程全局 `os.environ`），退出自动删除，无残留目录。
  - **Wheel 构建与隔离验证**：
    - 路径：`dist/agent_harness-1.8.0-py3-none-any.whl`（381,151 字节，SHA256
      `f36676d2c6f94f6f1f04b1b7059c4a8fea111752eea708cb81ab703ac6b87f2e`），
      本地 hatchling `--no-isolation` 构建。
    - 包内 57 个 `.py` 与 `src/agent_harness` **逐字节一致**（0 差异、双向 0 缺失）。
    - 解压至临时目录独立子进程导入：`__version__ == "1.8.0"`，路径来自 wheel，
      未预加载 `openai_codex`/`deepseek_harness`；针对 wheel 运行 `TestLazyImports` +
      `test_native_review_identity` + 第 4/5/6 轮全部测试共 **110 项 OK**。
      临时解压目录已删除。
- **未验证路径与剩余限制**：
  - 未执行真实账号登录、真实子进程启动后的模型对话或付费请求；`openai-codex==0.179.0`
    未在 `D:/Py312` 全局安装，本轮 P1-1 非 DSH 后端用自定义注册表假工厂验证通用缓存判断。
  - 并发初始化尚未完成时收到不同身份请求仍按既定策略抛 `HarnessError`（不中断第一个请求）；
    顺序完成后的身份切换会关闭旧实例并重建。`RuntimePool` 的显式 `config_fp` 槽位维度逻辑未改。
  - 默认实例若后续收到 `{}` 或仅默认 `model_source`（与默认实例最终配置等价）则复用而非重建；
    若需强制新实例，调用方可显式给出任意非默认配置或使用独立 Scope。

## 13. 第七轮审核问题修复复核（本轮）

复核日期：2026-12-26。本轮仅修复一个确认问题：默认 Runtime 创建后若系统默认配置变化，
旧默认实例的等价判断错误地重读当前默认配置，导致显式请求新默认 B 时复用了持有旧默认 A 的实例。

- **修复前独立复现**（`tests/test_native_round7_review.py` 首版 27 项，只引用已有接口）：
  - 未修改源码运行结果：`Ran 27 tests in 3.496s — FAILED (failures=14, errors=1)`（1 个 error 为
    并发测试等待新 B 实例 `start` 的 `entered_b` 超时，根因仍是旧默认实例被复用导致未走新 key 启动）。
  - 实测现象（用 `mock.patch.dict(os.environ, ..., clear=True)` 在上下文临时注入虚构默认
    `GEN_DSH_API_KEY=dummy-A` 等，退出自动恢复原环境，并断言 `os.environ` 前后完全相等）：
    默认 A 创建 `scope.get("dsh")` 后默认环境变为 B，再显式 `scope.get("dsh", api_key="dummy-B")`
    返回同一实例且 `_config["api_key"]` 仍为 `"dummy-A"`；`config={"api_key":"dummy-B"}`、
    Home（kw / 顶层 / `extra` 三种）、`model`、`base_url`、组合配置同理失败；锁定
    `0.3.0rc2` 子进程打印 `SCOPE_SAME_INSTANCE True`，SDK `dsh_home` 为 A 而非 B。
  - 另复现“旧实例默认 A、当前默认变 B、显式请求 A”时因重读当前默认 B 导致本应等价复用 A 却
    误重建的问题；定稿第 28 项（切换窗口测试）在源码修复后编写验证。
- **根因**：`scope_request_reuses_cached` 在 `old_fp == ""` 时调用
  `_resolve_dsh_factory_config(config=None, ...)` 重新读取当前环境/settings 默认值生成
  `default_digest`，其正确性依赖于“当前默认 == 旧实例创建时默认”这一不成立的假设。此外若仅
  在 `get()` 入口记录摘要，`build_agent` 构造前异步窗口内默认值漂移会造成摘要与实例配置错位。
- **修复设计与保存位置**：
  - `src/agent_harness/identity.py`：
    1. `compute_scope_identities` 内置 DSH 分支 `proj_digest = canonical_config_digest(proj)`
       始终计算并作为 `cfg_digest` 返回；custom 分支 `fp = proj_digest if has_identity else ""`
       保持 `config=None` 公开 `fp=""` 不变（`init_identity` 中 `fp` 维度仍区分 `None` 与 `{}`）。
    2. 新增内部函数 `scope_instance_effective_digest(backend, instance, fallback_digest, *,
       builtin_dsh=False)`：从实际实例 `instance._config` 经 `_dsh_runtime_projection` 计算
       `canonical_config_digest`，只返回 16 位十六进制摘要字符串。
    3. `scope_request_reuses_cached` 新增可选参数 `cached_effective_digest`；内置 DSH 分支直接
       比较 `cfg_digest == cached_effective_digest`（均非空时），旧快照缺失回退 `fp == old_fp`，
       彻底删除重读当前默认配置的代码；非 DSH 通用分支保持第六轮规则不变。
  - `src/agent_harness/scope.py`：新增私有字典 `self._effective_digests: dict[str, str]`（不新增
    公共 API、不改 `SessionState` 格式、不影响公开指纹格式）。只存 16 位摘要，绝不存明文
    API Key / Token / 环境值或完整 config 字典（测试断言所有值均为 16 位 hex 且不含 dummy 凭据）。
- **如何确保摘要与实际 Runtime 配置一致**：`_initialize_agent` 在 `await instance.start()`
  成功且完成 `self._closed`/`state.abandoned`/`waiters`/`self._initializing.get(target) is state`
  归属校验后、写入缓存时，直接调用 `scope_instance_effective_digest` 读取**已经构造并启动的
  实例自身的 `_config`** 计算摘要（不重新解析默认配置、不重建实例、不启动 SDK、不访问网络、
  不深拷贝回调/SDK 对象）。然后用局部变量 `eff_digest` 与 `_agents`/`_config_fps` 一并写入。
  测试 `test_construction_window_default_change_digest_matches_actual_runtime` 与
  `test_mid_switch_default_change_while_closing_old_instance` 分别用包装 `build_agent` 和
  包装 `_close_old_on_rebuild`（`Event` 同步，零固定 sleep）在“入口解析后、构造前”精确切换
  默认 key A→B，验证缓存摘要跟随实际 Runtime 配置 B 而非入口旧默认 A。
- **生命周期同步点**（与 `_config_fps` 一一对应）：
  - `__init__` 初始化空字典；仅 `start` 成功并通过归属校验后才写入对应 `target` 项。
  - `get` 缓存淘汰旧实例时同处 `pop(target, None)` 移除摘要、`_config_fps`、`_model_sources` 与
    `_agents`；因此切换后新实例启动失败或初始化被取消时，字典中无该 `target` 的摘要残留，也不
    回退旧账号。重试成功后只登记新成功实例的摘要。
  - 废弃旧初始化任务延迟完成时先通过 `state.abandoned` / `is not state` 检查并走
    `_cleanup_failed_start` 关闭自身，绝不写 `_effective_digests` 或覆盖新实例（已用忽略取消
    的旧 X 协程 + 后完成的新 Y 协程确定性验证）。
  - `_do_close` 中 `self._effective_digests.clear()` 与 `_config_fps.clear()` 同步执行；重复
    `close()` 幂等。不同 backend、不同 Scope 实例各自持有独立字典，互不污染。
- **复用 / 重建矩阵验证**（全部通过）：
  - 默认 A → 未指定配置（含默认已变 B 时未指定）：兼容复用；
  - 默认 A（当前默认 A）→ 显式 A / `{}` / 仅默认 custom：复用；
  - 默认 A（当前默认 A）→ 显式 B：重建；
  - 默认 A（当前默认 B）→ 显式 B：重建（本轮核心修复）；
  - 默认 A（当前默认 B）→ 显式 A（merged 与原实例一致）：复用原实例 A；
  - 显式 A → 未指定配置（默认任意）：复用；显式 A → 显式 A：复用；显式 A → 显式 B：重建；
  - Custom ↔ Native：双向均重建。
- **测试与验证汇总**：
  - 第 7 轮新增 **28** 项（首版 27 项修复前 `failures=14, errors=1`；定稿 28 项修复后全部 OK，
    单独运行约 1.3s）。与前 5/6 轮模块合并运行 93+27 等组合均 OK。
  - Native 基线（前 6 轮 Native 相关口径 203 + 35）单独运行：**`Ran 238 tests in 8.670s — OK`**。
  - 相邻第 1～4 轮 Native + `test_lazy_import` + `test_v040`：**`Ran 192 tests — OK`**。
  - 全量回归：基线 `1073 OK (skipped=16)` → 本轮 +28 项 → 最终全量
    **`Ran 1101 tests in 327.403s — OK (skipped=16)`，`FULL_EXIT=0`**（对应当前定稿源码与测试
    文件，自启动后未再改动源码/测试）。慢任务/unclosed/Task was destroyed 告警均为 0。
  - 核心并发与快照重复：每轮 47 项（第 7 轮方向矩阵与快照生命周期 18 项 + 第 6 轮生命周期并发 6
    项 + 第 5 轮 kwargs 并发 8 项 + 第 4 轮身份隔离与取消隔离 15 项），连续 **20 轮 = 940 次执行，
    0 失败、0 错误、0 残留存活非当前线程**（约 62.4s；通过 stdin 内联执行，无脚本文件落盘）。
  - **1.7.0（`git archive HEAD`）兼容对照**：6 后端 × 5 组共 30 组传统配置 `rt_id` / `cfg_fp` /
    codex 与 dsh custom 池指纹 **0 差异**（ACP/LLM 均为 `pool2:`）；4 组 Home 优先级组合
    （`extra` vs kw、顶层 vs extra、仅 extra、仅 kw）与 1.7.0 **完全一致**；未指定配置默认目录
    与“显式 A → 未传 config 复用”在两版均一致。临时归档目录已删除。
  - **锁定 SDK `deepseek-harness-sdk==0.3.0rc2` 验证**（独立子进程断言精确版本，mock
    `DeepSeekHarness.start` 阻止真实子进程启动）：
    - 默认环境 key A/Home A 创建 `ra` → `DeepSeekHarnessConfig` 的 `api_key="dummy-A"`、
      `dsh_home=homeA`、model `model-a`；
    - 默认环境切为 key B/Home B/model-b 后显式请求 B → `rb is ra` 为 False，打印
      `SCOPE_SAME_INSTANCE False`；`rb` 的真实 `DeepSeekHarnessConfig.dsh_home == homeB`、
      `api_key == "dummy-B"`、`model == "model-b"`，client env 中 `DEEPSEEK_API_KEY` 与
      `GEN_ENDPOINT_API_KEY` 均为 `"dummy-B"`；自定义声明式路由（`my-gw`/`openai-chat`）凭据
      仍走 `GEN_ENDPOINT_API_KEY == "dummy-B"` 且 Home 为 `homeB`。子进程 `TemporaryDirectory`
      自动清理，无残留。
  - **Wheel 验证**：`dist/agent_harness-1.8.0-py3-none-any.whl`（382,113 字节，SHA256
    `85b6511416bd23aec169c8e0b43a6b63f71eac6bf5d3f85790824a8ed2ae5442`），本地 hatchling
    `--no-isolation` 重建；包内 **57 个 `.py` 与 `src/agent_harness` 逐字节一致**（0 差异、0 缺失）；
    解压临时目录独立子进程导入（`__version__="1.8.0"`、路径来自 wheel、无预加载 SDK），运行
    `TestLazyImports` + `test_native_review_identity` + 第 5/6/7 轮测试共 **110 项 OK**；临时
    解压目录已删除。
- **未验证路径与边界**：未执行真实官方账号登录/子进程模型对话/付费请求；`openai-codex` 未全局
  安装。本机制不是自动凭据热更新：仅处理调用方显式传入配置时的身份判断；完全未指定新配置时按
  历史兼容复用。SDK 在更晚子进程启动阶段才读取的宿主环境值或外部官方账号文件状态变化不属于
  Runtime `_config` 快照范围（宿主 `DEEPSEEK_API_KEY`/`DEEPSEEK_BASE_URL` 在请求投影中以摘要
  形式参与，其变化通常触发保守重建而非静默复用）。

## 14. 第八轮审核问题修复复核（本轮）

复核日期：2026-12-26。本轮只处理两个问题：P1 DSH Native 完整账号身份被第七轮配置快照判断覆盖；
P2 Windows 默认解码环境下 SDK 子进程测试编码兼容与错误诊断安全。

- **P1 修复前复现**：
  - 内联真实默认注册表 `DshRuntime` 工厂（仅 mock `DshRuntime.start`）实测：同一 Home 的 native
    `runtime_identity="account-A"` → `"account-B"` 返回 `same=True, a._closed=False`；
    `native_identity="X"` → `"Y"` 同样 `same=True, c._closed=False`。
  - 新增 `tests/test_native_round8_review.py`（26 个测试方法，全部使用默认内置 DSH 工厂实际构造
    `DshRuntime`，不换工厂）在未修改源码上运行：`Ran 26 tests — FAILED (failures=14, errors=3)`。
    失败包含 `runtime_identity` A→B→A、`native_identity` A→B、`rt`/`ni` 组合互不抵消、显式身份
    有↔空切换、`ResolvedIdentity` 对象输入、SessionManager 真实链路与并发/生命周期用例；其中
    3 个生命周期 error 为 P1 错误复用导致新 B 实例 `start` 未进入而门控超时。源码修复后首轮
    26 项中 25 项立即通过，仅剩 1 处测试把 `_model_source` 写在 `DshSession` 上的属性名笔误
    （改读 `chat._runtime._model_source`）后即 26/26 OK（26 项定稿单独复跑确认 OK）。
- **P2 修复前复现**：
  - 在 `PYTHONIOENCODING=utf-8`（未强制 `PYTHONUTF8`）的父进程环境下嵌套运行第 7 轮锁定 SDK 测试，
    稳定复现与独立审核完全一致的
    `UnicodeDecodeError: 'gbk' codec can't decode byte 0xaf in position 6: illegal multibyte sequence`
    （reader 线程 GBK 解码子进程 UTF-8 输出失败），随后 `E` / 测试失败。
  - 新测试对未修复 R7 测试模拟 `subprocess.run` 返回 `stdout=None, stderr=None, returncode=7`
    时，原实现错误消息里的 `proc.stdout[-2000:]` / `proc.stderr[-2500:]` 触发
    `TypeError: 'NoneType' object is not subscriptable` 而非带退出码的 `AssertionError`；并验证
    R7 `subprocess.run` 原先未传 `encoding` 参数、`_find_locked_dsh_site` 原先不支持当前 Python
    环境正常安装的锁定版本包（mock 环境 distribution 时返回 None）。
- **P1 最终修复方案（配置快照与完整账号身份两个独立维度）**：
  - `src/agent_harness/identity.py`：新增内部函数 `scope_native_base_fp(backend, effective_config,
    runtime_identity, *, builtin_dsh=False)`，调用既有 `runtime_cache_identity(target,
    normalize_identity_config(effective_config), runtime_identity)`（含 `native_identity` 在内的
    config 规范化摘要、原生 Home、profile/model/env 摘要与 `runtime_identity`；支持
    `ResolvedIdentity` 分支，结构化合并无字符串 `split('|')`，不读 OAuth 凭据文件）。
    `compute_scope_identities` Native 分支改用该函数计算 `base_fp`（公式与原实现完全一致）。
    `scope_request_reuses_cached` 新增 `new_source`、`cached_base_fp`、`new_base_fp` 可选参数：
    - **内置 DSH Native**：`new_source` 为 native 时不走 `not fp` 兼容短路，要求
      `base_ok`（`new_base_fp` 与 `cached_base_fp` 均非空且相等）且 `cfg_digest ==
      cached_effective_digest`（实际实例配置投影一致；缺快照回退 `fp == old_fp`），缺一返回 False。
    - **内置 DSH Custom**：第七轮逻辑逐字保留（`not fp` 兼容复用、`cfg_digest ==
      cached_effective_digest` 快照比较、回退 `old_fp`）。
    - **非内置 DSH 后端**：原通用分支不变。
  - `src/agent_harness/scope.py`：新增私有 `self._native_base_fps: dict[str, str]`（只存哈希）。
    `get` 缓存命中条件额外要求 `not getattr(current, "_closed", False)`（手动关闭过的实例不再复用）；
    `new_base_fp` 在请求进入时算一次并传给 `scope_request_reuses_cached`，同时作为
    `native_base_fp` 传给 `_initialize_agent`，在实例 `start()` 成功且归属校验通过后与
    `_effective_digests` 一起写入。淘汰时在 `get` 同步 `pop`，`_do_close` 同步 `clear()`。
    由于 Native `base_fp` 只含显式 config 规范化身份与 `runtime_identity`（不含易变默认环境投影），
    既不会把请求入口旧默认环境快照强加给新实例，又准确反映调用方声明的账号身份。
- **P2 测试修复（不改产品代码）**：
  - `tests/test_native_round7_review.py`、`test_native_round6_review.py`、
    `test_native_round5_review.py` 的锁定 SDK 子进程调用统一设置子进程 `PYTHONIOENCODING=utf-8`、
    `PYTHONUTF8=1`，`subprocess.run` 加 `encoding="utf-8", errors="replace"`，错误消息先用
    `out = proc.stdout or ""`、`err = proc.stderr or ""` 并含 `exit={proc.returncode}`，断言内容不变。
  - 第 7 轮 `_find_locked_dsh_site` 顺序更新为：显式 `AH_LOCKED_DSH_SITE`（校验包与 0.3.0rc2
    dist-info）→ 当前 Python 环境 `importlib.metadata.distribution("deepseek-harness-sdk")` 且
    `version == "0.3.0rc2"`（取其 `locate_file("")` 目录并校验包文件）→ uv 缓存扫描（也要求精确
    0.3.0rc2 dist-info）。不联网、不改全局环境、不引入核心依赖；测试保持 `assertIsNotNone`（本机
    有锁定缓存包，绝不跳过）。
- **验证结果汇总**：
  - 第 8 轮新增测试 **26 项**全部通过（单独运行 OK）。测试全部走默认注册表真实内置 `DshRuntime`
    工厂；SessionManager 集成额外 mock `_acquire`/`_release` 槽位层以使用真实 `DshSession` 对象
    且绝不拉起子进程，检查 `chat._runtime` 底层实例替换与 `rt._closed` 真实关闭状态。
  - 第 7 轮 Custom 快照全部 28 项、第 6 轮 35 项、第 5 轮 30 项在 Windows 默认解码环境下合并运行
    全部通过。
  - Native 相关基线（266 项 = 第 1～7 轮相关套件）单独运行：**`Ran 266 tests in 10.433s — OK`**。
  - **Windows 默认解码环境全量**（`env -u PYTHONUTF8 -u PYTHONIOENCODING`）：
    **`Ran 1127 tests in 351.884s — OK (skipped=16)`，`FULL_EXIT=0`**；日志中 `UnicodeDecodeError`、
    `NoneType`、慢任务、unclosed、`Task was destroyed` 计数均为 **0**（基线 1101 + 新增 26 = 1127）。
  - **双环境最终定稿认证（严格串行、无任何前台并发负载、对应当前定稿源码与测试文件）**：
    - Windows 默认解码环境（去掉 `PYTHONUTF8` / `PYTHONIOENCODING`）：
      **`Ran 1127 tests in 341.775s — OK (skipped=16)`，`FULL_EXIT=0`**；
      `UnicodeDecodeError` / `NoneType` / 慢任务 / unclosed / `Task was destroyed` 均为 0。
    - UTF-8 环境（`PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`）：
      **`Ran 1127 tests in 341.954s — OK (skipped=16)`，`FULL_EXIT=0`**；上述告警计数同样全为 0。
  - **附带消除第 2 轮固有抖动测试（只改测试时序、原断言一字不减）**：在首次 UTF-8 全量中，
    `tests/test_native_round2_review.py::ScopeStartupCleanupTests::test_scope_close_during_startup_leaves_no_orphan`
    出现 1 次 `HarnessError("TaskAgentScope 已关闭或初始化结果已失效")`。经 50 次独立子进程单跑
    复核：默认环境与 UTF-8 环境**各有 3 次失败**（约 6% 固有抖动）。根因是该夹具 `start()` 立即完成、
    `close_delay=0.05` 作用于 `close()`，原测试用固定 `sleep(0.02)` 赌 `task` 已恢复交付——一旦测试
    协程先恢复并调用 `close()`（同步置 `_closed=True`），第 4 轮既有保护（`get` 末尾拒绝把已关闭/
    已失效实例交付给等待者）就会拒绝 `task` 返回。改为确定性
    `instance = await asyncio.wait_for(task, timeout=2.0)` 先完成启动交付再 `await scope.close()`，
    保留全部原断言（`closed == 1`、`resources == []`），修复后两种环境各 50 次单跑（共 100 次）
    **0 失败**。本次未改动 `scope.py` 的任何关闭保护逻辑。
  - **SDK 子进程编码兼容性 20 轮重复**：每轮分别在 Windows 默认 GBK 解码环境（去掉
    `PYTHONUTF8`/`PYTHONIOENCODING`）和 `PYTHONIOENCODING=utf-8`（未设 `PYTHONUTF8`）两种环境下
    运行真实锁定 SDK 测试，共 **20 轮 × 2 模式 = 40 次真实契约执行，0 失败**（每次确认
    `Ran 1 test` 与 `OK`，无跳过，耗时约 42.9s）。
  - **编码矩阵单测内验证**：`windows-default-decoding`（子进程确认 `sys.flags.utf8_mode=0`）、
    `pyioencoding-utf8-only`、`pythonutf8-1` 三种环境下目标 SDK 测试均通过；UTF-8 中文输出/中文
    错误流字节、空 stdout、空 stderr、中文非零退出输出均通过显式 UTF-8 解码正确展示；模拟
    `returncode=7` + None 流返回断言抛含 `7` 的 `AssertionError`；`returncode=5` + 中文诊断保留
    中文详情并抛 `AssertionError`。
  - **核心身份与并发 20 轮重复**：每轮 50 项（第 8 轮 Native 工厂身份 9 项 + Native 并发/生命周期
    8 项、第 7 轮默认变化复现 9 项 + 方向矩阵 9 项、第 4 轮并发隔离与取消隔离 15 项），连续 20 轮
    共 **1000 次执行，0 失败、0 错误、0 残留存活非当前线程**（耗时约 17.5s，Windows 默认解码环境）。
  - **1.7.0 历史对照**：`git archive HEAD` 临时解压独立子进程对照，6 后端 × 5 组传统配置
    `resolve_runtime_identity` / `config_fingerprint` / custom codex/dsh `pool_fp` 0 差异，
    扩展后端均为 `pool2:`。临时归档目录已删除。
  - **锁定 SDK 契约**：第 7 轮与第 8 轮涉及的锁定 `deepseek-harness-sdk==0.3.0rc2` 子进程测试
    在全量、20 轮重复与 wheel 隔离验证中均实际执行通过（真实 `DeepSeekHarnessConfig.dsh_home` /
    `api_key` / `model` 与 `DEEPSEEK_API_KEY` / `GEN_ENDPOINT_API_KEY` 路径检查）。
  - **Wheel**：`dist/agent_harness-1.8.0-py3-none-any.whl`（383,544 字节，SHA256
    `2f8260a56901cd8193ccdd949701f92100db9a22a03edb2a44ec051d231ab660`），`--no-isolation` 构建；
    57 个 `.py` 与 `src/agent_harness` 逐字节一致（0 差异、0 缺失）。在 Windows 默认解码环境下
    解压临时目录独立导入（`__version__="1.8.0"`、路径来自 wheel），运行 `TestLazyImports` +
    `test_native_review_identity` + 第 7、8 轮全部测试 + 第 2 轮 `ScopeStartupCleanupTests` 共
    **78 项 OK**。临时解压目录已删除。
- **未验证路径与边界**：未执行真实官方账号登录、真实子进程对话或付费模型请求；`runtime_identity`
  与 `native_identity` 是调用方声明的非敏感账号维度标识，本包不会读取官方 OAuth 凭据文件来检测
  外部文件内账号是否被静默替换——若同一 Home 下外部官方凭据文件被外部程序直接改写而调用方身份
  参数未变，需调用方显式更新 `runtime_identity` 或使用独立 Scope。锁定 SDK 测试在本机通过 uv
  缓存实际执行；在未安装也未缓存该版本的机器上测试按现有断言明确报缺依赖而非静默跳过。
