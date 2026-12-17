---
type: concept
title: 配置指纹与基座默认值
description: config_fingerprint 作为「配置变了要重建基座」的统一判定口径：FINGERPRINT_FIELDS 与 extra.reasoning_effort 的字段集、api_key 只进哈希不落明文、RuntimePool 与 SessionManager 两处消费方式、effort 通用档位到 codex/dsh 原生值的映射，以及 GEN_AGENT_BACKEND / AGENT_HARNESS_SESSIONS / CODEX_USER_API_KEY / CODEX_HOME / DSH_HOME 等环境变量与逐字保留的存量默认值。
tags: [configuration, fingerprint, reasoning-effort, environment-variables, backend-defaults]
---

# 配置指纹与基座默认值

agent-harness 的接入点配置是一个**纯 dict**（`build_*_agent(config=...)`）。围绕这个 dict，
包内有三个必须分清的问题：**哪些变化必须重建基座**（由 `config_fingerprint` 统一判定）、
**哪些取值需要翻译**（`effort.py` 把通用思考档位翻成基座原生值）、**哪些默认值逐字保留**
（codex/dsh 沙箱档位、effort 默认 `low`、`CLOSE_TIMEOUT=30.0`）。接入点 dict 各约定键的完整语义见
[Configuration](configuration.md)；本页聚焦指纹算法、消费点与环境变量边界。

## 一、config_fingerprint：单一事实源

0.4.0 之前，「配置指纹」在平台侧有两份重复实现——`django-master/apps/biz/chat/service.py` 的
`_config_fingerprint` 与 `executor_server/chat_service.py` 的 `_config_fp`——字段、顺序、算法完全一样，
属于会漂移的重复实现。0.4.0 收进 [src/agent_harness/config.py](../../src/agent_harness/config.py)
成为包内**单一事实源**，并从 `agent_harness` 顶层导出（`FINGERPRINT_FIELDS` / `config_fingerprint`）。

```python
FINGERPRINT_FIELDS = (
    "provider_id", "protocol", "base_url", "api_key", "model",
    "model_context_window", "model_max_output_tokens",
)

def config_fingerprint(config):
    if not isinstance(config, dict):
        return ""            # 非 dict / None → 空串 = 不参与判定
    raw = "|".join(str(config.get(k) or "") for k in FINGERPRINT_FIELDS)
    extra = config.get("extra") or {}
    effort = (extra.get("reasoning_effort") or "") if isinstance(extra, dict) else ""
    raw += f"|effort:{effort}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
```

设计要点：

- **只取「影响 SDK 连接 / 构建期参数」的键**。`mcp_servers`、超时、技能根等运行时可变项
  不进指纹——它们的变化不触发「重建基座」路径。
- **`extra.reasoning_effort` 必须进指纹**：它是基座**构建期**参数（codex 的 `default_effort`、
  dsh 的 `DeepSeekHarnessConfig(reasoning_effort=...)`）。若不进指纹，会话换思考档位不会重建基座、
  改了也不生效。这就是它被单列进 `|effort:` 段（而非并入 `FINGERPRINT_FIELDS` 元组）的原因；
  `extra` 不是 dict 时 effort 段取空串，不抛错。
- **api_key 只进哈希原文**：参与拼接串（所以换 Key 会触发重建），但指纹本身只是
  sha256 前 16 位十六进制，不含明文，Key 也不落日志。
- **非 dict（含 `None` / 字符串 / 列表）返回空串**，语义是「不参与判定」而不是「哈希空配置」——
  下游据此让不传 config 的调用复用已有实例，见下节。
- 拼接串固定为 `provider_id|protocol|base_url|api_key|model|context_window|max_output|effort:<档位>`。
  [tests/test_v040.py](../../tests/test_v040.py) 的 `TestConfigFingerprint` 直接断言了这条
  遗留公式（`"p|openai-chat|http://x|k|m|||effort:low"` 的 sha256 前 16 位），
  **改字段顺序、分隔符或截断长度等于破坏跨版本兼容**——存量指纹值在平台侧是可持久化比对的。

## 二、指纹的两个消费点：RuntimePool 与任务级 Scope

同一套指纹算法在包内有三处消费，口径一致但作用域不同：

| 消费点 | 作用域 | 变化时的行为 |
|---|---|---|
| `RuntimePool.session()`（[pool.py](../../src/agent_harness/pool.py)） | `(owner, session key)` 槽位持有的 `SessionManager` | `config_fp` 变化 → 关闭旧 manager 并重建；磁盘 `SessionState` 与原生上下文保留，下次 `resume` 走快路径；`lease.rebuilt=True` |
| `ConversationRunner.stream()`（[conversation.py](../../src/agent_harness/conversation.py)） | 一轮对话 | 默认自算 `config_fp or config_fingerprint(config or {})` 再传给池 |
| `TaskAgentScope.get()`（[scope.py](../../src/agent_harness/scope.py)） | 一个任务作用域内的某基座实例 | 重建实例；重建前 `close()` 旧实例（超时 / 失败只告警，不阻断重建） |

三处遵循同一条**空值不参与判定**规则：`fp` 为空串（`config=None`）时一律复用已有实例，
避免「不传 config 的调用」把已建好的实例顶掉；只有**两边都有非空指纹且不同**才触发重建。

```mermaid
flowchart TD
    A["pool.session(owner, key, config_fp=fp)"] --> B{"槽位已存在?"}
    B -->|"不存在"| C["factory 新建 manager，记 config_fp"]
    B -->|"busy"| D["Condition 等待，醒后重试"]
    B -->|"空闲且 fp 相同"| E["复用 manager（lease.rebuilt=False）"]
    B -->|"空闲且 fp 非空且不同"| F["close 旧 manager"]
    F --> G["factory 建新 manager，替换槽位"]
    G --> H["计数 rebuilds，原因 config_changed"]
```

*图：RuntimePool 用 `config_fp` 决定复用还是重建 `(owner, key)` 槽位的 `SessionManager`。*

池侧的重建有两条不变量值得记住（见 `RuntimePool._acquire` 的重建分支）：

- **磁盘状态保留**：重建只关旧 `SessionManager`，`SessionState` 仍持久化在
  `FileSystemSessionStore`（目录由 `AGENT_HARNESS_SESSIONS` 决定，见第五节），
  codex/dsh 的原生会话归档也各自在 home 目录里——所以下次 `resume` 命中已有会话走快路径，
  不是从零开始。
- **重建期间槽位不能停在 `busy=True`**：重建分支的任何失败 / 取消（包括 await close 旧
  runtime 时被 cancel）都会摘除槽位、复位 busy 并唤醒等待者，否则等待者永远醒不来、
  该会话永久卡死。

`SessionManager.resume` 一侧还有**另一套**判据——不是 `config_fingerprint`，而是
`HarnessCapabilities.resume_requires` 声明的字段逐项比对（codex 要求
`("session_id", "model")`，dsh 要求 `("session_id", "cwd", "model", "skills", "sandbox")`，
见 [registry.py](../../src/agent_harness/registry.py)）。两套判据的关系是：
`config_fp` 变化让池**换 manager**（进程级重建），`resume_requires` 比对决定换进来的 manager
是**续接旧会话还是开新会话**。例如 codex 的 `model` 必须进 `resume_requires`，因为 resume
不透传 model（沿用旧线程设置），不比对会让「换模型」静默沿用旧模型。
`skills` 字段刻意**不做**「空值不参与比对」——空元组是「本轮不选任何技能」的有意义值，
否则 dsh 取消全部技能后仍会命中带旧 `customSkillDirs` 的会话。其余字段空值不参与比对，
与平台「thread_model 为空不丢弃」的存量兼容一致。详见
[Session Resume and Handoff](../workflows/session-resume-and-handoff.md)。

## 三、effort 档位：通用语义与基座映射

平台在「我的 Agent 配置」里只给用户一个**通用档位**下拉（关闭 / 低 / 中 / 高 / 极高），
但两个基座接受的原生取值不同：codex(Responses) 是 `none / minimal / low / medium / high / xhigh`，
dsh(DeepSeek Harness) 是 `off / low / high / max`。[effort.py](../../src/agent_harness/effort.py)
的做法是配置层统一一套语义、构建基座时再映射——用户只选一次，平台负责翻译。

```python
EFFORT_CHOICES = {"off": ..., "low": ..., "medium": ..., "high": ..., "xhigh": ...}
DEFAULT_EFFORT = "low"

_TO_CODEX = {"off": "none", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh"}
_TO_DSH   = {"off": "off", "low": "low", "medium": "low", "high": "high", "xhigh": "max"}
```

- `medium` 在 dsh 侧折中取 `low`（dsh 无 medium 档），避免高开销；codex 的 `minimal` 在通用层
  无对应档位，反向识别时归到 `low`；dsh 的 `max` 反向归到 `xhigh`。
- `normalize_common` / `normalize_effort` 同时识别三套取值：通用值（identity）、
  codex 原生（`none`→`off`、`minimal`→`low`）、dsh 原生（`max`→`xhigh`）。
  本字段此前只以裸 JSON 存在，部分用户可能手敲过原生值，必须兼容。
- **容错**：认不出来（拼错、多余空格、数字）一律回退 `DEFAULT_EFFORT = "low"`，
  不让一处配置拼错拖垮整批任务；`default` 参数自身也先走 alias 归一。
  **未知基座显式抛 `ValueError`** 而不是静默透传通用名。
- ⚠️ 前端 `AgentEndpointFormDialog.vue` 的 `EFFORT_OPTIONS` 有一份对应副本
  （Python/TS 无法共享代码），改档位时两处必须同步。

effort 与指纹的闭环：`extra.reasoning_effort` 进指纹 → 换档位触发重建 → 重建时
`normalize_effort` 把新档位翻成基座原生值——三步缺一不可。

## 四、逐字保留的存量默认值

包从平台 `core/agent` 抽取时，以下默认值**逐字保留**（最大兼容，见
[src/agent_harness/\_\_init\_\_.py](../../src/agent_harness/__init__.py) 模块说明）：

| 默认值 | 位置 | 说明 |
|---|---|---|
| codex `sandbox_mode=danger-full-access` | [backends/codex.py](../../src/agent_harness/backends/codex.py) 的 `CODEX_SANDBOX_OVERRIDE` | 与 `web_search=disabled` 一起**无条件注入**（供应商无关，`config=None` 也带）；沙箱档位不开放配置 |
| dsh `permission_mode=danger-full-access` | [backends/dsh.py](../../src/agent_harness/backends/dsh.py) 的 `DEFAULT_PERMISSION_MODE` | 不传 sandbox 时行为与抽取前逐字一致；统一枚举 `full-access` 映射到 dsh 内部命名 |
| effort 默认 `low` | [effort.py](../../src/agent_harness/effort.py) 的 `DEFAULT_EFFORT` | 见上节 |
| `CLOSE_TIMEOUT = 30.0` | [scope.py](../../src/agent_harness/scope.py)；池侧对应 `DEFAULT_CLOSE_TIMEOUT = 30.0` | `TaskAgentScope` 重建 / 关闭基座的超时上限；关闭超时 / 失败只告警，不阻断重建 |

## 五、环境变量与共享 home 边界

| 环境变量 | 读取处 | 默认与语义 |
|---|---|---|
| `GEN_AGENT_BACKEND` | [scope.py](../../src/agent_harness/scope.py) 的 `resolve_backend` | 默认基座，默认 `codex`。优先级：显式注入的 settings → Django settings → 环境变量 → `codex`。Django 分支不可省：`override_settings(...)`（测试）与 settings 硬编码只改 settings、不改环境变量，少了这一步会静默失效；无 Django 时 `LazySettings` 抛异常、兜住后回落环境变量分支 |
| `AGENT_HARNESS_SESSIONS` | [session_store.py](../../src/agent_harness/session_store.py) 的 `DEFAULT_SESSIONS_ROOT` | `SessionManager(store=None)` 时默认 `FileSystemSessionStore` 的根目录，默认 `~/.agent-harness/sessions` |
| `CODEX_USER_API_KEY` | [backends/codex.py](../../src/agent_harness/backends/codex.py) | 用户 api_key 的**注入变量名**（非读取来源）：`model_providers.<id>.env_key` 指向它，真实值在启动那一刻经 `_env()` 注入子进程；写入顺序刻意放最后，不允许被同名 MCP 变量覆盖 |
| `CODEX_HOME` | codex service / mcp | codex 线程归档与 skills 的 home（默认 `~/.codex`） |
| `DSH_HOME`（及 `GEN_DSH_HOME`） | [backends/dsh.py](../../src/agent_harness/backends/dsh.py) | dsh 会话状态目录（session 元数据 + profiles + patches，默认 `~/.dsh`；有 Django 且拿到 `BASE_DIR` 时落 `<BASE_DIR>/.dsh`） |

**RuntimePool 明确不隔离 `CODEX_HOME` / `DSH_HOME`**：池隔离的是**进程级**状态
（一会话一 `SessionManager` → 一独立基座进程），而这两个目录是**卷 / 环境级**的共享边界——
codex 的线程归档按 thread_id 分文件、skills 开关按技能路径写 config，各会话技能根目录彼此独立；
dsh 侧多个运行时并发启动共享 `DSH_HOME` 的竞态，已在 `backends.dsh` 用「按 home 的进程级启动锁」
收敛，而不是靠池做目录隔离。

dsh 侧还有一组 `GEN_DSH_*`（provider / model / 超时 / 池上限 / `GEN_DSH_REASONING_EFFORT` /
`GEN_DSH_PERMISSION_MODE` 等）作为系统默认，接入点 `extra` 有值时才覆盖——完整清单见
[Configuration](configuration.md)。dsh 的路由声明里 api_key 走 `apiKeyEnv: GEN_ENDPOINT_API_KEY`
（刻意不用 `DSH_` / `DEEPSEEK_` 前缀，因为 `DSH_*` 是 dsh bootstrap 的保留前缀）。

## 六、聚焦测试

- [tests/test_v040.py](../../tests/test_v040.py)：`TestConfigFingerprint` 断言指纹与遗留公式逐字一致、
  长度 16、对 `model` 与 `extra.reasoning_effort` 变化敏感，且非 dict（`None` / str / list）返回空串。
- [tests/test_scope.py](../../tests/test_scope.py)：`resolve_backend` 的优先级
  （无配置默认 `codex`、`GEN_AGENT_BACKEND` 环境变量生效、显式注入 settings 优先）。
- [tests/test_pool.py](../../tests/test_pool.py)：`config_fp` 变化触发重建后
  `metrics["rebuild_reasons"]` 记为 `{"config_changed": 1}`。
- [tests/test_session_manager.py](../../tests/test_session_manager.py)：resume 的
  `resume_requires` 字段比对与换基座 / 换模型开新会话的路径。

## 相关页面

- [Configuration](configuration.md)：接入点 dict 的约定键与消费者全表。
- [Contracts and Registry](../architecture/contracts-and-registry.md)：`HarnessCapabilities` 注册与 `resume_requires` 声明。
- [Conversation Orchestration](../architecture/conversation-orchestration.md)：`ConversationRunner` 如何把 `config_fp` 传给池。
- [Session Resume and Handoff](../workflows/session-resume-and-handoff.md)：会话恢复判据与 handoff 上下文。