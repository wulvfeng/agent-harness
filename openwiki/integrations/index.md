# 文件

- [集成：codex 基座（backends/codex 与 codex/ 引擎包）](codex-backend.md) - codex 适配链路全解：backends/codex.py 的接入点配置注入（config_overrides/env、协议→wire_api 映射、沙盒/web_search 覆盖、MCP overrides、effort 归一、惰性 SDK import），codex/ 执行引擎包的 RPC 会话管理、事件流消费归一化与归档-恢复语义，以及 skills.py 逐轮技能收敛与 mcp.py 凭据边界。
- [集成：dsh 基座（backends/dsh 同步 SDK 异步桥接）](dsh-backend.md) - dsh 基座适配层（src/agent_harness/backends/dsh.py）的五个实测坑与对策：(cwd, model, 技能根, 权限档) 运行时池、asyncio.wait_for 接管整轮超时、to_thread 不可取消时的关进程回收、provider 路由 --patch 声明、启动期技能根，以及共享 DSH_HOME 的启动串行化、session home 的 export/import 迁移与 on_user_question 问答注入。
- [集成：技能收敛与 MCP 清单注入](skills-and-mcp.md) - 两条跨基座公共链路的实现语义——skills.py 的逐轮技能开关收敛（codex extraRoots 只能追加、靠 skills/config/write 排他声明；dsh 恒 supported=False，技能根是启动参数），以及 mcp.py 把内置 MCP 清单翻译成 codex config_overrides / dsh insert patch 的规则（stdio 与 streamable_http、逐个 enabled=false 排他继承项、凭据只传环境变量名）。
