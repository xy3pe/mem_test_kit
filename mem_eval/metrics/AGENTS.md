# `mem_eval.metrics` — Pure Evaluation Metrics, Reports, Latency, Cache & Diagnosis

纯领域指标、报表聚合、时延/缓存统计与确定性错题根因诊断包。

## 模块地图

| 路径 | 职责 |
| --- | --- |
| `ir_metrics.py` | 确定性 IR 排序指标（Recall@k / Precision@k / nDCG@k / MRR / MAP / 证据源召回） |
| `perf_metrics.py` | 检索端到端与分阶段耗时、返回 token 估算 |
| `qa_metrics.py` | 可插拔端到端 QA 准确率指标 |
| `llm_judge.py` | 两步 LLMJudge（Generic / LongMemEval 口径）与协议失败审计边界 |
| `mem0_longmemeval_prompt.py` | LongMemEval 答案生成与判分 Prompt 模板 |
| `context_tokens.py` | 基于 `tiktoken` (`cl100k_base`) 的精确上下文 token 计数 |
| `add_usage.py` | 写入阶段模型调用与 token 用量聚合 |
| `cache_stats.py` | 统一 `cache-events.jsonl` 解析、阶段/阶段缓存命中率与批次复用聚合 |
| `latency_stats.py` | 分位数统计、同步/异步写入剖析与防抖动回归门禁 |
| `report_models.py` / `report_scoring.py` / `evaluation_report.py` | 多数据集规范评测报告（JSON + Markdown，文件权限 `0644`） |
| `run_summary.py` | 从规范样本投影与任务序列构建阶段汇总（零 storage 耦合） |
| `daily_metrics.py` | 离线日报指标汇总与 HTML/JSON 渲染（零 SQLite 耦合） |
| `failure_diagnosis/` | 确定性逐题证据核验与根因分类（`taxonomy` / `extractors` / `diagnoser`） |

## 行为铁律

- 纯领域逻辑：零网络调用、零数据库/SQLite 直接访问。
- 严禁导入 `storage`、`sut`、`engine`、`mem_eval_gateway`、`mem_eval_workbench` 或 `jiuwen_memory`。
- 原子写与哈希统一复用 `mem_eval.common.{atomic_io,hashing,timefmt,logging_utils}`。
