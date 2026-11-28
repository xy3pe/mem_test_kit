# Agent Memory 抽样评测运行记录

开始时间  2026-11-26T21:40:10+08:00

运行状态  completed_with_errors

模型为 DeepSeek-V4.1-Flash-1017，OpenAI 格式，关闭思考。
向量使用本地 bge-m3:567m，1024 维。五档检索深度为 10、20、50、100、200。
抽取、去重、作答与裁判实际请求的输出上限统一为 65,536 token。

| 来源 | 已选题数 | 历史数 |
|---|---:|---:|
| beam | 2 | 1 |
| locomo_refined | 2 | 1 |
| longmemeval | 2 | 2 |
| personamem | 2 | 1 |

- Redis、Elasticsearch、Milvus 已通过客户端探测，共用数据盘上的持久化目录。
- BGE-M3 真实向量请求通过。
- 两种 SQLite 缓存已打开，已固定本地向量模型的实际 digest。

调度已结束。失败和阻塞的用例已单列，见 report.md。

更新时间  2026-11-26T22:59:16+08:00
