# Mem2 Benchmark Adapters

本模块把 LongMemEval、LoCoMo 和 JSONL 数据归一化为 `MemorySeed` / `QueryCase`。它只做
数据集解析和稳定映射，不执行评测、模型调用或状态管理。

## 规则

- sample 序号、session ID、turn 序号和 question ID 必须稳定且可复现；不得依赖遍历顺序或
  当前时间生成身份。
- 数据集原始时间只在 normalize 时固定一次；下游不要用运行时刻替换事件时间。
- 同一输入重复解析必须产生相同 seed/query 顺序、ID 和 metadata。
- 不调用 SUT、LLM、Embedding、Gateway、RunStore 或文件状态 marker。
- 不为单个 benchmark 把评测逻辑塞进 adapter；题型、答案证据和 session 边界归一化后才交给
  `control` / `metrics`。
- 大文件按需读取；不要把完整数据集或下载缓存提交进 Git。

## 测试

现有 adapter smoke 位于 `template/evaluation/smoke_test/`；迁移到目标结构时放到
`tests/unit/evaluation/benchmark/`，保留 campaign 级 fixture 只在 `tests/integration/`。
