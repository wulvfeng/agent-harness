# agent-harness 1.7.0 第三至九轮验收记录

- 日期：2026-12-21
- 范围：`E:/Desktop/GitHub/agent-harness`（未修改外部项目、全局配置或正式账号，未执行 Git 提交/推送/发布）
- 版本：`pyproject.toml` / `agent_harness.__version__` / CHANGELOG 均为 `1.7.0`（未发布工作版本）

## 1. 测试环境

| 项目 | 版本/路径 |
|---|---|
| Python | 3.12.10（`D:/Py312/python.exe`，符合 `>=3.12,<3.13`） |
| 完整依赖环境 | agent-client-protocol 1.1.0、httpx 0.28.1、deepseek-harness-sdk/runtime-bin 0.2.1rc2（用户级 Python312 站点安装）、Node 22.23.4；wheel 安装矩阵另验证 dsh extra 钉版 0.3.0rc2 |
| 无扩展依赖环境 | 独立 venv 仅安装本包基础 wheel（无 acp / httpx / codex / dsh SDK） |
| 真实 Codex ACP | `@agentclientprotocol/codex-acp` 2.16.1（临时目录安装）+ Codex CLI 0.178.0 + 本地 Node 22.23.4 |
| 真实 DSH ACP | `C:\Users\Administrator\AppData\Roaming\Python\Python312\Scripts\dsh.exe` 0.2.1-rc.2 |
| 本地模型网关 | 自写 ThreadingHTTPServer（Responses / Chat Completions / Anthropic Messages Mock，不消耗付费额度） |

## 2. 执行命令

```powershell
$env:PYTHONPATH = "src"
D:/Py312/python.exe -B -W default -m unittest discover -s tests -t . -v
git diff --check
```

无扩展依赖环境（独立 venv，仅安装基础 wheel）：

```powershell
$env:PYTHONPATH = "src"
<base-venv>/Scripts/python.exe -B -W default -m unittest discover -s tests -t . -v
```

真实联调（可选测试，默认跳过）：

```powershell
$env:AH_REAL_CODEX_ACP_ENTRY = ".../node_modules/@agentclientprotocol/codex-acp/dist/index.js"
$env:AH_REAL_NODE = ".../node.exe"
$env:AH_REAL_DSH_EXE = ".../Scripts/dsh.exe"
D:/Py312/python.exe -B -m unittest tests.test_real_harness_optin -v
```

第四轮新增回归：

```powershell
$env:PYTHONPATH = "src"
D:/Py312/python.exe -B -W default -m unittest tests.test_round4_acp tests.test_round4_llm -v
```

## 3. 第四轮测试统计

| 环境 | 总数 | 通过 | 失败/错误 | 跳过 | 资源告警 |
|---|---:|---:|---:|---:|---|
| D:/Py312（完整依赖） | 743 | 727 | 0 | 16 | 0 |
| 无扩展依赖 venv（基础 wheel） | 743 | 569 | 0 | 174 | 0 |
| 第四轮新增回归（完整依赖） | 31 | 31 | 0 | 0 | 0 |
| 可选真实 Codex ACP（启用环境变量） | 3 | 3 | 0 | 0 | 0 |
| 可选真实 DSH ACP 握手 | 1 | 1 | 0 | 0 | 0 |
| 安装矩阵（8 个干净 venv） | 8 组 | 8 组 `pip check` 通过、8 组冒烟通过 | 0 | 0 | — |
| D:/Py312（完整依赖，第五轮） | 763 | 747 | 0 | 16 | 0 |
| 无扩展依赖 venv（基础 wheel，第五轮） | 763 | 579 | 0 | 184 | 0 |
| 第五轮新增回归（完整依赖） | 20 | 20 | 0 | 0 | 0 |
| 第五轮 wheel 隔离矩阵（base / acp+llm / codex+dsh） | 3 组 | 3 组 `pip check` 与 3 组 site-packages 冒烟通过 | 0 | 0 | — |
| D:/Py312（完整依赖，第六轮） | 777 | 761 | 0 | 16 | 0 |
| 无扩展依赖 venv（基础 wheel，第六轮） | 777 | 585 | 0 | 192 | 0 |
| 第六轮新增回归（完整依赖） | 14 | 14 | 0 | 0 | 0 |
| 第六轮 wheel 隔离矩阵（base / acp+llm / codex+dsh） | 3 组 | 3 组 `pip check` 与 3 组 site-packages 冒烟通过 | 0 | 0 | — |

跳过项均为可选依赖缺失（ACP/httpx 相关类）或未启用的真实联调测试；无通过删测试/放宽断言取得的结果。
`tests/test_round3` 等已通过测试全部保留并继续通过；`test_llm_direct.py` 仅补充 Responses 协议必填 `status=completed` 夹具以匹配收紧后的契约。

## 4. 第四轮问题、根因、修复与回归

修复前复现：先写失败用例（`test_round4_acp.py` / `test_round4_llm.py`）运行得到 44 failures / 4 errors（部分用例随后补充），确认全部问题稳定复现后再修复。下表为最终逐项对照。

| 编号 | 修复前复现 / 根因 | 代码位置与修复 | 回归测试（最终通过） |
|---|---|---|---|
| P1-1 | 标记 1 个旧 ID + 16 个填充 ID 触发 `max_unsafe_sessions=16` LRU 淘汰，`is_unsafe(old)` 变 False；重开会话发送旧 ID 的 `load` 且 `resumed=True`。根因：有界集合直接丢弃旧标记；`new_session` 返回重复 ID 时 `discard` 风险标记；无跨 Runtime/checkpoint 持久失效状态。 | `backends/acp/runtime.py`：`mark_unsafe/is_unsafe` 有限内存+分代（容量耗尽提升代际、旧代 ID 保守禁止恢复）；固定 64KB 布隆过滤器跨代记录隔离 ID，`new_session` 重复 ID 保留风险；`load_session/resume_session` 入口自身拒绝不安全 ID（不发送远端调用）；`session_state.py` 新增 `resume_invalidated`（默认 False 兼容旧存档）；`session.py` `checkpoint` 写入失效状态，`resume_detailed` 在任何 runtime/load 前直接新建（`session_invalidated`）。 | `AcpUnsafeGenerationRound4Tests`：`test_bounded_overflow_still_blocks_old_unsafe_id_resume`、`test_real_cancel_unconfirmed_plus_overflow_still_blocks_old_id`、`test_new_session_duplicate_id_does_not_clear_unsafe_marker`、`test_session_manager_invalidated_state_persists_across_restart`、`test_runner_skips_invalidated_native_session_after_restart` |
| P1-2 | `await rt.close()` 后旧 `LlmSession` 调用 `ask/stream/stream_events` 仍新建 HTTP 请求并成功；等锁任务未被清理；旧 Session 在 Runtime 重新 `start()` 后复活；`release/close/淘汰` 后旧句柄仍可执行。根因：close 只清缓存/关闭 `_http_client` 未设生命周期闸门；会话句柄无失效标记；锁等待未监听生命周期事件。 | `backends/llm/runtime.py`：`_epoch` 代际 + `_closing` 闸门；`close()` 立即失效全部会话并中止在途/等锁任务，有界等待活动任务收尾；`_call_transport` 入口校验运行状态；`release_session/close_session/LRU` 失效旧句柄；`llm/session.py`：`_invalidated/_life_abort`、获取锁和拿到锁后双重校验、等锁与失效事件竞速、`_active_tasks` 跟踪与关闭有界收尾、旧句柄永久失效。 | `LlmRuntimeCloseRound4Tests`：`test_close_blocks_old_session_calls_even_after_restart`、`test_close_aborts_inflight_and_waiter_without_extra_request`、`test_close_aborts_injected_blocking_transport_and_waiter`、`test_release_close_and_eviction_invalidate_old_handles`、`test_release_session_aborts_active_request` |
| P1-3 | 流式 partial 后 `response.completed` 携带 `status=in_progress` 被判正常；非流式 `queued/in_progress` 带文本成功；`response.completed` 缺失 `status` 默认成功；`response.incomplete` 缺失内部 status、仅 `incomplete_details.reason=max_output_tokens` 返回 `done_kind=normal`。根因：`_finish/parse_nonstream_body` 用 `status or "completed"` 缺省值覆盖状态，未联合校验事件类型与内部状态。 | `backends/llm/providers/openai_responses.py`：`_finish(resp, event_type)` 事件类型优先（failed/cancelled 不被缺省覆盖）；`response.completed` 必须显式 `status=completed`，缺失/queued/in_progress/未知/矛盾状态不成功；`response.incomplete` 按 incomplete_details 归类且事件优先；`response.completed` 带 incomplete_details 视为矛盾；`parse_nonstream_body` 同样严格（空对象 `{}` 保留既有空响应不完整语义）；保留 usage 与首个终态，失败不写历史、不重试。 | `LlmResponsesStateRound4Tests`：`test_parser_strict_status_and_event_validation`、`test_nonstream_body_strict_status`、`test_http_stream_and_ask_bad_responses_states_never_succeed`（真实本地 HTTP，ask/stream 覆盖缺失/冲突/未知/部分正文+`[DONE]`/incomplete/failed，均请求 1 次、历史 0）、`test_http_normal_completed_keeps_usage_and_unique_terminal` |
| P1-4 | 配置 `acp.mcp_servers` URL 查询值/ userinfo/headers/env 凭据在模拟协议异常的 `data.details` 或错误消息中明文进入 `HarnessTurnFailedError`、AcpResumeError、stderr 诊断与日志。根因：`_redact_text` 只收集 MCP headers/env，不覆盖 URL query/userinfo/编码变体；部分错误路径直接 `str(exc)` 或 `from exc` 带出原文；start/list/new 等路径未统一脱敏；脱敏失败回退明文。 | `backends/acp/runtime.py`：`_url_secret_values/_collect_secrets` 收集启动 env/显式 env/MCP URL query+userinfo（含编码+解码）/headers/env；`_redact_text` 失败返回 `<redacted>`；start/new/load/resume/list/MCP 校验/close 日志统一走脱敏并将异常处理移出 except 链（clear context）；`transport.py`：`_secret_variants` 处理 URL 编码与大小写变体，`_redact` 增加 URL userinfo/query 与敏感 key=value 掩码，`spawn_agent` 将 MCP 秘密传入 stderr 脱敏集合；`session.py` `_map_prompt_error/_send_cancel_once` 脱敏并避免 `exc_info` 明文。 | `AcpRedactionRound4Tests`：`test_new_session_error_redacts_mcp_url_query_and_nested_detail`、`test_load_resume_list_error_redacted`、`test_start_auth_failure_and_mcp_validation_redacted`、`test_prompt_failure_events_journal_and_state_redacted`、`test_redaction_failure_never_falls_back_to_plaintext`、`test_cancel_and_close_failure_logs_redacted` |
| P2-5 | `rt.session(skills=...)` 已拒绝，但 `await s.ask("hi", skills=["x"])` 仍返回 `echo:hi`，假 Agent 收到 prompt；`stream_events` 的 `**kwargs` 静默吞掉 `model`/`sandbox` 等显式能力。根因：AcpSession `stream/stream_events` 未校验逐轮 skills，`**kwargs` 未检查。 | `backends/acp/session.py`：新增 `_validate_turn_skills` 在 `ask/stream/stream_events` 提交前拒绝；`_validate_event_kwargs` 对显式不支持能力 fail-closed，放行 `yield_items`/`drain_timeout`，未知参 TypeError；`runtime.py` `session()` 对 `allow_user_input` 放行、显式能力参数拒绝；`llm/session.py` 与 `llm/runtime.py` 同步收紧。 | `AcpPerTurnCapabilityRound4Tests.test_per_turn_skills_rejected_before_prompt_for_ask_stream_stream_events`（三种入口拒绝、prompt 次数 0、`yield_items` 与 `allow_user_input` 不误拒绝） |
| P2-6 | `llm.session_idle_seconds=0.03` 首轮退出等 0.1s 后同 ID 仍带旧历史，`session_home_exists` 仍 True；同 ID 先 `model=m1` 再显式 `m2` 第二次请求仍发 m1。根因：缓存命中分支未先判过期就刷新访问时间；`session_home_exists` 只查字典；缓存命中不更新显式 model。 | `backends/llm/runtime.py`：改用 `time.monotonic`；`session()` 先 `_evict_idle` 后命中/刷新；`session_home_exists` 同样判过期/失效/运行状态并移除过期项；缓存命中显式非空 `model` 更新 `sess._model`（后续请求发送新模型）；`llm/session.py` `_last_active` 单调时钟。 | `LlmIdleModelSerializationRound4Tests`：`test_idle_expiry_checked_before_touch_and_home_consistent`（两条路径：home 检测/直接 session，过期后请求仅新 prompt）、`test_explicit_model_switch_on_cached_session_not_silently_old` |
| P2-7 | `llm.max_sessions=1` 时在 `async with` 的 `a` 上下文内创建 `b`，随后再取 `a` 得到不同对象且旧历史丢失；同 ID 可能两把锁并发提交；嵌套上下文退出可能取消外层调用。根因：`_evict_sessions` 只检查锁是否 locked，未保护已进入上下文引用；`__aenter__/__aexit__` 用布尔而非引用计数。 | `backends/llm/runtime.py`：`_session_in_use` 保护 `_enter_count>0`/持锁/等锁；容量冲突允许暂时超限并在退出后 `_on_session_exit` 回收；同 ID 始终从缓存返回同一对象与同一把锁；`llm/session.py`：`_enter_count` 引用计数，内层退出不取消在途请求，最外层退出才取消并通知回收。 | `LlmIdleModelSerializationRound4Tests`：`test_entered_session_not_evicted_and_history_preserved`、`test_same_id_serialized_and_nested_exit_does_not_cancel_active`（自定义 transport 统计最大并发=1、嵌套退出后 slow 请求仍完成） |
| P2-8 | `UpdateRouter(maxsize=1, pending_sessions=64)` 向 2000 个未知 sid 各 push `tool_call`+`tool_call_update` 后 `_pending` 64 但 `overflow_stats()` 有 2000 项；仅按条数限制时单条文本合并可无限增大。根因：pending 淘汰未清理 `_overflow_by_session`；统计 map 无上限；文本合并无字节预算。 | `backends/acp/client.py`：`UpdateQueue` 跟踪文本/思考 UTF-8 内容字节（默认 1 MiB 预算，`max_bytes` 可配），超限显式溢出；`UpdateRouter` 淘汰 pending 同步 pop 溢出统计，`overflow_stats` 有界（默认 256），`_record_overflow` 有界 LRU，`drop/clear` 同步清理、重复关闭去重；`config.py` 新增 `queue_max_bytes()`，runtime 传入；保留 `dropped/orphaned` 汇总。 | `AcpRouterBoundsRound4Tests`：`test_unknown_sessions_overflow_stats_evicted_and_bounded`、`test_text_coalesce_byte_budget_fails_explicitly`（超限不静默截断已入队 60 字节）、`test_runtime_text_queue_budget_marks_turn_incomplete` |
| 补充验收 | 仅同连接多轮（无 load/resume）Agent 未验证；`keep` 策略在无恢复能力时保留远端对象无法复用。 | 修复 `AcpSession.__aexit__`：仅 `_can_resume()` 时按 `auto/keep` 保留，无恢复能力即使 `keep` 也明确关闭；同上下文多轮保留历史、跨上下文/ Runner 明确新建，Runner 通过上下文摘要注入衔接。 | `AcpSameConnectionRound4Tests`：`test_no_resume_agent_multiturn_history_same_context_only`、`test_runner_no_resume_agent_reports_fresh_context_each_turn`、`test_keep_policy_without_resume_is_corrected_to_close` |

## 5. 真实 Harness 联调结果

### 5.1 Codex ACP（第四轮复跑通过）

- `@agentclientprotocol/codex-acp` 2.16.1（临时目录 `npm install`，未改全局环境）+ Codex CLI 0.178.0（`C:\Users\Administrator\AppData\Local\Author Software\nvm\.nodejs\codex.exe`）+ 本地 Responses Mock 网关（无付费调用）。
- `tests.test_real_harness_optin.RealCodexAcpTests` 3 项全部通过：
  - `test_codex_acp_real_turns_resume_cancel`：initialize 动态协商（load/resume/list/close、MCP http/acp、auth api-key/chat-gpt）、`new_session`、连续两轮（第二轮请求携带首轮历史）、`load_session` 恢复（`resumed=True`、`history_replayed=False`）、取消阻塞流（`turn.cancelled`、`HarnessCancelledError`、标记不可复用）。
  - `test_codex_acp_real_tool_permission_allow_and_deny`：真实 `exec_command` 在隔离临时目录创建 `tool_test.txt`，工具生命周期事件，允许审批后实际执行；拒绝路径不执行命令（codex-acp 2.16.1 将轮次置为 `cancelled`）。
  - `test_codex_acp_real_process_exit_and_cleanup`：杀进程后请求明确失败、`close()` 幂等且资源释放。
- 输出中的 SDK 对未知不稳定通知 `auth/status_update`、`quota/status_update` 的 warning 来自 codex-acp 2.16.1 与 `agent-client-protocol` 1.1.0 的兼容提示，不影响上述断言。

### 5.2 DeepSeek Harness ACP（握手通过，会话级仍被上游阻塞）

- 本机 `dsh.exe` 0.2.1-rc.2：`tests.test_real_harness_optin.RealDshAcpHandshakeTests` 通过：进程启动、initialize 握手、协商能力
  （`agent_info.name=deepseek-harness-acp`、`load_session=False`、`resume_session=True`、`list_sessions=True`、`close_session=True`、`mcp_transports=('http',)`）。
- 以绝对 cwd、临时 `DSH_HOME`、本地不可达网关地址（`127.0.0.1:9`，虚构 key）调用 `new_session`，仍失败（不产生外网/付费调用）：

```text
HarnessTurnFailedError: ACP new_session 失败: RequestError: Internal error
（ACP session teardown failed: ACP session persistence flush failed:
The specified module could not be found.
\\?\E:\snapshot\node\node_modules\@koromix\koffi-win32-x64\win32_x64\koffi.node; ...）
```

- 根因仍为 DSH 单文件运行时内嵌 koffi 原生模块清单但运行期从构建机快照路径加载失败（上游二进制打包缺陷）。
  另记录：不传绝对 cwd 时 DSH 先返回 `Invalid params: cwd must be an absolute path`；传绝对 cwd 后复现上述 koffi 缺陷。
- 当前环境 WSL 被安全策略禁用，无法做 Linux 交叉验证；DSH 会话级首段时机/增量区分仍未验证，不假报通过。

### 5.3 LLM 三协议本地 HTTP Mock

三协议（openai-chat / openai-responses / anthropic）继续走生产默认 `httpx_transport` + 本地
`ThreadingHTTPServer` 覆盖 ask/stream 成功、多轮历史、HTTP 错误分类、超时/取消、SSE 多行、
usage 缺失、工具/长度/过滤/拒绝、失败不重试/不写历史；第四轮新增 Responses 非法状态矩阵：
`status_in_progress`、`status_queued`、`status_unknown`、`status_missing`、`contradictory`、
`incomplete_missing_status`、`cancelled_event`、`failed_missing_status`、
`partial_done_in_progress`（部分正文 + `[DONE]`），ask 与 stream 均失败、历史为空、请求次数 1；
正常 completed 响应保留 usage 与唯一终态，对应新增用例全部通过。

## 6. wheel 构建与安装矩阵

- 重建 wheel：`agent_harness-1.7.0-py3-none-any.whl`（60 entries），包含全部 ACP 模块（10 个 `.py` 分发条目）、LLM 模块（12 个）与
  `agent_harness/backends/resources/dsh_stream_bridge.js`（2256 bytes），METADATA extras 与 `pyproject.toml` 一致。
- 8 组干净 venv（`uv venv --seed` + `uv pip install --prerelease=allow` + `python -m pip check`）全部通过：
  - 基础包：`agent-harness==1.7.0`（无其他运行时依赖）
  - `codex`：`openai-codex==0.179.0`、`openai-codex-cli-bin==0.179.0`、`pydantic==2.13.5`
  - `dsh`：`deepseek-harness-sdk==0.3.0rc2`、`deepseek-harness-runtime-bin==0.3.0rc2`、`pydantic==2.13.5`
  - `acp`：`agent-client-protocol==1.1.0`
  - `llm`：`httpx==0.28.1`
  - `codex+dsh` / `acp+llm` / `all+acp+llm` 均无版本冲突。
- 安装后冒烟（在独立空临时目录、取消 `PYTHONPATH`，使用各 venv 的 `Scripts/python.exe`）：
  - 实际导入路径均为对应 venv 的 `Lib\site-packages\agent_harness\__init__.py`（例如
    `C:\Users\ADMINI~1\AppData\Local\Temp\ah_r4_matrix_j2N7b3\base\Lib\site-packages\agent_harness\__init__.py`），未误用仓库 `src`；版本 `1.7.0`。
  - 默认注册表 `('codex','dsh')`；扩展注册表 `('acp','codex','codex-acp','dsh','dsh-acp','llm')`。
  - 8 组均存在 DSH JS 资源；基础/`codex`/`dsh`/`llm` 环境缺失 `acp` 时启动 ACP 给出 `agent-harness[acp]` 提示，缺失 `httpx` 时 LLM 请求给出 `agent-harness[llm]` 提示；基础包不 import 任何 SDK。
  - `acp`、`acp+llm`、`all+acp+llm` 实际拉起假 ACP Agent 完成 `ask`（`echo:ok`）；`llm`、`acp+llm`、`all+acp+llm` 实际用注入 transport 完成 `ask`/`stream`（`pong`）。

## 7. 上游阻塞与未验证项（仍未完成/不勾选）

1. **DSH ACP 会话级联调**：受上游 `koffi.node` 打包缺陷阻塞（0.2.1rc2 本次复验一致；历史 0.2.2rc2 / 0.3.0rc2 同样复现）。握手通过不等于会话级通过，保留未验证。
2. **原生 `codex` / `dsh` 的 BackendContract**：本机 `openai_codex` 未安装、`dsh` 无可用模型凭据，未执行；PLAN.md 保留未勾选。原生路径由既有全量回归与真实 DSH 握手覆盖。
3. **真实付费模型调用与计费**：按约束未消耗付费额度，全部使用本地 Mock 网关。
4. **非 Windows 平台 DSH**：当前环境仅 Windows 且 WSL 被安全策略禁用，无法交叉验证。

## 8. 第四轮行为收紧与残余风险

- 行为收紧（有意、符合审核要求）：
  - ACP 不安全会话标记在容量溢出后采用分代 + 固定布隆过滤器保守隔离，旧代/未知 ID 不再自动恢复；`new_session` 返回重复隔离 ID 保留风险标记；`SessionState.resume_invalidated=True` 的存档重启后直接新建。
  - ACP 逐轮 `skills` 等显式能力在提交前拒绝；`session_close_policy="keep"` 无原生恢复能力时改为关闭。
  - ACP 文本/思考合并默认 1 MiB 字节预算，超限明确不完整失败。
  - OpenAI Responses 流式与非流式均要求显式合法 `status=completed`；缺失 status（除空对象 `{}` 沿用空响应不完整语义）、queued/in_progress/未知/矛盾状态均失败；`response.incomplete` 缺失 status 按 incomplete reason 归类。
  - LLM `Runtime.close()` / `release_session()` / `close_session()` / LRU 淘汰后旧句柄永久失效；Runtime 重启旧句柄仍不可用；显式 model 覆盖缓存会话后续请求模型。
- 残余风险：
  - 布隆过滤器为固定 64KB，极端情况下对全新 ID 有极低概率假阳性（保守拒绝复用，不影响内存有界，不重新信任旧 ID）。
  - 注入式 LLM transport 若主动吞掉取消并永不返回，`close()` 仅做有界等待（1s），会留下调用方任务由调用方处理；默认 httpx 与遵守取消的 transport/假 ACP Agent 均在关闭返回前清理完毕。
  - ACP 取消后保守标记会话不可复用（需新建会话）；LLM 首版仍为纯文本不执行工具；Codex ACP 拒绝权限即取消轮次；DSH ACP 会话级待上游修复。
- 本轮临时 venv、wheel 目录、npm 临时安装目录、临时测试工作目录与日志均在验收后清理；保留工作区源码、测试与文档改动供独立复审，未提交、推送或发布。

## 9. 第三轮记录摘要（保留）

- 第三轮已覆盖并继续回归通过：直接 `SessionManager` 跨账号身份隔离；ACP 每轮独立取消状态机与唯一终态；队列保真合并/溢出失败；LLM 三协议空响应/断流/工具/长度/拒绝失败不写历史；显式 sandbox/model/skills/MCP 能力校验；LLM 会话缓存/空闲回收/显式释放；ACP 路由生命周期与不安全集合有界；有效环境变量进入身份；ACP `session_close_policy`/严格假 Agent 关闭恢复边界；非正常 stop_reason；脱敏与认证方法发现。
- 第三轮统计基线：完整依赖环境 712 项（696 通过、16 跳过）；无扩展依赖 venv 712 项（565 通过、147 跳过）。第四轮扩展 31 项后基线更新为 743 项，旧用例全部保留并通过。
- 详细第三轮对照表与记录已由本节及 CHANGELOG 第三轮条目保留。

## 10. 第五轮修复与验收（2026-12-21）

- 工作区：`E:/Desktop/GitHub/agent-harness`，保留全部未提交/未跟踪改动；未修改外部项目、全局配置或正式账号，未提交/推送/发布。
- 修复前复现命令与结果：
  `PYTHONPATH=src D:/Py312/python.exe -B -W default -m unittest tests.test_round5_acp tests.test_round5_llm -v`
  → `Ran 20 tests ... FAILED (failures=34, errors=1)`（逐项确认后修复）。
- 修复后专项复验：`tests.test_round5_acp` 6 项、`tests.test_round5_llm` 14 项全部通过。
- 全量验证（Python 3.12.10，`-B -W default`，`unittest discover -s tests -t . -v`）：
  - 完整依赖环境（`D:/Py312`：acp 1.1.0、httpx 0.28.1、deepseek_harness 0.2.1rc2 等）：`Ran 763 tests`，`OK (skipped=16)`，通过 747/失败错误 0/资源告警与悬挂任务 0。
  - 无扩展依赖环境（临时 venv 仅安装基础 wheel；`PYTHONPATH=src`）：`Ran 763 tests`，`OK (skipped=184)`，通过 579/失败错误 0/资源告警 0。跳过均来自可选依赖（acp/httpx）或默认关闭的可选真实联调；无删除旧测试或放宽断言。
- `git diff --check`：通过。
- wheel 隔离验证：临时目录重建 `agent_harness-1.7.0-py3-none-any.whl`（60 entries，10 个 ACP `.py`、12 个 LLM `.py`、`backends/resources/dsh_stream_bridge.js` 2256 bytes，tests 不进入 wheel）；三组干净 venv（base / `acp,llm` / `codex,dsh`）`pip check` 全通过；从空工作目录、取消 `PYTHONPATH` 冒烟确认导入路径均为各 venv `Lib\site-packages\agent_harness\__init__.py`，版本 1.7.0，默认注册 `('codex','dsh')`、扩展注册 `('acp','codex','codex-acp','dsh','dsh-acp','llm')`，JS 资源存在；base/codex+dsh 缺扩展依赖时给出 `agent-harness[acp]`/`agent-harness[llm]` 安装提示；acp+llm 环境完成假 ACP `ask`（`echo:ok`）与注入 transport LLM `ask`/`stream`（`pong`，请求模型 `m1,m1`）。

### 10.1 逐项修复对照

| 编号 | 修复前复现 / 根因 | 修复文件与要点 | 回归测试 / 结果 |
|---|---|---|---|
| P1-1 ACP 旧句柄跨进程复活 | `async with rt.session(cwd=d) as a` 内 `await rt.close(); await rt.start()` 后旧 `a.ask("hi")` 仍向新连接发 prompt 并得到 `echo:hi`；根因：Session 只持有 runtime 引用与 `_native_id`，close 清缓存但不使旧对象失效，旧 `_prompt_stream`/清理路径共用新连接与 router。 | `backends/acp/runtime.py`：新增单调 `_generation`，`close()` 锁内先递增；`backends/acp/session.py`：会话绑定代际，`_is_stale/_check_handle` 在 `__aenter__`、`stream` 拿锁前后、`_prompt_stream` 入口/`router.ensure` 后/`drain` 后、`cancel`、`close_native` 复查；旧代 `__aexit__`/`_release_wrapper/_drop_router`/`_abort_turn/_send_cancel_once/_map_prompt_error` 不触碰新连接/队列/锁/不安全集合；`_prompt_stream` 抛旧句柄 RuntimeError 且不写远端 prompt。 | `AcpHandleGenerationRound5Tests`：`test_old_handle_invalid_across_close_restart_and_new_session_resumes`（ask/stream/stream_events/cancel/close_native 拒绝、严格假 Agent 新对象 `resumed=True`、延迟退出不影响新对象）、`test_old_queued_request_and_delayed_exit_do_not_touch_new_runtime`（排队请求/在途轮清理无 prompt/cancel 泄漏） |
| P1-2 ACP 重复进入破坏上下文 | 外层进入 `a` 后同 `thread_id` 再进入返回同一对象，退出内层导致外层 `ask` 报未进入；`FAKE_ACP_NO_RESUME=1` 时还把 `thread_id` 从 ID1 改写为 ID2；根因：`session()` 返回缓存对象无进入互斥、`__aenter__` 直接置 `_entered`/重走 `_enter`、`bind_session` 覆盖已占用 ID、`session()` 不校验 cwd。 | `backends/acp/session.py`：新增 `AcpSessionConflictError(RuntimeError, ValueError)`；`__aenter__` 在任何状态变更/RPC 前拒绝重复进入且保持外层可用；`_enter` 先 `bind_session` 校验冲突再更新本地状态；失败进入只清理自身 native/temp 记录；`backends/acp/runtime.py`：`session()` 同 ID 不同 cwd 拒绝；`bind_session` 发现活动重复 ID 抛冲突且不覆盖/不关闭原对象；`release_session` 仅清理对应对象缓存/锁。 | `AcpDuplicateEnterRound5Tests`：`test_duplicate_enter_rejected_without_mutating_outer_resumable`、`test_duplicate_enter_rejected_without_mutating_outer_no_resume`、`test_parallel_enter_exit_does_not_corrupt_session`、`test_duplicate_new_session_id_rejected_without_overwriting_active`（原对象缓存/可用性保持、无多余 new/close、重复 ID 无覆盖） |
| P1-3 LLM 建流阶段不受取消/截止时间约束 | 注入 `async def transport` 延时 0.4s / 等待 `asyncio.Event` 时，`stream_events(timeout=0.03)` 约 0.42s 后才超时；`chat.cancel()` 后 250ms 仍挂起，释放 Event 才取消；根因：`_open_stream` 直接 `await runtime.send_stream`，未与 deadline/`cancel_event` 竞速，建流阶段无取消信号。 | `backends/llm/session.py`：`_open_stream(req, cancel_event, limit, deadline)` 用 `asyncio.timeout(remaining)` + `_race(_invoke(), cancel_event)` 覆盖建流；`_turn_stream` 将同一绝对 deadline 传给建流与读取；`_call_nonstream` 读取也使用绝对 deadline；取消/超时映射到 `HarnessCancelledError`/`HarnessTimeoutError`，`finally` `aclose` 流资源；`backends/llm/runtime.py` `send_stream` 保持返回可取消迭代器。 | `LlmStreamOpenDeadlineRound5Tests`：`test_open_delay_uses_absolute_timeout_and_cancels_transport`（耗时 <0.25s、transport 协程被取消、单 TURN_FAILED、无历史污染）、`test_open_waiting_event_cancelled_by_chat_cancel_without_release`（不依赖 Event 释放、单 TURN_CANCELLED、锁/任务清理）、`test_open_waiting_event_times_out_and_closes_stream_resource`、`test_open_waiting_event_release_and_close_abort_cleanly`（release_session/runtime_close）、`test_outer_task_cancel_during_open_cancels_transport_and_cleans_up`、`test_normal_first_chunk_still_completes_with_single_terminal` |
| P1-4 LLM 排队请求被改投其他模型 | 第一条 `m1` 请求阻塞时第二条同句柄 `ask` 已排队，仅调用 `rt.session(thread_id=同ID, model="m2")` 后释放事件，实测请求模型为 `m1,m2`；根因：请求在拿到会话锁后才读取共享 `self._model`，且 `session()` 缓存命中直接改共享 `_model`。 | `backends/llm/session.py`：`ask`/`stream`/`stream_events` 调用时捕获 `model_snapshot`（`ask` 返回协程、`stream` 返回异步生成器均在调用时固定），`_config_with_model(model_snapshot)` 只用于该轮请求；`backends/llm/runtime.py` 缓存命中仍更新 `_model` 供后续新请求使用，历史/锁保持共享。 | `LlmModelSnapshotRound5Tests.test_queued_requests_bind_model_before_lock_for_all_entrypoints`（ask/stream/stream_events 三类入口排队请求均为 `m1,m1`；切换后新请求 `m2` 且历史含 first/queued/after-switch）；第四轮 `test_explicit_model_switch_on_cached_session_not_silently_old` 保留通过 |
| P2-5 LLM Runtime 启停竞态 | 用 `threading.Event` 卡住传递给 `asyncio.to_thread` 的 `httpx.AsyncClient` 构造后启动 `close`，释放后 `close` 已返回而 `start` 仍将 `_started=True` 并挂上新 client；并发 start 重复创建/取消启动泄漏孤儿 client；根因：start/close 无互斥与代际防护。 | `backends/llm/runtime.py`：新增 `_lifecycle_lock` 串行化 start/close；`start` 持锁构造共享 client，取消/失败时清理（取消时通过完成回调异步关闭线程稍后产出的孤儿 client），成功后仅赋值已构造 client；`close` 锁内递增 `_epoch`、关闭 client、失效会话并等待活动任务，`finally` 复位 `_closing`。 | `LlmLifecycleRaceRound5Tests`：`test_start_close_race_serialized_and_client_closed`（最终 `_started=False`、`_http_client=None`、创建 1 次关闭 1 次）、`test_double_start_creates_single_client_and_close_idempotent`、`test_cancelled_start_cleans_orphan_client_and_allows_restart`（取消后孤儿被关闭、可重启）、`test_failed_start_can_restart` |
| P2-6 三协议把错误类型当正文 | `parse_nonstream` 对 `content/text={"bad":1}` / 数字调用 `str()` 返回字典/数字字符串并成功；流式 delta 同样 `str()` 强转；根因：协议文本字段未做类型校验。 | `backends/llm/providers/common.py`：新增 `coerce_text` / `invalid_text_type_error`（只接受 `str`/`None`，Chat/分块允许合法文本块数组并逐块校验 `text` 为 `str`）；`openai_chat.py`/`openai_responses.py`/`anthropic.py` 流式 delta、内容块与非流式文本字段全部走 `coerce_text`，流式错误返回 `status="error"`（`llm_invalid_text_type`），非流式抛 `HarnessTurnFailedError`，不写历史。 | `LlmTextTypeValidationRound5Tests`：`test_nonstream_text_must_be_string_or_valid_parts`（三协议对象/数字/混合非法块失败；合法文本与合法多块拼接成功）、`test_stream_delta_text_type_validation`（三协议流式非法/合法/同帧 finish+非法不成功）、`test_bad_text_type_failure_not_recorded_in_history` |

### 10.2 兼容性与未验项

- 兼容性：默认注册表仍为 `('codex','dsh')`，扩展经 `create_extended_registry(acp=True, llm=True)` 显式启用；基础包零强制依赖，extras 版本钉住不变；原生 `AcpRuntime`/`LlmRuntime`/`AcpSession`/`LlmSession` 既有构造方式与公开方法保留；`ask/stream` 返回协程/异步生成器仍可直接 `await` / `async for`；第四轮全部用例（31 项）与旧 712 项测试未删除、未放宽断言并继续通过；ACP 可恢复远端会话退出策略、LLM 缓存/历史/锁语义保持。
- 行为收紧：ACP 旧本地句柄在 `close()` 后永久不可用（即使远端 ID 仍可被新对象恢复）；重复进入与同 ID 不同 cwd 明确抛 `AcpSessionConflictError`；重复活动 `new_session` ID 拒绝覆盖原对象；LLM 已发起/排队请求固定发起时模型，空闲切换模型影响后续新请求；LLM 建流阶段同受绝对超时与取消约束；同步线程 transport 内部阻塞无法被强制中断（调用方可及时返回，后台线程自行结束）；三协议非字符串文本字段明确 `llm_invalid_text_type` 失败且不入历史。
- 未验项（不假报通过）：
  1. **DSH ACP 会话级验证**：第五轮复验本机 `dsh.exe` 0.2.1-rc.2（临时 `DSH_HOME`、本地不可达网关 `127.0.0.1:9`、虚构 key）：`RealDshAcpHandshakeTests` 通过（`load_session=False`、`resume_session=True`、`list_sessions=True`、`close_session=True`、`mcp_transports=('http',)`），`new_session` 在绝对 cwd 下仍失败于上游 `koffi.node` 缺失（`ACP session persistence flush failed ... E:\snapshot\node\node_modules\@koromix\koffi-win32-x64\win32_x64\koffi.node`，错误已脱敏）；历史 0.2.2rc2/0.3.0rc2 同样阻塞。PLAN 该项保持未勾选。
  2. **原生 `codex` / `dsh` BackendContract**：本机 `openai_codex` 模块与发行包仍未安装（`importlib.util.find_spec` 为 None），DSH 无可用模型凭据，未执行；PLAN 该项保持未勾选。
  3. **真实付费模型调用/计费**：未使用真实付费凭据，全部使用本地 Mock 网关/注入 transport；Codex ACP 真实可选测试沿用第四轮已通过记录，本轮未重新安装临时 npm 适配器（条件未变）。
  4. **非 Windows DSH 交叉验证**：当前环境 WSL 不可用，未验证 Linux 运行时。
- 本轮创建的临时 wheel/venv/DSH_HOME/测试工作目录与日志在验收后清理；仅保留工作区源码、测试（含新增 `tests/test_round5_acp.py`、`tests/test_round5_llm.py`）与文档改动。

## 11. 第六轮修复与验收（2026-12-21）

- 工作区：`E:/Desktop/GitHub/agent-harness`，保留前五轮未提交/未跟踪文件；未修改外部项目、全局配置或正式账号，未提交/推送/发布。
- 修复前复现命令与结果：
  `PYTHONPATH=src D:/Py312/python.exe -B -W default -m unittest tests.test_round6_acp tests.test_round6_llm -v`
  → `Ran 14 tests ... FAILED (failures=12, errors=1)`；同代取消与既有兼容用例按预期通过。
- 修复后专项复验：`tests.test_round6_acp` 8 项、`tests.test_round6_llm` 6 项全部通过；第五轮 20 项、第四轮 31 项与既有 ACP/LLM 稳定性用例全部保留通过。
- 全量验证（Python 3.12.10，`-B -W default`，`unittest discover -s tests -t . -v`）：
  - 完整依赖环境（`D:/Py312`：acp 1.1.0、httpx 0.28.1、deepseek_harness 0.2.1rc2 等）：`Ran 777 tests`，`OK (skipped=16)`，通过 761/失败错误 0/资源告警与悬挂任务 0。
  - 无扩展依赖环境（临时 venv 仅基础 wheel；`PYTHONPATH=src`）：`Ran 777 tests`，`OK (skipped=192)`，通过 585/失败错误 0/资源告警 0。跳过均来自可选依赖（acp/httpx）或默认关闭的可选真实联调；无删除旧测试或放宽断言。
- `git diff --check`：通过。
- wheel 隔离验证：临时目录重建 `agent_harness-1.7.0-py3-none-any.whl`（60 entries，10 个 ACP `.py`、12 个 LLM `.py`、`backends/resources/dsh_stream_bridge.js` 2256 bytes，tests 不进入 wheel）；三组干净 venv（base / `acp,llm` / `codex,dsh`）`pip check` 全通过；从空工作目录、取消 `PYTHONPATH` 冒烟确认导入路径均为各 venv `Lib\site-packages\agent_harness\__init__.py`，版本 `1.7.0`，默认注册 `('codex','dsh')`、扩展六后端注册 `('acp','codex','codex-acp','dsh','dsh-acp','llm')`，JS 资源 2256 bytes；base/codex+dsh 缺扩展依赖给出 `agent-harness[acp]`/`agent-harness[llm]` 提示；acp+llm 完成假 ACP `ask`（`echo:ok`）与注入 transport LLM `ask`/`stream`（`pong`）。

### 11.1 逐项修复对照

| 编号 | 修复前复现 / 根因 | 修复文件与要点 | 回归测试 / 结果 |
|---|---|---|---|
| P1-1 同 Runtime 旧退出对象干扰新持有者 | 退出 `a` 后以同 `sid` 进入 `b` 并 `ensure(sid)` 得队列 `q`；`async with a` 仍成功（第二次 load），退出 `a` 后 `ensure` 返回不同队列；`a.close_native()` 关闭 `b` 正在使用的 `sid`；直接 `a.cancel/close_native` 也发给 `b`。根因：退出/异常清理无条件 `release_session + _drop_router`，无按原生 ID 活动引用，旧对象方法仅查 Runtime 代际不查持有关系。 | `backends/acp/runtime.py`：`_active_contexts` / `_active_turns` 按原生 ID 记录引用，提供注册/注销/空闲/其他持有者/缓存归属查询；`_evict_if_needed` 保护活动 ID；`release_session` 仅在无活动引用时清缓存/锁。`backends/acp/session.py`：`__aenter__` 登记上下文引用（重绑时迁移），`_stream_impl` 登记/注销在途轮次；`__aexit__`/异常失败清理仅在最后一个引用且缓存非他人时清理；`cancel`/`close_native` 拒绝已退出或已转交对象（无 RPC），`close_native` 无其他持有者时保留显式关闭契约；`_detach` 幂等避免重复关闭。 | `AcpWrapperOwnershipRound6Tests`：`test_old_exited_wrapper_cannot_drop_queue_or_close_transferred_session`（旧对象直接/重入后退出/再退出 cancel+close_native 拒绝、队列 q 与锁保持、b 正常 ask、最后释放后队列才更换）、`test_failed_reenter_cleanup_does_not_delete_other_holder_resources`；第三轮 `test_two_wrappers_same_native_serialize_and_share_unsafe` 等 122 项回归通过 |
| P1-2 ACP 取消收尾跨重启污染新连接 | `slow` 流读取首段后暂停 `_send_cancel_once`，`await rt.close(); await rt.start()`，新连接 `ensure(sid)+push` 哨兵且 `is_unsafe=False`；放开旧取消后等待 `aclose`，新连接 `is_unsafe` 变 True 且哨兵被 drain。根因：`_abort_turn` 只缓存开头 `stale`，`_send_cancel_once._do` 延迟取 `runtime.conn` 并在返回后写状态，跨 await 未动态复查代际。 | `backends/acp/session.py`：`_send_cancel_once` 在入口、`_do` 取连接前、cancel 返回后及外层 await 后复查 `_is_stale()`；`_do` 先检查再绑定当前 `conn`，陈旧时不写 `_turn_cancel_ok`、不记录异常；`_abort_turn` 每次 await 后重算代际，旧代 skip `mark_unsafe` 与 `router.drain`；`_unsafe_to_reuse` setter 代际守卫；同代取消仍标记隔离并清理。 | `AcpCancelRestartRound6Tests`：`test_old_cancel_cleanup_across_restart_preserves_new_sentinel`（新连接哨兵保留、`is_unsafe` 保持 False、新会话 `echo:ok` 可用、旧 `aclose` 正常结束）、`test_same_generation_cancel_still_marks_unsafe`；既有同代取消隔离矩阵通过 |
| P1-3 ACP/LLM 等锁请求在最外层上下文退出后仍执行 | ACP 在上下文内打开 `stream_events("partial")` 读首事件并排队 `ask("queued")`，退出后继续消费出现第二次 prompt；LLM 读首段后排队 `ask`，退出并 `aclose()` 后后台仍返回 `pong`（transport 调用 2）。根因：请求仅开始/拿锁时检查 `_entered`/stale，未绑定上下文进入代次，等锁未监听退出事件，重进后旧等待者复用新上下文。 | `backends/acp/session.py`：`_context_token`/`_entry_abort`，`ask`/`stream`/`stream_events` 调用时捕获令牌（`stream` 改调用即捕获返回异步生成器）；`_acquire_session_lock` 与锁/退出事件竞争，最外层退出立即撤销等待者；拿锁后复查令牌/句柄/安全状态；在途旧轮次保留缓冲事件与终态并延迟清理。`backends/llm/session.py`：`_context_token`/`_context_abort`，`ask`/`stream`/`stream_events` 捕获令牌；`_acquire_turn` 同时等待锁、`_life_abort` 与上下文退出事件，拿锁后复查可用性与令牌；`__aexit__` 仅 `_enter_count==0` 置位退出事件/取消；嵌套内层退出不干扰外层；已完成轮次历史保留且重进不产生新 RPC。 | `AcpContextExitRound6Tests.test_queued_waiters_invalidated_on_context_exit_and_reentry`（ask/stream/stream_events 三个等待者撤销、旧流仍交付终态、重进后新请求 `newturn` 正常、prompt 仅 `partial/newturn`）；`LlmContextExitRound6Tests`：`test_queued_requests_aborted_on_outer_exit_and_reenter_isolated`（三类等待者撤销、calls==1、重进后历史干净）、`test_nested_exit_does_not_invalidate_outer_waiters`、`test_completed_turn_not_replayed_after_reenter` |
| P2-4 ACP Runtime 关闭跳过应执行的远端清理 | strict 假 Agent 进入 `a` 后 `rt.mark_unsafe(sid)` 再 `await rt.close()`，日志只有 `new` 没有 `close`。根因：`close()` 先递增 `_generation`，随后调用旧对象 `_detach/_release_wrapper` 被 `_is_stale` 立即跳过。 | `backends/acp/runtime.py`：`close()` 递增代际后用原连接（`_spawned` 仍有效）按原生 ID 分组汇总 `_sessions`/活动集合会话，按策略（不安全、`session_close_policy="close"`、无恢复能力→`close_session`；安全可恢复 auto/keep→保留）调用有界 `close_session` 去重清理；失败捕获不阻断；不放开旧句柄 stale 保护。 | `AcpRuntimeCloseCleanupRound6Tests`：`test_close_performs_remote_cleanup_for_required_policies`（不安全/显式 close/无恢复三类日志含 `close sid`）、`test_close_preserves_safe_resumable_and_restart_can_load`（auto 可恢复无 close 且新 Runtime 严格 load 恢复）、`test_close_remote_failure_is_bounded_and_idempotent`（远端 close 抛错仍 5s 内关停、进程清理、重复 close 不重复 RPC） |
| P2-5 LLM 提前关闭流先放锁后清理 | 注入 async generator transport，消费首个 TEXT_DELTA 后 `await gen.aclose()`：返回时 `finally` 未置位、`_turn_lock` 已释放，下一请求可抢先打开；根因：`_stream_impl` 用 `async for` 持有内部生成器，`finally` 仅清 `_active_cancel`，内部流清理依赖异步生成器延迟终结/GC。 | `backends/llm/session.py`：新增 `_close_asyncgen_bounded`（默认 1.0s 有界；取消恶意清理不再无限等待；清理异常/延迟任务结果被消费且不覆盖原错误）；`_stream_impl` 显式持有 `_turn_stream` 并在 `finally` 中先有界关闭再退出 `_turn` 释放锁；`_turn_stream` 统一在 finally 中只关闭一次 `it/lines`（同一对象不重复），取消/异常/正常/提前关闭路径均如此。 | `LlmEarlyCloseRound6Tests`：`test_early_aclose_closes_stream_before_next_request_opens`（`aclose` 返回时 `closed=True`，下一请求打开前已清理）、`test_stream_closed_once_for_normal_error_early_cancel_paths`（normal/error/early/cancel 四路径 custom iterator `closes==1` 且原错误保留）、`test_blocked_stream_cleanup_is_bounded_and_releases_lock`（吞取消持续阻塞清理约 1s 返回上界、锁释放、下一请求可执行） |

### 11.2 兼容性、行为语义与未验项

- 兼容性：默认注册表仍为 `('codex','dsh')`，扩展六后端 `('acp','codex','codex-acp','dsh','dsh-acp','llm')` 需显式启用；基础包零强制依赖、extras 版本不变；第五轮 20 项、第四轮 31 项、第三轮与前序全部测试保留并通过；`AcpSession` 双包装对象合法重入、串行与共享不安全状态契约保持；`close_native()` 无其他持有者时仍可显式关闭。
- 行为收紧/明确：
  - 已退出或已转交的 ACP 对象 `cancel()` / `close_native()` 明确抛 `RuntimeError` 且不发 RPC；活动引用（上下文 + 在途轮次）全部释放时才清理共享队列/锁/缓存。
  - ACP 最外层上下文退出立即撤销尚未拿锁的旧等待请求（`HarnessCancelledError`）；已发出的旧轮次继续交付其已产生/后续缓冲事件与终态，不视为新 RPC；退出后立即重进产生新令牌，旧等待者不能借用。
  - ACP `Runtime.close()` 直接由 Runtime 执行必要远端 `close_session`（有界/幂等/去重，失败不阻断），安全可恢复会话仍保留。
  - LLM 最外层退出使旧等待者立即以 `HarnessCancelledError` 撤销；嵌套内层退出不影响外层；已完成轮次结果/历史保留，不因重进重发；提前关闭流在释放锁前完成清理，清理等待上限默认 1.0s，恶意阻塞清理被取消且不无限等待。
- 未验项（不假报通过）：
  1. **DSH ACP 会话级**：第六轮再次运行 `RealDshAcpHandshakeTests`（本机 `dsh.exe 0.2.1-rc.2`）握手/协商通过（`load_session=False`、`resume_session=True`、`list_sessions=True`、`close_session=True`、`mcp_transports=('http',)`）；临时 `DSH_HOME`、绝对 cwd、本地不可达网关 `127.0.0.1:9` 与虚构 key 测试 `new_session` 仍失败于上游 `E:\snapshot\node\node_modules\@koromix\koffi-win32-x64\win32_x64\koffi.node` 缺失（错误已脱敏）；历史 0.2.2rc2/0.3.0rc2 同样阻塞；`PLAN.md` 保持未勾选。
  2. **原生 `codex` / `dsh` BackendContract**：本机 `openai_codex` 仍未安装（`find_spec` 为 None）、DSH 无可用模型凭据，未执行；未用付费服务、未用假服务替代真实验证；`PLAN.md` 保持未勾选。
  3. **真实付费模型调用/计费**：未使用真实付费凭据，全部为本地 Mock 网关/注入 transport；真实 Codex ACP 可选测试沿用第四轮通过记录，本轮未重装临时 npm 适配器。
  4. **非 Windows DSH**：当前环境 WSL 不可用，未做 Linux 交叉验证。
- 本轮临时 wheel/venv/DSH_HOME/测试工作目录/日志与 `__pycache__` 在验收后清理；新增交付测试为 `tests/test_round6_acp.py`、`tests/test_round6_llm.py`，未见遗漏。

## 12. 第七轮修复与验收（2026-12-21）

- 工作区：`E:/Desktop/GitHub/agent-harness`，保留前六轮未提交/未跟踪文件；未修改外部项目、全局配置或正式账号，未提交/推送/发布。
- 基线复核：修复前完整依赖环境 `Ran 777 tests` `OK (skipped=16)`；`git diff --check` 通过。
- 新增回归：`tests/test_round7_acp.py`（16 项）与 `tests/test_round7_llm.py`（5 项），共 21 项。
- 修复前复现命令与结果：
  `PYTHONPATH=src D:/Py312/python.exe -B -W default -m unittest tests.test_round7_acp tests.test_round7_llm -v`
  → `Ran 21 tests ... FAILED (failures=14, errors=5)`；P1-3 两项按现状通过（见下）

### 12.1 逐项修复对照

| 编号 | 修复前复现 / 根因 | 修改文件与要点 | 回归测试 / 结果 |
|---|---|---|---|
| P1-1 ACP 关停期间仍接受请求且句柄跨重启生效 | 进入 `a` 后 `mark_unsafe(sid)`，用两个 Event 包装 `rt.close_session` 暂停在关停清理中；此时 `async with rt.session(cwd=d) as late` 仍成功且 `late.ask("unexpected")` 返回 `echo:unexpected`，日志出现第二个 `new` 与 `prompt`；先获取未进入的 `late` 在 close/start 后仍可 `ask`；无包装时 `create_task(close)` 后让出一次调度也能复现。根因：`close()` 只在结束时 `_started=False`，清理期间 `session()` 仍放行；代际在 `close()` 开头递增，关停窗口创建的新对象捕获的就是该新代际，重启后仍被视为有效；`close()` 被取消直接中断清理留下半状态。 | `backends/acp/runtime.py`：新增 `_closing` 闸门与 `_closing_count`，`close()` 入口同步置闸门+递增 `_generation`；清理移入独立任务 `_close_serialized/_close_locked`，调用方取消被捕获并继续等待清理完成后仍抛 `CancelledError`；`session()` 与 `new_session/load_session/resume_session/list_sessions` 在关停期间拒绝；并发 close/start 由生命周期锁串行，清理仍使用关停中的原连接执行去重远端 `close_session`。`backends/acp/session.py`：`_check_handle` 拒绝关停中操作，`__aenter__`/`_enter` 在 RPC 前后复查代际与关停状态。 | `AcpClosingGateRound7Tests`：`test_closing_rejects_new_session_and_stale_handle_after_restart`（关停窗口 `session()`/进入/原句柄 ask 均拒绝、无 `during-close` prompt、原连接 close RPC 仅一次、重启后 pre/active 均失效、新会话 `echo:fresh`）、`test_close_without_wrapper_gate_rejects_session_after_one_yield`、`test_cancelled_close_finishes_teardown_and_allows_restart`（取消后在清理完成前保持 pending，释放后抛 `CancelledError`，`_started/_spawned/_closing` 状态正确且可重启）、`test_concurrent_close_and_start_serialized`（start 等待关停完成、初始化 2 次、旧句柄仍失效）、`test_repeated_concurrent_close_sends_remote_close_once`（并发/重复 close 仅 1 次远端关闭） |
| P1-2 ACP 切换原生 ID 继承旧状态与迁移旧锁 | `FAKE_ACP_NO_RESUME=1` 下同一 `a = rt.session(cwd=d)` 顺序两次 `async with a`：第二次获得 ID2 后 `a._native_closed` 仍为 True，`ask` 报“原生会话已关闭”，日志只 close ID1 无 ID2 close。另一复现：上下文内 `it = a.stream_events("partial")` 读首事件后退出（旧轮次仍持锁），再进入 `a` 获得 ID2，`rt.session_lock(sid2) is lock1` 为 True；`a.ask("hi", timeout=.1)` 被外层 0.6s 超时打断，消费完旧 `it` 后才成功，日志仅有 ID2 close。根因：新建 ID 只改 `_native_id/thread_id` 未重置旧 ID 的 closed/unsafe 本地状态；`bind_session` 无条件把旧键锁迁移到新 ID，即使旧锁仍被旧轮次持有；切换前未检查旧轮次仍在途。 | `backends/acp/session.py`：新增 `_adopt_native_id` 在采用新原生 ID 时重置该对象的 `_native_closed/_unsafe_local`（不触碰 Runtime 按旧 ID 保存的隔离标记）；新增 `_permanently_closed`，显式 `close_native()` 后对象永久退役，`__aenter__` 在任何 RPC 前拒绝；`_guard_native_switch` 在真实原生 ID 切换前检查 `session_has_active_work`（在途轮次或持有锁），冲突抛 `AcpSessionConflictError` 且不发出 `new_session` RPC；`_enter` 检查 `is_session_closing` 并先 bind 后 adopt。`backends/acp/runtime.py`：`bind_session` 仅“临时键→真实 ID”迁移锁，真实 ID 切换在旧锁空闲且无在途轮次时才清理旧键残留，绝不迁移仍被持有的锁；新增 `session_has_active_work`、`is_session_closing`。 | `AcpNativeIdSwitchRound7Tests`：`test_sequential_reenter_without_resume_resets_state`（ID2 可用、`close=[ID1,ID2]`、prompts `one/two`）、`test_switch_with_active_turn_rejected_and_lock_not_migrated`（旧轮次持锁时重入冲突且 `new` 计数不增、消费旧流后按 ID1 关闭并清理、重入得 ID2、`lock2 is not lock1`、prompts `partial/hi`、无 cancel）、`test_old_turn_abort_marks_old_id_only_and_new_id_usable`（旧 `slow` 流中断只取消/隔离/关闭 ID1，新 ID2 可用且旧 ID 隔离标记仍在、不污染新会话）、`test_permanently_closed_wrapper_rejected_before_new_rpc`、`test_recoverable_same_id_reentry_still_delivers_buffered_events`（第六轮同 ID 缓冲事件契约保留） |
| P1-3 ACP/LLM 等锁请求在最外层上下文退出后仍执行 | 复核当前 777 基线：ACP 在上下文内打开 `stream_events("partial")` 读首事件并排队 `ask/stream/stream_events`、退出后消费旧流；LLM 读首段后排队三类请求、退出并关闭流。上述场景在第六轮上下文令牌/退出事件修复后已通过，**未能在当前基线复现报告中的第二次 prompt / transport 调用 2**；本轮补充独立回归固化并复核所有入口（`ask`/`stream`/`stream_events`、退出后立即重进、已收远端结果的缓冲事件/终态交付且不重发 RPC），未改源码、未放宽旧断言。 | 既有实现复核：`backends/acp/session.py` `ask/stream/stream_events` 调用时捕获 `_entry_snapshot`，`_acquire_session_lock` 与退出事件竞争并在拿锁后复查 `_entry_valid`；`backends/llm/session.py` `ask/stream/stream_events` 捕获 `_context_snapshot`，`_acquire_turn` 同时等待锁/`_life_abort`/上下文退出事件并在拿锁后复查 `_context_valid`，`__aexit__` 仅最外层置位撤销。已收到远端结果的旧流继续交付缓冲事件/终态，不当作新 RPC；退出后立即重进产生新令牌，旧等待者拒绝。 | `AcpOuterExitQueuedRound7Tests`：`test_queued_requests_do_not_run_after_outer_context_exit`（ask/stream/stream_events 三类等待者均撤销、旧流仍交付 `echo:partial`、prompt 仅 `partial`）、`test_immediate_reenter_cannot_let_old_waiters_use_new_context`（重进后旧等待者不借用、新请求 `fresh` 正常、prompt 仅 `partial/fresh`）；`LlmOuterExitQueuedRound7Tests`：`test_queued_requests_do_not_run_after_outer_context_exit`（三类等待者撤销、transport 仅 1 次）、`test_immediate_reenter_isolated_from_old_waiters_and_completed_turn`（重进后旧等待者拒绝、transport 仅 1→2 次、历史不含 queued-old）。注：这两组测试修复前后均通过，作为防回归保护保留；第六轮对应测试继续通过。 |
| P2-3 ACP 最后持有者退出清理依赖顺序与共享关闭 | 默认可恢复假 Agent：`a` 建会话正常退出后以 `sid` 得 `b`，进入 `b`、重进 `a`、`a.ask("test")`、`mark_unsafe(sid)`；先退出 `b` 最后退出 `a`，实测 `session_is_idle(sid)` 为 True 但 `_sessions`/`_session_locks` 残留且日志无该 `sid` close（安全会话同样残留缓存/锁）；根因 `_finish_exit/_maybe_finish_deferred_exit/_release_wrapper` 因 `_runtime_cache_owned_by_other` 直接跳过，最后退出者不是缓存所有者时不清理；延迟轮次同理。另实测 `a`、`b` 同时活动时 `a.close_native()` 发出远端 close 而 `b._native_closed` 仍 False，随后 `b.ask` 仍向已关闭 ID 发 prompt。 | `backends/acp/session.py`：`_finish_exit` 按原生 ID 与活动引用核定最终清理，删除“缓存属于其他（已退出）对象则跳过”的守卫；在无 `await` 的临界区先 `release_session(..., final=True)` 同步释放空闲缓存/锁，再用 `begin/end_session_close` 标记正在关闭的 ID，随后按策略执行远端 close 或仅释放队列；`_release_wrapper/_detach/close_native` 统一走 `_closing_sids` 守卫与幂等关闭；`_unsafe_for(sid)` 按目标 ID 判定安全状态；`close_native()` 先检查 `_runtime_has_other_active`（其他上下文/在途轮次）存在则抛 `RuntimeError` 不发出远端 close，再设永久关闭标记。`backends/acp/runtime.py`：`release_session(..., final=False)` 在无活动持有者且缓存非活动时，最终清理允许清理指向其他已退出包装的残留缓存，但不会删除已被新活动对象接管或将锁重置；新增 `begin/end_session_close`、`is_session_closing`。`_enter` 对关闭中的 ID 抛冲突；`bind_session` 不复活旧缓存。 | `AcpFinalHolderCleanupRound7Tests`：`test_last_holder_cleanup_both_exit_orders`（safe True/False × `b_then_a`/`a_then_b` 四组合：最后退出后 `session_is_idle`、`_sessions`/`_session_locks` 清空；安全会话无 close，不安全会话该 `sid` close 恰一次）、`test_deferred_turn_end_triggers_last_holder_cleanup`（两包装退出时轮次未结束，旧流完成后才清理并只在 unsafe 时 close 一次）、`test_final_cleanup_does_not_delete_new_takeover_wrapper`（远端 close 暂停期间新对象进入被冲突拒绝、另取新包装缓存后旧清理完成不误删、新对象随后 `echo:fresh`）、`test_shared_close_native_rejected_while_other_active`（双活动上下文时 `close_native` 拒绝且无 close RPC，两者仍可 `still-a`/`still-b`；最后无活动持有者时可显式关闭一次）；第三轮 `test_two_wrappers_same_native_serialize_and_share_unsafe` 保留通过 |
| P2-4 自定义 LLM 非流式迭代器清理无界 | 注入 `async def transport(req, **kw)` 返回自定义异步迭代器（`__anext__` 等待永不置位 Event；`aclose` 先置 `entered` 再等 `gate`，能正常响应取消）。`a.ask("q", timeout=.05)` 在 `entered` 后等待 1.3s 仍 pending 且 `_turn_lock` 锁定，直到放行 `gate` 才抛 `HarnessTimeoutError`。根因：`runtime._consume_async` 与 `session._call_nonstream` 的 `finally` 直接 `await aclose()`，无超时/有界机制，超时/取消会卡在清理阶段占着会话锁。 | `backends/llm/runtime.py`：`_consume_async` 复用 `session._close_asyncgen_bounded`（默认 1.0s 宽限，超时取消清理任务并消费异常，不覆盖原错误，不无限等待）；`backends/llm/session.py`：`_call_nonstream` 的 async-iterable 备用消费路径同样使用 `_close_asyncgen_bounded`，与流式路径统一实现、无循环导入；正常结束/超时/主动取消/release/runtime close/外层任务取消均只关闭一次迭代器、释放会话锁、失败不写历史。 | `LlmNonstreamBoundedCleanupRound7Tests`：`test_timeout_cleanup_is_bounded_and_releases_lock`（`entered` 后清理阻塞仍 <2.5s 以 `HarnessTimeoutError` 结束、锁释放、closes==1、下一轮正常且历史不含 q）、`test_cancel_and_release_close_bounded_without_overwriting_error`（`cancel`/`release_session`/`runtime.close` 三模式均 <2.5s、closes==1、错误类型保留）、`test_normal_completion_and_outer_task_cancel_close_once`（正常结束拼接文本+closes==1；外层任务取消保留 `CancelledError`、closes==1、锁释放） |

### 12.2 验证统计与兼容性

- 第七轮专项：修复前 `Ran 21 tests ... FAILED (failures=14, errors=5)`；修复后 `tests.test_round7_acp` 16 项 + `tests.test_round7_llm` 5 项全部通过；连续重复 3 轮（每轮 21 项）均通过。
- 完整依赖环境（`D:/Py312`，Python 3.12.10，`-B -W default`，`unittest discover -s tests -t . -v`）：`Ran 798 tests` `OK (skipped=16)`，**782 通过 / 16 跳过 / 0 失败错误**。
- 无扩展依赖环境（临时干净 venv 仅安装基础 wheel，`PYTHONPATH=src`）：`Ran 798 tests` `OK (skipped=208)`，**590 通过 / 208 跳过 / 0 失败错误**；跳过均来自可选 `acp`/`httpx` 缺失或默认关闭的可选真实联调测试。
- 日志扫描：两套全量日志与重复运行日志无 `ResourceWarning`、`Task was destroyed`、`Task exception was never retrieved`、`Exception ignored`、`unclosed`、`pending task`；清理检查无残留 Python 假 ACP 子进程。
- 回归：第四～六轮（73 项相关集合）与原有 777 项全部保留并通过；未删除/跳过/放宽旧测试。第五轮 20 项、第六轮 14 项继续通过。
- `git diff --check`：通过。
- wheel：临时目录重建 `agent_harness-1.7.0-py3-none-any.whl`（60 entries，ACP Python 模块 10、LLM Python 模块 12、`agent_harness/backends/resources/dsh_stream_bridge.js` 2256 bytes，tests 不进入 wheel）；`base`、`acp+llm`、`codex+dsh` 三组隔离 venv `pip check` 全部无损坏依赖；从空工作目录取消 `PYTHONPATH` 冒烟确认实际导入均为各 venv `Lib\site-packages\agent_harness\__init__.py`，版本 `1.7.0`，默认注册 `('codex','dsh')`、扩展六后端 `('acp','codex','codex-acp','dsh','dsh-acp','llm')`，基础/codex+dsh 环境缺依赖给出 `agent-harness[acp]`/`agent-harness[llm]` 提示，`acp+llm` 环境 ACP `ask` 返回 `echo:ok` 且 LLM `ask/stream` 返回 `pong`。
- 兼容性：默认 SDK 注册表仍为 `codex`/`dsh`，扩展后端需显式 `create_extended_registry(acp=True, llm=True)` 启用；基础包零强制依赖、extras 钉版不变；`AcpRuntime`/`LlmRuntime`/`AcpSession`/`LlmSession` 公开入口与既有合法行为保持。
- 行为收紧/明确：
  - ACP 关停窗口 `session()`/新建/恢复/列表接口均拒绝；关停清理抵抗调用方取消但在完成后仍通知取消；旧句柄跨重启永久失效；关停清理仍由 Runtime 用原连接执行且每次会话只发送一次远端 close。
  - ACP 显式 `close_native()` 后对象永久退役；共享会话有其他活动持有者时显式关闭被拒绝；最终清理按原生 ID/持有者核定，不依赖退出顺序、延迟轮次或旧缓存归属，且不误删清理期间新接管对象。
  - ACP 原生 ID 切换前遇到旧在途轮次/持锁冲突在 RPC 前拒绝；切换后新 ID 本地状态重置但旧 ID Runtime 隔离标记保留；不迁移被旧轮次持有的锁。
  - LLM 非流式异步迭代器清理与流式共用 1.0s 有界宽限；若外部迭代器吞掉取消并永久阻塞 `aclose()`，宽限到期后取消清理任务并释放会话锁，但该外部协程自身可能未终止（已写入 README 限制）。
- 未验项（不假报通过，第七轮复核实测条件）：
  1. **DSH ACP 会话级**：`D:/Py312` 中 `deepseek-harness-sdk/runtime-bin` 为 `0.2.1rc2`；本轮复跑 `RealDshAcpHandshakeTests` 通过（本机 `dsh.exe 0.2.1-rc.2` 握手/协商：`load=False`、`resume=True`、`list=True`、`close=True`、`mcp=('http',)`）；随后用临时 `DSH_HOME`、独立 cwd、本地不可达网关 `http://127.0.0.1:9/v1` 与虚构 key `sk-local-dummy` 调用 `new_session` 仍失败于上游运行时缺少打包 `koffi.node`：`ACP new_session 失败: RequestError: Internal error（ACP session teardown failed: ACP session persistence flush failed: The specified module could not be found. \\?\E:\snapshot\node\node_modules\@koromix\koffi-win32-x64\win32_x64\koffi.node; ...）`（已脱敏，不含虚构 key；无付费调用）；`PLAN.md` 保持未勾选。
  2. **原生 `codex` / `dsh` BackendContract**：`D:/Py312` 中 `openai_codex` 仍未安装（`find_spec` 为 None）、无可用模型凭据，未执行；隔离安装矩阵的 `codex,dsh` venv 成功安装 `openai-codex==0.179.0` 与 `deepseek-harness-sdk/runtime-bin==0.3.0rc2` 并通过 `pip check`（仅证明 extras 安装边界，不代表原生契约/真实模型通过）；未使用付费服务或假服务替代真实验证；`PLAN.md` 保持未勾选。
  3. **真实付费模型调用/计费**：未使用付费凭据，全部为本地 Mock/注入 transport；真实 Codex ACP 可选测试沿用第四轮记录（本轮未重装临时 npm 适配器，条件未变）。
  4. **非 Windows DSH**：当前环境 WSL 不可用，未做 Linux 交叉验证。
- 本轮创建的临时 wheel、venv、DSH_HOME/cwd、测试工作目录、日志与 `__pycache__` 在验收后清理；新增交付文件 `tests/test_round7_acp.py`、`tests/test_round7_llm.py` 已确认纳入工作区交付清单，未提交/推送/发布，未修改 OpenWiki 生成页。

## 13. 第八轮修复与验收（2026-12-21）

- 工作区：`E:/Desktop/GitHub/agent-harness`，保留前七轮未提交/未跟踪文件；未修改外部项目、全局配置或正式账号，未提交/推送/发布。
- 基线复核：修复前完整依赖环境 `Ran 798 tests` `OK (skipped=16)`；`git diff --check` 通过。
- 新增回归：`tests/test_round8_acp.py`（12 项）与 `tests/test_round8_llm.py`（5 项），共 17 项。
- 修复前复现命令与结果：
  `PYTHONPATH=src D:/Py312/python.exe -B -W default -m unittest tests.test_round8_acp tests.test_round8_llm -v`
  → `Ran 17 tests ... FAILED (failures=18, errors=1)`；简单单次调度 start 用例与同对象单次关闭回归按现状通过。

### 13.1 逐项修复对照

| 编号 | 修复前复现 / 根因 | 修改文件与要点 | 回归测试 / 结果 |
|---|---|---|---|
| P1-1 ACP 旧连接迟到 RPC 仍改当前连接状态 | 真实假 Agent 传输包装旧 `conn.new_session`（先 await 原方法取结果再 gate 暂停）：后台 `a.__aenter__` 暂停；`mark_unsafe("another")` 后 `close()/start()`，`is_unsafe(旧sid)` 为 True；放行 gate，旧 `__aenter__` 虽抛句柄失效，但 `is_unsafe(sid)` 变 False（旧响应经 `_record_safe_session` 写入新代）。`load_session` / `resume_session` 成功同样洗掉隔离状态；错误/超时路径返回旧错误而非失效语义。另包装旧 `conn.close_session` 后台 `close_native()` 暂停，重启后 `ensure(sid)` 得新队列 `q`、push 哨兵并 `begin_session_close(sid)`；放行旧响应后 `q` 身份改变、哨兵被清空、`is_session_closing(sid)` 变 False（旧 `close_session` 的 `router.drop` 与旧 finally 无令牌 `end_session_close` 越代）。根因：RPC 未绑定发起时连接/代际，跨 await 后直接写 `_safe_epochs`/丢弃 router/清除全局关闭集合；关闭标记只是无归属字符串集合。 | `backends/acp/client.py`：`UpdateRouter.drop` 增加可选 `guard`，在 router 锁内复核归属后才清理队列/关闭标记。`backends/acp/runtime.py`：新增 `connection_token()`（Runtime 代际 + 物理 spawned 身份）、`is_current_connection()`、`_drop_session_queue_token()`（router.drop 带 guard）；`new_session` / `load_session` / `resume_session` / `list_sessions` 捕获 token 与 conn，在成功/错误/超时返回后统一复核，过期则抛 `RuntimeError` 句柄失效且不写任何隔离/安全/缓存状态；`_run_remote_close` 发包仅要求同一物理连接，`router.drop` 绑定 token；`begin_session_close` 返回唯一归属令牌，`end_session_close` 仅当令牌匹配时清除；`_closing_sids` 改为 `dict[sid, token]`。`backends/acp/session.py`：`_finish_exit`/`_detach`/`close_native` 捕获并传递关闭令牌，`_drop_router` 使用 runtime 代际守卫；保留 Runtime.close 使用原连接执行必要清理的合法路径。 | `AcpLateRpcOwnershipRound8Tests`：`test_late_new_session_response_cannot_mark_old_id_safe`（旧响应后旧 sid 仍隔离、旧 `__aenter__` 抛错、新会话 `echo:ok`）、`test_late_load_and_resume_success_cannot_mark_old_id_safe`（load/resume 两方法子用例均保隔离并按失效报错）、`test_late_error_and_timeout_paths_are_stale_without_state_mutation`（new/load × error/timeout 四子用例均句柄失效且不污染新代）、`test_late_close_session_cannot_drop_new_queue_or_clear_marker`（新队列 `q` 身份不变、哨兵保留、新代关闭标记保持 True、新会话可用） |
| P1-2 ACP close 已开始但 start 提前成功返回 | `t=create_task(r.close()); await sleep(0)` 确认 `_closing=True` 后 `await r.start()` 实测提前返回：`start` 获取生命周期锁时关停内部任务尚未拿到锁，看到旧 `_started=True` 直接返回，随后 `await t` 后 `_started=False`。根因：`close()` 先置闸门再派生 `_close_serialized` 任务，`start` 不感知 `_closing`/清理任务且可能先抢到同一把锁；清理失败或取消时闸门/计数清理依赖内层方法 finally。 | `backends/acp/runtime.py`：新增 `_close_tasks` 登记活跃内部清理任务；`start()` 先在锁外 `_wait_for_close_completion()` 等待所有关停任务及 `_closing` 结束，再获取生命周期锁并复核 `_closing`（若发现则释放锁重试），避免持锁等待需要同一把锁的关停任务；实际启动逻辑拆为 `_start_locked()`；`close()` 将内部任务登记/移除，并把 `_closing_count` 递减与 `_closing=False` 清理移入外层 `finally`，保证调用方取消或内部任务异常后闸门/计数仍复位。 | `AcpCloseStartRaceRound8Tests`：`test_start_after_observed_close_waits_and_can_ask`、`test_start_waits_when_close_paused_before_lifecycle_lock`（Event 暂停 `_close_serialized` 进入锁前，start 不提前返回、放行后 ask `echo:ok`）、`test_multiple_concurrent_close_and_start_waits_all`（并发两次 close + start）、`test_cancelled_close_caller_and_failed_close_allow_restart`（调用方取消关闭后清理继续、start 等待后可用；`_close_serialized` 注入失败后 `_closing=False`/`_closing_count=0` 且可重启 ask） |
| P2-3 先显式关闭再 Runtime.close 重复远端关闭 | `async with r.session(cwd=d) as a: await a.close_native(); await r.close()` 日志同一 sid 出现 2 次 `close`，与单次关闭承诺不符；在途显式关闭与 `r.close` 并发/显式关闭取消/远端失败同样重复或状态不清；根因：`_close_locked` 聚合时只看 `_unsafe_to_reuse`（`_native_closed` 使 safe=False）便再次调用 `close_session`，Runtime 无“同连接生命周期已尝试/在途/成功/失败”记录。 | `backends/acp/runtime.py`：新增 `_close_records`（按物理连接 spawned 归属，连接重启/关闭清理）与 `_run_remote_close`：同一连接生命周期同 sid 仅创建一次远端 close 尝试，状态显式区分 `inflight` / `succeeded` / `failed` / `skipped_stale` 并记录 `error_type`；并发调用共享同一受 `asyncio.shield` 保护的 task（取消等待方不取消共享 RPC），完成后等待方直接复用不重发；成功/失败均不自动重试（新连接才重置）；发送 RPC 只要求同一物理连接（Runtime.close 推代际后仍可用原连接发送），`router.drop` 仍按连接代际守卫；`_close_locked` 调用 `close_session` 时自然命中记录去重。 | `AcpCloseDedupeRound8Tests`：`test_explicit_close_then_runtime_close_single_remote_close`（顺序显式关闭后 close 仅 1 次）、`test_inflight_explicit_close_and_runtime_close_share_single_attempt`（实时暂停在途 RPC，Runtime.close 等待且 close 调用与日志均 1 次）、`test_failed_explicit_close_not_retried_by_runtime_close`（`FAKE_ACP_CLOSE_FAIL=1` 记录 failed 后不重试）、`test_cancelled_explicit_close_keeps_shared_attempt_and_single_close`（取消显式关闭等待方后共享 RPC 继续，Runtime.close 复用且总计 1 次） |
| P2-4 LLM 非流式可迭代对象未关闭外层资源 | transport 返回 `Body`（`async def __aiter__` 内 yield 生成独立异步生成器，另有 `aclose` 设置 closed）：`ask` 返回 pong，退出上下文并 `close()` Runtime 后 `closed` 仍未置位；根因：`_consume_async` 与 `session._call_nonstream` 只对 `__aiter__()` 返回的迭代器关闭，未关闭原可迭代对象；`__aiter__` 抛错发生在 try 外导致清理完全未执行；两个资源清理若前者取消/异常会短路后者。 | `backends/llm/session.py`：新增 `_close_iterable_resources(iterable, iterator)`：去重后按“先 iterator、后 iterable”分别调用 `_close_asyncgen_bounded`（默认 1.0s），两者清理互不短路、归一化保留取消且清理异常不覆盖原始错误；`_call_nonstream` 异步可迭代分支与 `_turn_stream` 流式路径统一使用；`__aiter__` 调用移入 try 以确保失败也关闭外层。`backends/llm/runtime.py`：`_consume_async` 同样把 `__aiter__` 纳入 try/finally 并使用该 helper。 | `LlmNonstreamIterableCleanupRound8Tests`：`test_success_closes_iterator_and_outer_iterable_once`（顺序 iterator→body、单次、Runtime 关闭后不重复）、`test_same_object_only_closed_once`（iterable is iterator 仅关闭一次）、`test_error_timeout_cancel_close_outer_and_preserve_original_error`（正文错误+清理抛错仍保留 ValueError；超时保留 `HarnessTimeoutError`；取消保留 `HarnessCancelledError`；均关闭 Body、closes==1、锁释放、失败不入历史且下一轮成功）、`test_aiter_raises_still_closes_outer_iterable_and_preserves_error`（`__aiter__` 抛错仍关闭外层并保留 ValueError）、`test_session_nonstream_iterable_branch_closes_outer_resource`（覆盖 `session._call_nonstream` 备用消费分支） |

### 13.2 验证统计与兼容性

- 第八轮专项：修复前 `Ran 17 tests ... FAILED (failures=18, errors=1)`；修复后 `tests.test_round8_acp` 12 项 + `tests.test_round8_llm` 5 项全部通过；连续重复 3 轮（17 项/轮）均通过。
- 完整依赖环境（`D:/Py312`，Python 3.12.10，`-B -W default`，`PYTHONPATH=src`，`unittest discover -s tests -t . -v`）：`Ran 815 tests` `OK (skipped=16)`，**799 通过 / 16 跳过 / 0 失败错误**。
- 无扩展依赖环境（临时干净 venv 仅安装基础 wheel，`PYTHONPATH=src`）：`Ran 815 tests` `OK (skipped=220)`，**595 通过 / 220 跳过 / 0 失败错误**；跳过均来自可选 `acp`/`httpx` 缺失或默认关闭的可选真实联调测试。
- 资源与进程检查：修正一处测试夹具恢复错绑后重新全量运行，日志无 `ResourceWarning`、未关闭 Pipe/transport、`Task was destroyed`、`Task exception was never retrieved`、`asynchronous generator` 错误等告警；清理检查无残留 Python 假 ACP 子进程。
- 回归：第五~七轮及稳定性 63 项专项回归通过；原有 798 项与第五~七轮新增/全部原有用例保留通过，未删除/跳过/放宽断言。
- `git diff --check`：通过。
- wheel：临时目录重建 `agent_harness-1.7.0-py3-none-any.whl`（60 entries，ACP 10 / LLM 12 / `backends/resources/dsh_stream_bridge.js` 2256 bytes，tests 不进入 wheel）；`base`、`acp+llm`、`codex+dsh` 三组隔离 venv `pip check` 全部通过；空目录取消 `PYTHONPATH` 冒烟确认导入路径均为各 venv `site-packages\agent_harness\__init__.py`，版本 `1.7.0`，默认注册 `('codex','dsh')`、扩展六后端 `('acp','codex','codex-acp','dsh','dsh-acp','llm')`，基础/codex+dsh 缺失扩展提示正确，`acp+llm` 冒烟 ACP `echo:ok`、LLM `ask/stream` `pong` 通过。
- 兼容性：默认 SDK 注册仍为 `codex`/`dsh`，扩展后端需显式启用；基础包零强制依赖、extras 钉版不变；`AcpRuntime`/`LlmRuntime`/`AcpSession`/`LlmSession` 公开入口与既有合法流程保持；安全可恢复 ACP 会话仍保留远端会话并由新对象恢复。
- 行为收紧/明确：
  - ACP 旧连接迟到 RPC（成功/错误/超时）统一按句柄失效失败，绝不写新代隔离/安全/缓存/队列/关闭标记；同代正常操作不受影响。
  - ACP `close()` 观察后 `start()` 等待全部关停清理完成再启动；取消关闭调用方或关停内部任务异常都不会留下 `_closing=True`/计数泄漏。
  - ACP 远端关闭尝试策略：同一物理连接生命周期同 `sessionId` 一次尝试；`inflight` 期间并发等待同一受 shield 任务；`succeeded`/`failed`/`skipped_stale` 均记录且不自动重试；新连接/重启重置；显式关闭与 Runtime.close 共享记录。
  - LLM 非流式同时有 iterable 与 iterator 时两者各自有界关闭（默认 1.0s 宽限），同一对象只关一次；`__aiter__` 抛错/超时/取消/正文错误均保留原始错误并释放会话锁；外部清理若吞掉取消永久阻塞仍只影响其自身终止（锁在宽限后释放），此前限制仍适用。
- 未验项（不假报通过，第八轮复核实测条件）：
  1. **DSH ACP 会话级**：`D:/Py312` 中 `deepseek-harness-sdk/runtime-bin` 为 `0.2.1rc2`；本轮复跑 `RealDshAcpHandshakeTests` 通过（本机 `dsh.exe 0.2.1-rc.2` 握手/协商：`load=False`、`resume=True`、`list=True`、`close=True`、`mcp=('http',)`）；使用临时 `DSH_HOME`、独立 cwd、本地不可达网关 `http://127.0.0.1:9/v1` 与虚构 key `sk-local-dummy` 调用 `new_session` 仍失败于上游缺少打包 `koffi.node`：`ACP new_session 失败: RequestError: Internal error（ACP session teardown failed: ACP session persistence flush failed: The specified module could not be found. \\?\E:\snapshot\node\node_modules\@koromix\koffi-win32-x64\win32_x64\koffi.node; ...）`（错误已脱敏，无付费调用）；`PLAN.md` 保持未勾选。
  2. **原生 `codex` / `dsh` BackendContract**：`D:/Py312` 中 `openai_codex` 仍未安装（`find_spec` 为 None）、无可用模型凭据，未执行；隔离 `codex,dsh` venv 仅验证 extras 安装与 `pip check`（`openai-codex==0.179.0`、`deepseek-harness-sdk/runtime-bin==0.3.0rc2`），不代表原生契约/真实模型通过；未用付费服务或假服务替代；`PLAN.md` 保持未勾选。
  3. **真实付费模型调用/计费**：未使用付费凭据，全部为本地 Mock/注入 transport；真实 Codex ACP 可选测试沿用第四轮记录（本轮未重装临时 npm 适配器，条件未变）。
  4. **非 Windows DSH**：当前环境 WSL 不可用，未做 Linux 交叉验证。
- 本轮创建的临时 wheel、venv、DSH_HOME/cwd、测试工作目录、日志与 `__pycache__` 在验收后清理；新增交付文件 `tests/test_round8_acp.py`、`tests/test_round8_llm.py` 已确认纳入工作区交付清单，未提交/推送/发布，未修改 OpenWiki 生成页。

## 14. 第九轮修复与验收（2026-12-21）

- 工作区：`E:/Desktop/GitHub/agent-harness`，保留前八轮未提交/未跟踪文件；仅修改独立包与测试/文档；未修改业务仓库、全局配置或正式账号，未提交/推送/发布。
- 基线复核：修复前完整依赖环境 `Ran 815 tests`（799 通过 / 16 跳过）；`git diff --check` 通过。
- 新增回归：`tests/test_round9_acp.py`（8 项）与 `tests/test_round9_llm.py`（6 项），共 14 项。
- 修复前复现命令与结果：
  `PYTHONPATH=src D:/Py312/python.exe -B -W default -m unittest tests.test_round9_acp tests.test_round9_llm -v`
  → `Ran 14 tests ... FAILED (failures=11, errors=2)`（另 1 项边界用例按设计先通过：未持久化旧任务时 Runtime.close 有界返回）。

### 14.1 逐项修复对照

| 编号 | 修复前复现 / 根因 | 修改文件与要点 | 回归测试 / 结果 |
|---|---|---|---|
| P1 取消显式关闭等待者后同 ID 被恢复 | 正常进入 `a` 保存 `sid` 并退出（默认可恢复，远端保留）；包装 `rt.conn.close_session` 在**实际发 RPC 前** `ready.set()` 等待 `gate`；`t=create_task(a.close_native())`，`ready` 后取消 `t` 收取 `CancelledError`。实测 `rt.is_session_closing(sid)` 为 False（`_close_records[sid]["status"]=="inflight"`），随后 `async with rt.session(thread_id=sid) as b` 成功恢复、`q=router.ensure(sid)` 推入哨兵，放行 `gate` 后共享任务 `router.drop` 清空 `b` 的队列（哨兵消失、队列身份改变），日志出现 new→load→close。根因：共享任务由 shield 保护但 wrapper 的 `finally` 在等待者被取消时提前 `end_session_close` 撤销标记；`is_session_closing` 只看 wrapper 令牌，且 `load_session/resume_session` 自身不检查关闭中。 | `backends/acp/runtime.py`：`is_session_closing` 同时检查 `_closing_sids` 与 `_close_records` 中 `task` 未完成的共享关闭（覆盖远端 RPC + 队列清理直到 task 真正结束）；`load_session`/`resume_session` 入口对清理中同 ID 抛 `AcpResumeError("closing", ...)`；关闭归档改为在 `task` 完成后由等待方/完成回调幂等执行，不再因 wrapper 提前结束而丢标记。`backends/acp/session.py`：`_cleanup_failed_enter` 在关闭中/共享任务 inflight 时不清理该 ID 队列/缓存；其它 ID 的 `new_session`/会话不受影响。 | `AcpClosingOwnershipRound9Tests`：`test_cancel_explicit_close_waiter_blocks_same_id_until_shared_task_done`（取消等待者后 `is_session_closing` 保持 True、同 ID 进入/`load_session` 被拒、其它 ID 可正常 `echo:other-ok`、放行后 close 仅 1 次且完成后新对象可用）、`test_cancel_context_exit_waiter_keeps_shared_close_marker`（取消 `__aexit__` 等待者同样保持标记并单次关闭）、`test_multiple_waiters_cancel_one_keeps_shared_close_and_single_rpc`（两等待者取消其一，另一继续等待，共享 RPC 仅一次）、`test_failed_remote_close_clears_marker_and_is_not_retried`（失败终态后标记清除且不自动重试）、`test_close_timeout_is_bounded_clears_marker_and_not_retried`（`close_timeout=0.15` 有界结束并记录失败不重试）、`test_runtime_close_after_inactive_close_is_bounded_and_isolated`（退出上下文且不在活动表的旧句柄关闭暂停时 `rt.close()` 有界返回；重启后新连接队列哨兵与标记不被旧任务清除；旧任务有界收尾） |
| P2 长期运行持有每个已完成关闭任务 | `FAKE_ACP_NO_RESUME=1`、`max_sessions=4` 运行 200 次 `async with rt.session(cwd=d): pass`：`_sessions`/`_session_locks` 为 0，但 `_close_records` 长度 200，200 个已结束 Task 及 conn/spawned 仍被强引用。根因：`_close_records` 仅在启停时重置，终态条目与在途条目混存且不释放 Task 引用。 | `backends/acp/runtime.py`：拆分在途 `_close_records` 与紧凑有界终态 `_close_done`（`max(64, min(4096, max_sessions*4))`，默认 `max_sessions=128` 时 512）；`_finalize_close_record` 幂等移除 inflight 并释放 task/conn/spawned/token 引用，终态仅存 `status/error_type`；固定 64KB 关闭布隆记录同连接历史已关闭 ID：终态记录淘汰后旧 ID 再次关闭不再无条件重发（固定内存与“任意历史永久精确去重”的明确取舍）；新建/加载/恢复通过 `_register_live_session` 清除同 ID 旧终态并记入有界 `_fresh_close_ids`，wrapper 关闭令牌与 `_close_locked` 活跃会话强制标记保证新生命周期关闭不被误跳；不同物理连接启停重置全部记录/布隆。 | `AcpCloseRecordLifecycleRound9Tests`：`test_many_short_sessions_do_not_retain_finished_tasks`（200 次短会话后 `_sessions`/`_session_locks`=0、`_close_records`=0、`_close_done`≤64 且无 task/conn/spawned 字段；早期被淘汰 ID 再次关闭日志 close 仍为 1 不重发；新会话仍正常关闭）、`test_reused_id_after_new_connection_closes_again`（同连接复用 ID 两次各关闭一次=2，重启新连接同 ID 再关闭=3） |
| P2 自定义同步 LLM transport 可关闭对象不关闭 | 注入普通 `def transport` 返回 `Body`（`__iter__` 返回 `iter(self.items)`，`close()` 计数，测试保留强引用）；`ask`、流式读首个 `TEXT_DELTA` 后 `await it.aclose()`、完整消费流后关闭 Runtime，三个 `Body.close` 计数均为 0。根因：`_aiter_from_sync`/`session._aiter_sync` 仅包装 `next` 不关闭资源，`send_nonstream` 同步分支在线程中直接拼接字符串、未清理 iterable/iterator，`_call_nonstream` 同步备用分支同样缺失。 | `backends/llm/session.py`：新增 `_SyncResourceState`（互斥状态：身份去重、`close()` 单次、若线程中 `next` 在执行则登记延后由该线程在 `next` 返回后执行，避免并发关闭）、`_close_sync_bounded`（`asyncio.to_thread(close)` + 1.0s 宽限，不阻塞事件循环、超时消费异常）、`_SyncIterToAsync`（`iter`/`next` 均在线程执行；`__iter__` 抛错/`next` 异常/哨兵结束均清理并保留原始异常）；`session._call_nonstream` 的同步结果先包装再走统一异步消费分支。`backends/llm/runtime.py`：`send_stream`/`send_nonstream` 同步结果统一返回/消费 `_SyncIterToAsync`，`_aiter_from_sync` 保留名称返回该包装；异步资源清理逻辑（第八轮 `_close_iterable_resources`）不变。 | `LlmSyncTransportCleanupRound9Tests`：`test_ask_stream_early_close_full_stream_close_bodies`（三类操作后各 `Body.close==1`，且 close 不在事件循环线程执行）、`test_distinct_iterable_and_iterator_both_closed_same_only_once`（独立 iterator/iterable 各自关闭 1 次；同对象只关 1 次）、`test_iter_raises_closes_outer_and_preserves_error`（`__iter__` 抛 `ValueError` 仍关闭外层、保留错误、释放锁、下一轮成功）、`test_parse_failure_closes_body_and_does_not_write_history`、`test_timeout_returns_promptly_and_defers_close_until_next_returns` 与 `test_cancel_returns_promptly_and_defers_close_until_next_returns`（阻塞的同步 `next` 在线程中未返回时 ask 及时以超时/取消结束并释放锁，期间不并发 close；放行 `next` 后才执行 `close`，计数各 1） |

### 14.2 验证统计与兼容性

- 第九轮专项：修复前 `Ran 14 tests ... FAILED (failures=11, errors=2)`；修复后 14/14 通过，连续重复 3 轮（每轮 14 项）均通过且无 `ResourceWarning`/未取任务异常。
- 完整依赖环境（`D:/Py312`，Python 3.12.10，`PYTHONPATH=src`，`-B -W default -m unittest discover -s tests -t . -v`）：`Ran 829 tests` `OK (skipped=16)`，**813 通过 / 16 跳过 / 0 失败错误**；日志扫描无 `ResourceWarning`、`Task was destroyed`、未取任务异常、未关闭 transport/异步生成器告警；无残留假 ACP 子进程。
- 无扩展依赖环境（临时干净 venv 仅安装基础 wheel，`PYTHONPATH=src` 运行源码测试）：`Ran 829 tests` `OK (skipped=228)`，**601 通过 / 228 跳过 / 0 失败错误**；跳过均为可选 `acp`/`httpx` 缺失或默认关闭的真实联调；日志无资源/任务告警。
- 回归：第五~八轮及稳定性 80 项专项回归全部通过；原有 815 项保留通过，未删除/跳过/放宽断言。
- `git diff --check`：通过。新增未跟踪交付文件已核对纳入：`tests/test_round9_acp.py`、`tests/test_round9_llm.py`（sdist 包含 `/tests`；wheel 仅运行包）。
- wheel：临时目录重建 `agent_harness-1.7.0-py3-none-any.whl`（60 entries，ACP 10 / LLM 12 / `backends/resources/dsh_stream_bridge.js` 2256 bytes，无 tests）；`base`、`acp,llm`、`codex,dsh` 三组隔离 venv `pip check` 全部通过；空目录取消 `PYTHONPATH` 冒烟确认导入路径均为各 venv `site-packages\agent_harness\__init__.py`，版本 `1.7.0`，默认注册 `('codex','dsh')`、扩展六后端 `('acp','codex','codex-acp','dsh','dsh-acp','llm')`，基础/codex+dsh 缺失依赖提示正确；`acp+llm` 冒烟 ACP `echo:ok`、LLM `ask/stream`（同步可关闭 Body 计数 `[1,1]`）通过。
- 兼容性：默认 SDK 注册仍为 `codex`/`dsh`；扩展后端仍需显式 `create_extended_registry(acp=True, llm=True)`；基础包零强制依赖、extras 钉版（`agent-client-protocol==1.1.0` / `httpx==0.28.1`）不变；`AcpRuntime`/`LlmRuntime`/`AcpSession`/`LlmSession` 公开 API 与既有合法流程保持；安全可恢复 ACP 会话仍保留并可跨新对象恢复。
- 行为明确/限制：
  - ACP 共享关闭任务完成（含队列清理）前，同连接同 ID 拒绝 load/resume/进入；取消等待者不取消共享 RPC；失败/超时终态不自动重试；同连接终态去重对最近 `max(64, min(4096, max_sessions*4))` 个关闭 ID 精确，超出部分由固定 64KB 布隆保守识别历史已关闭 ID 以避免无条件重发；由于布隆存在误判可能，新会话通过显式 fresh 标记/关闭令牌强制发送，绝不静默跳过必要关闭。旧连接上未跟踪的旧关闭任务（已退出且不在活动表的旧句柄）在 `Runtime.close()` 时不被无限等待：其自身受 `close_timeout` 约束，迟到收尾受连接代际守卫，不触碰新连接队列/标记/终态表。
  - LLM 同步 `next/close` 在线程池执行：阻塞的同步 `next` 无法被强制中断；超时/取消会及时返回并释放会话锁，`close()` 延后到该 `next` 返回后执行；阻塞的同步 `close()` 最长等待 1.0s 宽限后停止等待（线程可能仍存活，属外部同步实现限制）。
- 未验项（不假报通过，第九轮复核实测条件）：
  1. **DSH ACP 会话级**：`D:/Py312` 中 `deepseek-harness-sdk/runtime-bin` 为 `0.2.1rc2`；本轮 `RealDshAcpHandshakeTests` 通过（本机 `dsh.exe 0.2.1-rc.2` 握手/协商：`load=False`、`resume=True`、`list=True`、`close=True`、`mcp=('http',)`）；临时 `DSH_HOME`、独立绝对 cwd、本地不可达网关 `http://127.0.0.1:9/v1` 与虚构 key `sk-local-dummy` 调用 `new_session` 仍失败于上游缺少打包 `koffi.node`（`ACP session teardown failed ... E:\snapshot\node\node_modules\@koromix\koffi-win32-x64\win32_x64\koffi.node`，错误已脱敏、无付费调用）；`PLAN.md` 保持未勾选。
  2. **原生 `codex` / `dsh` BackendContract**：`D:/Py312` 中 `openai_codex` 仍未安装（`find_spec` 为 None）、无可用模型凭据，未执行；隔离 `codex,dsh` venv 仅安装 extras（`openai-codex 0.179.0` / `deepseek-harness-sdk/runtime-bin 0.3.0rc2`）并 `pip check` 通过，仅证明安装边界；未用付费服务或假服务替代真实验证；`PLAN.md` 保持未勾选。
  3. **真实付费模型调用/计费**：未使用付费凭据，全部为本地 Mock/注入 transport；真实 Codex ACP 可选测试沿用第四轮记录（本轮未重装临时 npm 适配器，条件未变）。
  4. **非 Windows DSH**：当前环境 WSL 不可用，未做 Linux 交叉验证。
- 本轮创建的临时 wheel、venv、DSH_HOME/cwd、冒烟工作目录、日志与 `__pycache__` 在验收后清理；工作区仅保留源码、测试与文档改动（含新增 `tests/test_round9_acp.py`、`tests/test_round9_llm.py`），未提交/推送/发布，未修改 OpenWiki 生成页。

## 15. 第十轮修复与验收

- 复现基线：修改前 4 个 ACP 交错场景和 6 个同步 LLM 子场景全部失败。修复后新增取消恢复清理测试，6 个测试方法（11 个场景）在源码与隔离安装的 wheel 中均通过。
- ACP：在新会话响应到达前已经执行 close_native 时，包装对象拒绝进入；没有其他持有者的新 ID 由原连接清理。load 与 resume 使用同一套在途请求登记，close_session 使同 ID 的既有登记失效。关闭完成后才到达的旧结果也不能再登记为有效会话。正常完成、失败、取消及运行时重启均释放登记。
- LLM：在线程和事件循环之间明确同步 transport 返回值的清理责任。取消先发生时由工作线程回收迟到的对象，返回值先到但调用方尚未取走时由取消路径回收。如果取消发生在 __iter__ 中，线程返回后跳过首次 next 并按对象身份关闭迭代器和外层资源。已在执行的同步调用仍需自行返回，无法强制终止线程。
- 测试入口：tests.test_round10.EnterCloseTests 与 tests.test_round10.LateSyncResourceTests。使用本地严格模式假 ACP Agent 和带线程屏障的同步 transport，未调用付费模型。DSH ACP 会话级联调及原生 SDK BackendContract 的未验范围沿用第九轮记录。
- 构建：Hatchling 生成 1.7.0 wheel 与 sdist，sdist 包含 tests/test_round10.py。wheel 安装到独立目录后，Python -I -S 验证默认 codex、dsh 注册与扩展六后端注册，另在带 ACP 依赖的环境从该安装目录运行新增测试。
- 最终全量回归：Python 3.12，PYTHONPATH=src，python -B -W default -m unittest discover -s tests -t . -v。完整依赖 835 项，819 通过、16 跳过（381.251 秒）。无扩展依赖 835 项，602 通过、233 跳过（16.713 秒）。两组均无失败。
