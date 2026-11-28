# Agent Memory 抽样评测运行记录

开始时间  2026-11-26T16:30:10+08:00

运行状态  interrupted

抽取、作答与裁判均配置为 deepseek-flash，OpenAI 格式，思考关闭。
向量使用本地 bge-m3:567m，1024 维。五档检索深度为 10、20、50、100、200。

| 来源 | 已选题数 | 历史数 |
|---|---:|---:|
| beam | 2 | 1 |
| locomo_refined | 2 | 1 |
| longmemeval | 2 | 2 |
| personamem | 2 | 1 |

- Redis、Elasticsearch、Milvus 已通过客户端探测，共用数据盘上的持久化目录。
- BGE-M3 真实向量请求通过。
- DeepSeek 非思考请求通过。



更新时间  2026-11-26T16:55:07+08:00

BEAM 历史第 109 条对话的抽取请求返回 finish_reason=length，该历史构建失败，关联 2 题被阻塞。随后停止本次尝试，保留工作日志及输入。

[同题复跑记录](../2026-11-26-deepseek-mini8-64k/run-status.md)

中止记录时间  2026-11-26T16:57:26+08:00
