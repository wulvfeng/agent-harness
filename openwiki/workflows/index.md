# 文件

- [工作流：ConversationRunner 轮次编排（1.0）](conversation-turn.md) - 描述一轮对话的完整生命周期——池租约获取、resume_detailed 判定、上下文与技能注入、流式事件消费、终态严格校验、checkpoint 落盘、session.checkpointed 与 turn.completed 的顺序保证，含 TurnRequest 结构化输入、cancel 取消、ExecutionPhase 失败阶段、终态后 drain 取回原始异常、DuplicateTurnError 与 stats() 指标。
- [工作流：池租约调度、重建与回收（RuntimePool）](pool-scheduling.md) - RuntimePool 端到端调度流程——(owner, session key) 池化动机、租约获取（busy 等待 / 容量 LRU 淘汰 / 健康检查）、config_fp 重建、崩溃判 stale（_CRASH_HINTS）、重建期取消安全、四条回收路径与 invalidate、stats() 指标全集口径与 include_owners=False 用法。
- [工作流：会话恢复与交接（SessionManager 快慢路径）](session-resume-and-handoff.md) - SessionManager.resume_detailed() 的端到端判定链——store.load、能力声明与指纹校验、session_home_exists 快/慢路径、state_missing 不静默降级，以及 checkpoint 落盘与 context/task_context 的保留覆盖语义；含 SessionState 字段详述与 SessionStore 三档存储。
- [工作流：轮次取消、断线重放与 Journal 运维](turn-replay-and-cancel.md) - ConversationRunner.cancel(turn_id) 的线程安全取消闭环、TurnJournal 的有界留存与快照隔离、after_seq 增量回放契约与 reset_required 三类不连续的运维口径。
