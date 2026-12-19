---
type: integration
title: 集成：技能收敛与 MCP 清单注入（跨基座公共链路）
description: agent_harness 的两条跨基座公共链路：skills.py 的逐轮技能开关收敛（codex 生效、dsh 恒 supported=False）与 mcp.py 的内置 MCP 清单→基座配置纯翻译层（codex config_overrides 与 dsh --patch insert），以及两者的凭据边界与实测依据。
tags: [skills, mcp, codex, dsh, integration]
verified:
  - by: openwiki/0.10.0
    at: 2026-12-16T16:17:32.625Z
---

# 集成：技能收敛与 MCP 清单注入（跨基座公共链路）

本页覆盖两条与「基座选择」解耦的公共链路，源码都在 `src/agent_harness/` 顶层，
零 Django 依赖，主机 worker 与容器 `executor_server` 共用同一份实现：

1. **技能收敛**（`skills.py`）：把「勾选 = 可用」落实到基座的技能开关，
   发生在轮次编排的 SKILLS 阶段（见
   [轮次编排](../workflows/conversation-turn.md) 中 `ExecutionPhase.SKILLS`）。
2. **MCP 清单注入**（`mcp.py`）：把内置 MCP 清单翻译成基座各自的配置覆盖形式
   ——codex 基座走 `config_overrides`，dsh 基座走 `--patch insert` 覆盖文件。

```mermaid
flowchart TD
    subgraph 编排层["轮次编排（conversation.py）"]
        SKILLS["SKILLS 阶段<br/>_apply_skills"]
    end
    subgraph 技能链路["技能收敛（skills.py）"]
        APPLY["apply_skills<br/>注入技能根（各基座实现）"]
        ENF["enforce_skill_selection"]
        CXF["CodexSession：skills/list + skills/config/write"]
        DSHF["DshSession：恒 supported=False<br/>技能根是启动期 customSkillDirs"]
    end
    subgraph MCP链路["MCP 翻译层（mcp.py）"]
        MO["mcp_overrides → codex -c 覆盖项"]
        INH["inherited_mcp_names → 宿主继承项枚举"]
        RDP["render_dsh_mcp_patch → dsh insert patch"]
    end
    subgraph 构造层["基座构造（backends/）"]
        BCDX["backends/codex.py<br/>_config_overrides + _env"]
        BDSH["backends/dsh.py<br/>_mcp_patch_path + env 注入"]
    end
    SKILLS --> APPLY
    SKILLS --> ENF
    ENF --> CXF
    ENF --> DSHF
    BCDX --> MO
    BCDX --> INH
    BDSH --> RDP
```

图：两条链路的组件关系——技能收敛发生在轮次 SKILLS 阶段；MCP 翻译层在两个基座的构造/启动期被消费。

## 一、技能收敛：为什么 `apply_skills` 不够，需要逐轮开关

### 背景

codex 基座的 `skills/extraRoots/set` RPC **只能追加**技能根，排不掉默认发现：
codex 会把自带系统技能 seed 到 `CODEX_HOME/skills/.system`，在任何会话里都可见
——用户不勾也照样「全部能用」。要让模型真的看不到未勾选的技能，必须经
`skills/config/write(enabled=False)` 逐个关掉。因此策略定为逐轮收敛：
**本轮注入根之内的 = enabled，其余 = disabled**。

`skills.py` 的 `enforce_skill_selection` 是从平台
`executor_server/chat_service.py::_enforce_skill_selection` 抽取出的公共逻辑，
业务侧不再直接钻 `chat._agent._client()._client()._call_sync` 这类 SDK 私有路径。

### 公共算法（`skills.py::enforce_skill_selection`）

公共函数本身**不含任何基座知识**，只接收两个回调并按目录前缀收敛：

- `list_skills(cwds)`：返回 `skills/list` 原始结果；
- `write_skill(path, enabled)`：切换单个技能开关；
- `roots`：本轮注入的技能根目录清单（缺尾斜杠也认，内部统一补成 `dir/`）；
- `cwd`：让基座按工作目录归属技能。

对每个技能条目按 `path.startswith(prefix)` 判定「是否在本轮根之内」（`want`）；
当前开关状态与期望一致则跳过，不一致才调 `write_skill`，`changed` 只计真正
发生切换的条目。返回形状统一为
`{supported, enabled, changed, reason}`，其中 `enabled` 是**本轮真正可用**的
技能名（比 SDK 的 `visible` 更准——后者把 disabled 的也算进去）。

关键语义细节（均有测试覆盖，见文末「测试」）：

- **`enabled` 字段缺失按「开启」处理**：判定式是
  `is_on = item.get("enabled") is not False`。若写成 `bool(item.get("enabled"))`，
  「没写该字段」会被误判成「已经关了」而跳过切换——严格模式出现漏关。
- **`keep_system_skills=True` 时跳过对系统技能的收敛**：`scope == "system"`
  的条目无论是否在本轮根之内都强制 `want = True`（保留、不关）。默认 `False`。
- **技能是增强项，任何失败都降级不抛异常**：`skills/list` 调用失败、返回结构
  异常（`data` 不是数组）都返回 `supported=False`；单个技能开关切换失败只告警，
  且当 `want=True` 时仍把该技能报进 `enabled`（按 SDK 默认开启的现状处理），
  不拖垮整轮执行。

### 基座接线差异：codex 生效，dsh 恒 `supported=False`

- **codex**（`codex/service.py::CodexSession.enforce_skill_selection`）：SDK 未为
  这两个 RPC 生成封装，只能走 `_agent._client()._client` 的私有路径拿
  `skills/list`（带 `forceReload: True`）与 `skills/config/write`；整段调用收在包内，
  SDK 升级改名时只在这里降级为 `supported=False`，不扩散到业务代码。
  空 `roots` 也会把非系统技能全部关掉。
- **dsh**（`backends/dsh.py::DshSession.enforce_skill_selection`）：dsh 的技能根是
  **进程启动参数**（`customSkillDirs`），由会话创建时决定，不存在逐轮开关，
  因此恒返回 `{"supported": False, ...}`，reason 说明「技能由会话启动期技能根决定」。
  与 codex 同名方法保持同一返回形状，业务侧无需 `if agent == "codex"`；
  `supported=False` 时调用方回落 `apply_skills` 的报告。

### 发生位置：轮次编排的 SKILLS 阶段

技能收敛不是业务层各自调的，而是统一发生在 `ConversationRunner` 的轮次编排里，
阶段标记为 `ExecutionPhase.SKILLS`（0.8.4 引入的阶段枚举，写进失败/取消终态事件的
`data["phase"]`，详见
[轮次编排](../workflows/conversation-turn.md) 的 ExecutionPhase 说明）。
内部方法 `_apply_skills` 每轮**无条件**执行（空列表也调，用于清残留）：

1. 先调 `chat.apply_skills(roots)` 注入技能根（异常/非 dict 结果都降级为
   `supported=False` 并计入 `skill_apply_failures` 指标，继续执行）；
2. 再调 `chat.enforce_skill_selection(roots, keep_system_skills=...)` 逐轮收敛
   （`keep_system_skills` 来自 runner 构造参数，默认 `False`）；
3. 汇总报告时，`visible` 口径优先取收敛结果 `enforced.enabled`（仅在其
   `supported=True` 时），否则回落 `apply_skills` 的 `visible`；并剔除 SDK 把
   「注入根目录名」误算进 missing 的口径噪音。

同样的「apply + enforce」双调用也出现在步骤编排 `steps.py::StepRunner.run_chat`
（`apply_skills=True` 时），口径一致、失败只告警。

## 二、MCP 清单注入：`mcp.py` 纯翻译层

`mcp.py` 是内置 MCP 清单到基座配置的**纯翻译层**：不含 Django、不做网络调用，
把同一份清单（每项含 `name` / `transport` / `command` / `args` / `url` / `env_ref`）
分别翻译成 codex 的 `-c` 覆盖项与 dsh 的 patch YAML。config dict 里靠三个约定键
启用管控：`mcp_servers`（清单）、`mcp_disable_inherited`（是否禁用宿主继承项）、
`mcp_env`（凭据真实值）。**调用方不显式带 `mcp_servers` 键 = 冒烟/系统默认链路，
行为逐字不变（零回归）**——codex 与 dsh 两侧都遵循这一约定。

### 标识校验：注入层兜底，不是表单校验

`_NAME_RE` 只要求点路径安全：ASCII 字母数字 `-` `_`，长度 1~64，不含 `.` / 空格 /
引号。内置 MCP 的严格格式（小写开头、2~64 位）由业务表单序列化器约束；
这里刻意放宽，因为宿主 `config.toml` 里继承来的 MCP 可能是单字符或含大写
（例如 GitHub）——若套用表单正则，那些项会被漏掉、不会被 `enabled=false` 关掉，
「只让内置生效」的隔离就出现缺口。

### codex 方向：`mcp_overrides` → `config_overrides`

`backends/codex.py::_config_overrides` 在检测到 `MCP_SERVERS_KEY in config` 时，
调用 `mcp_overrides(servers, disabled)` 生成一串 `mcp_servers.<id>.<字段>=值`
覆盖项，拼进 `CodexConfig(config_overrides=...)`。值用 `json.dumps` 生成 TOML
字面量（基本字符串/数组/bool/int 的写法 TOML 与 JSON 一致，Windows 反斜杠路径
转义后仍是合法 TOML 基本字符串）。实测依据（2026-11-14，openai-codex 0.147 的
codex.exe + `mcp get --json`）：

- `command` / `args`（含中文、带空格元素）/ `env_vars` 数组均正确解析为 stdio transport；
- 提供 `url` 即 `streamable_http` transport；
- `enabled=false` 如实生效。

翻译规则（`mcp_overrides`）：

| 输入 transport | 行为 |
| --- | --- |
| `stdio`（默认） | 必须有 `command`，输出 `command` + `args` + 可选 `env_vars`；缺 command 则跳过并告警 |
| `http` | 必须有 `url`，输出 `url` + 可选 `bearer_token_env_var`（只取第一个凭据变量，多个则告警）；缺 url 则跳过 |
| `sse`（旧式 HTTP+SSE） | **跳过并告警**：codex CLI 的 `--url` 只认 streamable_http，`transport="sse"` 被静默忽略；若把 `/sse` 当 `/mcp` 连会 405 且极难排查。这类端点由 dsh 基座承接 |

每个成功翻译的条目都追加 `mcp_servers.<id>.enabled=true` 显式启用；
`disabled` 集合里的宿主继承项则逐个输出 `enabled=false`（与内置清单同名的自动排除，
同名时以内置配置为准）。完整性不足的条目一律「宁可少挂一个」，也不让 codex
因为残缺配置直接起不来。

#### merge 语义限制与 `inherited_mcp_names`

codex 会**隐式继承**宿主 `~/.codex/config.toml` 里 `[mcp_servers.*]` 的 MCP
（本机实测有带浏览器控制能力的 `node_repl` / `cua_repl`）。实测确认
`-c mcp_servers={}` 与 `-c mcp_servers.<id>={}` **不能清空或覆盖**继承表
——配置是 merge 语义，覆盖后 `mcp get` 仍返回原配置。因此「只让内置清单生效」
唯一的办法是把宿主未登记的项**逐个** `enabled=false`。

`inherited_mcp_names()` 负责枚举：从 `CODEX_HOME`（缺省 `~/.codex`）下的
`config.toml` 读出 `mcp_servers` 表的键名；文件不存在、解析失败一律返回空集合
（容器镜像里本来就没有这份文件，可选文件不该让任务失败）。
调用方在 `config.get(MCP_DISABLE_INHERITED_KEY)` 为真时，用
`inherited_mcp_names() - 内置清单标识` 得到需要禁用的集合。

### dsh 方向：`render_dsh_mcp_patch` → `--patch insert` 覆盖层

dsh 基座的 MCP 是 `@deepseek-ai/dsh-mcp-client` 插件行，靠启动期 `--patch` 文件装配。
实测（2026-11-14，dsh 0.2.1rc2，`dsh --profile headless --patch mcp.yml --dump-config`）：

- patch 必须走 `- insert:` 才能**新增**条目——直接写 `- id: mcp-xxx` 会被拒
  （`patch: entry "mcp-xxx" not found`，patch 只能覆盖已有 id）。这是上一轮
  误判「DSH 不支持 MCP」的直接原因；
- `@deepseek-ai/dsh-mcp-client` 原生接受 `stdio` / `streamable-http` / `sse` 四种
  transport，所以清单里的 `http` 映射为 `streamable-http`、`sse` 原样保留
  （codex 侧不支持的旧式 SSE 端点在 dsh 基座下可用）；
- `!!js process.env.X` 是 dsh 的表达式标量，运行时才求值。

`render_dsh_mcp_patch` 返回完整 patch 文本；**没有有效条目时返回空串**，调用方据此
跳过生成 patch 文件，避免写出 `- insert:` 后为空、会被 dsh 拒绝的文件。
stdio 条目的 `env_ref` 还会先按 `[A-Z][A-Z0-9_]{1,63}` 过滤变量名。

http/sse 条目的 Authorization 头由 `dsh_auth_env_name(server_name)` 派生变量名
（`DSH_MCP_AUTH_<大写服务名>`，截断到 64 字符），值为业务层拼好的 `Bearer ` 前缀
token。派生原因：codex 的 `bearer_token_env_var` 会自己加 Bearer 前缀，而 dsh 的
`headers.Authorization` 拿到什么就发什么——为了让管理员在 .env 里只填裸 token，
这里统一派生一个带前缀的变量供 patch 引用。

运行时接线（`backends/dsh.py`）：

- `_merge_endpoint_config` 同样只在 endpoint 显式带 `mcp_servers` 键时才把
  `mcp_servers` / `mcp_env` 透传进运行时配置（零回归约定与 codex 侧一致）；
- `_mcp_patch_path()` 按 patch 文本的 sha1 摘要生成内容寻址文件
  `dsh_home/patches/mcp-<digest>.yml`（原子写：临时文件 + `os.replace`），写失败
  只记日志并返回 None（不挂 MCP，不阻断启动）。MCP 清单是 **DshRuntime 实例级**
  配置（与技能根不同——后者是会话级、必须进槽位 key），跨任务自然换实例。

### 凭据边界（两个基座同一口径）

`env_vars` / `bearer_token_env_var`（codex）与 patch 里的 `!!js process.env.X`
（dsh）**只接收环境变量名**，真实值一律不落配置文件、不进 job 包、不进日志、
不进落盘的 patch 文件：

- codex：`config["mcp_env"]`（str→str dict）在构造 agent 那一刻经
  `backends/codex.py::_env` 装入 `CodexConfig(env=...)` 注入子进程；
  api_key 固定放最后写入，不允许被 MCP 同名变量覆盖 `CODEX_USER_API_KEY`。
- dsh：`mcp_env` 同样在运行时启动那一刻（`_spawn_blocking` 组装
  `DeepSeekHarnessConfig(env=...)` 时）注入子进程，且放在 `ENDPOINT_API_KEY_ENV`
  之前写入，保证固定 key 变量不被同名顶掉。
- 审计面：`mcp_audit()` 只输出标识与 transport 的摘要，**绝不带**
  command / url / env_ref；dsh patch 文件因只含变量名，凭据轮换不需要改
  内容寻址文件名。

## 测试

- `tests/test_v040.py::TestSkillSelection` 直接测公共 `enforce_skill_selection`：
  未勾选与系统技能被关闭（`changed=2`、`list_skills` 只收到 `[cwd]`）、
  `keep_system_skills=True` 保留系统技能且不产生开关、`enabled` 缺失按开启处理
  会补关、RPC 失败与结构异常都降级 `supported=False`、开关切换失败仍按现状
  报 `enabled`、dsh 会话恒 `supported=False` 且 reason 含「启动期」。
- `tests/test_conversation.py` 的 `ScriptedChat` 记录 `apply_skills` /
  `enforce_skill_selection` 的调用参数（含 `keep_system_skills` 透传），并可用
  脚本注入失败/畸形返回，验证编排层「失败只告警不中断」。
- `tests/test_contract.py::test_cross_backend_switch_keeps_context_and_strict_skills`
  验证跨基座切换（codex→dsh）时 `skills` 属于会话启动期约束、不触发 resume
  （能力声明 `skills_at_session_start=True`、`resume_requires` 含 `skills`），
  这正是 dsh 技能根只能启动期决定的契约层体现。

## 相关页面

- [codex 基座](codex-backend.md)：`config_overrides` / `env` 注入的完整链路
- [dsh 基座](dsh-backend.md)：启动期参数、patch 装配与运行时池
- [轮次编排](../workflows/conversation-turn.md)：SKILLS 阶段在整轮中的位置
- [快速上手](../quickstart.md)