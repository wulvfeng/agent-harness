# 文件

- [集成：codex 基座（backends/codex 与 codex/ 引擎包）](codex-backend.md) - codex 适配链路全解：backends/codex.py 的接入点配置注入（config_overrides/env、协议→wire_api 映射、沙盒/web_search 覆盖、MCP overrides、effort 归一、惰性 SDK import），codex/ 执行引擎包的 RPC 会话管理、事件流消费归一化与归档-恢复语义，SDK 硬钉 0.179.0 的升级适配原则与复查点，以及 skills.py 逐轮技能收敛与 mcp.py 凭据边界。
- [集成：dsh 基座（backends/dsh 同步 SDK 异步桥接）](dsh-backend.md) - dsh 基座适配层（src/agent_harness/backends/dsh.py）的五个实测坑与对策：(cwd, model, 技能根, 权限档) 运行时池、asyncio.wait_for 接管整轮超时、to_thread 不可取消时的关进程回收、provider 路由 --patch 声明、启动期技能根，以及共享 DSH_HOME 的启动串行化与 1.1.6/1.1.7 并发竞态修复、session home 的 export/import 迁移、on_user_question 问答注入与流式桥接安装入口（钉版 0.3.0rc2）。
