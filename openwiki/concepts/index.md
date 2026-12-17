# 文件

- [能力模型与沙盒档位：声明代替分支](capabilities.md) - agent-harness 如何用 HarnessCapabilities 与 SandboxLevel 把 codex / dsh / 第三方基座的能力差异与降级策略「声明」出来，而不是让调用方按厂商写 if——包含流式 / 中断 / 问答 / 技能 / 沙盒 / 会话恢复各能力位的语义、两家基座支持矩阵、SandboxLevel 到两家 SDK 沙盒参数的翻译、注册表与 SessionManager 的消费链路，以及 StreamChunkSpec / UsageRecord / SkillReport / UserInputRequest 等跨基座数据结构。
- [配置体系：接入点 dict、约定键、effort 映射与环境变量](configuration.md) - 接入点配置的纯 dict 契约与各约定键（provider_id/protocol/base_url/api_key/model、extra、MCP 三键、user_input_handler）在 codex 与 dsh 两侧的不同消费方式，reasoning_effort 通用档位到基座原生值的映射与存量兼容，以及 GEN_AGENT_BACKEND / AGENT_HARNESS_SESSIONS / GEN_DSH_* 等环境变量的读取优先级与凭据注入边界。
- [上下文交接：TaskContext、append_turn 与滚动摘要](context-handoff.md) - 跨基座、换模型或 home 丢失后的上下文恢复机制——SessionState.context 滚动摘要（append_turn 口径）、结构化 TaskContext 字段与 render()、ResumeResult 语义，以及 ConversationRunner 新会话首轮提示词的注入顺序。
- [会话状态抽象：SessionState、SessionStore 与 home 交接](session-state.md) - 解释 agent_harness 中跨基座会话身份的统一抽象——SessionState 冻结数据类、三档默认 SessionStore（内存/文件/Null）的文件落盘与安全细节、session_home 打包与 zip slip 防线，以及快路径（就地引用 home）与慢路径（portable payload 跨机迁移）的区别。
