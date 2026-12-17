# 文件

- [工作流：ConversationRunner 轮次编排（0.7/0.8）](conversation-turn.md) - 描述一轮对话的完整生命周期——池租约获取、resume_detailed 判定、上下文与技能注入、流式事件消费、终态严格校验、checkpoint 落盘、session.checkpointed 与 turn.completed 的顺序保证，含 TurnRequest 结构化输入、cancel 取消、ExecutionPhase 失败阶段、终态后 drain 取回原始异常、DuplicateTurnError 与 stats() 指标。
- [工作流：池调度与租约生命周期](pool-scheduling.md) - 跨系统工作流页——RuntimePool 租约从 session() 进入到释放的完整生命周期：同会话串行/异会话并行、容量 LRU 淘汰、config_fp 变化重建、崩溃判 stale、健康检查、busy 等待与取消安全、空闲回收，以及 stats() 指标口径与轮次计数守恒。
- [工作流：会话恢复与 checkpoint 交接](session-resume.md) - SessionManager 的端到端会话恢复判定流程——store.load → resume_requires 指纹比对 → home 检测 → 快路径/慢路径/state_missing——与 checkpoint 落盘链路（export_session → SessionState → store.save），各结局对应的 SessionEvent 与 ResumeResult 字段，以及上下文交接在其中的位置。
- [工作流：StepRunner 单步执行内核](step-execution.md) - 讲清工作流步骤与聊天共用的单轮执行内核——StepRequest 输入与 StepOutcome 结果归集口径（reply/status/text_chars/usage/tool_events/thread_id）、run()（TaskAgentScope 工作流入口）与 run_chat()（已建会话的容器执行器入口）两条路径、TaskContext 与技能注入，以及 0.9.0 起失败/取消终态必抛 HarnessError 子类、终态后限时 drain 与显式关闭的终态契约。
- [工作流：断线重连与 TurnJournal 回放](turn-replay.md) - 讲清 TurnJournal 如何支撑断线重连——start/append/finish 记账、after_seq 游标回放、三类 reset_required 判定、容量截断与 running 保护、深拷贝快照隔离，以及消费方（GET /v1/chat/turns/{turn_id}/events 与 ConversationRunner.turn_events）与 Journal 状态机的对应。
