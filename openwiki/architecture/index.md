# 文件

- [会话编排层：RuntimePool、ConversationRunner、TurnJournal 与 StepRunner](conversation-orchestration.md) - agent-harness 执行编排层的职责与不变量——按 (owner, session key) 池化运行时的 RuntimePool（串行/并行、容量淘汰、config_fp 重建、崩溃判 stale、空闲回收）、多轮编排的 ConversationRunner（done 顺序、终态策略 TerminalPolicy 统一收口、取消、阶段化失败）、有界回放的 TurnJournal、工作流/容器执行器共用的单步内核 StepRunner，以及两个 Runner 共用的终态真相源 TerminalPolicy/TerminalStream。
- [架构总览：分层 Harness 抽象与模块地图](overview.md) - agent-harness 包的分层结构（调用方 → 契约/注册表/生命周期核心层 → 编排层 → 基座适配层 → SDK 子进程）、零核心依赖与惰性 SDK 加载规则、stream()/stream_events() 双轨设计，以及源模块到职责的地图。
