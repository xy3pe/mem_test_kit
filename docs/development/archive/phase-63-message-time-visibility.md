# Phase 63 回放评测的消息可见时间

状态：implemented

## 边界与实施

沿用[最终架构的方法身份](../architecture/longmemeval-final-architecture.md)、[实施计划](../architecture/longmemeval-implementation-plan.md)和[工程结构](../architecture/engineering-structure.md)。Phase 62 的 SDK 和 MCP 共享冻结历史。数据集消息通过 `occurred_at` 写入，Agent Memory 将其投影到 `t_message`。对有提问时刻的数据，检索应在 Top K 之前按消息时间取闭区间上界。版本时钟由 SUT 管理。Schema 的事件时间窗口继续作为独立条件。

1. 在 `evaluation/sut/message_visibility.py`（位于 `template/`）构造 SDK/MCP 都能传递的过滤表达式。使用 SUT 的 UTC 毫秒约定。缺少提问时间时查询完整历史；LoCoMo Refined 的首场会话参考日期与 LongMemEval 的单题独立 haystack 提问日期（其合成 `HH:MM` 可能早于同日标准答案会话）只用于提示词，不施加 `t_message` 截断。无效的显式时刻报错。
2. 从 `local-mini8/daily_query.py` 和 `template/evaluation/scripts/canonical_job_worker.py` 移除提问时间到版本时间的映射。在本地查询执行产物记录实际过滤条件，方法身份包含过滤规则源码。共享历史构建、重试、报告计分及任务隔离沿用现有机制。
3. 先补回归，覆盖迟到回放、未来消息、恰好等于上界、无时刻、来源日期及错误输入。使用 8744 控制台，从同一任务配置派生 SDK 和 MCP 两次单题运行。按冻结查询的五个事件 ID 与实际进入 Top 10 的来源事件 ID 求交集，核对报告及两个模型阶段。

## 迁移与回滚

新方法用于新运行，旧任务和报告保留原身份。回滚使用上一版评测代码及其方法身份。无新增配置、存储迁移或热更新。未决事项为零。

## 验收结果

消息可见性单测覆盖临界毫秒、缺失时间、来源日期及无效值。canonical launcher 集成测试在实际调用边界断言消息时间谓词和空版本回溯点。两种模式的同一道 TimlMemBench 题在 Top 10 均召回 5/5 条标准证据，均得 1 分。两次答题请求的用户输入哈希均与各自的十条召回上下文重建结果相符。
