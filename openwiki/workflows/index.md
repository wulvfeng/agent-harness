# 文件

- [工作流：ConversationRunner 轮次编排](conversation-turn.md) - 描述一轮对话的完整生命周期——池租约获取、resume_detailed 判定与用户输入桥绑定、上下文与技能注入、_TurnEventPump 三路竞速取流、TextAccumulator 分段正文累计、终态严格校验、checkpoint 落盘、session.checkpointed 与 turn.completed 的顺序保证，含 TurnRequest 结构化输入、cancel 取消、ExecutionPhase 失败阶段、终态后 drain 取回原始异常、DuplicateTurnError 与 stats() 指标。
- [工作流：DSH 真流式桥接（--patch 插件 → 对账状态机 → text.replace）](dsh-stream-bridge.md) - dsh 基座真 token 级流式输出的端到端链路——瞬态帧 agent/assistant-stream 经 --patch 注入的 ESM 桥接插件转成 codeforge/assistant-chunk 通知、dsh_stream_bridge.py 的内容寻址安装与并发锁、DshStreamReconciler 的去重/重试/最终对账/无标识影子分段规则、GEN_DSH_STREAM_MODE 与合并窗口开关，以及失败时回退 step 结束整段输出的降级语义。
