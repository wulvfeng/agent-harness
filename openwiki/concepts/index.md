# 文件

- [上下文交接：TaskContext、append_turn 与滚动摘要](context-handoff.md) - 跨基座、换模型或 home 丢失后的上下文恢复机制——SessionState.context 滚动摘要（append_turn 口径）、结构化 TaskContext 字段与 render()、ResumeResult 语义，以及 ConversationRunner 的摘要滚动、checkpoint 持久化与首轮提示词注入顺序。
- [统一事件协议 v1：AgentEvent、EventType 与错误分类](event-protocol.md) - agent-harness 跨基座归一化事件协议 v1 的完整口径——AgentEvent 数据模型与 wire 序列化、iter_agent_events/iter_session_events 双入口、usage 规则、HarnessError 异常族与 classify_error；events 层「最后一个终态为准」与 Runner 侧 TerminalPolicy「首个终态生效」的分工、session.checkpointed 终态顺序，以及 DSH 流式桥接经 text_replace/text.replace 与 codeforge/assistant-chunk 增量事件的 1.2 语义（无标识旧流兼容按「身份优先于内容」判定连续完整消息，反向认领幂等按消息身份+签名去重）；含 1.0 起的事件协议稳定性承诺。
