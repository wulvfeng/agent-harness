---
type: integration
title: 集成：技能收敛与 MCP 清单注入
description: 两条跨基座公共链路的实现语义——skills.py 的逐轮技能开关收敛（codex extraRoots 只能追加、靠 skills/config/write 排他声明；dsh 恒 supported=False，技能根是启动参数），以及 mcp.py 把内置 MCP 清单翻译成 codex config_overrides / dsh insert patch 的规则（stdio 与 streamable_http、逐个 enabled=false 排他继承项、凭据只传环境变量名）。
tags: [skills, mcp, codex, dsh, skill-selection, config-overrides, credentials]
sources:
  - id: openwiki-source-a255bd6ba6812a1aa2440a24
    resource: repo://src/agent_harness/backends/codex.py
  - id: openwiki-source-c0fd7a7089969408a2aaedfd
    resource: repo://src/agent_harness/backends/dsh.py
  - id: openwiki-source-a6fffa38aeed357d72644704
    resource: repo://src/agent_harness/codex/service.py
  - id: openwiki-source-90fd63893ad1e1beda9b0fa4
    resource: repo://src/agent_harness/conversation.py
  - id: openwiki-source-d79fb00a32f972119eb9814f
    resource: repo://src/agent_harness/mcp.py
  - id: openwiki-source-ad3aa52fd7911af480631455
    resource: repo://src/agent_harness/skills.py
  - id: openwiki-source-43631466fcf0a29673d5d805
    resource: repo://src/agent_harness/steps.py
  - id: openwiki-source-a4705dd60ff1ea0de46fa087
    resource: repo://tests/test_v040.py
generated: { by: "openwiki/0.9.0", at: "2026-12-16T16:17:32.625Z" }
verified:
  - by: openwiki/0.9.0
    at: 2026-12-16T16:17:32.625Z
---

# 集成：技能收敛与 MCP 清单注入

本页覆盖两条与基座无关、但落地规则各基座不同的公共链路：

1. **技能收敛**（`src/agent_harness/skills.py`）：把「勾选 = 可用」落实到基座的技能开关，逐轮排他；
2. **MCP 清单注入**（`src/agent_harness/mcp.py`）：把内置 MCP 清单翻译成 codex 的 `config_overrides`（或 dsh 的启动期 patch）。

两者的共同姿态：**技能与 MCP 都是增强项**——任何失败都降级或跳过，绝不抛异常中断轮次。

## 一、逐轮技能收敛：`enforce_skill_selection`

### 为什么 `apply_skills` 不够

codex 的 `skills/extraRoots/set` 只能**追加**根，排不掉默认发现：codex 会把自带
系统技能 seed 到 `CODEX_HOME/skills/.system`，在任何会话里都可见——不勾也照样
「全部能用」。只有 `skills/config/write(enabled=False)` 才能让模型真的看不到某
个技能。因此逐轮收敛的语义是：**本轮注入根之内的技能 = enabled，其余 = disabled**
（空 `roots` 也会把非系统技能关掉）。

dsh 的技能根是**进程启动参数**（`customSkillDirs`，经 `--patch` 在会话创建时写
入，见 [dsh 基座](dsh-backend.md)），没有对等的逐轮开关 RPC——其
`enforce_skill_selection` 恒返回 `supported=False`，与 codex 同名方法保持同一返
回形状，业务侧无需 `if backend == "codex"` 分支；`supported=False` 时调用方回落
`apply_skills` 的报告。能力声明侧对应 `HarnessCapabilities.skills_at_session_start`
（dsh=True：进程级启动参数；codex=False：会话内逐轮），见
<!-- openwiki: broken internal link [../concepts/capabilities.md] file "../concepts/capabilities.md" does not exist. Fix the href or restore the target, then delete this comment. -->
[能力模型](../concepts/capabilities.md)。

### 公共实现与基座适配的分层

`skills.py` 的 `enforce_skill_selection()` 是纯公共逻辑：它不 import 任何 SDK，只
要求调用方注入两个回调——`list_skills(cwds)` 返回 `skills/list` 原始结果、
`write_skill(path, enabled)` 切换单个技能开关——外加 `roots` / `cwd` /
`keep_system_skills` 参数。RPC 接入收在各基座会话内部：

- **codex**：`CodexSession.enforce_skill_selection()`（`codex/service.py`）经
  SDK 私有路径 `self._agent._client()._client` 调 `_call_sync(_request_raw, ...)`
  发出 `skills/list`（`forceReload=True`）与 `skills/config/write`，再委托公共
  实现。SDK 未暴露这两个 RPC 时（基座未起 / SDK 改名）整段降级为
  `supported=False`，扩散面止于适配层一处。
- **dsh**：`DshSession.enforce_skill_selection()`（`backends/dsh.py`）直接返回
  `{"supported": False, "enabled": [], "changed": 0, reason=...}`，不发起任何
  RPC。

```mermaid
sequenceDiagram
    participant CR as ConversationRunner._apply_skills
    participant DS as DshSession
    participant CS as CodexSession
    participant SK as skills.py 公共实现
    CR->>DS: apply_skills(roots)
    DS-->>CR: 启动期已生效的报告
    CR->>CS: enforce_skill_selection(roots)
    CS->>CS: 取 SDK 私有 RPC 路径（失败即 supported=False）
    CS->>SK: list_skills / write_skill 回调
    SK->>SK: skills/list 后逐项判定 want
    SK-->>CS: 需要切换时调 write_skill
    SK-->>CS: {supported, enabled, changed, reason}
    CS-->>CR: 报告
    CR->>DS: 每轮无条件 apply_skills(空列表也调，清残留)
    CR->>DS: enforce_skill_selection → supported=False（回落 apply_skills 报告）
```

图示：`ConversationRunner` 每轮先无条件 `apply_skills`（清残留）再逐轮
`enforce_skill_selection`；codex 走公共收敛实现，dsh 恒降级回落。

### 收敛算法的关键语义

公共实现（`skills.py`）逐条处理 `skills/list` 返回的条目：

- **归属判定**：技能 `path` 以某个注入根为前缀（根清单统一补尾斜杠）即
  `want=True`；`keep_system_skills=True` 时 `scope == "system"` 的技能强制保
  留，不参与收敛。
- **`enabled` 缺失按开启处理**：判定写成 `item.get("enabled") is not False` 而
  非 `bool(item.get("enabled"))`——后者会把「没写该字段」（None）误判成「已经
  关了」而跳过切换，造成严格模式漏关。
- **状态一致则不写**：当前开关与 `want` 相同就跳过，只有真正切换才计数
  `changed += 1`。
- **`enabled` 报告比 SDK 的 `visible` 更准**：返回值里的 `enabled` 是**本轮真
  正可用**的技能名清单（SDK 的 `visible` 会把 disabled 的也算进去）。
- **单项切换失败不中断**：只告警并按「当前状态」处理（`want=True` 时仍报可
  见，SDK 默认开），继续收敛其余技能。

### 降级矩阵（技能是增强项）

| 失败点 | 行为 |
| --- | --- |
| `skills/list` 抛异常 | `supported=False` + reason，不抛异常 |
| `skills/list` 返回结构异常（`data` 不是数组） | `supported=False`（防 SDK 升级改字段名破口） |
| 条目缺 name/path、`skills` 非数组、条目非 dict | 跳过该项 |
| 单个 `write_skill` 失败 | 告警后按当前状态继续，不拖垮整轮 |
| SDK 未暴露技能 RPC（codex 私有路径取不到） | `supported=False` |
| dsh 基座 | 恒 `supported=False`（技能根是启动参数） |

`ConversationRunner._apply_skills`（`conversation.py`）在此之上再做一层兜底：
`apply_skills` / `enforce_skill_selection` 抛异常时计入 `skill_apply_failures`
指标、只告警并继续执行；返回值不是 dict 也按 `supported=False` 归一。它每轮
**无条件**调用 `apply_skills`（空技能列表也调，用于清掉上一轮残留），随后调用
`enforce_skill_selection`；可见数优先取收敛结果的 `enabled`（`supported` 时），
否则回落 `apply_skills` 的 `visible`。`StepRunner.run_chat`（`steps.py`，步骤链
路 `apply_skills=True` 时）同样以 try/except 包裹这两个调用，失败只告警继续。
<!-- openwiki: broken internal link [../workflows/conversation-turn.md] file "../workflows/conversation-turn.md" does not exist. Fix the href or restore the target, then delete this comment. -->
轮次编排的整体语义见[对话轮次工作流](../workflows/conversation-turn.md)。

## 二、内置 MCP 清单注入：`mcp.py`

### 三个约定键：不传即行为逐字不变

`mcp.py` 是**零 Django 依赖**的纯翻译层，主机 `codex_worker` 与容器
`executor_server` 共用同一份实现（容器镜像里的 `/app/core` 就是从本目录复制过
去的），避免两边键名漂移。它在接入点 config dict 里认三个约定键：

- `mcp_servers`：内置 MCP 清单（每项含 name / transport / command / args / url /
  env_ref）；
- `mcp_disable_inherited`：是否禁用宿主继承来的 MCP；
- `mcp_env`：MCP 凭据的环境变量名→真实值映射。

**只有调用方显式带上 `mcp_servers` 键才启用 MCP 管控**：config=None / 冒烟 /
其它没接这套逻辑的调用方行为逐字不变（零回归）。dsh 侧同口径——
`_merge_endpoint_config` 只在 endpoint 显式带 `mcp_servers` 键时才把它与
`mcp_env` 并入配置；容器侧 `DshRuntime(config=显式字典)` 不带这两个键 → 不生成
patch。

### codex：翻译成 `config_overrides`

`backends/codex.py` 的 `_config_overrides()` 在 config 显式带 `mcp_servers` 键
时调用 `mcp_overrides(servers, disabled)` 生成一串 `-c key=value` 覆盖项，随其
它供应商覆盖一起装进 `CodexConfig(config_overrides=...)`，只作用于本次启动的
codex 子进程、不写 `~/.codex/config.toml`。

**为什么要逐个 `enabled=false` 排他**：codex 会隐式继承宿主
`~/.codex/config.toml` 里 `[mcp_servers.*]` 的 MCP（实测有 `node_repl` /
`cua_repl` 等），而配置是 merge 语义——实测 `-c mcp_servers={}` /
`-c mcp_servers.<id>={}` **不能清空或覆盖**继承表。所以「只让内置清单生效」只
能把「宿主登记了、但不在内置清单里」的项逐个 `enabled=false`：
`inherited_mcp_names()` 枚举宿主清单，`mcp_overrides` 的 `disabled` 参数自动排
除与内置清单同名的项（同名时以内置配置为准，不禁用）。

`inherited_mcp_names()` 的降级姿态：宿主 config.toml 读不到 / 解析失败一律返回
空集合（容器镜像里本来就没有这份文件，全新部署不该因一个可选文件让任务失败）。

**标识校验只保点路径安全**：`_NAME_RE` 只要求 ASCII 字母数字 `-` `_`、长度
1~64，不含 `.` / 空格 / 引号。这是**注入层的安全兜底，不是表单校验**——内置
MCP 的标识格式由业务表单约束（小写开头、2~64 位），但宿主继承来的 MCP 可能是
单字符或含大写（例如 GitHub）；在这里套用表单的严格正则会漏掉那些项、不会被
`enabled=false` 关掉，等于隔离出现缺口。

**传输方式翻译规则**（`mcp_overrides`，实测依据 openai-codex 0.147 的 codex.exe
+ `mcp get --json`）：

| 清单 transport | codex 侧行为 |
| --- | --- |
| `stdio`（缺省值） | `mcp_servers.<id>.command` + `.args`（数组）+ 可选 `.env_vars`（变量名数组）；缺 command 则跳过并告警 |
| `http` | `mcp_servers.<id>.url` → streamable_http transport（codex 只认它）；缺 url 则跳过；凭据取 `env_ref[0]` 写 `.bearer_token_env_var`（多个时告警只取第一个） |
| `sse` | **必须跳过并告警**：旧式 HTTP+SSE 端点在 codex 侧不可用（实测 transport="sse" 被忽略），不能静默把 /sse 当 /mcp 连（会 405 且极难排查）；这类端点改由 dsh 基座选用 |

值用 `toml_value()`（即 `json.dumps`）生成 TOML 字面量：基本字符串 / 数组 /
bool / int 的写法 TOML 与 JSON 一致（Windows 反斜杠路径转义成 `\\`，TOML 基本
字符串合法）。每个有效条目都先发 `mcp_servers.<id>.enabled=true` 再跟具体配
置；`disabled` 里的名字排序后逐个发 `enabled=false`。标识非法或重复的条目跳过
并告警（宁可少挂一个，也不让 codex 因「只有 enabled=true、没有 transport」的
配置直接起不来）。

### 凭据边界：只传环境变量名

`env_vars` / `bearer_token_env_var` 都只接收环境变量**名**；真实值由调用方在启
动 agent 那一刻经 `mcp_env` 键 → `backends/codex.py` 的 `_env()` 注入
`CodexConfig(env=...)` 子进程环境。**不落配置文件、不进 job 包、不进日志**。
`_env()` 里 api_key 固定放最后写入，保证模型 key 的固定变量名
（`CODEX_USER_API_KEY`）不允许被 MCP 同名变量覆盖；没有任何值时返回 None（走
系统默认）。另有 `mcp_audit()` 只产出含 name / transport 的审计摘要，绝不带
command / url / env_ref。

### dsh：启动期 `--patch insert` 覆盖层

dsh 的 MCP 走完全不同的通道：`@deepseek-ai/dsh-mcp-client` 插件行，靠启动期
`--patch` 的 `insert` 装配（实测 dsh 0.2.1rc2：直接写 `- id: mcp-xxx` 不带
insert 会被拒 "patch: entry not found"，新增条目必须走 insert）。
`render_dsh_mcp_patch()` 把同一份清单渲染成 YAML：

- `transport` 映射：`http` → `streamable-http`；`sse` **原生支持**、原样写出
  （与 codex 侧相反——dsh 插件四种 transport 都被接受）；缺省 `stdio` 写
  command + args；
- `env_ref` 先经 `[A-Z][A-Z0-9_]{1,63}` 过滤（dsh 表达式标量只认这种变量名）；
  stdio 写 `env: {VAR: !!js process.env.VAR}`；http/sse 写
  `headers.Authorization: !!js process.env.DSH_MCP_AUTH_<NAME>`——
  `dsh_auth_env_name()` 派生的变量名（截到 64 字符），因为 dsh 的 Authorization
  拿到什么就发什么（不像 codex 的 bearer_token_env_var 会自动加 `Bearer ` 前
  缀），由业务层拼好带前缀的值；
- 没有有效条目时返回空串，调用方据此**跳过生成 patch 文件**（避免写出一个
  `- insert:` 后为空、会被 dsh 拒绝的文件）。

`!!js process.env.X` 是 dsh 的表达式标量，运行时才求值；真实凭据经
`DeepSeekHarnessConfig(env=...)` 注入子进程环境，patch 落盘内容永远不含机密。
`DshRuntime._mcp_patch_path()` 按 patch 文本 digest 缓存文件——MCP 清单是
DshRuntime 实例级配置（与技能根的会话级不同，不需要进槽位 key），凭据轮换不改
文件名。

```mermaid
flowchart TD
    CFG["接入点 config dict"] --> KEY{"显式带 mcp_servers 键？"}
    KEY -- "否" --> SAME["不生成任何 MCP 覆盖，行为逐字不变"]
    KEY -- "是" --> WHICH{"基座？"}
    WHICH -- "codex" --> TRANS["mcp_overrides 翻译"]
    TRANS --> STDIO["stdio：command / args / env_vars"]
    TRANS --> HTTP["http：url / bearer_token_env_var（只取 env_ref 第一个）"]
    TRANS --> SKIP["sse：跳过并告警（codex 不支持）"]
    TRANS --> DIS["mcp_disable_inherited：宿主继承项逐个 enabled=false"]
    STDIO --> OVR["config_overrides 注入 CodexConfig"]
    HTTP --> OVR
    DIS --> OVR
    ENV["mcp_env：变量名→真实值"] --> SUB["子进程环境（不落盘不进日志）"]
    OVR --> SUB
    WHICH -- "dsh" --> PATCH["render_dsh_mcp_patch 生成 insert YAML"]
    PATCH --> FILE["digest 缓存 patch 文件，空结果则不生成"]
    FILE --> SPAWN["dsh 启动期 --patch 装配"]
```

图示：同一份内置 MCP 清单在两个基座上的注入路径——codex 经
`config_overrides` 运行时注入，dsh 经启动期 insert patch 装配；凭据在两条路径
上都只以环境变量名出现。

## 三、扩展点与改动注意

- **新增基座**：技能收敛只需实现同形状的 `apply_skills` /
  `enforce_skill_selection`（不支持就恒返回 `supported=False`，并在能力声明里
  标 `skills_at_session_start`）；MCP 注入只需消费三个约定键并保证「不传键零回
  归」。
- **不要把表单校验搬进 `mcp.py`**：这里的标识正则只是注入层安全兜底，收紧它会
  让宿主继承项漏掉 `enabled=false` 排他，破坏「只让内置生效」的隔离。
- **codex 侧 RPC 私有路径**（`_client()._client`）是唯一需要跟着 SDK 升级检查
  的点：取不到时两处（apply_skills / enforce_skill_selection）都降级
  `supported=False`，不影响轮次执行。
<!-- openwiki: broken internal link [../concepts/capabilities.md] file "../concepts/capabilities.md" does not exist. Fix the href or restore the target, then delete this comment. -->
- 相关页面：[codex 基座](codex-backend.md)、[能力模型](../concepts/capabilities.md)、
<!-- openwiki: broken internal link [../workflows/conversation-turn.md] file "../workflows/conversation-turn.md" does not exist. Fix the href or restore the target, then delete this comment. -->
  [对话轮次工作流](../workflows/conversation-turn.md)。
