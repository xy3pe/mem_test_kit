# Mem2 Benchmark Adapters

本模块提供 deterministic task-family mapping、query-first selection、Source Registry，以及
LongMemEval/LoCoMo/PersonaMem/BEAM 的 canonical adapters。它只做数据集解析和稳定映射，不执行
评测、模型调用或状态管理。

## 规则

- sample 序号、session ID、turn 序号和 question ID 必须稳定且可复现；不得依赖遍历顺序或
  当前时间生成身份。
- 数据集原始时间只在 normalize 时固定一次；下游不要用运行时刻替换事件时间。
- 同一输入重复解析必须产生相同 seed/query 顺序、ID 和 metadata。
- 不调用 SUT、LLM、Embedding、Gateway、RunStore 或文件状态 marker。
- 不为单个 benchmark 把评测逻辑塞进 adapter；题型、答案证据和 session 边界归一化后才交给
  `control` / `metrics`。
- 大文件按需读取；不要把完整数据集或下载缓存提交进 Git。
- `ContextProfile.profile_id` 必须使用统一 lower-case 命名；同一 source 的 profile 必须能从
  capability 枚举，未知 profile 不得回退默认。
- query-first selection 必须保证每条 query 唯一 family/history；容量不足 fail closed。
- family 需要多个 history 时，必须先在最小 history 集合内尽量均分题量，再按稳定顺序选具体 query。
- 带 `options.selection_pool` 的子集使用既有 selection key 和来源完整配额先物化基准池，再在池内选题；切换控制台展示视图不改变选题。

## 测试

现有 adapter smoke 位于 `template/evaluation/smoke_test/`；迁移到目标结构时放到
`tests/unit/evaluation/benchmark/`，保留 campaign 级 fixture 只在 `tests/integration/`。

Phase 25-29 的新增测试覆盖 task family、selection、source registry、context profile 和四个
canonical source；测试不读取正式远程数据。
