# Changelog

## 1.8.0 (未发布，待独立审核验收)

> 状态：工作版本，尚未发布到 PyPI。

### 新增：Native 原生模型配置模式（默认仍是 custom）

- **ModelSource**：新增 `ModelSource`（custom / native）与 `model_source_from_config()`。
  不传 / 显式 custom 与 1.7.0 行为逐字一致；非法值抛 `HarnessConfigError`，不静默降级。
  支持顶层 `config['model_source']` 与 `config['acp']['model_source']`（二者冲突报错）。
- **统一能力声明**：`HarnessCapabilities` 新增 `supported_model_sources`（默认
  `('custom',)`，第三方适配器不改代码仍兼容）、`native_model_override`、
  `auth_status_check`，以及 `supports_model_source()` 查询。codex / dsh / acp 三预设
  声明 native；llm 仅 custom；native 显式 model 仅 codex / dsh 允许，ACP 拒绝。
- **Codex native**：不注入 custom `model_provider` / `model_providers.*` /
  `CODEX_USER_API_KEY` / `base_url` / 窗口覆盖；保留 sandbox、web_search、MCP、
  `extra.reasoning_effort`；支持显式 `model` 与可选 `codex_home`（只给本次子进程注入
  `CODEX_HOME`，不改 os.environ）。native 下 portable 导出返回空、导入拒绝。
- **DSH native**：清除包内 `GEN_DSH_MODEL/PROVIDER/API_KEY/BASE_URL` 默认值，
  DSH_HOME 走显式 dsh_home > 环境 DSH_HOME > ~/.dsh；不向 SDK 传 provider / api_key /
  base_url（使用 SDK 自身默认 provider 与 DSH 自己的认证），显式 model 可透传。
  保留权限、Skills、MCP、流式桥接；生成 patch 写到 `AGENT_HARNESS_CACHE_DIR` 或
  `~/.agent-harness/dsh-patches/<home摘要>`，不修改官方 DSH_HOME。native 禁止 portable
  导出/导入。项目锁定 SDK 0.3.0rc2（本机曾安装 0.2.1rc2，历史验证也覆盖
  0.2.2rc2 / 0.3.0rc2）的 `DeepSeekHarnessConfig` 仍默认
  `provider="deepseek-official"` / `model="deepseek-v4-flash"`，没有 profile 默认
  模型查询接口：native 未指定 model 时使用 SDK 自身默认值，不解析 profile 的
  `agent-default-model`（文档明确）。
- **ACP native**：不注入 custom 模型连接；`codex-acp` / `dsh-acp` 的 `acp.env` 按
  后端官方保留变量集合（Home / 认证 / 模型路由）在配置校验阶段拒绝，只报字段名，
  通用 acp 第三方 Agent 的正常启动配置放行；native 默认额外继承
  APPDATA / LOCALAPPDATA / XDG_* / GEMINI_CLI_HOME 等官方配置目录（不继承 API Key）；
  dsh-acp 未显式 dsh_home 时默认 ~/.dsh；保留 auth_method_id 认证握手。
- **LLM**：capabilities 只声明 custom；`build_agent` / `SessionManager` 在构建前抛
  `HarnessUnsupportedCapabilityError`，直接构造 LlmRuntime 也拒绝 native。
- **认证状态检测**：新增 `AuthStatus` / `AuthCheckResult` / `check_auth(runtime)` 与
  运行时可选 `check_auth()`。Codex 使用官方 `AsyncCodex.account()`（不发起模型请求、
  不登录/退出/刷新凭据），只返回账号类型；DSH / ACP / LLM 返回 unsupported；失败/
  超时返回 unknown，不伪造 authenticated，不回显邮箱 / Token。
- **身份、池与恢复**：custom 旧 `config_fingerprint` 输出不变；native 自动身份包含
  model_source、原生 home、显式 model/profile、配置摘要与认证相关环境摘要（只回摘要）。
  `SessionState` 新增 `model_source`（旧存档缺字段 = custom）；custom 与 native 不能
  互相续接，native 必须 runtime_identity 一致。`RuntimePool` / `TaskAgentScope` 跟踪
  model_source，custom <-> native 切换即使 config_fp 为空也重建。显式
  `runtime_identity` / `config_fp` / `config['native_identity']` 可用于同 home 账号切换
  后的失效重建（不读取 OAuth Token 作为身份）。
- **验证**：新增 `tests/test_native_model_source.py`（34 项）与
  `tests/test_native_model_source_lifecycle.py`（14 项）共 48 项；完整环境
  `883 tests OK (skipped=16)`；无真实模型调用、无登录/退出、无凭据读取。
  真实 Codex SDK/账号与 DSH 原生登录、Gemini CLI ACP 未做端到端验证（本机无
  openai-codex / codex CLI，也无授权进行真实登录/付费调用）。

### 第一轮审核问题修复（1.8.0 工作版本内）

- **P1-1 身份变化重建**：SessionManager / TaskAgentScope / RuntimePool /
  ConversationRunner 统一使用幂等有效身份计算；显式 `runtime_identity`、
  `config['native_identity']`、原生 Home 变化时关闭旧 Runtime 并重建，custom 旧语义不变。
- **P1-2 Native 环境变量保护**：按后端保留变量集合拒绝 `mcp_env` / `extra_env` /
  `acp.env` 中的 Home / 认证 / 路由变量（Windows 大小写不敏感，仅报字段名不回显值），
  正常 MCP 凭据与第三方 ACP 启动配置继续放行。
- **P1-3 统一 Home 解析**：str / Path / os.PathLike / 相对路径 / 环境变量 / 官方默认统一
  规范化，多来源冲突报配置错误；直接构造 `DshRuntime` 的 Session Home、环境校验、
  patch 目录与 spawn 参数也已统一到同一有效 Home。
- **P2-1 Custom 指纹等价**：省略 `model_source` 与显式 `custom` 在六后端
  `resolve_runtime_identity` / `resolve_pool_fingerprint` 中完全一致，与 1.7.0 基准一致。
- **P3-1 文档版本口径**：修正 README / CHANGELOG / VALIDATION-1.8 中锁定 SDK 版本描述，
  明确区分项目锁定版本（0.3.0rc2 / 0.179.0）、本机安装版本与历史验证版本。
- **验证**：新增 43 项审核回归（39 + 4）；完整环境 `926 tests OK (skipped=16)`；
  锁定 SDK `openai-codex==0.179.0` 与 `deepseek-harness-sdk==0.3.0rc2` 配置契约验证通过。

### 第二轮审核问题修复（1.8.0 工作版本内）

- **P1-1 工厂 overrides 不得覆盖 Native**：`model_source` 正式入口为 `config`；工厂参数
  重复给出且语义一致允许，冲突或非法值抛 `HarnessConfigError`（只报字段名）。native 下
  `dsh_home`、`model_catalog`、模型连接字段与保留 env 的 overrides 冲突同样拒绝；
  portable 导入导出保护与最终 Runtime 模式始终一致；其他工厂入口同步受统一闸门保护。
- **P2-1 Native Home 优先级**：显式 Home > 宿主官方环境变量 > 官方默认；宿主环境变量
  可被显式配置覆盖且不再污染身份计算，多个显式来源冲突仍拒绝，不修改 `os.environ`。
- **P2-2 启动失败资源清理**：`TaskAgentScope` 对构造成功但 `start()` 失败/超时/取消的
  实例执行带超时的 `close()` 清理，保留原始异常与取消语义，不污染缓存、不回退旧账号；
  `close()` 与进行中的 `start()` 并发时持锁避免残留；Codex 半启动 client 也就地回收。
- **P2-3 池身份结构化**：native / 扩展后端池指纹改为 `pool2:<JSON摘要>`，自动身份、
  外部 `config_fp`、显式 `runtime_identity` 字段独立；调用链内用 `ResolvedIdentity` 传递
  已计算身份，不再 `split("|")` 去重或 `endswith` 猜测；custom 旧指纹逐字不变。
- **兼容性边界变化**：`resolve_pool_fingerprint` 对 native/扩展后端不再输出旧 `a|auto`
  拼接格式（该格式存在字段碰撞）；显式 Home 与宿主环境变量不同不再报冲突（新优先级）。
- **验证**：新增 29 项第二轮回归；完整环境 `955 tests OK (skipped=16)`；锁定 SDK 配置
  契约验证与 wheel 源码一致性检查通过。

### 第三轮审核问题修复（1.8.0 工作版本内）

- **P1-1 工厂 Home 参数生效**：`consume_framework_kwargs` 统一把 `dsh_home` /
  `codex_home` 工厂参数与 `config` / 嵌套显式 Home 合入唯一有效配置，冲突报错、等价
  接受；`TaskAgentScope.get` 的缓存身份使用同一有效配置，切换 Home 正确重建 Runtime；
  `llm` 拒绝 Home 参数，SDK 构造函数不收到框架 Home 参数；custom 顶层 `dsh_home`
  合并行为同步修正。
- **P2-1 有界初始化与关闭**：各 backend 初始化作为独立任务跟踪，`TaskAgentScope.close()`
  主动取消并有界等待初始化任务，不再等待初始化锁；已关闭 Scope 不会回填延迟完成的
  Runtime；不响应取消的第三方 SDK 由后台强引用集合持有并消费异常，Scope 等待有明确上限。
- **P2-2 取消来源区分**：仅当 `current_task().cancelling() > 0` 时认定为外部取消；
  清理任务自身抛 `CancelledError` 不再覆盖原始启动异常；后台清理任务有强引用生命周期
  管理、完成后移除引用、无未消费异常。
- **P2-3 重复 model_source 统一消费**：公共入口校验通过后消费框架拥有的 `model_source`
  参数，六内置后端行为一致，不再向 `CodexAgent` / `AcpRuntime` / `LlmRuntime` 透传导致
  `TypeError`；第三方适配器合法 kwargs 仍原样透传。
- **验证**：新增 25 项第三轮回归；完整环境 `980 tests OK (skipped=16)`；并发与取消
  用例连续 5 次复跑通过；1.7.0 六后端 Custom 身份/指纹对照与锁定 SDK 配置契约验证通过。

### 第四轮审核问题修复（1.8.0 工作版本内）

- **P1-1 并发身份隔离**：`TaskAgentScope` 初始化任务由 Scope 统一拥有并关联有效身份
  （model_source + 有效配置全字段摘要 + 缓存身份）；同身份共享初始化，同 backend 不同
  身份并发初始化明确抛 `HarnessError`（提示等待完成或使用独立 Scope），绝不返回错误账号
  实例；顺序身份切换仍按既有语义关闭旧实例并重建；写入缓存前校验任务归属与等待者状态。
- **P1-2 等待者取消隔离**：等待者通过 `asyncio.shield` 等待共享任务并登记等待者计数，
  单个等待者取消不影响其他等待者；全部等待者取消后由 Scope 取消并托管未完成初始化，
  废弃任务不回填缓存；新请求不继承废弃任务。
- **P2-1 关闭生命周期**：`TaskAgentScope` 持有唯一共享 `close_task`，所有 `close()`
  等待该任务；调用方取消不中断整体清理，后续 `close()` 可继续等待同一流程，已缓存
  实例不会残留；不响应取消的第三方 SDK 仍由有界等待与后台强引用集合托管。
- **验证**：新增 28 项第四轮回归（含真实 DshRuntime 工厂与跨层集成）；核心并发用例
  连续 20 轮 0 失败；完整环境 `1008 tests OK (skipped=16)`。

### 第五轮审核问题修复（1.8.0 工作版本内）

- **P1 DSH custom 工厂 kwargs 身份缺失（1.7.0 历史遗留缺陷）**：此前 `TaskAgentScope`
  对 custom codex/dsh 只按 `config_fingerprint(config)` 计算缓存身份，`scope.get("dsh",
  config={"model": "m"}, api_key="A")` 后再传 `api_key="B"` 会静默复用旧 key 的实例。
  现按内置 DSH 工厂**真实合并优先级与最终生效配置**计算身份：把 `build_dsh_agent`
  的配置合并抽取为纯计算函数 `_resolve_dsh_factory_config`（工厂运行行为不变），Scope 对
  最终运行时配置投影求摘要，覆盖 `api_key` / `base_url` / `model` / `provider` / `api` /
  `model_catalog` / `dsh_home` / `dsh_bin` / `profile` / `reasoning_effort` /
  `extra_env` / `mcp_env` / `mcp_servers` 及超时/窗口等静态运行时字段。
- **合并优先级与无效参数口径**：工厂 kwargs override > `config.extra` 嵌套项 >
  `config` 顶层字段（`provider_id + protocol` 仅在 config 阶段转换为 `provider`/`api`；
  kwargs override 里裸写 `provider_id`/`protocol` 不触发路由转换，故不改变最终投影）>
  settings/环境默认。`extra.dsh_home` 覆盖顶层 `dsh_home`。被高优先级 override 覆盖的
  低优先级 config 值变化**不**触发重建；同一有效配置经 config 或 override 不同入口传入
  可正常复用。`user_input_handler` / `logger` / `callback` 等动态对象参数不按 id 纳入
  身份；凭据只以摘要参与，指纹与异常文本不回显明文 key。非内置同名第三方 `dsh`
  工厂通过 `_builtin_backend` 标记区分，不强套内置合并逻辑。
- **P2 model_source 与 Home 等价规范化**：`Scope` 并发初始化身份不再直接使用未规范化的
  `canonical_config_digest`。新增 `normalize_identity_config()`：custom 省略
  `model_source` 与 `"custom"` / `ModelSource.CUSTOM` / `None` / `""` / 大小写空白变体 /
  `acp.model_source` 等价归一；native 的 `"native"` / `ModelSource.NATIVE` / 大小写空白
  变体与嵌套形式统一；native 已确认一致的 Home 显式来源（后端实际支持的顶层与嵌套槽位）
  折叠为规范路径，消除 `str`/`Path`、相对/绝对、分隔符、Windows 大小写差异。非法值与
  顶层/嵌套冲突仍早抛 `HarnessConfigError`，`config=None` 与 `config={}` 并发身份仍区分，
  且不修改调用方 dict。
- **缓存与并发边界**：缓存 `fp` 与并发 `init_identity` 共用同一投影摘要。顺序切换有效
  连接参数会关闭旧实例并新建；同身份不同入口并发共享同一初始化；不同身份（不同 key /
  Home / `model_source` 等）并发初始化仍明确抛 `HarnessError`。内置六后端的稳定非 callable
  kwargs（排除动态回调名单）纳入 Scope 身份，Codex/ACP/LLM 上误传的未知连接 kwargs
  不再被缓存静默吞掉，而是进入工厂按其签名报错；第三方适配器 kwargs 继续原样透传，
  公共 `resolve_runtime_identity` / `config_fingerprint` 与 custom codex/dsh 的
  `resolve_pool_fingerprint` 保持 1.7.0 口径。
- **验证**：新增 `tests/test_native_round5_review.py` 30 项（含真实 `DshRuntime` 工厂
  mock `start`、六后端等价矩阵、独立子进程锁定 `deepseek-harness-sdk==0.3.0rc2`
  `DeepSeekHarnessConfig` 与凭据 env 传递验证）；全量 `1038 tests OK (skipped=16)`；
  核心并发测试 20 轮共 600 次执行 0 失败；`git archive` 对照 1.7.0 公共身份口径一致。

### 第六轮审核问题修复（1.8.0 工作版本内）

- **P1-1 默认实例错误吞掉后续显式配置（历史遗留缺陷修复）**：此前 Scope 复用判断
  `fp and old_fp and fp != old_fp` 在旧实例为首次 `config=None` 创建的默认实例（`old_fp=""`）时，
  会把后续显式 `api_key` / `model` / `base_url` / `dsh_home` 等请求直接命中旧实例而静默忽略。
  新增内部方向性判断 `scope_request_reuses_cached`：新请求未指定配置（`fp` 为空）仍兼容复用；
  旧实例 `old_fp` 为空而新请求有显式有效配置时，仅在与默认实例最终运行时配置可证等价时复用，
  否则按既有重建流程关闭旧实例、使用新配置启动（`start` 失败不回退默认账号、不污染缓存）。
  Custom/Native 模式切换、并发 `None` 与 `{}` 身份区分及前四轮取消/关闭机制保持不变。
- **P1-2 DSH Custom 工厂 `dsh_home` 优先级回归修复**：`consume_framework_kwargs` 此前把工厂
  `dsh_home` 提前塞进顶层 `config.dsh_home`，导致 `_merge_endpoint_config` 阶段被
  `config.extra.dsh_home` 反压（1.7.0 为 `merged.update(overrides)`，工厂 Home 最高）。现对
  **Custom DSH** 非空工厂 `dsh_home` 在统一消费阶段即覆盖顶层 `dsh_home`，并从拷贝的 `extra`
  中移除被覆盖的 `dsh_home`（`PathLike` 转 `str`，不修改调用方嵌套 dict，二次消费幂等），恢复：
  `kwargs.dsh_home > extra.dsh_home > config.dsh_home > settings/默认目录`。Native 严格 Home
  冲突校验与非 DSH 后端逻辑完全不动；被覆盖的低优先级 Home 变化不再触发 Scope 重建。
- **验证**：新增 `tests/test_native_round6_review.py` 35 项（真实 `DshRuntime` 工厂、9 宫格
  Home 矩阵、方向切换矩阵、生命周期/取消/并发竞争及独立子进程锁定
  `deepseek-harness-sdk==0.3.0rc2` `DeepSeekHarnessConfig.dsh_home` 验证）；全量
  `1073 tests OK (skipped=16)`；并发与切换关键用例 20 轮共 760 次执行 0 失败；`git archive`
  1.7.0 对照与 wheel 逐字节一致性/独立导入验证通过（详见 `VALIDATION-1.8.md` 第 12 节）。

### 第七轮审核问题修复（1.8.0 工作版本内）

- **默认 Runtime 创建时有效配置快照（历史错误复用修复）**：第六轮 `scope_request_reuses_cached`
  在 `old_fp` 为空时通过重读当前 `_resolve_dsh_factory_config(config=None)` 推断旧默认实例身份，
  当系统默认配置（如 `GEN_DSH_API_KEY` / `GEN_DSH_HOME` / `GEN_DSH_MODEL` / `GEN_DSH_BASE_URL`）
  从 A 变成 B 后，显式请求 B 会因“与当前默认相等”而错误复用持有 A 的旧 Runtime。现改为：
  `TaskAgentScope` 内部新增 `_effective_digests`（仅存 16 位哈希摘要，不存明文配置/凭据），
  在实例 `start()` 成功且归属校验通过后从**实际实例 `instance._config`** 计算并登记，与
  `_agents`/`_config_fps` 同步淘汰清理与 `close()` 清空；复用比较改为 `cached_effective_digest`
  与新请求 `cfg_digest` 比较，彻底删除重读当前默认配置的推断。`compute_scope_identities` 对
  内置 DSH 始终返回请求解析出的 `proj_digest` 作为 `cfg_digest`，但保留 `config=None` 时
  `fp=""` 的公开兼容行为（因此未指定新配置时仍兼容复用，`None` 与 `{}` 并发仍区分）。
- **构造窗口一致性**：由于快照取自 `start()` 完成后实际实例的 `_config` 投影，即使 `get()` 进入
  或关闭旧实例的异步窗口内系统默认配置发生变化，保存的摘要也与新 Runtime 实际持有配置一致。
- **边界声明**：本修复不提供全局凭据自动热更新或环境轮询；完全未指定新配置的请求继续沿用
  历史兼容复用，SDK 在更晚子进程启动阶段才读取的外部环境/账号状态变化需调用方显式给参。
- **验证**：新增 `tests/test_native_round7_review.py` 28 项；全量 `1101 tests OK (skipped=16)`；
  Native 基线 238 项 OK；核心并发与快照用例 20 轮共 940 次执行 0 失败；1.7.0 对照与锁定
  `deepseek-harness-sdk==0.3.0rc2` `DeepSeekHarnessConfig` 契约及 wheel 验证通过（见
  `VALIDATION-1.8.md` 第 13 节）。

### 第八轮审核问题修复（1.8.0 工作版本内）

- **P1 DSH Native 完整账号身份被配置快照覆盖（第七轮引入的回归修复）**：第七轮
  `scope_request_reuses_cached` 对内置 DSH 只比较 `cfg_digest`（SDK 配置投影摘要），绕过了
  含 `runtime_identity` 与 `native_identity` 的 `base_fp` 完整身份，导致同一 Home 下切换
  Native 账号错误复用旧 Runtime。现拆分为两个独立内部维度：Custom 继续沿用第七轮创建时配置
  快照（`cfg_digest` vs `cached_effective_digest`）与未指定配置兼容规则；Native 必须同时满足
  `new_base_fp == cached_base_fp`（经内部 `scope_native_base_fp` / 现有
  `runtime_cache_identity` 结构化计算，覆盖 `native_identity`、`runtime_identity`、原生
  Home 及配置/环境摘要，不字符串 split、不读 OAuth 文件）和 `cfg_digest == cached_effective_digest`，
  且实例 `_closed` 为 False。Scope 内部新增 `_native_base_fps`（仅存哈希），与 `_config_fps` /
  `_effective_digests` 同生共死（`start` 成功且归属校验后登记，淘汰 pop、失败/取消不留痕、
  `_do_close` 清空）。公开指纹、`SessionState` 格式与异步取消/关闭机制未改。
- **P2 Windows SDK 子进程测试编码兼容**：第 5、6、7 轮锁定 SDK 测试的子进程环境显式设置
  `PYTHONIOENCODING=utf-8` 与 `PYTHONUTF8=1`，父进程 `subprocess.run` 显式指定
  `encoding="utf-8", errors="replace"`，错误消息使用 `(proc.stdout or "")` / `(proc.stderr or "")`
  避免 GBK 解码异常与 `NoneType` 切片掩盖真实失败；非零退出码仍如实报错并保留中文诊断文本。
  `_find_locked_dsh_site`（第 7 轮）扩展发现顺序：`AH_LOCKED_DSH_SITE` 显式目录 → 当前 Python
  环境正常安装且版本精确为 `0.3.0rc2` 的 `importlib.metadata.distribution` → uv 缓存目录；
  不联网安装、不改全局环境、严格版本匹配、本机锁定契约测试不跳过且实际执行。
- **附带消除第 2 轮测试固有抖动（仅测试代码，断言不减）**：
  `test_native_round2_review.py::test_scope_close_during_startup_leaves_no_orphan` 原先在
  `start()` 立即完成、`close_delay` 作用于 `close()` 的夹具上用固定 `sleep(0.02)` 对赌任务恢复
  顺序，单测独立连跑实测每 50 次出现 3 次 `HarnessError("初始化结果已失效")` 抖动。改为先
  `await asyncio.wait_for(task, timeout=2.0)` 确定取得已启动实例再 `await scope.close()`，
  原有 `instance.closed == 1` 与 `resources == []` 断言一字不减，修复后连跑 100 次 0 失败。
- **验证**：新增 `tests/test_native_round8_review.py` 26 项（全部基于默认注册表真实内置 DSH 工厂，
  含 SessionManager + InMemorySessionStore 集成）；Windows 默认解码与 `PYTHONUTF8=1` 双环境
  全量均为 `1127 tests OK (skipped=16)`；核心身份并发与 SDK 编码专项 20 轮重复 0 失败；1.7.0
  对照与 wheel 逐字节一致性/独立导入验证通过（详见 `VALIDATION-1.8.md` 第 14 节）。


## 1.7.0 (未发布，待独立审核验收)

> 状态：工作版本，尚未发布到 PyPI。1.4–1.6 条目同样为未发布的开发阶段记录。

### 第十轮审核修复

- ACP 在新建会话期间收到显式关闭后，拒绝迟到的进入结果，回收没有其他持有者的新会话。关闭同一 ID 会使此前仍在等待的 load 和 resume 失效，避免恢复已关闭的会话或重复发送关闭请求。等待记录随操作结束释放。
- 自定义同步 LLM transport 超时或取消后，工作线程会清理迟到的返回对象。如果取消发生在创建迭代器期间，线程返回后会跳过首次 next 并分别关闭独立的迭代器和外层对象。已进入的同步调用仍需自行返回。

### 第九轮审核修复（P1 1 / P2 2–3）

- **取消关闭等待者后同 ID 不再被提前恢复（P1）**：`AcpRuntime.is_session_closing`
  除 wrapper 归属令牌外，同时以共享关闭任务（`_close_records` 中 `task` 尚未
  完成）作为关闭状态依据，覆盖远端 `close_session` 与队列清理全过程；取消
  `close_native()` / 上下文退出等待者不会取消共享 RPC，也不再提前撤销关闭标记。
  `load_session` / `resume_session` 自身入口显式拒绝清理中的同 ID（抛
  `AcpResumeError("closing", ...)`），`session()` 失败进入清理在关闭/共享任务
  inflight 期间不删除其队列与缓存。其他 ID 不受影响；取消等待者后共享 RPC
  仍只发送一次；失败/超时结束即按终态记录不自动重试；旧连接迟到任务仍受连接
  代际守卫。退出上下文且不在活动表的旧句柄显式关闭若在 `Runtime.close()` 时
  仍 inflight，关停不无限等待：旧任务由 `close_timeout` 有界收尾，记录被重置后
  其回调不会写新连接状态或新队列（保证范围：旧连接任务可能短暂留存直至自身
  超时/返回，但不触碰新连接）。
- **长期运行 Runtime 不再持有已完成关闭 Task（P2）**：`_close_records` 仅保留
  进行中操作（task/conn/spawned 等强引用），完成即由回调/等待方幂等归档为
  `_close_done` 紧凑终态（仅 status/error_type，有界 LRU：`max(64, min(4096,
  max_sessions * 4))`），并释放 Task/conn/spawned/token 引用；固定 64KB 关闭
  布隆记录同连接历史已关闭 ID，终态淘汰后旧 ID 再次关闭不会无条件重发（固定
  内存与永久精确去重的取舍）；新建/加载/恢复成功的会话通过
  `_fresh_close_ids`（有界）及关闭令牌强制新生命周期关闭，`new_session`/
  `load_session`/`resume_session` 同时清除同 ID 旧终态，避免误跳新会话必要
  关闭；启停/新物理连接重置全部历史。
- **自定义同步 LLM transport 资源清理（P2）**：新增 `_SyncResourceState` /
  `_SyncIterToAsync`：同步 iterable 与 iterator 按身份去重并分别有界清理
  （`close()` 放线程执行，默认 1.0s 宽限，不阻塞事件循环；超时后停止等待并
  消费异常）；若线程中仍有 `next` 执行，`close()` 延后到该 `next` 返回的同一
  线程执行，不与 `next` 并发；`__iter__` 抛错/解析失败/提前关闭/超时/取消均
  保留原始错误、单次关闭并释放会话锁；`send_stream`/`send_nonstream` 与
  `session._call_nonstream` 同步备用路径统一复用，异步资源清理逻辑保持。

### 第八轮审核修复（P1 1–2 / P2 3–4）

- **ACP 迟到 RPC 不再越过连接代际修改新代状态（P1-1）**：`AcpRuntime` 新增
  连接代际令牌（Runtime 代际 + 物理连接对象身份）与归属判定；`new_session` /
  `load_session` / `resume_session` / `list_sessions` 在 RPC 返回（成功、错误、
  超时）后均复核归属，迟到成功不写 `_record_safe_session`/隔离标记、不返回旧
  结果而按句柄失效失败；`close_session` 的远端 RPC 绑定发起时物理连接，队列
  `router.drop` 增加连接代际 guard（在 router 锁内复核）；`begin_session_close`
  返回唯一归属令牌，`end_session_close` 仅匹配令牌时清除，旧 `finally` 不清理
  新一代同 ID 关闭标记；会话侧 `_finish_exit`/`_detach`/`close_native` 捕获并
  传递令牌，`_drop_router` 走代际守卫，缓存/安全状态写入保持原代际检查；
  Runtime.close 使用原连接的合法清理路径保留。
- **ACP close 已开始后 start 不再提前返回（P1-2）**：`AcpRuntime` 追踪活跃关停
  内部任务 `_close_tasks`；`start()` 在获取生命周期锁之前先等待所有已观察到的
  关停任务与 `_closing` 结束（锁内再次复核 `_closing`，若发现则释放锁重试，
  避免持锁等待同一把锁）；`close()` 将闸门/计数清理放入外层 `finally`，即使
  内部清理任务失败或调用方取消也能保证计数归零与可重启；覆盖紧邻调度、暂停在
  `_close_serialized` 进入锁前、并发多次 close、调用方取消与内部失败后重启。
- **ACP 显式关闭与 Runtime.close 共享同一远端关闭尝试（P2-3）**：新增按物理
  连接生命周期保存的 `_close_records`；同一 `sessionId` 只发起一次远端
  `close_session` 尝试，状态显式区分 `inflight` / `succeeded` / `failed` /
  `skipped_stale`；并发调用等待同一个受 shield 保护的共享任务（取消等待方不
  取消共享 RPC）；成功或失败记录后同一连接生命周期内不自动重试，新连接/重启
  才重置记录；`Runtime.close` 聚合会话时复用记录，不再对已显式关闭（含失败/
  取消/在途）的会话重复发送远端 close；安全可恢复会话保留路径不变。
- **LLM 非流式异步可迭代对象外层资源有界关闭（P2-4）**：新增
  `_close_iterable_resources(iterable, iterator)`：区分可迭代对象与其迭代器，
  不同时按“先迭代器、后外层可迭代对象”各自有界清理（默认 1.0s，两次清理互不
  短路），相同对象仅关闭一次；`runtime._consume_async` 即使 `__aiter__` 抛错也
  会关闭外层资源；`session._call_nonstream` 备用消费分支与 `_turn_stream` 流式
  路径统一复用，清理异常不覆盖正文/超时/取消原始错误，失败不写历史且不遗留
  会话锁。
- **验证**：新增 `tests/test_round8_acp.py`（12 项）与 `tests/test_round8_llm.py`
  （5 项）共 17 项；修复前复现 `failures=18, errors=1`，修复后全部通过并连续
  重复 3 轮通过；完整依赖环境 815 项（799 通过 / 16 跳过 / 0 失败错误 / 0 资源
  告警），无扩展依赖 venv 815 项（595 通过 / 220 跳过 / 0 失败错误）；`git diff
  --check` 通过。wheel 重建 60 entries（ACP 10 / LLM 12 / DSH JS 2256B），
  `base`、`acp+llm`、`codex+dsh` 三组隔离安装 `pip check` 与 site-packages 冒烟
  通过（默认注册 `('codex','dsh')`、扩展六后端 `('acp','codex','codex-acp',
  'dsh','dsh-acp','llm')`）。本机 DSH 0.2.1-rc.2 握手/协商复验通过，`new_session`
  仍被上游 `koffi.node` 缺失阻塞；原生 `codex`/`dsh` BackendContract 因 `D:/Py312`
  无 `openai_codex` 与可用模型凭据未执行（隔离 `codex,dsh` 安装矩阵仅证明 extras
  可安装），PLAN 两项保持未勾选。

### 第七轮审核修复（P1 1–3 / P2 4–5）

- **ACP 关停闸门与旧句柄跨重启失效（P1-1）**：`AcpRuntime` 新增 `_closing`
  闸门，`close()` 在入口同步推进代际并禁止 `session()` / `new_session` /
  `load_session` / `resume_session` / `list_sessions` 等新业务操作；关停清理在
  独立任务中执行并抵抗调用方取消（清理完成后仍向上抛取消），并发
  `close()`/`start()` 由生命周期锁与关闭计数串行化；关停期间获取或此前获取
  未进入的句柄在重启后仍永久失效；Runtime 仍使用原连接执行必要远端
  `close_session` 且去重（重复并发 close 只发送一次）。
- **ACP 原生 sessionId 切换状态与锁隔离（P1-2）**：`_enter` 切换到新原生 ID 时
  通过 `_adopt_native_id` 重置该对象上旧 ID 的 `_native_closed`/`_unsafe_local`
  状态（不洗掉 Runtime 中旧 ID 的隔离标记）；显式 `close_native()` 后对象永久
  退役，重入在发出任何 RPC 前拒绝；真实原生 ID 之间切换前若旧轮次仍在途或
  旧会话锁仍被持有，抛出 `AcpSessionConflictError` 且不发出新建 RPC；
  `bind_session` 仅允许“临时键→真实 ID”迁移锁，真实 ID 切换绝不迁移仍被持有
  的锁，只在旧锁空闲且无在途轮次时清理旧键残留；旧轮次收尾始终按原 sid 执行。
- **ACP 最后持有者清理与共享关闭语义（P2-3）**：`_finish_exit` 按原生 ID 与
  当前持有者核定最终清理，不再因缓存指向其他已退出包装而跳过；先在无 `await`
  的临界区同步释放空闲缓存/锁，再用 `_closing_sids` 阻止清理期间同 ID 新对象
  进入，远端关闭后进行有界收尾且不误删刚接管的新包装缓存；覆盖两种退出顺序、
  延迟结束的轮次、正常与不安全会话；`close_native()` 在仍有其他活动上下文/
  在途轮次时明确拒绝，避免关闭共享远端会话后其他持有者继续向已关闭 ID 发请求。
- **LLM 非流式异步迭代器有界清理（P2-4）**：`runtime._consume_async` 与
  `session._call_nonstream` 的备用消费路径统一复用 `_close_asyncgen_bounded`
  （默认 1.0s 清理宽限），正常结束、超时、`cancel`、`release_session`、
  `runtime.close()` 与外层任务取消均在宽限内关闭一次迭代器、释放会话锁、不写
  失败历史且不覆盖原始错误；外部实现若吞掉取消永久阻塞清理，宽限到期后取消
  清理任务并释放锁（不保证外部协程自身终止，已记录限制）。
- **复核与回归（P1-3）**：第七轮复核 ACP/LLM 最外层上下文退出后排队请求的
  `ask` / `stream` / `stream_events` 路径，现有第六轮进入令牌/退出事件保护在
  当前基线（777 项）上已覆盖所述场景（新增独立回归固化并通过，未放宽/删除
  旧测试）：退出后旧等待者均以 `HarnessCancelledError`/拒绝结束，无新 prompt/
  transport 调用；立即重进同一对象不会让旧等待者借用新令牌；已收到远端结果
  的缓冲事件/终态仍按原契约交付且不计作新 RPC。
- **验证**：新增 `tests/test_round7_acp.py`（16 项）与
  `tests/test_round7_llm.py`（5 项）共 21 项；修复前复现 `failures=14,
  errors=5`（P1-3 两项按现状通过），修复后全通过；完整依赖环境 798 项
  （782 通过 / 16 跳过 / 0 失败错误 / 0 资源告警），无扩展依赖 venv 798 项
  （590 通过 / 208 跳过 / 0 失败错误 / 0 资源告警）；`git diff --check` 通过。
  wheel 重建 60 entries（ACP 10 / LLM 12 / DSH JS 2256B），base、`acp+llm`、
  `codex+dsh` 隔离安装 `pip check` 与 site-packages 冒烟通过（默认注册
  `('codex','dsh')`、扩展六后端 `('acp','codex','codex-acp','dsh','dsh-acp','llm')`）。
  本机 DSH 0.2.1-rc.2 握手/协商复验通过，`new_session` 仍被上游 `koffi.node`
  缺失阻塞；原生 `codex`/`dsh` BackendContract 因无可用模型凭据未执行（隔离
  venv 安装 `openai-codex==0.179.0` 与 `deepseek-harness-sdk==0.3.0rc2` 仅验证
  安装矩阵，不代表真实模型联调通过）；PLAN 两项保持未勾选。

### 第六轮审核修复（P1 1–3 / P2 4–5）

- **ACP 同 Runtime 内旧退出对象不再干扰新持有者**（P1-1）：`AcpRuntime` 按原生
  sessionId 新增活动上下文/在途轮次引用表（`register/unregister_session_context`、
  `register/unregister_session_turn`、`session_is_idle`、`session_has_other_active`、
  `session_cache_owned_by_other`）；共享锁、更新队列与包装缓存仅在最后一个引用
  释放时清理，活动/in-flight 会话不被淘汰。`AcpSession` 退出或异常清理时只移除
  自身引用，失败进入不再 drop 他人队列/锁/缓存；已退出或已转交对象的
  `cancel()` / `close_native()` 明确拒绝且不发远端 RPC；`close_native` 保留
  “无其他持有者时可显式关闭”的既有契约；两个包装对象合法重入、串行与共享
  不安全状态的第三轮契约保持。`AcpSession` 非流式 `ask`/`stream_events` 继续
  兼容 `async for`/`await`。
- **ACP 取消收尾跨重启不再污染新连接**（P1-2）：`_send_cancel_once` 在取连接前、
  cancel 返回后与外层 await 后复查 Runtime 代际，延迟执行的 `_do` 不再获取重启后
  新连接、迟到成功/异常不写回状态；`_abort_turn` 在每次 await 后动态重查代际，
  旧代清理不发 cancel、不标记新连接 `is_unsafe`、不 drain 新连接队列；同代取消
  仍正常隔离并清理，旧请求自身取消结果保持不变。
- **ACP/LLM 最外层上下文退出撤销旧等待请求**（P1-3）：ACP 引入上下文令牌 +
  `_entry_abort` 事件，`ask`/`stream`/`stream_events` 在调用时绑定令牌；等锁改为
  可取消竞争，最外层退出立即撤销等待者，拿锁后再次校验令牌/句柄/安全状态；
  退出后立即重进同一对象时旧等待者不能借新上下文发请求；已发出的在途轮次保留
  其缓冲事件/终态并延迟到最后引用释放再清理。LLM 引入 `_context_token` /
  `_context_abort`，`_acquire_turn` 同时等待锁、生命周期失效与上下文退出事件，
  拿锁后复查令牌与可用性；嵌套 `_enter_count` 内层退出不改变令牌/不取消外层；
  已有完成轮次历史保留且重进不产生新 RPC。
- **ACP Runtime 关闭执行必要远端清理**（P2-4）：`AcpRuntime.close()` 在递增代际
  后，直接使用关停中的原连接按策略组（不安全、`session_close_policy="close"`、
  无恢复能力 → 远端 `close_session`；安全可恢复 auto/keep → 保留）执行有界、
  幂等、去重清理，远端失败被捕获不影响关停；旧句柄代际保护保持不变，不再依赖
  已被 stale 拦截的旧对象 `_detach/_release_wrapper`。
- **LLM 提前关闭流先清理后放锁**（P2-5）：`_stream_impl` 显式持有内部
  `_turn_stream` 并在 `finally` 中调用有界清理（默认 1.0s，取消恶意阻塞清理，
  不无限等待、不覆盖原始错误），确保 transport/内部流 `aclose` 完成于会话锁
  释放之前；正常结束、异常、取消、提前 `aclose` 路径均只关闭一次，下一请求
  不会抢在清理前打开；`_turn_stream` 关闭迭代器/底层流同样去重且有界。
- **验证**：新增 `tests/test_round6_acp.py`（8 项）与 `tests/test_round6_llm.py`
  （6 项）共 14 项回归；修复前复现 12 个断言失败 + 1 个错误，修复后全部通过。
  完整依赖环境 777 项（761 通过/16 跳过/0 失败错误/0 资源告警），无扩展依赖
  venv 777 项（585 通过/192 跳过/0 失败错误/0 资源告警）；`git diff --check`
  通过；wheel 仍 60 entries（含 DSH JS 资源），base / `acp,llm` / `codex,dsh`
  三组干净 venv `pip check` 与取消 `PYTHONPATH` 的 site-packages 冒烟通过。
  真实 DSH 握手复验通过、`new_session` 仍受上游 `koffi.node` 阻塞；原生
  `openai_codex` 仍未安装，PLAN 两项保持未勾选。

### 第五轮审核修复（P1 1–4 / P2 5–8）

- **ACP 旧句柄跨 Runtime 重启永久失效**（P1-1）：`AcpRuntime` 新增单调生命周期
  代际 `_generation`，`close()` 在生命周期锁内先推进代际；`AcpSession` 创建时
  绑定代际，`ask`/`stream`/`stream_events`/`cancel`/`close_native` 与 `_prompt_stream`
  锁内、跨 `await` 后均复查代际，旧句柄一律拒绝，不得向新连接发 prompt/cancel/
  close，也不得清理新连接的缓存/锁/路由队列；旧代 `__aexit__` 延迟退出仅本地
  失效；旧轮失败清理在旧代不发远端 cancel、不标记不安全、不 drain 新队列。
  保留可恢复远端 ID 时，新建对象仍通过正常 `load/resume` 恢复（严格假 Agent
  `FAKE_ACP_STRICT=1` 验证）。
- **ACP 重复进入 / 会话冲突拒绝**（P1-2）：同一活动会话重复 `__aenter__` 在任何
  状态变更与 RPC 前抛 `AcpSessionConflictError`（同时是 `RuntimeError`/
  `ValueError` 子类），外层上下文保持可用；`rt.session(thread_id, cwd=...)`
  不同 cwd 不再静默复用；`bind_session` 发现远端 `new_session` 返回已被其他活动
  会话占用的重复 ID 时拒绝覆盖并只清理自身临时缓存，不误关/误清原对象。
- **LLM 流建立阶段受取消与绝对截止时间约束**（P1-3）：`_open_stream` 将建流调用
  与读取共用同一绝对 deadline 和 `cancel_event`（`_race` + `asyncio.timeout`），
  `chat.cancel()` / `release_session()` / `runtime.close()` / 超时 / 外层任务取消
  都能中止等待中的 `async def transport` 协程并及时收尾；单终态、失败不写历史、
  流资源 `aclose`、等锁任务与追踪任务清理均有回归；同步线程 transport 的真实限制
  写入 README/VALIDATION（线程内同步阻塞不可强制中断）。
- **LLM 排队请求在发起时绑定模型**（P1-4）：`ask` / `stream` / `stream_events`
  在进入会话锁等待前捕获模型快照（`stream` 改为调用即捕获并返回异步生成器），
  之后同 ID 别名在排空期间通过 `runtime.session(model=...)` 切换不会改投已发起/
  已排队请求；切换后新发起请求使用新模型，历史与锁仍共享不被拆散。README 明确
  说明空闲/活跃时同 ID 切换模型对后续请求的别名语义。
- **LLM Runtime 启停竞态**（P2-5）：`start()` / `close()` 由 `_lifecycle_lock`
  串行化，关闭后早先启动任务不能复活 Runtime；并发 `start()` 只创建一个共享
  `AsyncClient`；取消启动会通过完成回调关闭线程稍后产出的孤儿 client；构造失败
  可重启；`close()` 幂等且清理活动任务。生命周期代际仍在 `close()` 递增使旧会话
  永久失效。
- **三协议文本字段类型严格校验**（P2-6）：新增 `coerce_text`，只接受字符串（或
  `None`/缺失），OpenAI Chat 保留合法文本分块数组并逐块校验 `text` 必须为字符串；
  OpenAI Responses / Anthropic 的流式 `delta`、内容块 `text` 与非流式文本字段
  遇对象/数字/混合非法块明确失败（`llm_invalid_text_type`），不再 `str(dict)` 把
  异常类型当正文成功或写入下一轮历史。
- **验证**：新增 `tests/test_round5_acp.py`（6 项）与 `tests/test_round5_llm.py`
  （14 项）共 20 项回归；修复前复现 34 个断言失败 + 1 个错误，修复后全部通过。
  完整依赖环境 763 项（747 通过/16 跳过/0 失败），无扩展依赖 venv 763 项
  （579 通过/184 跳过/0 失败），两套均无 ResourceWarning/悬挂任务；
  `git diff --check` 通过；wheel 仍 60 entries（含 DSH JS 资源），基础 /
  `acp,llm` / `codex,dsh` 三组干净 venv `pip check` 与取消 `PYTHONPATH` 的
  site-packages 导入冒烟通过。真实 DSH 握手复验通过、`new_session` 仍受上游
  `koffi.node` 阻塞；原生 `openai_codex` 仍未安装，PLAN 两项保持未勾选。

### 第四轮审核修复（P1-1 ~ P1-4 / P2-5 ~ P2-8）

- **ACP 不安全会话有限内存不重新信任**（P1-1）：`mark_unsafe()` 容量耗尽时提升
  隔离代际并清空当前代记录，旧代/未知 ID 保守禁止 `load/resume`；当前代新建会话
  记录安全代际；固定 64KB 布隆过滤器跨代记住已隔离 ID，`new_session` 返回重复旧
  ID（含跨代）不再清除风险标记；`load_session`/`resume_session` 自身也拒绝不安全
  ID（不向远端发送 `load/resume`）。`SessionState` 新增向后兼容的
  `resume_invalidated` 字段，`checkpoint` 持久化失效状态，重启/换 Runtime/
  SessionManager/Runner 恢复前直接新建（`session_invalidated`）；真实取消未确认
  路径与重复 ID 均覆盖。
- **LLM Runtime 关闭后旧会话不可继续发请求**（P1-2）：`close()` 开始即置关闭
  标记并永久失效全部会话句柄（递增生命周期代际），有界等待活跃与等锁任务收尾；
  会话锁获取与传输入口双重校验生命周期，关闭后新增 HTTP 调用为 0；旧 Session
  在 Runtime 重新 `start()` 后仍不可复活；`release_session` / `close_session` /
  LRU 淘汰同样使旧句柄失效，同逻辑 ID 不出现两把可执行锁；默认 HTTP 与注入
  transport 的 `ask`/`stream`/`stream_events`、关闭幂等与无悬挂任务均验证，
  关闭时活动任务在 `close()` 返回前已完成。
- **OpenAI Responses 终态协议事件与内部状态联合校验**（P1-3）：流式
  `response.completed` 必须显式 `status=completed`；`queued` / `in_progress` /
  未知 / 缺失 `status` / 矛盾状态（completed 事件配 incomplete 状态或
  incomplete_details）均不得成功；`response.incomplete` 缺少内部 `status` 时按
  `incomplete_details.reason` 归类（如输出长度限制），不再回落 `normal`；
  `response.failed` / `response.cancelled` 事件优先失败；非流式同样严格校验
  status 与 incomplete_details，空对象 `{}` 仍按既有空响应不完整语义处理；
  正常响应、usage 与唯一终态保留，失败不写历史且不重试。真实本地 HTTP Mock 覆盖
  ask/stream、缺失字段、冲突字段、部分正文 + 后续 `[DONE]`。
- **ACP MCP URL/查询/userinfo/头/环境凭据统一脱敏**（P1-4）：集中收集启动
  环境、显式 `acp.env`、MCP URL 查询值/userinfo（含 URL 编码与解码变体）、MCP
  headers/env 与已记录秘密；`transport._redact` 支持编码变体、URL userinfo/
  查询参数通用掩码与敏感 key=value 掩码；`spawn_agent` 将 MCP 秘密纳入 stderr
  脱敏集合；`new_session` / `load_session` / `resume_session` / `list_sessions`
  / `start()` 认证 / MCP 参数校验 / cancel 与 close 失败日志 / prompt 失败事件 /
  Journal / SessionState 全部收口；公开异常消息、`error`、异常链格式化不含明文；
  脱敏失败返回固定占位符，绝不回退明文，保留异常类型与原因分类。
- **ACP 逐轮 Skills 与显式能力校验**（P2-5）：`ask` / `stream` / `stream_events`
  逐轮显式 `skills` 在提交前 fail-closed 拒绝（远端 prompt 次数为 0）；
  `stream_events`/`session` 不再通过 `**kwargs` 静默吞掉 `model`/`sandbox`/
  `mcp_servers`/`effort` 等显式能力；上层正常默认参数（`allow_user_input` /
  `yield_items` / `drain_timeout`）不误拒绝；LLM `stream_events`/`session` 同步
  收紧显式能力参数。
- **LLM 空闲过期与模型选择修正**（P2-6）：缓存命中前先判断空闲过期再刷新访问
  时间，改用单调时钟；`session_home_exists` 与实际可恢复状态一致（过期/关闭/
  失效返回 False 并移除）；缓存会话显式指定新 `model` 时按契约更新后续请求
  模型，不再静默发往旧模型；历史所有权与宿主历史注入不重复。
- **LLM 在用引用保护与串行锁**（P2-7）：仍在上下文内 / 持锁 / 排队任务对应的
  会话不被 LRU 淘汰，允许容量暂时超限并在退出上下文后及时回收；同 ID 再次获取
  返回同一对象与同一把锁，并发提交实测最大并发 1；上下文进入引用计数，嵌套
  退出不会误取消外层在途请求；旧句柄被淘汰后永久失效。
- **ACP 未知会话统计与关联存储有界**（P2-8）：`UpdateRouter` 淘汰 pending 会话时
  同步清理对应溢出明细，诊断表带上限（默认 256）；`dropped`/`orphaned` 汇总
  保留；`closed` / `pending` / `closed_maxsize` 及重复关闭均有界；新增单会话
  文本/思考合并 UTF-8 字节预算（`acp.update_queue_max_bytes`，默认 1 MiB），
  条数未满但字节超限时明确标记溢出并由 Session 判定不完整失败，不静默截断已入队
  正文。
- **同连接多轮与 `keep` 边界**：仅支持同一连接内多轮的 Agent（无 load/resume）
  同一上下文连续两轮保留历史，跨上下文与 Runner 跨轮明确新建（Runner 通过上下文
  摘要注入衔接，不谎称原生续接）；`session_close_policy="keep"` 在无恢复能力时
  修正为关闭，避免远端会话泄漏。
- **验证**：新增 `tests/test_round4_acp.py`（18 项）与 `tests/test_round4_llm.py`
  （13 项，纯 parser 测试在无 httpx 环境也运行）等共 31 项第四轮回归；完整依赖
  环境 743 项（727 通过/16 跳过/0 失败）与无扩展 venv 743 项（569 通过/174 跳过/
  0 失败）通过；wheel 重建 60 entries（含 DSH JS 资源），8 组干净 venv 安装矩阵
  `pip check` 全通过，取消 `PYTHONPATH` 实测导入路径为各 venv `site-packages`；
  真实 Codex ACP 3 项可选联调复跑通过，真实 DSH 握手通过但 `new_session` 仍受
  上游 `koffi.node` 阻塞（不假报通过）。

### 第三轮审核修复（P1-1 ~ P1-6 / P2-1 ~ P2-7）

- **直接 SessionManager 跨账号会话隔离**（P1-1）：`effective_runtime_identity()`
  统一收敛自动身份与调用方附加身份（幂等合并，外部身份不能覆盖自动身份）；
  `SessionManager.resume()` / `resume_detailed()` 直接调用自动计算扩展后端身份，
  `checkpoint` 保存实际有效身份；扩展后端旧存档缺少身份时保守新建
  （`runtime_identity_missing`），绝不向新账号发送旧原生 ID 的 `load`；原生
  codex/dsh 旧语义不变。ConversationRunner / RuntimePool / StepRunner /
  TaskAgentScope 统一口径，不再重复拼接。
- **ACP 取消后绝不误报成功**（P1-2）：每轮独立 `cancel_event`，`_prompt_stream`
  同时等待 prompt / update / 取消；`cancel()` 被接受后即使远端忽略取消并返回
  `end_turn`、延迟确认、继续发迟到正文、权限等待中取消或远端退出，都只产出唯一
  `turn.cancelled` 并抛 `HarnessCancelledError`；已提交的成功终态不被迟到取消
  覆盖；取消通知并发共享同一发送任务，区分通知送达与远端确认停止；无法确认时
  按原生 ID 标记不可复用。
- **ACP 队列溢出不静默丢正文**（P1-3）：`UpdateRouter` 改为有界 `UpdateQueue`：
  队满时正文/思考增量保序合并（容量 1/2/10 下 100 条增量完整保留）、usage 快照
  取最新；无法合并的关键事件（工具/未知等）标记会话溢出并计数，Session 收尾前
  判定为 `HarnessIncompleteTurnError`，绝不残缺成功；按会话区分溢出诊断；
  慢消费者不阻塞其他会话。
- **LLM 空响应/纯空白不再伪造成功**（P1-4）：三协议流式与非流式统一要求有效
  正文（空串/纯空白/仅元数据/仅 usage/仅结束标志均失败，不写历史）；合法空格
  与代码块内容不受影响。
- **LLM 终态严格化**（P1-5）：`[DONE]` 只表示传输结束，不替代任何协议的原生
  完成事件；Responses 要求 `response.completed` 有效状态，Anthropic 要求
  `message_delta.stop_reason` + `message_stop`；`response.failed` /
  `response.incomplete` / `max_tokens` / `tool_use` / 拒绝等非正常原因不被后续
  普通结束标记覆盖；迟到正文/重复终态/异常后完成均按首个终态与失败语义处理；
  非流式同步判定。
- **显式能力需求 fail-closed**（P1-6）：新增 `HarnessUnsupportedCapabilityError`；
  ACP 显式 `sandbox` / `model` / `skills` 在创建会话前拒绝（标准 ACP 无法保证，
  不静默扩大权限）；`acp.mcp_servers` 按握手协商的传输类型校验后实际传给
  `new_session` / `load_session` / `resume_session`；LLM 拒绝显式 `sandbox` /
  `skills`（`model` 支持会话级覆盖）；SessionManager / ConversationRunner /
  StepRunner / 直接 Runtime 路径一致，第三方后端保持旧兼容行为。
- **LLM 会话缓存有界**（P2-1）：`llm.max_sessions`（默认 128）+ 空闲回收
  `session_idle_seconds`（默认 1800）+ LRU；正在执行的会话不淘汰；
  `release_session()` / `close_session()` 显式释放；`Runtime.close()` 中止在途
  请求并关闭 HTTP 客户端；淘汰后 `session_home_exists=False`，历史不跨会话泄漏。
- **ACP 路由/不安全集合生命周期**（P2-2）：已关闭会话的迟到事件不重建常驻队列
  （有界关闭集合）；未知会话预注册事件进入有界临时缓存；不安全 session ID 集合
  有界 LRU；锁/包装对象/队列统一释放；缓存淘汰不触碰已进入/持锁会话。
- **有效环境变量进入身份**（P2-3）：启动环境解析与身份计算共用
  `resolve_launch_env`（预设 + 白名单继承 + 显式 env）；`CODEX_HOME`、
  `DSH_HOME`、`HOME`/`USERPROFILE`、显式允许的认证类环境变量、非本机 LLM 代理
  变量纳入受控摘要；`PATH`/`TEMP` 等噪声变量不触发重建。
- **ACP 会话关闭/恢复边界**（P2-4）：退出上下文时，支持原生恢复且安全的会话保留
  远端原生会话（只释放本地包装/队列），不支持恢复或不可复用时关闭；
  `acp.session_close_policy`（auto/close/keep）与 `chat.close_native()` 显式控制；
  Runtime 关闭保留持久会话的可恢复可能；严格假 Agent 验证 close 后旧 ID 失效、
  `resume_unsupported` / `resume_not_found`、跨 Runtime 重启恢复、缓存键/锁重绑。
- **ACP 非正常停止原因**（P2-5）：`end_turn` 唯一成功；`max_tokens` →
  `AcpOutputLimit`、`max_turn_requests` → `AcpTurnLimit`、`refusal` →
  `AcpRefusal`、缺失 → `AcpMissingStopReason`、未知 → `AcpStopReason`；保留原始
  `stop_reason`；部分输出仍可展示但终态明确失败。
- **脱敏与认证**（P2-6）：权限回调异常日志只记类型不记消息/堆栈；ACP 错误文本与
  取消日志脱敏（env / MCP 头与环境凭据 / Bearer / sk-*）；认证方法发现与显式
  `auth_method_id` 选择、认证失败提示（含可用方法）；MCP 凭据不进日志/事件/
  存档；LLM api_key/extra_headers 不进事件、Journal、SessionState。
- **稳定性与回归测试**（P2-7）：新增 `test_identity_direct.py`、
  `test_acp_round3.py`、`test_llm_round3.py`、`test_stability_round3.py`；覆盖
  多 Runtime/多 Session 并发、进程崩溃隔离、慢消费者隔离、取消后立即新任务、
  同原生会话双包装对象竞争与共享不安全状态、多次 RuntimePool 启停、25 次会话
  创建释放、1000 会话缓存有界、无任务/连接泄漏；契约测试扩展为 LLM 三协议 +
  ACP 三预设。

### 第二轮审核修复（P1-1 ~ P1-9）

- **LLM 默认非流式 ask() 修复**（P1-1）：消除 `timeout` 重复传参导致的
  `TypeError`；单次 timeout 统一优先于配置默认值；默认 httpx 路径通过本地
  HTTP Mock Server 对三协议（openai-chat / openai-responses / anthropic）
  实测；HTTP 401/403/429/5xx/连接失败/超时/无效 JSON/空响应均映射为包内异常，
  不泄漏响应体、不重复请求。
- **LLM 流式整体 deadline**（P1-2）：单次 timeout 覆盖配置默认值并覆盖整个
  turn（心跳/零碎事件不能延长）；超时关闭实际 HTTP 请求、抛 `HarnessTimeoutError`、
  不写成功历史、不遗留任务/连接/生成器；`AsyncClient` 构造放到线程中避免
  阻塞事件循环。
- **LLM 取消真正中断阻塞 HTTP**（P1-3）：请求头等待与响应体读取均与
  `cancel_event` 竞速，流式与非流式 `ask()` 都可立即取消；取消不产生
  `TURN_COMPLETED`、不写历史、不污染下一轮、不影响其他会话；同会话并发串行。
- **ACP 超时/取消通知远端**（P1-4）：超时、主动取消、调用方提前 `aclose`、
  外部任务取消、进程异常等统一清理：发送 `session/cancel`、有界等待远端停止、
  清理任务/队列；非正常中止按原生 session ID 标记不可安全复用；清理不覆盖原始
  异常，每轮最多发送一次取消；记录 `last_abort_notified/confirmed`。
- **ACP 同会话并发锁竞态**（P1-5）：拿到原生 session 锁后重新检查安全状态；
  安全状态按真实原生 session ID 在 Runtime 层管理，多个包装对象无法绕过；
  等锁任务取消不影响持锁任务。
- **运行时身份全配置覆盖**（P1-6）：`resolve_runtime_identity` 对整份有效
  config 做结构化规范化摘要，覆盖 `dsh_home`、env 值、`env_allowlist`、
  permissions 字典值、回调身份、LLM `extra_headers` 等；`runtime_fingerprint`
  改用结构化 JSON 序列化避免分隔符碰撞；身份自动贯穿 Scope / RuntimePool /
  ConversationRunner / SessionManager / SessionState / 恢复流程；原生
  codex/dsh 仍用旧 `config_fingerprint`；旧存档读取兼容。
- **LLM 完成原因严格判定**（P1-7）：Anthropic 保存 `message_delta.stop_reason`，
  `message_stop` 不覆盖工具/长度/拒绝原因，并识别 `tool_use` 内容块；
  OpenAI Responses 识别 function_call / incomplete / failed / refusal；
  OpenAI Chat 识别 tool_calls / function_call / length / content_filter；
  三协议非流式 `ask()` 同样执行这些判定；未成功请求不写历史。
- **ACP 动态能力协商接入运行路径**（P1-8）：解析真实 SDK `InitializeResponse`
  （snake/camel 兼容）为 `AcpNegotiatedCapabilities`（loadSession/resume/list/close、
  MCP 传输、authMethods、prompt 能力）；注册表静态能力注入实例；
  `effective_capabilities` 收窄 resume/MCP/认证信息；SessionManager 恢复逻辑
  使用实例有效能力；实例协商互不污染全局注册表；上下文窗口 `usage_update`
  与 PromptResponse token 用量分开上报。
- **ACP 恢复失败分类**（P1-9）：`load_session` 按异常分类：仅「不支持 / 会话
  不存在」走可解释新建；认证/权限/连接/协议错误抛 `AcpResumeError` 不静默新建；
  区分 load / resume / list / close 支持；恢复成功不声称历史已重放；
  SessionManager 如实上报 `resumed=False` + reason 并 checkpoint 新 ID；
  旧原生 ID 不再映射到新建会话。

### 其他可靠性补齐

- ACP Runtime `start()` 并发安全、`close()` 幂等、全部调用有界等待；关闭时
  清理会话缓存/锁/路由队列；会话数量上限淘汰；Windows 子进程树清理（taskkill
  /T 在父进程存活时执行并验证后代退出）；stderr 诊断捕获（脱敏）。
- ACP 权限审批返回官方 `RequestPermissionResponse(outcome=...)` 包装（真实双向
  允许/拒绝已联调）；回调线程执行 + 超时 + 异常默认拒绝；队列有界背压。
- LLM 传输：显式 `stream` 元数据判定；`classify_http_error` 接入请求路径；
  同步自定义 transport 放线程执行；不自动重试已交付请求。
- LLM 会话：逻辑会话 ID；同会话串行；历史预算（`max_history_turns` /
  `max_history_chars`）防止无限增长；内存会话恢复（Runtime 存活期内可续接，
  关闭后走新建 + 宿主历史注入）；system/developer 角色按协议映射。
- 架构整理：`backends/acp/{transport,capabilities,permissions}.py`、
  `backends/llm/{transport,sse,history}.py` 与 `backends/llm/providers/`
  三协议子模块；保留原有导入路径。
- 版本统一：`pyproject.toml` / `agent_harness.__version__` / CHANGELOG 统一
  为 1.7.0（未发布工作版本）。

### 运行可靠性修复（第一轮审核后 P1/P2）

- **ACP 等待竞态**（P1-1）：prompt 完成与 update 到达改为 `asyncio.wait` 双等待，整体 deadline 控制，不再出现"已返回却空等 timeout"；prompt 完成后有界 drain。
- **运行时身份闭环**（P1-2）：新增 `resolve_runtime_identity(backend, config)`，由包自动计算扩展后端身份（含 command/args/env 值/凭据摘要），贯通 TaskAgentScope / ConversationRunner；原生 codex/dsh 仍用旧 `config_fingerprint`。换程序/换账号不再误复用 runtime。
- **ACP 同会话并发**（P1-6）：按原生 sessionId 加互斥锁，同会话串行、不同会话并行。
- **LLM 非阻塞 HTTP**（P1-3）：`llm` extra 启用 `httpx==0.28.1`，用 `AsyncClient.stream` 做真正异步流式；基础包仍零强制依赖，可注入 transport 保留。HTTP 异常分类（401/403/429/5xx/timeout/connect）。
- **LLM 断流检测**（P1-4）：三种协议必须收到有效完成信号（finish_reason / response.completed / message_stop）；半截正文抛 `HarnessIncompleteTurnError`，绝不写入成功历史。
- **取消机制**（P1-5）：ACP 取消走 `session/cancel` + 有界等待，取消后会话标记不可安全复用；LLM 取消置位 cancel_event 关闭实际 HTTP 响应。
- **能力三层模型**（P2-1）：ACP initialize 协商结果按实例保存；新增 `effective_capabilities()` = 静态声明 ∩ 协商 ∩ 宿主允许，不回写全局 spec。
- **ACP 会话 ID 绑定**（P2-2）：新建后把临时缓存键换成真实原生 ID，关闭后释放缓存/锁；ACP usage 改用 SDK 真实字段 total_tokens/input_tokens/output_tokens（P2-3）。
- **LLM 逻辑会话 ID**（P2-4）：新建会话生成 `llm_<uuid>` 稳定逻辑 ID；基础历史每轮都带、失败轮不入历史（P2-5）；有状态 SSE 解码器支持跨行 event / 多行 data / [DONE]（P2-6）；工具请求/length/内容过滤明确失败，不伪造成功（P2-7）。
- **测试与交付**：新增 `tests/test_fault_injection.py`（14 项针对性复现）；ACP 契约测试在缺 SDK 时整类跳过（P2-8）；PLAN.md 勾选实际完成项；干净环境验证基础包/llm/acp extras 安装矩阵。

### 真实 DSH ACP 联调（dsh 0.3.0rc2，2026-12-21）

- 环境：`D:\Py312`（Python 3.12.10）、`deepseek-harness-sdk` / `deepseek-harness-runtime-bin` **0.3.0rc2**（本机由 0.2.1rc2 升级）、`agent-client-protocol==1.1.0`、Windows。
- 本地 Mock 模型网关：Anthropic Messages SSE（`POST /v1/messages`、`x-api-key`、模型 `deepseek-v4-flash`），通过 `acp.env` 注入 `DEEPSEEK_BASE_URL` / `DEEPSEEK_API_KEY`，临时 `DSH_HOME` + 临时工作目录，未写用户项目。
- 实测通过：initialize 协商（`protocol_version=1`、`load_session=False`、`resume_session=True`、`list_sessions=True`、`close_session=True`、`mcp_transports=('http',)`）；`session/new`；连续两轮 `text.delta` + `usage.updated` + `turn.completed`（第二轮模型请求 `roles=[user, assistant, user]` 携带上一轮回复）；关闭 runtime 后用同一 `DSH_HOME` 重启并 `session/resume` 成功（`resumed=True`，请求带首轮助手回复）。
- 修复：dsh 0.3.0rc2 对未知会话 `session/resume` 返回 `Invalid params: session is not resumable: <id>`，原分类命中 `invalid params` → `protocol` 直接抛 `AcpResumeError`；`transport.classify_resume_error` 将 `not resumable` / `cannot be resumed` 归为 `not_found`，走「新建并重绑」，认证/权限/连接/协议错误仍继续抛错；新增 2 项分类回归用例。
- 实测边界：DSH **ACP profile 不做 token 级增量推送**——模型侧 0.203s 已输出首片段、1.016s 第二段，客户端直到 2.610s `message_stop` 才收到唯一一条 `agent_message_chunk`（整段「你好，世界」）。真 token 级流式仍只在 SDK 路径（`--patch` 桥接）；ACP 通道按「单条 text.delta + 终态」如实映射，不伪造流式。
- 仍未验证：真实模型调用/计费、真实 dsh 下的工具/思考/取消/权限审批（本轮 Mock 只回纯文本）、codex-acp 适配器（本机未装）。

## 1.6.0 (未发布)

### 通用 LLM 直连（openai-chat / openai-responses / anthropic）

- 新增 `backends/llm/`：`LlmRuntime` / `LlmSession` + 三协议 provider 适配器（请求序列化 / SSE 流解析 / usage 映射）。初版曾用 stdlib urllib（零强制依赖）；1.7 已替换为可选依赖 `httpx.AsyncClient`（`[llm]` extra），基础包仍零强制依赖。
- `build_llm_agent(config=...)` 走注册表 `create_extended_registry(llm=True)`；首版**不执行** Shell / 文件写入 / MCP / Skills / 工具请求，收到工具请求不伪造成功。
- 复用已有 `protocol` 配置名（openai-chat / openai-responses / anthropic），不自动拼接版本路径；api_key 只进请求头，不落日志/事件/状态。
- 历史所有权：宿主 `history` 只注入一次，后续轮次带本会话 user/assistant 对，恢复不重复注入；无 usage 时不伪造零费用。
- `llm` extra 保持空槽位（无外部依赖）；三协议用本地模拟服务验证流式/非流式/上下文/取消/计量。

## 1.5.0 (未发布)

### 通用 ACP 后端（stdio JSON-RPC）

- 新增 `backends/acp/`：runtime / session / client / events / permissions / config / presets，基于官方 `agent-client-protocol`（导入名 `acp`，钉 1.1.0）。
- 三个预设：`dsh-acp`（`dsh --profile acp`，需显式 `DSH_HOME`）、`codex-acp`（Zed 的 codex-acp 适配器，非原生）、`acp`（命令由可信宿主配置，默认关闭）。
- `spawn_agent_process` + `acp.Client` 回调；按 session_id 路由 update，同会话串行 prompt；取消走 `session/cancel` 不杀进程；stdout 只走 JSON-RPC 帧，诊断走 stderr。
- 事件映射：agent_message_chunk → text.delta、agent_thought_chunk → reasoning.delta、tool_call(_update) → tool.*；终态由 `PromptResponse.stop_reason` 单独生成，交 TerminalPolicy 统一处理；usage_update 是上下文快照，不当作本轮计费。
- 权限审批默认拒绝（DeniedOutcome），仅宿主 handler 显式返回已知 optionId 才放行；环境变量最小白名单继承。
- 假 ACP server 实测：握手 / 创建 / 流式文本+工具 / 唯一终态 / ask / 多会话隔离 / cancel / 权限拒绝 / ConversationRunner 接入全通过；dsh-acp profile 存在性已验证，真实会话与 codex-acp 因凭据/适配器环境限制记为未验证项。

## 1.4.0 (未发布)

### 兼容扩展基础（注册表 / 身份 / 能力 / 依赖）

- 新增 `create_extended_registry(*, acp=False, llm=False)`：从默认表创建**独立实例**，按需注册扩展后端；老入口 `create_default_registry().names() == ("codex","dsh")` 不变。
- 新增 `resolve_target(backend, *, transport=None, registry=None)`：transport `sdk/acp` 解析到规范注册名（codex+acp→codex-acp、dsh+acp→dsh-acp）；未启用/冲突提前报错，禁止静默改走默认基座；贯通 `build_agent` / `TaskAgentScope.get`（均加可选参数）。
- 新增 `runtime_fingerprint()`（独立于 `config_fingerprint`，后者输出逐字不变）：覆盖规范注册名/程序/参数/环境键/权限/模型/地址/协议/凭据，敏感值只进受控哈希。
- `SessionState` 加带默认值字段 `runtime_identity` / `provider`（1.3.0 存档可读）；`resume_detailed`/`checkpoint` 贯通身份，不符则新建会话并给原因；修复「仅注入 scope 时能力查询用默认表」的不一致。
- `HarnessCapabilities` 加带默认值字段 `mcp_carrier_locations` / `capabilities_negotiated`（位置参数兼容）；`mcp.placement_supported` 保留 codex/dsh 旧行为，未知/扩展后端改 fail-closed（堵住「非 codex 即放行 query」）。
- pyproject 新增独立 `acp` / `llm` extras；基础零强制依赖、codex/dsh/all 行为不变。
- 新增 `tests/test_compat_baseline.py` 等升级守卫测试；全量测试 421 → 500。

## 1.3.0 (2026-12-20)

### MCP 凭据承载扩展（header / query / env）

- `mcp_overrides` / `render_dsh_mcp_patch` 支持服务项可选 `auth={location,name,prefix,env_var,value_env}`：
  - `header`：codex 默认 `Authorization + Bearer ` 仍走 `bearer_token_env_var`，其他头名/前缀走 `env_http_headers`；DSH 写 `headers.<name>: !!js process.env.<value_env>`；不传 `auth` 时与旧版逐字一致；
  - `query`：DSH 用 `!!js` 表达式在运行时拼 `?<name>=<encodeURIComponent(token)>`（token 不进 patch 文件）；codex 无此机制，跳过并告警；
  - `env`（stdio）：codex `env_vars` / DSH `env` 按配置的变量名引用。
  - 显式 `auth` 不合法、或承载位置与端点类型不匹配（远端配 env、stdio 配 header/query）时跳过该服务并告警，绝不静默降级成无鉴权挂载。
- 新增 `placement_supported(backend, location)`：codex 支持 header/env、不支持 query；DSH 三者皆支持。
- 新增 `tests/test_mcp_carrier.py` 11 条单测；M0 实测：codex 0.172 接受 `env_http_headers`，DSH `--dump-config` 接受 `!!js` URL 表达式（含 `encodeURIComponent`）。

## 1.2.3 (2026-12-19)

### DSH 流式末轮审查收尾（消息身份优先级 + 反向认领幂等）

- **P2 不同消息 ID 相同正文不再误去重**：无标识完整消息的判断顺序改为身份优先于内容 —— 双方都有身份且不同 → 独立回复追加（`msg-1 A` + `msg-2 A` 得到 `AA`）；身份相同且内容相同 → 重复丢弃；身份相同但内容不同 → 同段修正；缺少身份时才按内容做兼容判断。
- **P2 反向认领后重复完整消息不再重复正文**：无标识完整消息被唯一在流 step 反向认领（`step1 delta A` → 无标识 `message(id=1) A`）时同步记录已消费消息的身份与签名，迟到/重复的同一条消息按去重丢弃（不再出现 `AA`）；同身份内容变化按原 `(turn, step)` 发 `text_replace` 修正，不同身份则作为独立回复追加。
- **P3 已知兼容性限制记录**：带标识与无标识分段交替出现时（如「无标识 A → step1 → 带标识 step2 B → 无标识 C → step3」）消费端可能得到 `ACB`，属旧流单键语义的固有边界；正常 DSH 事件都带 `turn/step`，写入模块文档与 `CHANGELOG`，暂不增加复杂状态机。
- **验证**：新增 4 项回归用例，全量 **410 tests OK**。

## 1.2.2 (2026-12-19)

### DSH 流式收尾项（无标识流兼容策略 + 分段顺序）

- **P2 无标识旧流兼容策略明确化**：没有 `turn/step` 的事件只作为单段旧流兜底，并在模块文档写清边界；正常 DSH 桥接/完整事件均携带 `turn/step`，不受影响。
- **P2 多个无标识 step 不再互相覆盖**：无标识分段内部维护有序影子分段（已认领 step / 无标识完整消息），任一影子分段变化时向无标识分段发「合并后的完整正文」`text_replace`，不留下空段占位、也不制造额外键顺序问题；连续 `无标识 A/step1、无标识 B/step2(BC)` 在 TextAccumulator、前端及简易按 key 拼接器下均得到 `ABC`（而非 `BC`）。
- **P2 反向孤立场景**：带标识 step 正在流式时收到无标识完整消息，若恰好只有一个在流 step，则视为该 step 的收尾（按其 `(turn, step)` 结算/修正），不再多出无标识副本造成 `AA`。
- **P2 连续无标识完整消息策略**：优先使用消息身份（`message.id` / `messageId` / `message_id` / `data.messageId` / `attemptId`）——身份不同视为独立回复追加、身份相同视为同段修正；缺少身份时默认按同一无标识分段的修正覆盖（避免 `A→AB` 拼成 `AAB`），边界写入文档。
- **分段清空语义统一**：`TextAccumulator.replace("")` 与前后台聊天气泡 `applyTextReplace("")` 改为移除空分段（后续同 key 增量重新起段），保证无标识段迁移/重试清空后拼接顺序正确。
- **验证**：新增 7 项 Reconciler / TextAccumulator 回归用例，全量 **406 tests OK**；真实 dsh `0.3.0rc2`（独立包）与 `0.2.2rc2`（主项目）各配合本地假 Anthropic Messages SSE 网关 E2E 通过（增量实时到达、`done` 正文无重复）；Portal `useWorkflowRun` 实时预览改为按 `(turn, step)` 分段累计后截尾 400 字。

## 1.2.1 (2026-12-19)

### DSH 流式审查剩余项修复（P1–P3）

- **P1 工作流全链路 `text_replace`**：本地工作流（Django `services.py`）、容器事件转发（`dispatcher.py`）、事件能力声明（`job_package.py`）、管理端工作台与门户工作流过程展示统一消费 `text_replace`，保留 `turn`/`step`/`reason` 并按 `(turn, step)` 分段替换（重试清空 / 最终对账修正不覆盖其它 step）。
- **P2 多 step 独立状态**：`DshStreamReconciler` 改为 `_active` 按 `(turn, step)` 维护独立状态（attempt / 正文 / index / 已流式），不同 step 事件交错到达不再互踩；新增 `stale_chunks` 统计。
- **P2 失效 attempt 过滤**：`_StepState.retired_attempts` 记录被重试取代的旧 attempt，其迟到事件直接忽略，不会再次清空/覆盖新尝试正文。
- **P2 边界修复**：无 step 增量后接带 step 完整消息时，修正发到同一（无标识）分段，不再拼成 `AAB`；同 step 第二条不同内容完整消息改为 `text_replace` 覆盖，不再追加成 `AAB`；工具摘要按新增去重。
- **P3 配置修复**：`GEN_DSH_STREAM_COALESCE_MS` 不再经过 `_blank_to_none`，数字 `0` 正确关闭合并窗口（此前静默回落 30ms）。
- **P3 公共组件**：新增 `TextAccumulator`（按 `(turn, step)` 分段累计正文，统一 `ConversationRunner` / `StepRunner` / Django 聊天视图）；明确字数口径：`received_chars`（实际接收增量，含重试撤回）与 `content_chars`（最终有效正文，`StepOutcome.text_chars` 保持有效正文口径）。

## 1.2.0 (2026-12-19)

### DSH 流式桥接加固（审查 P1–P3）

- **P1 并发安装**：插件/patch 改为内容寻址不可变文件（文件名带内容哈希），新增进程内按 `dsh_home` 加锁、唯一临时文件名、`os.replace` 有限次重试与同内容复用；修复 Windows 并发初始化时流式静默降级。
- **P1 重试文本一致**：统一事件协议新增 `text.replace`（legacy 块 `text_replace`）。同一 step 内 `attemptId` 变化时先发 `text_replace(text="")` 清掉旧尝试已展示文本再流新尝试，不再出现 `HelHello` 重复；执行器 SSE、Django 本地/远程透传与落库、历史回放及前后台聊天页均按 `(turn, step)` 分段替换，不覆盖其它 step。
- **P2 最终对账**：`assistant/message` 作为该 step 最终真相；与已流式文本不一致时发 `text_replace` 整段修正（丢中间片/乱序/改写均可修复）；按 `(turn, step, attemptId, index)` 去重增量，丢弃迟到增量与重复完整消息；step 隔离避免旧 step 残留抑制新 step 正文。
- **P3 结构/配置/性能**：拆分为 `dsh_stream_bridge.py`、`dsh_stream_state.py`、`resources/dsh_stream_bridge.js`；新增 `GEN_DSH_STREAM_MODE`（`auto`/`bridge`/`off`）与 `GEN_DSH_STREAM_COALESCE_MS`（默认 30ms，首片立即发送，工具/修正/done 前强制刷新）；增加插件安装、首个增量生效、降级非流式日志；保留 `_map_events` 等兼容入口。

## 1.1.8 (2026-12-19)

### 新增：DSH 真流式输出（实时文本增量桥接）

- **根因**：dsh 运行时内部有瞬态流式帧 `agent/assistant-stream`（`text-delta` / `reasoning-delta` / `tool-call-delta` 等，Web/Desktop 客户端据此逐 token 渲染），但官方 Python SDK 的 `sdk` profile（`sdk-jsonrpc-server`）只转发持久 `session/event`，不转发该瞬态帧；适配层此前只从 step 结束后的完整 `assistant/message` 取文本 → 页面表现为整段一次性输出。
- **修复**：启动 dsh 时通过 `--patch` 注入纯 ESM 小插件（`codeforge-stream-bridge.mjs`，写入 `$DSH_HOME/patches/`），监听 `agent/assistant-stream`，把 `text-delta` 帧包装成 `session.event` 形状的 JSON-RPC 通知写到 stdout；Python 侧 `_session_event_forwarder` 原样接收，`_map_events` 映射为 `delta`（真 token 级流式），并在该 step 的完整 `assistant/message` 到达时跳过已流式输出的正文、只保留 `tool-call` 工具事件。写盘失败 / 插件缺失时回退旧行为（step 结束整段输出），不阻断对话。
- 仅依赖 dsh 核心的 `agent/assistant-stream` 事件与 `--patch` 本地插件加载能力（0.2.2rc2 实测；0.3.x 源码核对一致）。
- **验证**：新增 8 项单元测试（流式映射、正文去重、无桥接回退、启动期 patch 注入）；全量 **361 OK**；打包版 dsh runtime + 本地假 Messages SSE 网关端到端实测，文本增量按 0.5s 间隔实时到达且最终正文不重复。

### 基座 SDK 升级与兼容性记录

- Codex Python SDK 和 CLI 从 `0.172.0` 升至 [`0.179.0`](https://pypi.org/project/openai-codex/0.179.0/)，DeepSeek Harness SDK 和运行时从 `0.2.2rc2` 升至 [`0.3.0rc2`](https://pypi.org/project/deepseek-harness-sdk/0.3.0rc2/)。
- **适配原则**：保留现有调用方式。仅在确认 SDK 变化影响现有对接时调整适配代码，并为受影响的路径补充回归测试。上游新增可选字段或参数本身不触发适配。
- 新版依赖在独立 Python 3.12 环境中通过依赖检查和 353 项单元测试。使用真实 CLI 和本地模拟模型接口验证了两个基座的启动、流式回复、用量事件、重启续聊和旧版会话恢复，另验证了 DSH 自定义 OpenAI 兼容路由。未验证真实模型触发的工具调用、审批和用户提问。
- 后续复查点：Codex 新增 `client_turn_id` 和 `thread/sample/textDelta`，当前未依赖已移除的 `WebSearchProvider`。DSH 新增可选 `time_zone` 和恢复参数 `permission_mode`；省略后者会保留历史会话权限。若发现恢复后的实际权限与请求档位不符，优先复现并修正该路径。

## 1.1.7 (2026-12-17)

### 修复

- DSH 启动任务持有同一事件循环内的 DSH_HOME 启动锁。调用方取消后可立即退出，重试会等待原启动结束及迟到实例回收。排队期间已取消的请求不再启动子进程。
- `close()` 对进行中的启动仅等待 `spawn_close_wait` 秒（默认 1 秒）。等待超时或外层取消不会取消后台回收任务。超时返回时仍可能有未完成的启动线程。
- 新增同一运行时及跨运行时重试、排队取消、关闭超时和关闭期间取消的回归测试。

## 1.1.6 (2026-12-17)

### 修复：DSH 运行时启动与关闭/取消/切换处理器的并发竞态（1.1.5 审查 P1）

- **启动中 `close()` 导致子进程泄漏**：`_ensure_started` 改为创建受追踪的
  `_spawn_harness` 任务（`_spawn_tasks`）；启动完成后在池锁内复查
  `_closed` / `slot.stale`，命中则关闭刚拉起的实例并抛 `DshError`，不再把
  已脱离运行时池的实例赋给槽位。`close()` 在池锁内快照并**限时等待**进行中的
  启动任务落地（`spawn_close_wait`，默认 1.0s；超时后启动任务仍会自行回收），
  关闭返回前不残留存活实例。
- **启动中取消等待导致迟到实例泄漏**：`_spawn_harness` 用
  `asyncio.shield(run_in_executor)` 等待后台线程；任务被取消时登记
  `_discard_late_spawn` 收尾任务（纳入 `_closing_slots`），等线程落地后立即
  关闭实例，不再因 `to_thread` 无法取消而丢失结果。
- **启动中处理器切换**：忙槽位已标 `stale`，启动完成时被识别并关闭旧实例；
  `_acquire` 失败清理路径移除未启动的 stale 槽位，避免残留活跃池/退役表。
- 抽取 `_close_harness()` 供槽位关闭与迟到实例回收复用；`_close_slot` 行为不变。
- 新增 5 项生命周期回归测试：`test_close_during_spawn`、
  `test_close_waits_for_starting_slots`、`test_cancel_during_spawn`、
  `test_handler_change_during_spawn`、`test_no_live_process_after_close`；
  全量 **348 OK**。

## 1.1.5 (2026-12-17)

### 修复：DSH 退役槽位关闭遗漏、旧进程审批归属（1.1.4 审查 P1）

- **P1 `Runtime.close()` 遗漏退役忙碌槽位**：新增 `_retired_slots` 统一登记
  「已从活跃 `_slots` 摘除但仍被进行中会话占用」的过期槽位；`_acquire` 跳过
  stale 槽位时登记，`_release` 释放归零时移除，`close()` 同时关闭活跃槽位与
  退役槽位（此后旧会话再释放为空操作）。池淘汰关闭改走 `_schedule_close`，
  统一纳入 `_closing_slots` 等待。
- **P1 旧进程审批请求被新 Handler 接管**：`_start_approval_pump(harness,
  ui_handler)` 在**启动时**绑定 `ui_handler.dsh_approval_handler`，不再每次请求
  动态读取全局 `_user_input_handler`。旧进程 A 的 `approval/request` 始终交给
  启动期处理器 A；A 已解除桥 / 关闭时 fail-closed 返回 `cancelled`（未绑定
  处理器时 `rejected`）。与 `on_user_question` 的进程级绑定语义一致。
- 测试：更新 `test_approval_pump_uses_spawn_handler`（旧进程请求不落到新桥），
  新增 `test_close_closes_retired_busy_slot`、
  `test_close_closes_stale_busy_slot_after_handler_switch`；全量 **343 OK**。

## 1.1.4 (2026-12-17)

### 新增：交互可观测性与文档（1.1.3 审查 P2 / 设计细节）

- **孤儿事件泵任务可观测**：新增 `orphan_pump_stats()`（并从包根导出），
  返回 `orphan_tasks_current` / `orphan_tasks_total` / `orphan_tasks_recovered`
  / `pump_close_timeouts` 以及 `items` 明细（task 名、backend、turn_id、
  创建时间、存活时长 age_ms、超时原因、是否存活）。
  `ConversationRunner.stats()` 新增 `orphan_pump` 字段；
  `_TurnEventPump` 接收 `backend` / `turn_id` 供孤儿登记使用；任务最终退出时
  计入 `orphan_tasks_recovered` 并清理明细。
- **交互语义文档澄清**：`SessionManager.resume_detailed()` 与 README 明确区分
  「运行时级 `user_input_handler`（保持/关闭/更新）」与「会话级
  `allow_user_input`（本会话是否允许触发交互；未指定 handler 时为 False、不
  继承上一轮）」，以及取消语义与孤儿任务查询方式。
- 新增 `test_orphan_task_metrics` 回归测试，全量 **341 OK**。

## 1.1.3 (2026-12-17)

### 修复：取消与审批竞态、DSH 忙槽位处理器切换（1.1.2 审查发现）

- **取消后仍可能批准权限申请（P0）**：
  - `ConversationRunner.cancel()` 接受取消时立即 `bridge.abort()`（先于设置
    取消事件并返回），取消返回后任何迟到回答都会被拒绝；SDK 侧阻塞的
    审批/提问线程同步唤醒并拿到取消/拒绝结果。
  - `answer_user_input()` 增加 `active["event"].is_set()` 与
    `bridge.aborted` 检查；`UserInputBridge.answer()` 在锁内检查 `_aborted`，
    与 `abort()` 用同一把锁确定先后顺序：取消先落定则一律拒绝，回答先落定
    则视为取消前已提交（无法事后撤销）。
- **DSH 忙槽位切换处理器后继续复用旧配置（P1）**：
  - `_Slot` 新增 `stale` 标记；`set_user_input_handler()` 对空闲槽位立即摘除
    并关闭，对 `inflight > 0` 的槽位标记 `stale`（不打断本轮）。
  - `_release()` 在 `inflight` 归零且 `stale` 时按身份摘除并后台关闭；
    `_acquire()` 遇到 `stale` 槽位绝不复用而是另建新槽位（同 key 不冲突），
    旧槽位释放时也不会误删新槽位；`close()` 会等待后台关闭任务收尾。
- 新增 9 项回归测试（取消后迟到回答、跨线程取消、桥立即中止、并发
  cancel/approve 序列化、DSH 忙槽位 stale / 释放关闭 / 新会话不复用等），
  全量 340 OK。

## 1.1.2 (2026-12-17)

### 修复：用户输入（1.1.1 审查发现的两项问题 + 交互开关语义）

- **DSH 第二轮审批 / 提问失效（P1）**：`UserInputRouter` 改由
  `SessionManager` 持有（`user_input_router()`），生命周期与 RuntimePool 槽位
  一致——同一运行时跨轮次复用同一个 Router，dsh 启动期绑定的
  `on_user_question` 与审批泵方法引用不会因轮次结束而指向已废弃的旧对象；
  每轮只替换 Router 上的 `UserInputBridge`；槽位被池淘汰时 Router 一起释放。
  `ConversationRunner` 移除自维护的 `_ui_routers` 表。
- **事件泵关闭超时失效（P1）**：`_TurnEventPump.aclose()` 改用
  `asyncio.wait(timeout=...)`；此前 `asyncio.timeout` 包 `await task`，遇到
  持续吞 `CancelledError` 的任务会被无限拖住。超时后放弃等待、登记孤儿任务
  （保留引用 + done 回调收尾）、置 `close_failed`，Runner 据此
  `pool.invalidate` 废弃该运行时。
- **交互模式切换（开→关）残留处理器**：
  - `SessionManager` 用哨兵区分 `user_input_handler`：未指定 = 保持原配置、
    显式 `None` = 关闭、对象 = 启用/更新；`ConversationRunner` 每轮显式下发
    （不允许交互时传 `None`）。
  - DSH `set_user_input_handler`：处理器身份变化（含非空→非空）即关闭空闲
    槽位让下次 spawn 重新绑定；审批泵每次请求动态读取当前处理器。
  - Codex 非交互恢复线程时显式覆盖回默认审批档位（避免恢复出上次的
    on-request + user 审批策略，被 SDK 默认处理器自动 accept）。
- **测试**：新增 8 项回归（DSH 同 Router 第二轮审批 / 提问、审批泵动态读处理
  器、处理器变更关闭空闲槽位、SessionManager 未指定/None/对象语义、交互开关
  True→False→True、False→True、吞取消任务关闭限时），全量 **331 OK**。

## 1.1.1 (2026-12-17)

### 修复：用户输入（1.1.0）三项审查问题

- **同会话并发排队时审批路由被抢占（P0）**：`ConversationRunner.stream()` 改为
  成功获取会话独占租约**之后**再 `set_bridge`；此前排队中的下一轮会在等待
  租约时就覆盖会话级路由，把正在执行轮次的审批请求路由到自己（A 等审批、
  B 等租约互相干等）。同时路由随最后一条活跃轮次结束回收（避免 `_ui_routers`
  随历史会话无限累积）。
- **审批等待期间取消的循环等待（P1）**：`_TurnEventPump.next()` 收到取消信号
  时先 `bridge.abort()` 唤醒阻塞在 handler 上的 SDK 线程，再关闭事件泵任务；
  此前 abort 排在外层 `finally`，当 SDK 收尾又依赖审批线程退出时形成
  「pump 等流收尾 → 流等审批线程 → 审批线程等 abort → abort 等 pump」死锁。
  `_TurnEventPump.aclose()` 同步加入 `close_timeout` 限时保护。
- **审批参数严格类型校验（P1）**：`codex_decision` / `dsh_approval_response`
  对 `approved` 只认 bool（或 None + 文本回答），`"false"` / `1` / `[]` 等
  非布尔值一律按拒绝（`decline` / `rejected`），不再因真值判断被误当允许；
  `UserInputBridge.answer()` 入口对非 bool 的 `approved` 抛 `ValueError`。
- **测试**：新增 6 项回归（同会话排队不抢桥、排队轮次取消不影响活动审批、
  SDK 清理依赖审批线程时的取消不死锁、事件泵关闭限时、非布尔审批值、
  路由回收），全量 323 OK。

## 1.1.0 (2026-12-17)

### 新增：用户输入（权限申请 / 提问）

- **统一事件协议新增两个事件类型**：
  - `user.input.request`：Agent 需要权限或有问题要问用户，事件流**暂停等待**
    回答（`data` 含 `request_id` / `kind=approval|question` / `question` /
    `detail` / `options` / `questions` / `tool` / `allow_session`）。
  - `user.input.resolved`：用户已提交回答（`request_id` / `approved` /
    `answer` / `answers`）。两者均写入 TurnJournal，可回放。
- **`TurnRequest.allow_user_input`（默认 False）**：仅显式开启时才向基座注入
  用户输入桥；无人值守任务保持关闭，行为与旧版逐字一致。
- **新增 `agent_harness.user_input` 模块**：
  - `UserInputBridge`：每轮一个，SDK 线程阻塞 `request()` 等回答，事件循环线程
    （或 HTTP 线程）用 `answer()` 提交，轮次结束/取消 `abort()` 唤醒；
  - `UserInputRouter`：挂到 runtime 上的稳定回调，按当前轮查找桥；无桥时
    fail-closed（审批拒绝 / 提问驳回）；
  - 归一化函数：`codex_approval_payload` / `codex_decision` /
    `codex_question_payload` / `codex_question_response` /
    `dsh_question_payload` / `dsh_question_response` /
    `dsh_approval_payload` / `dsh_approval_response`。
- **`ConversationRunner`**：
  - `stream()` 在 `allow_user_input=True` 时创建桥并经 `SessionManager` 把
    路由传给 runtime；新增 `_TurnEventPump` 合并 SDK 事件流与用户输入队列
    （可取消；等待用户期间不打断上游事件流）；
  - 新增 `answer_user_input(turn_id, request_id, approved=?, answer=?, answers=?,
    owner=?, key=?)`（线程安全）与 `has_pending_user_input(turn_id)`；
  - `SessionManager.resume_detailed(..., user_input_handler=?)` 把处理器随
    runtime 构建下发 / 动态同步，并传 `allow_user_input` 给 `runtime.session`。
- **codex 基座**：交互式会话以 `approval_policy=on-request` +
  `approvals_reviewer=user` 创建/恢复线程（新建与续接都覆盖）；审批请求
  （commandExecution / fileChange）与 `item/tool/requestUserInput` 都经桥
  提问，支持「允许一次 / 本会话允许 / 拒绝」（`acceptForSession`）。
  `CodexAgent.set_user_input_handler()` 支持运行中动态挂载 / 恢复默认处理器。
- **dsh 基座**：处理器存在时以 `on_user_question` + `approval_requests=True`
  启动子进程，并启动 `dsh-approval-pump` 线程消费 `approval/request` 队列；
  提问/审批都经桥；中止时按原生语义返回 `{"cancelled": true}` /
  `{"outcome": "cancelled"}`。`DshRuntime.set_user_input_handler()` 在处理器
  有无变化时重建空闲槽位。

### 测试

- 317 OK（新增 `tests/test_user_input.py`：负载/回答归一化、桥与路由的
  阻塞/取消/fail-closed、ConversationRunner 回答后继续、等待中取消、
  默认关闭不下发处理器、dsh 审批泵）。

## 1.0.2 (2026-12-17)

### 修复

- **dsh 后端补齐 `usage.model_context_window`**：dsh 运行时 usage 事件不带
  上下文窗口字段，`DshCallRecord` 也没有该属性 → `normalize_usage` 后
  usage 缺少 `model_context_window`，平台对话页只能回落档位当分母（与 codex
  基座口径不一致）。现在 `DshBackend.ask()` 按路由声明的同一口径（模型目录
  条目 `context_window` 优先，回落顶层 `model_context_window`，都没有则不填）
  写入 `DshCallRecord.model_context_window`，随 `usage.updated` /
  `turn.completed` / checkpoint 的 usage 一起下发。
- 新增 `_resolve_context_window(cfg, model)` 辅助函数（与
  `_render_route_patch` 写 `contextWindow` 的取值口径一致）。

### 测试

- 308 OK（新增 `TestDshUsageContextWindow` / `TestDshUsageContextWindowAsync`：
  目录优先与顶层回落、`normalize_usage` 透传、`stream_events` 的
  `usage.updated` 带窗口）。

## 1.0.1 (2026-12-17)

1.0.0 发布后自查发现的缺陷修复，公共 API 与承诺范围不变。

### 修复

- **`TerminalPolicy.resolve()` 外部取消时漏掉显式关闭**：`_drain` 在外部任务
  取消时直接抛 `CancelledError`，`close()` 不在 `finally` 里就被跳过，上游
  生成器的 `finally`（释放锁 / 后台任务 / SDK 资源）只能等 GC——与 1.0 承诺的
  「显式关闭上游流」相悖。改为 `try/finally` 保证一定关闭。
- **`TerminalStream` 在 `GeneratorExit` 期间可能再抛新异常**：所在异步生成器被
  关闭时若终态是失败/取消，`__aexit__` 会走 `resolve()` 抛异常，导致
  "async generator ignored GeneratorExit"。改为 `exc_type is not None` 一律只
  关闭、不抛。
- **契约测试遇终态后阻塞的后端会挂死**：`test_at_most_one_terminal_event` /
  `test_events_follow_protocol` / `test_strict_contract_rejects_missing_terminal`
  直读原始流且无超时。新增 `raw_stream_timeout`（默认 30s）与
  `_with_raw_timeout()`，阻塞后端现在**快速失败**并给出明确原因。
- **契约自测存在假绿灯**：`_problems()` 只取用例名，断言 `any("xxx" in p)` 会
  因「因别的原因失败」而误判通过。改为带上完整失败原因，并把阻塞用例的断言
  收紧到「必须是超时原因」。
- **`test_early_exit_closes_upstream` 形同虚设**：原来只验证再 `aclose()` 不抛
  异常。改为断言异步生成器的 `ag_frame is None`（真正被关闭）。
- 清理 `conversation.py` 中已不再使用的 `HarnessTurnFailedError` 导入。

### 测试

296 → 300 全过（新增：外部取消时仍显式关闭上游、`GeneratorExit` 不再抛新异常、
阻塞后端快速失败、提前退出关闭断言）。

## 1.0.0 (2026-12-17)

首个稳定版。**自本版起公共 API 纳入兼容性承诺**：同一主版本内不破坏签名与已
文档化的行为语义；确需变更时走「新增 + 弃用期」，不直接删除。

### 兼容性承诺

- README 新增「公共 API 稳定性（1.0 起）」章节，明确 Stable / Internal 分级：
  `AgentRuntime` / `AgentSession` / `AgentEvent` / `EventType` /
  `ConversationRunner` / `TurnRequest` / `StepRunner` / `StepRequest` /
  `StepOutcome` / `TurnJournal` / `RuntimePool` / `ExecutionPhase` /
  `TerminalPolicy` / `TerminalStream` / 异常层级与 `classify_error()` 返回值 /
  事件序号规则 / 终态语义 均为 **Stable**；SDK 适配与 `_` 前缀实现为 **Internal**。
- **不纳入承诺**：底层 SDK 行为与异常、模型输出内容、性能数值、Journal 容量
  上限、回放结果里的 `owner` / `key` 内部字段。
- 新增 `tests/test_public_api.py`（20 项）：把承诺变成可执行守卫——Stable 导出
  必须存在且列入 `__all__`、异常层级与 `kind` 不得漂移、`classify_error()` 返回
  值不得超出承诺集合、事件 wire 往返无损、事件类型 wire 值固定、协议版本钉死、
  回放字段集合固定、首个终态生效、失败终态绝不判成功、Runner 公共方法与签名
  不得缺失。破坏任意一条即测试变红。

### 修正

- `classify_error()` 文档补全：此前只列了 `cancelled / timeout / not_started /
  config / parse / harness / fatal`，遗漏了实际会返回的 `failed` /
  `incomplete` / `duplicate`。1.0 承诺前把文档改准，避免调用方按文档写分支
  漏判。

### 已知限制（1.0 范围外）

- 真实 Codex / DSH 双基座的长时间运行与并发压测**尚未执行**；本版的正确性
  建立在 296 项单测 / 故障矩阵 / 契约自测之上。第三方后端可用
  `agent_harness.testing.BackendContract` 自验。
- 平台侧（`mydjangovue`）尚未同步 1.0.0 wheel，执行器镜像需手动重建。

## 0.9.1 (2026-12-17)

### 第三方后端契约测试工具 + 公共 API 稳定性声明

- 新增 `agent_harness.testing.BackendContract`（unittest 基类）：第三方后端只需
  实现 `create_backend()` 即可自验。覆盖运行时启停、会话异步上下文管理器、事件
  协议（类型合法 / 序号递增）、**至多一个终态**、缺失终态被 strict 契约拒绝、
  首个终态处停止消费、提前退出后显式关闭上游流、usage 可解析、工具事件结构、
  `cancel()` 可用。可覆盖 `prompt` / `session_kwargs` / `check_ask` /
  `check_cancel`。
- `TerminalStream` 语义修正：消费方**主动**提前退出（上游未耗尽）时只负责显式
  关闭，不再抛「缺失终态」——放弃本轮是消费方的选择，不该被当成契约违反；
  只有上游流自然耗尽却无终态才判为 `HarnessIncompleteTurnError`。
- README 新增「公共 API 稳定性（1.0 起）」章节：明确 Stable / Internal 分级与
  承诺范围（签名、事件字段、异常层级、序号规则、终态语义），并列出**不纳入
  承诺**的部分（底层 SDK 行为、模型输出、性能数值、Journal 容量上限）。
- **测试**：270 → 276 全过（新增 `tests/test_testing_contract.py`：合规后端全绿，
  多终态 / 序号倒退 / usage 不可解析 / 缺 cancel 四类违规均被对应用例抓出）。

## 0.9.0 (2026-12-17)

### 终态策略统一（TerminalPolicy）

0.8.x 时终态处理分散在 `events.py`（以**最后一个**终态为准）、`conversation.py`
（首个终态 + 异常恢复）、`steps.py`（结果提取 + 成功截断）三处，改一处另一处
就漏。本版把规则收进新模块 `terminal.py`，两个 Runner 共用同一套实现。

新增 `agent_harness.terminal`：

- `TerminalPolicy`——终态策略核心：首个终态生效 / 事件过滤 / 一致异常 /
  缺失终态 / 限时 drain / 显式关闭。需要自定义取数方式（如可取消取数）的
  消费方直接用它。
- `TerminalStream`——即用封装：`async with TerminalStream(source) as events`，
  `async for` 只产出首个终态及其之前的事件，退出时完成 drain + 一致异常 +
  显式关闭。
- `TERMINAL_EVENT_TYPES` / `DEFAULT_DRAIN_TIMEOUT`（有测试防与事件层漂移）。

### 修复（0.8.4 独立包评审的三个问题）

- **StepRunner 不再把失败执行当成功返回**：底层先 `turn.failed` /
  `turn.cancelled` 又补发 `turn.completed` 时，此前 `iter_session_events` 以最后
  一个终态为准不抛异常，`run_chat` 又在 `completed` 处 `break`，于是失败执行
  返回了成功 outcome。现在失败 / 取消终态一定抛异常，不返回 outcome。
- **异常类型与已提交终态一致**：`failed → cancelled` / `cancelled → failed`
  这类矛盾终态下，抛出的异常类型必须与 Journal / 指标一致（此前 Journal 记
  `failed` 却抛 `HarnessCancelledError`）。类型一致时**原样抛出**上游异常
  （保留 `TimeoutError` / `HarnessIncompleteTurnError` 等原始分类），冲突时抛
  「与终态一致的异常」并用 `raise ... from` 异常链保留原始诊断信息。
- **返回前显式关闭上游流**：不再依赖 GC 时机，`run_chat` 返回时上游生成器的
  `finally` 已执行完（释放锁 / 后台任务 / SDK 资源），避免下一次调用撞上未
  完成的清理。
- **失败后上游阻塞及时失败**：`StepRunner.run_chat` 新增 `drain_timeout`
  参数，终态后阻塞按宽限超时兜底，不再无限期等待。

### 测试

248 → 270 全过。新增 `tests/test_terminal.py`（15 项策略单测）+ 两个 Runner 的
接入回归（StepRunner 失败/取消后补 completed、失败后阻塞、返回前关闭流；
ConversationRunner 两种矛盾终态的异常一致性；两个 Runner 规则一致性防漂移）。

## 0.8.4 (2026-12-17)

### 修复（0.8.3 独立包评审：终态策略 / 异常分类 / 阶段化失败 / 指标守恒）

- `ConversationRunner`：
  - **终态后不再接受事件**：收到 `turn.completed` 即停止消费底层流，行为异常的
    SDK 在 done 之后补发的 `text.delta` / 工具事件 / 重复终态一律丢弃，不再污染
    最终正文与 Journal（此前 `hellolate` 式的正文污染）。成功、失败、取消三条
    终态路径策略统一：首个终态生效。
  - **保留原始异常类型**：终态事件交付后把上游流走完（丢弃事件）以取回它自己的
    终态异常并原样抛出，调用方 `except TimeoutError` /
    `except HarnessIncompleteTurnError` 不再拿到被统一重构成的
    `HarnessTurnFailedError` 壳。新增 `TERMINAL_DRAIN_GRACE`（默认 5s）与
    `terminal_drain_grace` 构造参数：上游在终态后阻塞时超时兜底，绝不挂死本轮。
  - **阶段化失败事件**：新增 `ExecutionPhase`（acquire / startup / resume /
    skills / streaming / checkpoint / cleanup）。流外阶段（acquire / resume /
    skills / checkpoint 等）失败现在也补发 `turn.failed` / `turn.cancelled`
    终态事件，`data["phase"]` 标明阶段、`data["error_type"]` 标明原始异常类型，
    原始异常随后原样抛出。此前 checkpoint 写入失败只有 Journal 状态、没有事件。
  - **中断计入指标**：新增 `turns_interrupted`（消费方提前关闭生成器时计入），
    `stats()` 新增 `turns_running`，满足
    `turns_started == completed + failed + cancelled + interrupted + running`。
- `StepRunner`：
  - **终态策略与 `ConversationRunner` 统一**：收到 `turn.completed` 即停止消费，
    行为异常的 SDK 在 done 之后补发的 delta / 工具事件 / 重复终态不再污染
    `outcome.content` / `reply` / `usage`，也不再外发给 `on_event`。
- **测试**：237 → 248 全过（新增 completed 后 delta / 重复 completed /
  completed 后 failed / 保留 TimeoutError / 保留 IncompleteTurnError /
  checkpoint 失败带 phase / interrupted 指标 / 指标守恒 / 终态后会话清理 /
  终态后上游阻塞不挂死 / StepRunner 终态策略）；`DoubleTerminalChat` /
  `LateEventChat` 补齐 `__aexit__`，消除「关闭会话失败」日志噪音。

## 0.8.3 (2026-12-16)

### 修复（0.8.2 复查：轮次内部状态一致性）

- `ConversationRunner`：
  - **事件规范化**：所有对外产出（含 `session.checkpointed` / `turn.completed`
    / `turn.cancelled`）统一使用请求的 `turn_id` 与从 1 连续递增的 `sequence`
    （不再透出底层 SDK 的空/外部 turn_id 或不连续序号）。
  - **最终正文兜底**：底层 `turn.completed` 未带正文时，用已收到的 `text.delta`
    拼接作为最终回复，写入 `session.checkpointed.reply`、上下文摘要、Journal
    `result.reply` 与最终 `turn.completed.data.text`。
  - **终态承诺前移 / 取消闭环**：收到完成终态后立即移出活跃表（checkpoint 期间
    及 `turn.completed` 事件内调用 `cancel()` 返回 `False`）；取消/失败终态的
    Metrics 与 Journal 在交付终态事件之前完成，消费方收到 `turn.cancelled` /
    `turn.failed` 后立即 `aclose()` 也不会漏记或改写终态。
  - **重复 turn_id 拒绝**：新增 `DuplicateTurnError(HarnessError)`；活跃轮次或
    Journal 已留存的 `turn_id` 再次执行时直接拒绝，不污染原记录。
  - **终态唯一（复查修复）**：底层先发 `turn.failed` / `turn.cancelled` 又发
    `turn.completed` 时，收到第一个终态事件即停止消费后续事件并按该终态抛异常。
    修复前一轮会被计两次（failed + completed）、Journal 终态被静默改写成
    `completed`，且失败轮次的上下文仍会照常 checkpoint 落盘。
- `TurnJournal`：
  - **快照隔离**：写入（事件/结果）与读取（summary/events/result）均深拷贝，
    调用方修改返回值不会影响内部保存的数据。
  - **序号缺口识别**：`get(after_seq>0)` 除容量截断外，也会识别返回事件未从
    `after_seq+1` 连续递增的缺口并置 `reset_required=True`；新增 `has(turn_id)`。
  - **深拷贝兜底（复查修复）**：字段不可 `deepcopy` 时退化为浅拷贝——旁路日志
    不得因某个字段不可拷贝而打断主流程或让回放接口 500（0.8.3 初版会抛
    `TypeError`，属回归）。
  - **淘汰后 finish 不抛错（复查修复）**：`finish()` 目标记录已被淘汰时补建空
    归属记录，不再因 `TurnRecord` 缺 `owner` / `key` 抛 `TypeError`。
  - **游标超前识别（复查修复）**：`after_seq` 超出日志已知最大序号时置
    `reset_required=True`，客户端不再把「游标错乱」误判成「没有新事件」。
- **测试**：224 → 237 全过（新增 turn_id 统一、delta-only 回复兜底、完成事件内
  取消、取消事件后立即关闭统计、重复 turn_id 拒绝、终态指标/事件 exactly-once、
  Journal 快照隔离、序号缺口、游标超前、不可拷贝负载、淘汰后 finish、双终态与
  取消后迟到事件用例）。

## 0.8.2 (2026-12-16)

### 增量回放与故障测试

- `journal.TurnJournal`：
  - 回放结果新增 `first_sequence`（当前保留事件的最小序号）与
    `reset_required`（客户端 `after_seq` 已落在被截断淘汰的区间、必须重新
    拉取完整快照的标记），供平台做 `afterSeq` 增量续传与截断自愈。
  - 首次完整快照（`after_seq=0`）即使发生截断也不置 `reset_required`，
    由调用方按 `truncated` + 终态 `reply` 兜底。
- **故障矩阵测试**（`tests/test_fault_matrix.py`）：
  - 运行时：异常退出补失败终态并恢复、空闲回收与新请求竞争、容量等待超时、
    重建过程取消不泄漏槽位；
  - 聊天通信：连续取消幂等、完成后取消不降级、收到 done 后提前关闭仍记成功；
  - 数据一致性：双增量读者序号连续不重叠、截断后要求重置、journal 并发读写；
  - 工作流：步骤中途取消关闭上游、超时参数透传、中途切换基座/模型、
    失败后用新线程重试、空回复完成由平台产物守卫判定。

## 0.8.1 (2026-12-16)

### 修复（0.8.0 复查）

- `ConversationRunner`：
  - **排队/获取租约阶段取消或外部任务被取消时回收租约**：`_acquire_session`
    失败路径检查 `__aenter__` 是否已拿到租约，已拿到则调用 `__aexit__` 释放
    池槽位，避免会话永久卡在 busy；不再吞掉外层任务的取消信号（辅助等待任务
    改为取消 + 回调消费异常）。
- `events.iter_session_events`：
  - 原生 `stream_events()` 自身抛错且未产出终态时，先补发 `turn.failed` 事件
    （保留原异常类型与消息）再上抛，保证严格终态契约与事件回放一致。
- `journal.TurnJournal`：
  - `owner` / `key` 查询改为严格匹配：未记录归属的条目不再被带归属条件的
    查询命中。

## 0.8.0 (2026-12-16)

### 新增：执行可靠性 · 取消闭环 · 回放 · StepRunner

- **未知终态状态严格失败兜底**（`events.py`）：`done` 的 `status` 只接受
  `completed / success / succeeded`（缺省/空按 completed，兼容 DSH 不带 status）；
  `unknown / incomplete / aborted / expired / rejected` 等未知值产出 `turn.failed`
  （`error_type=unknown_status:<status>`，保留原始 `status`），严格模式抛
  `HarnessTurnFailedError`；原生 `stream_events` 缺失终态时也补发 `turn.failed`。
- **`TurnJournal`（`journal.py`）**：有界内存轮次日志（200 轮 / 每轮 2000 事件），
  记录 owner/key/status/events/result；支持 `after_seq` 增量回放、owner/key 校验、
  超限截断标记、只淘汰已结束轮次；`ConversationRunner.stats()` 暴露 journal 统计。
- **`ConversationRunner`**：
  - `TurnRequest.turn_id`（空则自动生成）；`cancel(turn_id, owner=, key=)` 线程安全
    请求取消活跃轮次（产出 `turn.cancelled` 后抛 `HarnessCancelledError`，不 checkpoint）；
  - `turn_events(turn_id, after_seq=, owner=, key=)` 回放；`active_turns()`；
  - 全轮次事件/终态写入 journal；`session.checkpointed` 携带 `turn_id`。
- **`StepRunner`（`steps.py`）**：工作流单轮执行统一内核
  `StepRequest / StepOutcome / StepRunner`；`run_chat()` 供已建会话的容器执行器与
  Django 工作流共用（事件消费、终态、结果/usage/工具汇总、TaskContext 注入、可选技能），
  `StepRunner(scope).run()` 供 `TaskAgentScope` 调用方直接使用。
- **测试**：188 → 207 全过（新增 `test_journal.py`、`test_steps.py`、`test_matrix.py`
  兼容性矩阵，以及未知状态 / 取消 / 回放回归用例）。

## 0.7.1 (2026-12-16)

### 修复（0.7.0 复查）

- `ConversationRunner`：
  - **提前关闭 / 取消时显式关闭底层事件流**：`stream()` 在 `finally` 中先
    `aclose()` 本轮事件迭代器再关闭 chat；`events.iter_session_events` 同样在
    `finally` 关闭原生 `stream_events()` / 兜底 `iter_agent_events()` 迭代器，
    避免消费方中途断开后后台轮次继续跑。
  - **成功指标结算时机**：checkpoint 成功后先记 `turns_completed` / 耗时 / 首 token
    指标，再产出 `session.checkpointed` / `turn.completed`；消费方收到终态事件即停止
    迭代时不再漏记成功或误记为失败。
  - `apply_skills` / `enforce_skill_selection` 返回非 dict 时降级为
    `supported=False`（不再在后续 `.get()` 处抛 `AttributeError` 打断整轮）。
- `handoff.TaskContext`：`from_dict()` / 构造时对非法或非正 `version` 容错回落
  `TASK_CONTEXT_VERSION`（兑现「永不抛」约定，坏状态不会让 `checkpoint` 失败）。
- 测试：185 → 188 单测全过（新增提前关闭事件流关闭/指标结算、非 dict 技能结果、
  TaskContext 非法版本用例）。

## 0.7.0 (2026-12-16)

### 新增：ConversationRunner · 结构化任务上下文 · 可观测性

- **`conversation.py`（核心）**：新增 `ConversationRunner` / `TurnRequest` 统一对话轮次
  编排（本地 Django 与容器 `executor_server` 共用同一实现）：
  - 池租约（含获取超时）→ `resume_detailed` → 任务上下文 / 历史回放 / 滚动摘要注入
    → 技能注入与逐轮收敛 → 统一事件流（strict 终态）→ checkpoint → 事件顺序；
  - **结构化输入**：`TurnRequest(prompt, history, skills, timeout, task_context)`；
    `prompt` 始终是用户原文，`history` 独立传入（不再用中文字符串标记猜测是否含历史）；
  - **done 顺序**：checkpoint 成功后才产出新事件 `session.checkpointed`，随后才产出
    `turn.completed`（业务层据此发前端 done）；失败 / 取消 / 缺失终态不落 checkpoint；
  - **会话 checkpoint 确认**：`session.checkpointed.data` 带 `history_applied`
    （历史回放已接收并处理）、`resumed` / `resume_reason`、`usage`、`chars`、`skills`、
    `duration_ms` / `first_token_ms` 等；
  - **技能收敛**收进包内（空列表也下发 `apply_skills` 清残留；`enforce_skill_selection`）；
  - **指标**：`ConversationRunner.stats()` 返回池快照 + 对话指标
    （turns / 恢复成功率 / 交接次数 / checkpoint 失败率 / 首 token 耗时 / 取消次数）。
- **`handoff.TaskContext`（0.7.0）**：结构化任务上下文（`objective` / `stage` /
  `notes` / `completed` / `artifacts` / `decisions` / `constraints` / `next_action`），
  `render()` 生成提示词块，`merge()` / `to_dict()` / `from_dict()`；
  `SessionState.task_context` 持久化、`ResumeResult.task_context` 返回、
  `checkpoint(..., task_context=...)` 传入（不传保留旧值）。
- **`events.py`**：新增 `EventType.SESSION_CHECKPOINTED = "session.checkpointed"`。
- **`pool.RuntimePool`**：
  - `pool.session(..., timeout=秒)` 租约获取超时（超时抛 `HarnessTimeoutError`，不残留 busy）；
  - `stats()` 新增 `idle` / `waiting` 与 `metrics`（acquires / acquire_timeouts /
    avg/max_acquire_wait_ms / factory 耗时统计 / rebuilds / evictions / idle_releases /
    unhealthy / stale_releases / created / factory_failures）；`stats(include_owners=False)`
    供健康接口脱敏展示。
- 测试：185 单测全过（0.6.2 为 160；新增 `tests/test_conversation.py` 与池超时/指标、
  TaskContext / SessionManager.task_context 用例）。

## 0.6.2 (2026-12-16)

### 修复（可靠性 · P0/P1）

- `pool.RuntimePool`：**修复重建期间取消导致槽位永久 busy 的卡死**。重建流程
  （含关闭旧 manager、建新 manager、写回槽位）整体纳入异常清理：任何失败/取消
  都复位 `busy`、摘除指向旧 manager 的槽位并唤醒等待者；新建未交付的 manager
  一并关闭，不再泄漏。
- `events`：统一**终态契约**（`iter_agent_events` / `iter_session_events` 默认
  `strict=True`）：只有 `turn.completed` 算成功；`turn.failed` /
  `turn.cancelled` 在事件下发后抛 `HarnessTurnFailedError` /
  `HarnessCancelledError`；流结束却没有任何终态事件时补发 `turn.failed` 并抛
  `HarnessIncompleteTurnError`。第三方/原生 `stream_events` 同样受约束。
- `errors`：新增 `HarnessTurnFailedError`（kind=failed）与
  `HarnessIncompleteTurnError`（kind=incomplete），导出到包顶层与
  `classify_error`。
- 测试：149 → 160 单测全过（新增重建取消卡死回归、失败/取消终态抛错、缺失终态、
  strict=False 兼容、原生 stream_events 终态校验，以及 `tests/test_contract.py` 契约测试）。

## 0.6.1 (2026-12-16)

### 修复（0.5.0 / 0.6.0 复查）

- `registry`：codex 的 `resume_requires` 补上 `model` —— resume 不透传 model，
  不比对会让「换模型」静默沿用旧线程的旧模型，也避免平台换模型后注入的历史
  回放被重复喂进旧线程。
- `session.resume_detailed`：指纹比对对 `skills` 做**严格元组比对**（空元组是
  「本轮不选技能」的有效值）。此前「空值不参与比对」导致 dsh 取消全部技能后
  仍续接带旧 `customSkillDirs` 的会话。
- `session.checkpoint`：`state.skills` 记调用方**传入**的技能根，而非适配器
  归一化后的 `chat._skill_roots` —— 否则下一轮指纹拿归一化值比原始入参永远
  不一致，同会话每轮都会新建。
- `pool.RuntimePool`：配置变更重建 manager 期间若池被 `close_all()`，关闭新
  manager 并抛错，避免泄漏一个不在池里的基座进程。
- `handoff.append_turn`：`max_chars=1` 时输出长度不再超限。
- 测试：146 → 149 单测全过（新增 skills 指纹 / checkpoint 入参 / 截断边界）。

## 0.6.0 (2026-12-16)

### 新增（P2 · 跨基座上下文恢复 / 全新会话可带上下文）

- `session_state.SessionState` 新增 `context: str = ""`：随会话状态持久化的
  业务上下文摘要（旧 `state.json` 缺该字段时回落空串，兼容存量）。
- `session.resume_detailed(...) -> ResumeResult`：返回 `chat` / `resumed` /
  `reason` / `previous_backend` / `previous_session_id` / `context`；原
  `resume()` 内部委托并仍返回 chat（旧调用零改动）。新建会话（换基座 / 换模型 /
  home 丢失 / import 失败）时 `context` 带回上一会话保存的摘要，供调用方作为
  首轮提示词前置上下文，实现跨基座 / 上下文丢失后继续。
- `session.checkpoint(..., context=None)`：`context` 传字符串=覆盖保存；
  不传/None=**保留**旧摘要（旧调用不会把摘要清空）。
- 新增 `handoff.append_turn(previous, user_text, assistant_text, max_chars=4000)`：
  滚动摘要纯函数（空白折叠、单条过长保留首尾、总量超限保留尾部）。
- 导出 `ResumeResult` / `append_turn` / `CONTEXT_DEFAULT_MAX_CHARS`。
- 测试：130 → 146 单测全过（新增 `tests/test_handoff.py`）。

## 0.5.0 (2026-12-16)

### 新增（P2 · 多会话并发池 RuntimePool）

- `pool`：新增 `RuntimePool` / `SessionLease`（导出到包顶层）。
  - 池化粒度 = **(owner, session key)**：每个会话独立 `SessionManager` →
    独立 `TaskAgentScope` / 基座进程；同会话串行，不同会话（同用户亦然）并行。
    解决此前「按用户一把锁」导致同用户多会话窗口排队的问题，同时隔离 codex
    `skills/extraRoots` 等进程级状态。
  - `pool.session(owner=..., key=..., config_fp=...)` 异步上下文：返回 `SessionLease`
    （`manager` / `rebuilt` / `config_fp`）；`config_fp` 变化时关闭旧 manager 并重建
    （磁盘 `SessionState` 与原生上下文保留，下次 resume 快路径）。
  - 容量：`max_per_owner` / `max_entries`（0 = 不限）；满了先淘汰空闲 LRU 槽位
    （关闭其 runtime），无空闲可淘汰则等待，绝不强杀正在跑的会话。
  - `release_idle()` 回收空闲超时槽位（跳过在跑的）；`invalidate(owner, key=None)`
    显式失效（空闲立即关闭，在跑的标 stale 于释放时回收）。
  - lease 体内抛出基座崩溃类异常（`TransportClosedError` 等名称特征 /
    `HarnessNotStartedError`）→ 释放时自动回收该 runtime，下次请求重建。
  - 可选同步 `health_check(manager) -> bool`：复用空闲槽位前校验，False/异常按失效处理。
  - `touch(owner, key=None)` 刷新活跃时间；`stats()` 返回可观测快照；`close_all()` 收尾。
- `backends.dsh`：DSH_HOME 级启动锁改为**模块级按 home 共享**（0.5.0 起
  RuntimePool 会为每个会话各建一个 `DshRuntime`，共享同一个 `DSH_HOME`；
  实例级锁挡不住跨 runtime 并发启动 `profiles/` 的竞态）。
- 测试：112 → 130 单测全过（新增 `tests/test_pool.py` 18 项）。

## 0.4.0 (2026-12-16)

### 新增 / 变更（P1 · 业务链路迁到统一事件，SDK 差异收回包内）

- `events`：`iter_session_events(chat, prompt, ...)` 会话级唯一入口 —— 优先走
  `chat.stream_events()`，第三方只实现旧 `stream()` 也能自动归一化；工具事件
  `data` 增加展示用 `title`（`运行命令 · …` / `修改文件 · …` / `调用工具 · …`，
  与旧 `summarize_thread_item` 同口径）与 `command` 字段。
- `skills`：新增 `enforce_skill_selection()`（纯回调，零 SDK 依赖）；`CodexSession`
  新增 `enforce_skill_selection(roots, keep_system_skills=...)` 方法（原先散在
  `executor_server/chat_service.py` 的私有 RPC 钻取整体收进包内）；`DshSession`
  同名方法返回 `supported=False`，业务侧不再 `if agent == "codex"`。
- `backends.dsh`：公开 `merge_endpoint_config`（`_merge_endpoint_config` 保留为别名）。
- `config`：新增 `config_fingerprint()` / `FINGERPRINT_FIELDS`（消除业务侧两份重复实现）。
- `errors`：统一基类 `HarnessError` + 子类 + `classify_error()`；`CodexServiceError`
  / `DshError` 改为继承它（旧捕获方式不变）。
- `capabilities`：新增 `event_stream` / `skills_at_session_start`；
  `SessionManager` 按后者决定技能根是否随会话创建传入（dsh=True / codex=False）。
- `TaskAgentScope.get()`：同一 scope 内收到**不同的显式 config** 时关闭旧基座并重建
  （config=None 仍沿用已有实例，不破坏旧调用）。
- 业务迁移：本地聊天、容器聊天、工作流步骤、Docker 执行器全部改走
  `iter_session_events()`；容器聊天 codex 工具事件由 `item` 改为与前端一致的 `tool`。
- 测试：97 → 112 单测全过（新增 `tests/test_v040.py`）。

## 0.3.0 (2026-12-16)

### 新增（P0 · 统一事件协议 v1）

- `events`：`EventType` / `AgentEvent`（含 `sequence` / `timestamp` / `backend` /
  `data` / `raw` / `protocol_version`）+ `to_wire()` / `from_wire()`（可直接推 SSE / 回放）。
- `iter_agent_events()`：把 codex（`StreamChunk` + RootModel `ThreadItem` + 嵌套
  `ThreadTokenUsage`）与 dsh（dict 块 + `DshCallRecord`）归一为同一套事件：
  `turn.started` / `text.delta` / `tool.completed` / `tool.failed` / `usage.updated` /
  `turn.completed` / `turn.failed` / `turn.cancelled`（`reasoning.delta`、`tool.started`
  先占位，legacy 流不伪造）。
- `CodexSession.stream_events()` / `DshSession.stream_events()`：与旧 `stream()`
  同源的双轨旁路（旧流与旧调用方零改动）；异常/取消先补事件再原样上抛。
- `item_to_dict()` / `normalize_usage()` 进包：业务层不再重复处理 SDK 形状差异
  （`_item_dict` / `_usage_dict`）。
- 契约测试：`tests/test_events.py` + `tests/fixtures/events_golden.json` 黄金样本，
  覆盖 RootModel 扁平化、老版 pydantic、usage 嵌套/平铺、失败/取消/提前退出关闭上游。

### 约束

- 新增符号带默认值；`AgentSession` / `AgentRuntime` 契约与旧 `stream()` 行为不变，
  零 SDK / 零 Django 依赖，81 → 97 单测全过。

## 0.2.1 (2026-12-16)

- codex：`_config_overrides` 支持从配置顶层键透传 `model_context_window` /
  `model_max_output_tokens`（映射为 codex config.toml 的同名键）——修复平台
  模型目录里填的上下文窗口对 codex 基座不生效的问题（SDK 按内置元数据自报）。
- dsh：`_merge_endpoint_config` 支持顶层键透传；`_render_route_patch` 在模型
  目录缺失（远端容器模式）时回落顶层键填写 `contextWindow` / `maxTokens`。

# 变更记录

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本遵循语义化版本。

## [0.2.0] - 2026-12-07

### 新增（P0 · 会话状态抽象层）

- `session_state`：`SessionState`（跨基座可序列化的会话身份）、`SessionEvent` 统一事件
- `session_store`：`SessionStore` Protocol + 三档默认（InMemory / FileSystem / Null），
  `create_default_session_store()`；文件系统版原子写 + per-key 锁 + opaque key
- `session`：`SessionManager`，包内编排恢复快慢路径、指纹校验、home 丢失检测
- `session_home`：适配器专用 home 打包/检测工具（zip slip 防线）
- `capabilities`：新增 `resume` / `resume_scope` / `resume_requires` / `portable_export`
  四个能力字段（默认保守 False，不改现有行为）
- 两家适配器新增 `session_home_exists` / `export_session` / `import_session`

### 约束

- 新增字段/方法全部带默认值；现有 `build_agent` / `TaskAgentScope` / `services.py` 零改动
- 45 → 81 单测全过（新增 36 项，零 SDK / 零 Django 依赖）

## [0.1.0] - 2026-12-03

首个独立发布版本。此前该包内嵌在 CodeForge 平台的 `django-master/core/agent` 下，
本版抽出为独立库，行为与抽取前逐字等价。

### 新增

- `contracts`：`AgentRuntime` / `AgentSession` 两个 Protocol（别名 `HarnessRuntime` / `HarnessSession`）
- `registry`：`HarnessRegistry` / `HarnessSpec`，替代硬编码 if/else；重复注册同名报错
- `scope`：`TaskAgentScope` 任务级 agent 池、`build_agent()`、`resolve_backend()`
- `capabilities`：`SandboxLevel` / `HarnessCapabilities` / `StreamChunkSpec` / `UsageRecord`
  / `SkillReport` / `UserInputRequest` / `UserInputAnswer` / `ExecutionReport`
- `backends.codex`：接入点配置翻译、MCP 注入、思考档位归一、沙盒档位映射、问答回调注入
- `backends.dsh`：运行时槽位池、路由 patch、技能注入、事件映射、沙盒映射、问答回调注入
- `codex.service` / `codex.consumer`：codex 单次调用与多轮会话封装
- `effort` / `mcp` / `text`：两个基座共用的公共工具

### 约束

- 零核心依赖（仅 stdlib）；SDK 通过 extras 按需安装，且惰性 import
- Python `>=3.12,<3.13`
- `openai-codex==0.172.0`、`deepseek-harness-sdk==0.2.2rc2` 硬钉

### 已知限制

- dsh 的 `cancel()` 是降级实现（wire 未暴露 per-turn cancel），`capabilities.interrupt=False`
- dsh 的沙盒是 session 级（进程级参数），换档会换子进程
