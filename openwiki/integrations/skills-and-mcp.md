---
type: integration
title: 集成：技能收敛与 MCP 清单注入
description: 两条跨基座公共链路的深度解析：skills.py 的逐轮技能开关收敛语义（codex 靠 skills/config/write 排他、dsh 恒 supported=False），以及 mcp.py 把内置 MCP 清单翻译成 codex config_overrides 与 dsh patch 的规则、三个约定键的零回归门禁与凭据只传变量名的边界。
tags: [skills, mcp, cross-backend, credential-boundary, codex, dsh, integration]
---

# 集成：技能收敛与 MCP 清单注入

平台要在**两个基座**（codex / dsh）上做同一件用户可见的事：「用户勾了哪些技能，模型就只能用哪些技能」与「只挂内置清单里的 MCP 服务」。两边的底层能力差异极大（codex 有会话期 RPC，dsh 只有进程启动参数；codex 用 `-c key=value` 覆盖配置，dsh 只吃 `--patch` 的 YAML insert），因此包内把公共语义抽成**两个纯逻辑模块**，把差异收进适配层：

| 层 | 文件 | 职责 | 依赖 |
| --- | --- | --- | --- |
| 技能收敛 | [skills.py](../../src/agent_harness/skills.py) | 按注入根收敛技能开关的**纯算法**（回调注入，不持句柄） | stdlib only |
| MCP 翻译 | [mcp.py](../../src/agent_harness/mcp.py) | 内置 MCP 清单 → codex `config_overrides` / dsh `--patch` 文本 | stdlib only |
| 编排调用 | [conversation.py](../../src/agent_harness/conversation.py) / [steps.py](../../src/agent_harness/steps.py) | 每轮无条件调用 + 失败降级 | — |

两个公共模块（`skills.py` / `mcp.py`）都**零 Django、零 SDK 依赖**，只用 stdlib（`mcp.py` 额外在函数内惰性 import `tomllib`）：主机 `codex_worker` 与容器 `executor_server` 共用同一份实现，避免两边键名漂移（容器镜像里的 `/app/core` 就是从本目录复制过去的）。`skills.py` 的 `__all__` 只导出 `enforce_skill_selection`——它是被 codex 引擎包内部消费的实现细节，不是对外 API。

## 技能：勾选 = 可用，为什么 `apply_skills` 不够

技能是**增强项**，但 codex 侧存在一个默认发现带来的隔离缺口：

- `CodexSession.apply_skills()` 经 `skills/extraRoots/set` 把技能根交给 codex。该 RPC 是**覆盖式 set**，只能**追加**根、排不掉默认发现：codex 会把自带系统技能 seed 到 `CODEX_HOME/skills/.system`，任何会话里都可见——不勾也照样「全部能用」。
- 真正能让模型看不到某个技能的是 `skills/config/write(enabled=False)`。所以必须有一层**逐轮收敛**：本轮注入根之内的 = enabled，其余 = disabled。

两条通道的职责因此分开：`apply_skills` 负责「本轮有哪些根」，`enforce_skill_selection` 负责「不在本轮的关掉」。

```mermaid
flowchart TD
    R["ConversationRunner 每轮，SKILLS 阶段"] --> A["apply_skills 无条件调用，空列表也调，清残留"]
    A --> E{"chat 是否实现 enforce_skill_selection"}
    E -->|"codex"| C["经私有 RPC 透传调 skills/list 与 skills/config/write"]
    E -->|"dsh"| D["同名方法恒返回 supported=False"]
    C --> J["skills.enforce_skill_selection 纯算法收敛开关"]
    J --> F{"结果是否可信"}
    F -->|"失败或结构异常"| G["降级 supported=False，只告警，整轮继续"]
    F -->|"正常"| H["enabled 是本轮真正可用的技能名"]
    D --> G
    G --> S["visible 回落 apply_skills 的 visible"]
    H --> S
```

上图：一轮里技能注入与开关收敛的调用与降级路径——两个通道各自失败都只降级、绝不中断整轮。

### 纯算法层：回调注入而非持有句柄

`skills.enforce_skill_selection()` 不 import 任何 SDK、不持有任何 client 句柄，而是要求调用方注入两个回调：

```python
await enforce_skill_selection(
    list_skills=...,   # async (cwds: list[str]) -> skills/list 原始结果
    write_skill=...,   # async (path, enabled) -> 切换单个技能开关
    roots=..., cwd=..., keep_system_skills=False,
)
```

codex 侧 `CodexSession.enforce_skill_selection()` 负责把 SDK 私有路径包成这两个回调：SDK 未为 `skills/list` / `skills/config/write` 生成包装，只能走 `self._agent._client()._client` → `._call_sync` / `._sync._request_raw` 透传。取不到句柄时**立即降级**，不假装成功：

```python
{"supported": False, "enabled": [], "changed": 0, "reason": f"SDK 未暴露技能 RPC: ..."}
```

整段私有路径因此收在引擎包内一处，SDK 升级改名时只在这里降级，不再扩散到业务代码。

### 收敛判定的四条不变量

`roots` 先归一成带尾斜杠的前缀元组（`str(r).rstrip("/") + "/"`），随后逐条判定：

1. **归属**：`want = any(path.startswith(prefix) for prefix in keep)` —— 注入根之内的技能才该启用。空 `roots` 意味着全部关掉（非系统技能）。
2. **系统技能豁免**：`scope == "system"` 且 `keep_system_skills=True` 时 `want` 强制为 `True`，即跳过对基座自带系统技能的收敛。
3. **缺失字段按开启算**：`is_on = item.get("enabled") is not False`。用 `bool(item.get("enabled"))` 会把「没写该字段」误判成「已经关了」而跳过写入 → 严格模式**漏关**。这是本函数最容易被改坏的一行。
4. **只在状态不符时写**：`is_on == want` 时不发 RPC，`changed` 不累加；否则 `await write_skill(path, want)`。

返回 `{supported, enabled, changed, reason}`。`enabled` 是**本轮真正可用**的技能名（去重后按清单顺序），比 SDK 的 `visible` 更准——后者把 disabled 的也算进去。

```mermaid
sequenceDiagram
    participant CH as CodexSession
    participant K as skills 纯算法层
    participant C as codex CLI

    CH->>C: skills/list（forceReload=true，cwds）
    C-->>CH: data 数组，每项含 skills 清单
    CH->>K: list_skills 结果 + roots + keep_system_skills
    loop 每个技能条目
        alt 当前开关已符合期望
            K->>K: 跳过，不计数
        else 需要收敛
            K->>C: skills/config/write（enabled，path）
        end
    end
    K-->>CH: enabled / changed / reason
```

上图：一轮技能收敛的 RPC 时序——只有「状态与期望不符」的技能才产生一次写调用。

### 失败语义：全部降级为 supported=False

技能是**增强项**，任何失败都**不抛异常、不中断轮次**。公共层的降级点与编排层的兜底如下：

| 失败点 | 归属 | 降级结果 |
| --- | --- | --- |
| `list_skills` 抛异常 | skills.py | `{"supported": False, "enabled": [], "changed": 0, "reason": "skills/list 失败: ..."}` |
| `skills/list` 返回结构异常（`data` 不是数组） | skills.py | `supported=False`，reason 为「返回结构异常」 |
| 单个 `write_skill` 抛异常 | skills.py | 记 warning，按「当前状态」处理：`want=True` 时仍报可见（SDK 默认开），循环继续 |
| 条目缺 `name` / `path`，或 `skills` 不是数组 | skills.py | 静默跳过该条（`skills` 可能是 `None` / 字符串 / 数字，直接迭代会 `TypeError`） |
| SDK 未暴露 `_client` / `_sync._request_raw` | codex/service.py | `supported=False`，reason 为「SDK 未暴露技能 RPC」 |
| `chat` 未实现该方法 | conversation.py / steps.py | 保持默认报告（Runner 侧 `{"supported": False, "reason": "not implemented"}`） |
| 方法调用抛异常 | conversation.py / steps.py | 记 warning；Runner 侧同时计入 `skill_apply_failures` 指标 |
| 返回值不是 dict | conversation.py / steps.py | 降级成 `{"supported": False, "reason": "invalid apply_skills result"}`（enforce 侧为 `"invalid enforce result"`） |

`StepRunner.run_chat()` 只告警、不累计指标——它的产出 `StepOutcome` 不携带技能报告。

### 每轮无条件调用，是为了清残留

`ConversationRunner._apply_skills()` 在 `ExecutionPhase.SKILLS` 阶段**无条件**执行：`apply_skills(list(roots))` 空列表也调，随后 `enforce_skill_selection(roots, keep_system_skills=...)`。无条件是刻意的——上一轮注入过的技能根/开关会留在会话里，只有每轮重下发才能回到「本轮勾选集合」。上报前还会剔掉口径噪音：SDK 按 `<root>/<技能>/SKILL.md` 归名，根本身归不出技能名（会得到 `.skills`），Runner 按根目录名过滤后再报。最终报告口径 `{supported, requested, visible, suspended, missing, reason}` 随 `session.checkpointed.data["skills"]` 下发。

工作流侧的 `StepRunner.run_chat(apply_skills=True)` 走同一条路径（`StepRunner.run()` 固定传 `apply_skills=True`），保证单轮步骤与多轮对话的技能语义一致。

### 基座差异：为什么 dsh 恒 supported=False

dsh 的 `enforce_skill_selection()` 是一个**常量返回**：

```python
{"supported": False, "enabled": [], "changed": 0,
 "reason": "dsh 的技能由会话启动期技能根决定，不支持逐轮开关收敛"}
```

原因是 dsh 的技能根来自插件 `@deepseek-ai/dsh-skill-filesystem` 的 `customSkillDirs`，属**进程启动参数**，子进程起来后改不了；适配层在 `session(skills=...)` 阶段就已归一成根清单、写进 `--patch`，并纳入槽位 key（换技能集就换进程）。它保留同名方法纯粹是为了**形状一致**：业务侧无需按 backend 分支，`supported=False` 时调用方回落 `apply_skills` 的报告。

这与能力声明里的 `skills_at_session_start` 是同一件事的两个侧面：

| 能力位 | codex | dsh |
| --- | --- | --- |
| `apply_skills` | True（会话期 `skills/extraRoots/set`，可热改） | True（启动期 `customSkillDirs`，只报状态） |
| `skills_at_session_start` | False（会话内逐轮注入） | True（技能根必须建会话时就给） |

`SessionManager` 据此决定要不要在 `session(...)` 时传技能：只有 `cap.skills_at_session_start` 为真才传（`skills=(skill_tuple or state.skills or None) if cap.skills_at_session_start else None`，resume 与新建两条路径同规则）；codex 侧因此恒传 `None`，走会话内逐轮 `apply_skills`——传进去反而让不同技能组合互相冲突（`CodexSession.session()` 收下 `skills` 也是**收了不用**，只记在 docstring 里）。dsh 的 `apply_skills` 只做一致性校验：本轮请求的根与会话启动时的根不一致就返回 `supported=False` + 可操作 reason（说明需重建会话）；一致时 `visible` 只报本次追加的技能，并额外给 `visibleScope="injected"` 说明口径。

## MCP：清单 → 覆盖项的纯翻译

`mcp.py` 不做任何策略判断，只把「内置 MCP 清单」翻译成两种基座各自能吃的文本。清单条目形状固定：`name` / `transport`（`stdio` / `http` / `sse`）/ `command` / `args` / `url` / `env_ref`。

### 三个约定键：不传即逐字不变

```python
MCP_SERVERS_KEY = "mcp_servers"
MCP_DISABLE_INHERITED_KEY = "mcp_disable_inherited"
MCP_ENV_KEY = "mcp_env"
```

管控的启用条件是**调用方显式带上 `mcp_servers` 键**：codex 侧 `_config_overrides` 用 `if MCP_SERVERS_KEY in config` 判定，dsh 侧 `merge_endpoint_config` 同样用 `if MCP_SERVERS_KEY in endpoint`（并顺带把 `mcp_env` 归一成 dict 一起并入）。判定基于**键存在**而不是取真值，所以显式传空清单也算「已声明管控」。`config=None`、冒烟链路、以及不带这两个键的 `DshRuntime(config=显式字典)`，行为**逐字不变**，属零回归门禁。

### codex：`-c mcp_servers.<id>.*` 覆盖项

`mcp_overrides(servers, disabled)` 产出可直接拼进 `CodexConfig(config_overrides=...)` 的字符串元组。值一律经 `toml_value()`（即 `json.dumps(value, ensure_ascii=False)`）生成 TOML 字面量——基本字符串 / 数组 / bool / int 的写法 TOML 与 JSON 一致，中文与空格安全，Windows 反斜杠路径转义成 `\\` 也是合法的 TOML 基本字符串。

传输方式的翻译规则（依据 openai-codex 0.147 + `mcp get --json` 实测）：

| `transport` | 产出 | 备注 |
| --- | --- | --- |
| `stdio`（默认） | `.command` + `.args`（+ `.env_vars`） | 缺 `command` 则整条跳过并告警 |
| `http` | `.url` + `.bearer_token_env_var` | codex 的 `--url` 就是 streamable_http；缺 `url` 跳过 |
| `sse` | **跳过 + 告警** | 旧式 HTTP+SSE（2024-11-05）在 codex 侧不可用，实测 `-c ...transport="sse"` 被忽略；不能静默把 `/sse` 当 `/mcp` 连（会 405 且极难排查），这类端点由 dsh 基座承接 |

每个有效条目末尾追加 `mcp_servers.<name>.enabled=true`。http server 只支持**一个** bearer token 变量，`env_ref` 有多个时只取第一个并告警；stdio 的 `env_vars` 则是整个列表。

标识校验刻意**宽松于业务表单**：`_NAME_RE = [A-Za-z0-9_-]{1,64}`，只要求点路径安全。内置 MCP 的标识格式由表单侧 serializer 约束（小写开头、2~64 位），但宿主 `config.toml` 里继承来的 MCP 可能是单字符或含大写（例如 GitHub）——在注入层套用表单的严格正则会让这些项漏掉、不被 `enabled=false` 关掉，等于「只让内置生效」的隔离出现缺口。

完整性不足的条目（标识非法 / 重复、缺启动命令、缺地址）一律**跳过并告警**：宁可少挂一个，也不要让 codex 因为「只有 `enabled=true`、没有 transport」的配置直接起不来。

### 继承项排他：为什么只能逐个 enabled=false

codex 会**隐式继承**宿主 `~/.codex/config.toml` 里 `[mcp_servers.*]` 的 MCP（实测有 `node_repl` / `cua_repl`，前者带浏览器控制能力）。只注入内置清单而不动它们，等于所有用户仍共用管理员本机的那组 MCP。

关键实测约束：`-c mcp_servers={}` / `-c mcp_servers.<id>={}` **不能清空或覆盖**继承来的表（配置是 merge 语义，`mcp get` 仍返回原配置）。所以「只让内置清单生效」只能**逐个把宿主未登记的项 `enabled=false`**。

`inherited_mcp_names()` 负责枚举宿主项：读 `CODEX_HOME`（默认 `~/.codex`）下的 `config.toml`，用 `tomllib` 解析。文件不存在、解析失败、`mcp_servers` 不是字典——**一律返回空集合**：容器镜像里本来就没有这份文件，全新部署也不该因为一个可选文件让任务失败。

`mcp_disable_inherited` 为真时，`backends/codex._config_overrides` 这样组合：

```python
disabled = inherited_mcp_names() - {清单里的 name}
overrides.extend(mcp_overrides(servers, disabled))
```

同名项自动排除（以内置配置为准，不禁用）；`mcp_overrides` 内部对 `disabled` 也会先做 `{str(n).strip() for n in disabled} - declared` 再排序输出，只保留通过 `valid_name` 的点路径安全标识。

### 凭据边界：只传环境变量名

`env_vars`（stdio）与 `bearer_token_env_var`（http）都只接收环境变量**名**，真实值在启动 agent 那一刻经 `CodexConfig(env=...)` 注入子进程（`backends/codex._env`），**不落配置文件、不进 job 包、不进日志**。`_env()` 只接受 `str → str`，且 `api_key` 放最后写入——固定变量名 `CODEX_USER_API_KEY` 不允许被同名 MCP 变量覆盖。

审计侧同样守这条边界：`mcp_audit()` 只产出 `{name, transport}` 摘要，**绝不含 `command` / `url` / `env_ref`**，是专为可外发的审计/展示口径准备的。

### dsh：`--patch` 的 insert 覆盖层

dsh 没有 `-c` 覆盖机制，内置 MCP 走另一条通道。`render_dsh_mcp_patch()` 把清单渲染成 YAML 的 `- insert:` 块，每条对应一行 `@deepseek-ai/dsh-mcp-client` 插件配置：

```yaml
- insert:
    - id: mcp-<name>
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: "<name>"
        transport: stdio
        command: "..."
        args: [...]
```

- 直接写 `- id: mcp-xxx`（不带 `insert`）会被拒：`patch: entry "mcp-xxx" not found`——patch 只能覆盖已有 id，**新增条目必须走 insert**。这是上一轮误判「dsh 不支持 MCP」的直接原因。
- 传输映射与 codex 不同：dsh 的客户端原生支持 `sse`，所以 `http` → `streamable-http`、`sse` → `sse`（旧版把 sse 也写成 streamable-http，等于浪费了原生能力）。
- 鉴权走 `headers.Authorization: !!js process.env.DSH_MCP_AUTH_<NAME>`；`!!js` 是 dsh 的表达式标量，运行时才求值。派生名由 `dsh_auth_env_name()` 生成（大写化 + 非 `[A-Z0-9_]` 转下划线 + 前缀 `DSH_MCP_AUTH_`，截到 64 字符）。**codex 的 `bearer_token_env_var` 会自己加 `Bearer ` 前缀，dsh 拿到什么就发什么**——为了让管理员在 `.env` 里只填裸 token，值的前缀由业务层拼好。
- stdio 条目的 `env` 块同样只写 `!!js process.env.<VAR>`，且变量名先过 `[A-Z][A-Z0-9_]{1,63}` 过滤（不合规的变量会被丢掉，这正是上面「截到 64」的原因）。
- **没有有效条目时返回空串**，调用方据此跳过生成 patch 文件——避免写出一个 `- insert:` 后为空、会被 dsh 拒绝的文件。

落盘时机在 `DshRuntime._mcp_patch_path()`：`mcp_servers` 为空、或 `render_dsh_mcp_patch()` 返回空串 → 返回 `None` 不挂载；否则按文本 sha1 摘要生成 `DSH_HOME/patches/mcp-<digest>.yml`（临时文件 + `os.replace` 原子替换），三层 patch（路由声明 + 技能根 + 内置 MCP）按顺序叠进 `DeepSeekHarnessConfig(patches=...)`。与技能根不同，MCP 清单是**运行时实例级**配置（`TaskAgentScope` 每任务新建一个 `DshRuntime`），因此摘要**不进槽位 key**；又因为 patch 文件里只有变量名，凭据轮换不需要改文件名，落盘内容永远不含机密。写不进 patches 目录时只记 error 并返回 `None`（照常启动，失败信息交给运行时暴露）。

## 与相邻页面的关系

- 接入点配置里三个约定键的完整口径、缺省不注入原则见 [配置与注入](../concepts/configuration.md)。
- codex 侧 `config_overrides` / `env` 的其余部分（provider 命名空间、`wire_api`、沙盒与 `web_search` 覆盖）见 [codex 基座](codex-backend.md)；dsh 的 `--patch` 三层叠加与槽位 key 见 [dsh 基座](dsh-backend.md)。
- `apply_skills` / `enforce_skill_selection` 在轮次中的位置与指标口径见 [对话轮次](../workflows/conversation-turn.md)；能力位声明见 [统一能力模型](../concepts/capabilities.md)。