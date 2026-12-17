---
type: concept
title: 配置体系：接入点 dict、配置指纹、effort 映射与环境变量
description: 接入点配置的纯 dict 契约与各约定键（provider_id/protocol/base_url/api_key/model、extra、MCP 三键、user_input_handler）在 codex 与 dsh 两侧的不同消费方式，config_fingerprint 的字段集与「配置变了要重建基座」判定口径，reasoning_effort 通用档位到基座原生值的映射与存量兼容，以及 GEN_AGENT_BACKEND / AGENT_HARNESS_SESSIONS / GEN_DSH_* 等环境变量的读取优先级与凭据注入边界。
tags: [configuration, endpoint-config, config-fingerprint, reasoning-effort, environment-variables, credentials]
---

# 配置体系：接入点 dict、配置指纹、effort 映射与环境变量

「接入点配置」在 agent-harness 里始终是**一个纯 dict**：业务侧从平台的 AgentEndpoint 行
组装出来，经 `build_codex_agent(config=...)` / `build_dsh_agent(config=...)` 或注册表
`registry.build(name, config=...)` 传入。核心层与注册表**零 Django 依赖**——settings 的
读取由调用方（平台）完成、或只在适配层内部发生，本层只认纯 dict
（[src/agent_harness/registry.py](../../src/agent_harness/registry.py) 模块说明）。
`config=None` 在两个基座上都表示「走系统默认」：codex 完全走 `~/.codex/config.toml`，
dsh 完全走 settings / 环境变量读出的系统默认。

指纹算法（`config_fingerprint` 的字段集与判定口径）见第二节；两个消费点
（`RuntimePool` / `ConversationRunner`）的完整机制、`resume_requires` 双判据与逐字保留的
存量默认值见 [配置指纹与基座默认值](configuration-and-fingerprints.md)。本页其余部分聚焦
**约定键的语义**、**两侧消费方式的差异**、**effort 映射**与**环境变量边界**。

## 一、约定键总表

接入点 dict 的键分三层：**顶层供应商字段**、**`extra` 子字典**、**MCP 约定键**。

| 键 | 层级 | codex 侧消费 | dsh 侧消费 |
|---|---|---|---|
| `provider_id` | 顶层 | `model_provider=<id>` 及 `model_providers.<id>.*` 命名空间 | 作为**路由声明的名字**写入 `--patch`（非直传运行时的名字） |
| `protocol` | 顶层 | 经 `_WIRE_API_BY_PROTOCOL` 映射为 `wire_api`（0.147 起两种协议都映射为 `responses`） | 经 `_DSH_API_BY_PROTOCOL` 映射为 pi-ai 路由的 `api`（wire） |
| `base_url` | 顶层 | `model_providers.<id>.base_url` | 路由声明的 `baseURL`；声明式路由**不继承**系统默认 `GEN_DSH_BASE_URL`，未填时清空 |
| `api_key` | 顶层 | 经 `env` 注入子进程变量 `CODEX_USER_API_KEY`，`env_key` 指向它 | 经 `env` 注入子进程变量 `GEN_ENDPOINT_API_KEY`，声明里 `apiKeyEnv` 指向它 |
| `model` | 顶层 | `model=<model>`（仅**构建默认**，实际模型按会话传入） | 运行时级参数，进 (cwd, model) 槽位 key |
| `model_context_window` / `model_max_output_tokens` | 顶层 | 归一为正整数后覆盖 `model_context_window` / `model_max_output_tokens` | 写进路由声明的 `contextWindow` / `maxTokens`（模型目录优先，取不到才用顶层键） |
| `name` | 顶层 | 不使用 | 路由声明的 `displayName`（可选） |
| `model_catalog` | 顶层 | 不使用 | 取当前模型条目补全声明（可选） |
| `extra.reasoning_effort` | extra | 通用档位 → `normalize_effort(raw, "codex")` → `default_effort` | 通用档位 → `normalize_effort(raw, "dsh")`；仅在 extra 确实配了时覆盖系统默认 |
| `extra.start_timeout` | extra | 归一为正 float 后作为 `CodexAgent` 启动超时 | 不使用 |
| `extra.profile` / `extra.dsh_home` / `extra.dsh_bin` | extra | 不使用 | 字符串类白名单，原样透传覆盖系统默认 |
| `extra.initialize_timeout` / `turn_timeout` / `shutdown_timeout` / `max_runtimes` / `max_tokens` | extra | 不使用 | 数值类白名单，类型归一且**容错**（非法/非正一律忽略、沿用系统默认） |
| `extra.request_timeout` | extra | 不使用 | 允许 `None`（不限握手回执），无需默认 |
| `mcp_servers` / `mcp_disable_inherited` / `mcp_env` | 顶层 | 见第五节 | 见第五节 |
| `user_input_handler` | 顶层 | 显式形参优先，其次 `config["user_input_handler"]` | 同 codex 口径（`build_dsh_agent` 形参或 config 键） |

两条贯穿两侧的原则：

- **缺省/空白一律不注入**：codex 侧各字段缺省就不生成对应 override（让 codex 走自己的
  默认，而不是塞空串）；dsh 侧 `_blank_to_none` 把空串 / `0` 归一成 `None`，一律视为
  「未填」不覆盖系统默认——否则空串 api_key 会把环境里真实的 Key 覆盖成空。
- **用户配错一条不该让整批任务崩**：effort 非法值回退 `low`、数值类 extra 非法/非正
  忽略、MCP 条目不完整跳过并告警；但 dsh 侧的 `provider_id` 形态与 `protocol` 取值是
  **刻意 fail fast** 的例外——静默换一条路由会让请求发往不相干端点，错误指向上游 4xx，
  极难定位（见 [merge_endpoint_config](../../src/agent_harness/backends/dsh.py) 的 Raises 说明）。

## 二、config_fingerprint：哪些键变化要重建基座

接入点 dict 里只有**影响 SDK 连接 / 构建期参数**的键会触发「配置变了要重建基座」，
判定口径由 [config.py](../../src/agent_harness/config.py) 统一（0.4.0 收进包内，此前平台侧
`apps/biz/chat/service.py` 的 `_config_fingerprint` 与 `executor_server/chat_service.py`
的 `_config_fp` 各写一份，字段顺序与算法完全一样、属于会漂移的重复实现）：

```python
FINGERPRINT_FIELDS: tuple[str, ...] = (
    "provider_id", "protocol", "base_url", "api_key", "model",
    "model_context_window", "model_max_output_tokens",
)

def config_fingerprint(config: Any) -> str:
    if not isinstance(config, dict):
        return ""            # 非 dict / None → 空串 = 不参与判定
    raw = "|".join(str(config.get(k) or "") for k in FINGERPRINT_FIELDS)
    extra = config.get("extra") or {}
    effort = (extra.get("reasoning_effort") or "") if isinstance(extra, dict) else ""
    raw += f"|effort:{effort}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
```

- **字段集就是上面 7 个顶层键 + `extra.reasoning_effort`**：`reasoning_effort` 必须进指纹，
  因为它是基座**构建期**参数（codex 的 `default_effort`、dsh 的
  `DeepSeekHarnessConfig(reasoning_effort=...)`）——不进指纹则换思考档位既不重建也不生效。
  它被单列成 `|effort:` 一段而不是并入元组，正是为了让拼接串保持「7 段字段 + 1 段 effort」的
  遗留形状；`extra` 不是 dict 时该段取空串、不抛错。
- **api_key 只进哈希原文、不落明文**：它参与拼接串（所以换 Key 会触发重建），但指纹本身只是
  sha256 的前 16 位十六进制、**不含明文**；[src/agent_harness/config.py](../../src/agent_harness/config.py)
  的模块 docstring 明确「api_key 只进哈希原文，不落日志 / 指纹本身不含明文」。结合第三、四、五节
  的注入方式，Key 在包内的去向只有三处：启动子进程时的环境变量（codex `CODEX_USER_API_KEY` /
  dsh `GEN_ENDPOINT_API_KEY`）、参与哈希的原文、以及池与会话状态里持久化的**指纹值**——
  没有任何一处会把 Key 写成配置文件或日志。
- **MCP 三键与超时类 `extra` 不进指纹**：只有上面 7 个顶层键加 `extra.reasoning_effort` 会影响
  判定，所以「换 MCP 清单 / 改超时」不走重建基座的路径。
- **非 dict（`None` / 字符串 / 列表）返回空串**，语义是「不参与判定」而不是「哈希空配置」：
  下游据此让不传 config 的调用复用已有实例，而不是把已建好的基座顶掉。
- **拼接串是跨版本兼容契约**，固定为
  `provider_id|protocol|base_url|api_key|model|context_window|max_output|effort:<档位>`，
  [tests/test_v040.py](../../tests/test_v040.py) 的 `TestConfigFingerprint` 逐字断言了这条公式
  （`"p|openai-chat|http://x|k|m|||effort:low"` 的 sha256 前 16 位）、长度 16、对 `model` 与
  `extra.reasoning_effort` 变化敏感，且 `None` / str / list 返回空串——**改字段顺序、分隔符或
  截断长度等于破坏跨版本兼容**，存量指纹在平台侧是可持久化比对的。

```mermaid
flowchart TD
    A["接入点 dict 或 None"] --> B{"是 dict?"}
    B -->|"否"| C["返回空串：不参与判定"]
    B -->|"是"| D["按 FINGERPRINT_FIELDS 顺序拼接七个顶层键"]
    D --> E["追加 effort 段，取值自 extra.reasoning_effort"]
    E --> F["sha256 取前 16 位十六进制"]
    F --> G{"与槽位已存的 config_fp 比对"}
    G -->|"两边都非空且不同"| H["关闭旧基座并重建"]
    G -->|"相同或任一方为空"| I["复用现有实例"]
```

*图：`config_fingerprint` 从接入点 dict 到「重建 / 复用」判定的完整路径。*

`FINGERPRINT_FIELDS` 与 `config_fingerprint` 都从 `agent_harness` 顶层导出
（[src/agent_harness/\_\_init\_\_.py](../../src/agent_harness/__init__.py)）。包内三处消费同一套算法：

| 消费点 | 作用域 | 指纹变化时的行为 |
|---|---|---|
| `TaskAgentScope.get(backend, config=...)`（[scope.py](../../src/agent_harness/scope.py)） | 一个任务作用域内的某基座实例 | 重建实例；重建前 `close()` 旧实例，超时 / 失败只告警、不阻断重建（`CLOSE_TIMEOUT=30.0`） |
| `RuntimePool.session(owner, key, config_fp=...)`（[pool.py](../../src/agent_harness/pool.py)） | `(owner, session key)` 槽位持有的 `SessionManager` | 关闭旧 manager 并重建；磁盘 `SessionState` 与原生上下文保留，下次 `resume` 走快路径 |
| `ConversationRunner.stream()`（[conversation.py](../../src/agent_harness/conversation.py)） | 一轮对话 | 默认自算 `config_fp or config_fingerprint(config or {})`，再传给池租约 |

三处遵循同一条**空值不参与判定**规则：`fp` 为空串时一律复用已有实例，只有**两边都有非空
指纹且不同**才重建。指纹决定的是「换不换基座实例」；换进来的实例是续接旧会话还是开新会话，
由 `HarnessCapabilities.resume_requires` 的字段逐项比对决定（另一套判据），完整关系见
[配置指纹与基座默认值](configuration-and-fingerprints.md)。

## 三、codex 侧：config_overrides + env 两路注入

[backends/codex.py](../../src/agent_harness/backends/codex.py) 的 `build_codex_agent`
只做「按平台约定构造实例」，把供应商配置翻译成两样东西，交给 `CodexConfig`：

- **`config_overrides`**（等价于 codex CLI 的 `-c key=value`，只作用于本次启动的子进程、
  不写 `~/.codex/config.toml`）：模型、provider 命名空间（`model_providers.<id>.name`
  必填——缺失会让子进程起不来，表现为 `TransportClosedError`；用 ASCII 安全的
  `provider_id` 而非中文显示名）、`wire_api`、`base_url`、`env_key`、窗口/输出上限，
  以及 MCP 覆盖项。
- **`env`**（启动子进程前注入的环境变量）：用户 `api_key` 放进固定变量名
  `CODEX_USER_API_KEY`（`CODEX_USER_API_KEY_ENV`），与 `model_providers.<id>.env_key`
  配对——这是 codex 官方「自定义 provider 用环境变量存 key」的标准做法；内置 MCP 的
  凭据变量值也在这里注入。api_key **最后写入**，不允许被同名 MCP 变量覆盖。

两个与供应商无关的 override（`sandbox_mode=danger-full-access` 与 `web_search=disabled`）
**无条件注入**——`config=None` 的冒烟分支也带上，否则那条分支会把 web_search 打开、
在不支持该 server-side tool 的网关上第一轮就失败。

与 dsh 的关键差异：codex 的 `model` 只是**构建默认**——agent 由任务级 scope 按基座缓存，
而模型是步骤级解析的，实际模型由调用方在 `session(model=...)` 按会话传入
（线程级生效）。`sandbox_mode` / `approval_mode` 刻意不开放配置注入（沙箱已固定为
danger-full-access，审批档位待真 key 验证）。

## 四、dsh 侧：系统默认 + 接入点叠加

dsh 的配置是**两段合成**（[backends/dsh.py](../../src/agent_harness/backends/dsh.py)）：

1. `_read_settings(settings_obj=None)` 读系统默认：有 Django 且已配置（以探测
   `settings.BASE_DIR` 判定）就从 Django settings 读 `GEN_DSH_*`；独立包场景回落
   **同名环境变量** + 当前工作目录。`GEN_DSH_HOME` 缺省时落 `<BASE_DIR>/.dsh`
   （SDK 明确拒绝隐式使用 `~/.dsh`），独立包场景落 `<cwd>/.dsh`。settings 只在
   **真正构造实例时**才访问（本模块会在无 Django 的场合被 import）。
2. `_merge_endpoint_config`（公开别名 `merge_endpoint_config`，0.4.0）把该用户在该
   基座的激活接入点**叠加**（而非替换）到系统默认之上：接入点只填用户关心的几个字段
   （key / 模型 / 地址），其余（DSH_HOME、超时、池上限等）沿用系统默认——「只填 key
   就行」。顶层 `base_url` / `api_key` / `model` 直接透传；`provider_id` 经
   `_PROVIDER_ID_RE`（`^[a-z][a-z0-9-]{0,62}$`）校验后成为**路由声明的名字**
   （dsh 的 provider 是「已声明路由」的注册表，直传未声明的名字会被 `NO_ADAPTER` 拒绝），
   `protocol` 必须落在 `_DSH_API_BY_PROTOCOL`（openai-chat / openai-responses /
   anthropic）内，否则 `DshError`。`provider_id` 为空（老数据）才回落内置路由
   `deepseek-official`，此时协议也只允许与内置 wire 相符的取值。

声明式路由有一条容易忽略的规则：**不继承系统默认 `base_url`**——用户没填地址时清空，
让该路由用自己的默认地址；否则 anthropic / 其它网关的请求会静默发往 DeepSeek 官方端点，
报 404 且极难定位。路由未填地址时按 provider 名去重告警一次（子进程按槽位拉起，
不节流会刷屏）。

dsh 的 `permission_mode` 刻意**不进接入点 extra 白名单**：它是平台级取舍（worker 无人
值守，必须 `danger-full-access`），不该由单个用户的供应商配置决定；只有部署侧的
`GEN_DSH_PERMISSION_MODE` 能改它。运行时槽位按 `(cwd, model, 技能根, 权限档)` 分槽，
进程级参数（技能根、`DSH_PERMISSION_MODE`）必须进槽位 key——换它们就换子进程。

## 五、MCP 约定键与凭据边界

三个约定键（[src/agent_harness/mcp.py](../../src/agent_harness/mcp.py) 的
`MCP_SERVERS_KEY` / `MCP_DISABLE_INHERITED_KEY` / `MCP_ENV_KEY`）只在调用方
**显式带上**时才启用管控：不传 `mcp_servers` = 冒烟 / 系统默认链路，行为逐字不变。
两侧都只在 config 里**含 `mcp_servers` 键**时才动作——codex 的 `_config_overrides`
与 dsh 的 `_merge_endpoint_config` 都用 `if MCP_SERVERS_KEY in config` 作闸，
容器侧构造 `DshRuntime(config=显式字典)` 不带这两个键就不会生成 patch。

- `mcp_servers`：内置 MCP 清单，每项含 `name` / `transport`（stdio / http / sse）/
  `command` / `args` / `url` / `env_ref`。codex 侧经 `mcp_overrides()` 翻译成
  `-c mcp_servers.<id>.*` 覆盖项（值用 `json.dumps` 生成 TOML 字面量；每项末尾补一条
  `enabled=true`；旧式 sse 在 codex 侧不可用、跳过并告警——`transport="sse"` 会被 CLI
  静默忽略，若当 streamable_http 连会 405）；dsh 侧经 `render_dsh_mcp_patch()` 渲染成
  `--patch` 的 `- insert:` 块（`@deepseek-ai/dsh-mcp-client` 插件行，`transport` 写
  `streamable-http` / `sse` / `stdio`），清单为空或无有效条目时返回空串、调用方跳过生成
  patch 文件（避免写出 `- insert:` 后为空、会被 dsh 拒绝的文件）。
- `mcp_disable_inherited`：**只在 codex 侧生效**。codex 会**隐式继承**宿主
  `~/.codex/config.toml` 的 MCP，且 `-c mcp_servers={}` 不能清空继承表（merge 语义）
  ——只能把「不在内置清单里」的宿主项逐个 `enabled=false`。枚举函数
  `inherited_mcp_names()` 读 `CODEX_HOME`（默认 `~/.codex`），读不到 / 解析失败返回
  空集（不让一个可选文件拖垮任务）；与内置清单同名的宿主项自动排除（以内置配置为准）。
  dsh 的 `_merge_endpoint_config` 只透传 `mcp_servers` 与 `mcp_env` 两键，不读这个开关。
- `mcp_env`：内置 MCP 的 `env_vars` / `bearer_token_env_var` 只声明**变量名**，真实值
  在启动 agent 那一刻经 `CodexConfig(env=...)`（codex）或 `DeepSeekHarnessConfig(env=...)`
  （dsh）注入子进程——**不落配置文件、不进 job 包、不进日志**；dsh 的 patch 文件里
  只有 `!!js process.env.X`，所以凭据轮换不需要改文件名（patch 文件名只是文本内容的
  sha1 摘要）。codex 侧 http server 只支持一个 bearer token 变量（取 `env_ref` 第一个，
  多个则告警）；dsh 侧的 Authorization 派生变量名由 `dsh_auth_env_name()` 生成
  （`DSH_MCP_AUTH_` 前缀，截到 64 字符），因为 codex 会自己加 `Bearer` 前缀而 dsh 的
  `headers.Authorization` 拿到什么就发什么。
- `mcp_audit(servers)` 是配套的**审计摘要**函数：只返回 `name` + `transport` 两个字段，
  刻意**不带** `command` / `url` / `env_ref`——即使清单里写了凭据变量名以外的敏感内容，
  审计输出也不会带出去。

标识校验刻意**宽松于表单**：注入层只要求点路径安全（ASCII 字母数字 `-` `_`，长度 1~64），
因为宿主继承来的 MCP 可能是单字符或含大写（如 GitHub）——套用表单的严格正则会让这些项
漏掉、不被 `enabled=false` 关掉，等于隔离出现缺口。dsh 侧另有一条：`env_ref` 里的变量名
必须匹配 `[A-Z][A-Z0-9_]{1,63}` 才会被渲染进 patch，不匹配的值静默丢弃。

## 六、effort：通用档位到原生值的映射

[effort.py](../../src/agent_harness/effort.py) 刻意零依赖（不 import SDK / Django）。
平台在「我的 Agent 配置」里只给用户一个**通用档位**下拉（关闭 / 低 / 中 / 高 / 极高），
但两个基座的原生取值不同：codex 是 `none / minimal / low / medium / high / xhigh`，
dsh 是 `off / low / high / max`。统一存通用档位、构建基座时再映射，用户只选一次。

```python
EFFORT_CHOICES = {"off": ..., "low": ..., "medium": ..., "high": ..., "xhigh": ...}
DEFAULT_EFFORT = "low"

_TO_CODEX = {"off": "none", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh"}
_TO_DSH   = {"off": "off", "low": "low", "medium": "low", "high": "high", "xhigh": "max"}
```

- **存量兼容**：该字段此前只以裸 JSON 存在，部分用户手敲过原生值。`normalize_common`
  经 `_ALIAS_TO_COMMON` 同时识别三套取值：通用名（identity）、codex 原生
  （`none`→`off`、`minimal`→`low`）、dsh 原生（`max`→`xhigh`）。
- **容错**：认不出来（拼错、多余空格、数字）一律回退 `DEFAULT_EFFORT = "low"`，
  不让一处配置拼错拖垮整批任务；`default` 参数自身也先走一次 alias 归一（调用方可能
  拿原生值当回退，如 `default="max"`）。
- **映射细节**：`medium` 在 dsh 侧折中取 `low`（dsh 无 medium，避免高开销）；
  codex 的 `minimal` 在通用层无对应档，反向归到 `low`（避免与「关闭」混淆）。
- **未知基座显式抛 `ValueError`** 而不是静默透传通用名——通用名未必是那个基座的合法值，
  静默透传会让新增基座时踩坑。
- ⚠️ 前端 `AgentEndpointFormDialog.vue` 的 `EFFORT_OPTIONS` 有一份对应副本
  （Python/TS 无法共享代码），改档位时两处必须同步。

两侧调用点：codex 在 `build_codex_agent` 内 `normalize_effort(raw, "codex")` 后构造
`ReasoningEffort`（它是 str 子类、构造不校验，必须先归一）；dsh 在
`_merge_endpoint_config` 内 `normalize_effort(raw, "dsh")`，且**只在 extra 确实配了时**
覆盖——没配则保留 `_read_settings()` 从 `GEN_DSH_REASONING_EFFORT` 读到的系统默认。
codex 侧 effort 默认 `low` 是有意为之：生成类步骤是多轮工具往返的长链，思考档位越高、
每次工具调用间被放大的推理开销越大。

## 七、环境变量与读取优先级

| 环境变量 | 读取处 | 语义与优先级 |
|---|---|---|
| `GEN_AGENT_BACKEND` | [scope.py](../../src/agent_harness/scope.py) 的 `resolve_backend` | 默认基座。优先级：显式注入的 settings 对象 → Django settings → 环境变量 → 默认 `codex`。Django 分支不可省：`override_settings(...)`（测试）与 settings 硬编码只改 settings、不改环境变量，少了这一步会静默失效；无 Django 时 `LazySettings` 抛异常、兜住后回落环境变量分支。空值回落 codex（老部署 .env 无此变量），非法值抛 `ValueError` |
| `AGENT_HARNESS_SESSIONS` | [session_store.py](../../src/agent_harness/session_store.py) 的 `DEFAULT_SESSIONS_ROOT` | `SessionManager(store=None)` 时 `FileSystemSessionStore` 的根目录，默认 `~/.agent-harness/sessions` |
| `GEN_DSH_*` | [backends/dsh.py](../../src/agent_harness/backends/dsh.py) 的 `_read_settings` | dsh 系统默认：`GEN_DSH_HOME` / `GEN_DSH_PROVIDER`（默认 `deepseek-official`）/ `GEN_DSH_MODEL`（默认 `deepseek-v4-flash`）/ `GEN_DSH_PROFILE`（默认 `sdk`）/ `GEN_DSH_API_KEY` / `GEN_DSH_BASE_URL` / `GEN_DSH_BIN` / `GEN_DSH_REASONING_EFFORT` / `GEN_DSH_MAX_TOKENS` / `GEN_DSH_INITIALIZE_TIMEOUT`（30s，只保护握手）/ `GEN_DSH_REQUEST_TIMEOUT` / `GEN_DSH_TURN_TIMEOUT`（43200s，整轮兜底）/ `GEN_DSH_SHUTDOWN_TIMEOUT`（5s）/ `GEN_DSH_MAX_RUNTIMES`（3）/ `GEN_DSH_PERMISSION_MODE`。有 Django 时从 settings 读，否则从同名环境变量读；接入点 `extra` 有值时才覆盖（叠加而非替换） |
| `CODEX_USER_API_KEY` | [backends/codex.py](../../src/agent_harness/backends/codex.py) | 用户 api_key 的**注入变量名**（非读取来源）：`model_providers.<id>.env_key` 指向它，真实值在启动那一刻经 `_env()` 注入子进程；写入顺序刻意放最后 |
| `GEN_ENDPOINT_API_KEY` | [backends/dsh.py](../../src/agent_harness/backends/dsh.py) | dsh 侧同角色变量名，路由声明里 `apiKeyEnv` 指向它。刻意**不用** `DSH_` / `DEEPSEEK_` 前缀——`DSH_*` 是 dsh bootstrap 的保留前缀，避免与运行时的启动环境快照互相干扰 |
| `CODEX_HOME` | [codex/service.py](../../src/agent_harness/codex/service.py)、[mcp.py](../../src/agent_harness/mcp.py) | codex 线程归档与 skills 的 home（默认 `~/.codex`）；继承 MCP 枚举也读它 |
| `DSH_PERMISSION_MODE` | [backends/dsh.py](../../src/agent_harness/backends/dsh.py) 的 `_spawn_blocking` | dsh **官方定义**的配置名（原样使用）：运行时据此切换审批策略；平台默认注入 `danger-full-access`（审批策略 `never`，无人值守下 `ask` 只会得到 `outcome=unavailable`） |

凭据边界一句话总结：**所有 key 都不落配置文件**——codex 走 `env_key` 指向的子进程
环境变量，dsh 走声明里的 `apiKeyEnv`；MCP 凭据在 patch / override 文件里只有变量名。
`RuntimePool` 明确不隔离 `CODEX_HOME` / `DSH_HOME`（它们是卷 / 环境级共享边界，
进程级隔离由池负责，详见 [pool.py](../../src/agent_harness/pool.py) 模块说明与
[池调度](../workflows/pool-scheduling.md)）。

## 八、编排层对 config 的消费（ConversationRunner）

[conversation.py](../../src/agent_harness/conversation.py) 的 `ConversationRunner.stream()`
是本地 Django 与容器执行器共用的轮次编排，它对接入点 dict 的处理遵循三条分工：

- **config 只用于指纹与恢复判定，不直接构造基座**：进入执行体后先算
  `fp = config_fp or config_fingerprint(config or {})`（调用方显式传入的 `config_fp`
  优先），连同可选的空闲回收一起交给池租约 `_acquire_session`；随后把 config 原样
  传给 `manager.resume_detailed(key, backend=..., config=..., cwd=..., model=...,
  sandbox=..., skills=...)`。基座的实际构造发生在更下游的
  `SessionManager → TaskAgentScope.get(backend, config=...)`。
- **cwd 由编排层负责建目录**：`Path(cwd).mkdir(parents=True, exist_ok=True)` 在取租约
  之前执行——工作目录是步骤级参数，不属于接入点配置。
- **model / sandbox 是步骤级参数，不是接入点键**：它们与 `skills` 一起逐轮传入，
  决定 dsh 的运行时槽位与 codex 的会话参数；接入点里的 `model` 只是构建默认
  （见第三节的说明）。

因此「换接入点配置」与「换模型 / 换沙箱」走的是两条不同的生效路径：前者经指纹触发
池 / scope 的基座重建，后者逐轮传入、由 `SessionManager` 的 `resume_requires` 比对
决定续接还是开新会话。完整机制见
[池调度](../workflows/pool-scheduling.md) 与
[对话轮次编排](../workflows/conversation-turn.md)。

## 九、扩展点与注意事项

- 第三方基座经 `HarnessRegistry.register(HarnessSpec(name, factory))` 加入，工厂签名
  `(*, config, logger, **kwargs)`——`config` 就是同一份纯 dict；注册表对 `config`
  不做任何解释，键的语义完全由适配器定义（`HarnessSpec.build` 只把它原样交给工厂）。
  见 [契约与注册表](../architecture/contracts-and-registry.md)。
- `build_*_agent` 的 `**overrides` 透传优先级最高（供测试 / 特殊场景），dsh 侧在
  `merged.update(overrides)` 时甚至晚于接入点叠加——测试注入可以压过用户配置。
- `user_input_handler` 支持两种给法（显式形参优先、其次 `config["user_input_handler"]`），
  因为注册表路径只能传 config；不注入时两侧都保持 SDK 默认（不询问），行为不变。
- 改协议取值时注意事实源分布：codex 的 `_WIRE_API_BY_PROTOCOL` 在
  [backends/codex.py](../../src/agent_harness/backends/codex.py)、dsh 的
  `_DSH_API_BY_PROTOCOL` 在 [backends/dsh.py](../../src/agent_harness/backends/dsh.py)
  ——核心层零耦合不能 import 业务层常量，两处复刻并互查（协议取值的事实源在平台侧
  `apps.biz.genprojects.constants`）。
- 改指纹字段集前先看 [tests/test_v040.py](../../tests/test_v040.py) 的
  `TestConfigFingerprint`：它逐字断言了遗留拼接公式与长度 16，是跨版本兼容的唯一护栏。

## 相关页面

- [配置指纹与基座默认值](configuration-and-fingerprints.md)：指纹的三个消费点、
  `resume_requires` 双判据的关系与逐字保留的存量默认值。
- [契约与注册表](../architecture/contracts-and-registry.md)：`config` 在注册表 /
  `TaskAgentScope` 中的流转与能力声明。
- [集成：codex 基座](../integrations/codex-backend.md)：`config_overrides` 各键与
  `codex/` 引擎包的执行细节。
- [集成：dsh 基座](../integrations/dsh-backend.md)：五个实测坑、路由声明与
  `(cwd, model, 技能根, 权限档)` 运行时池。
- [集成：技能与 MCP](../integrations/skills-and-mcp.md)：三个 MCP 约定键在两侧
  的落地形态与凭据注入链路。
- [池调度](../workflows/pool-scheduling.md) 与 [对话轮次编排](../workflows/conversation-turn.md)：
  `config_fp` 如何驱动槽位重建、每轮如何消费 config。