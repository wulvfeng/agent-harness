# 文件

- [集成：codex 基座（backends/codex 与 codex/ 引擎包）](codex-backend.md) - codex 适配链路全解：backends/codex.py 的接入点配置注入（config_overrides/env、协议→wire_api 映射、沙盒/web_search 覆盖、MCP overrides 与 v1.3.0 auth 凭据承载三分支、effort 归一、惰性 SDK import），codex/ 执行引擎包的 RPC 会话管理、事件流消费归一化与归档-恢复语义，SDK 硬钉 0.179.0 的升级适配原则与复查点，以及 skills.py 逐轮技能收敛与 mcp.py 凭据边界。
- [集成：dsh 基座（同步 SDK 异步桥接与运行时池）](dsh-backend.md) - backends/dsh.py 适配层：(cwd, model, 技能根, 权限档) 运行时池、asyncio.wait_for 整轮超时、to_thread 不可取消时的关进程回收、provider 路由 --patch 声明、共享 DSH_HOME 启动串行化、session home export/import、on_user_question 问答与审批泵、流式桥接安装入口，以及 0.2.2rc2→0.3.0rc2 SDK 升级口径。
- [集成：技能收敛与 MCP 清单注入（跨基座公共链路）](skills-and-mcp.md) - agent_harness 的两条跨基座公共链路：skills.py 的逐轮技能开关收敛（codex 生效、dsh 恒 supported=False）与 mcp.py 的内置 MCP 清单→基座配置纯翻译层（codex config_overrides 与 dsh --patch insert），以及 1.3.0 凭据承载扩展（可选 auth 字典、header/query/env 承载、跳过并告警的失败语义）与两者的凭据边界。
