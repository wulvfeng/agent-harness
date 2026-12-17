# 文件

- [配置体系：接入点 dict、约定键、effort 映射与环境变量](configuration.md) - 接入点配置的纯 dict 契约与各约定键（provider_id/protocol/base_url/api_key/model、extra、MCP 三键、user_input_handler）在 codex 与 dsh 两侧的不同消费方式，reasoning_effort 通用档位到基座原生值的映射与存量兼容，以及 GEN_AGENT_BACKEND / AGENT_HARNESS_SESSIONS / GEN_DSH_* 等环境变量的读取优先级与凭据注入边界。
- [上下文交接：TaskContext、append_turn 与滚动摘要](context-handoff.md) - 跨基座、换模型或 home 丢失后的上下文恢复机制——SessionState.context 滚动摘要（append_turn 口径）、结构化 TaskContext 字段与 render()、ResumeResult 语义，以及 ConversationRunner 新会话首轮提示词的注入顺序。
- [统一事件协议 v1：AgentEvent、EventType 与错误分类](event-protocol.md) - agent-harness 跨基座归一化事件协议 v1 的完整口径——AgentEvent 数据模型与 wire 序列化、iter_agent_events/iter_session_events 双入口、usage 规则、HarnessError 异常族与 classify_error；并说明 events 层「最后一个终态为准」与 Runner 侧 TerminalPolicy「首个终态生效」的分工，以及 1.0 起的事件协议稳定性承诺。
