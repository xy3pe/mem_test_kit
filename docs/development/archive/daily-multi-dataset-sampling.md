# Daily 多数据集采样配置

**状态：** fixed
**日期：** 2026-11-17
**配置：** `template/evaluation/configs/multi_dataset_sampling.daily.yml`

## 1. 固定规则

- canonical family 共 13 个，每个 family 固定 30 道 query。
- 一个 family 只分配给实际声明支持它的 Source Adapter。
- 该 family 在 `N` 个 Source 间平均分配，单 Source 配额为 `ceil(30 / N)`。
- family 总量因此可能因向上取整略高于 30；配置必须显式固化取整结果，不在运行时临时计算。
- LongMemEval 使用 `longmemeval_s` profile，实际数据必须是 `longmemeval_s_cleaned.json`。
- 其余数据集使用当前最小上下文档位：LoCoMo `full`、PersonaMem `32k`、BEAM `100k`。
- PersonaMem 正式默认 `profile_policy=official_system_profile`，评测协议固定为
  `personamem-v2-official-mcq`；`dialogue_only` 和 open-ended narrow 只能在隔离诊断中显式选择。
- 每个 source 必须显式设置 `qa_prompt_profile=daily-native-v1`。AML 竞赛使用独立配置
  `multi_dataset_sampling.aml-competition.yml` 和 `aml-competition-v1`。
- 固定 `selection_key=daily-v1`，不能按运行日期生成，否则每日样本会漂移。
- query-first 先选出覆盖来源配额所需的最小 history 集合，再把同一 family 的题量在该集合内尽量均分；容量不足时允许不等分配。
- 当前均衡算法版本为 `query-first-balanced-v2`，算法版本变化必须改变 selection fingerprint。

当前 13 个 family 的覆盖 Source 数只有 1、2、3 三种，因此实际分配全部是整数：`30`、`15`、`10`，本次配置没有出现需要向上取整的分数。

## 2. Family 总配额

| canonical family | 可用数据集 | 每个数据集配额 | 总计 |
| --- | --- | ---: | ---: |
| `single_fact_recall` | LoCoMo / LongMemEval / BEAM | 10 | 30 |
| `multi_fact_synthesis` | LoCoMo / LongMemEval / BEAM | 10 | 30 |
| `inferential_reasoning` | LoCoMo | 30 | 30 |
| `temporal_reasoning` | LoCoMo / LongMemEval / BEAM | 10 | 30 |
| `knowledge_update` | LongMemEval / BEAM | 15 | 30 |
| `preference_personalization` | LongMemEval / PersonaMem / BEAM | 10 | 30 |
| `ownership_attribution` | PersonaMem | 30 | 30 |
| `abstention` | LongMemEval / BEAM | 15 | 30 |
| `contradiction_resolution` | BEAM | 30 | 30 |
| `forget_compliance` | PersonaMem | 30 | 30 |
| `sensitive_protection` | PersonaMem | 30 | 30 |
| `instruction_compliance` | BEAM | 30 | 30 |
| `summarization` | BEAM | 30 | 30 |

## 3. Source 配额与评测口径

### 评测口径

| 来源 | context profile | evaluation profile | daily QA prompt | 主指标 |
| --- | --- | --- | --- | --- |
| LoCoMo Refined | `full` | `locomo-refined-v1.0.0` | `daily-native-v1` | refined LLM judge pass rate，附 token F1/BLEU1 |
| LongMemEval | `longmemeval_s` | `longmemeval-cleaned-2025-09` | `daily-native-v1` | 官方题型 judge accuracy |
| PersonaMem-v2 | `32k` | `personamem-v2-official-mcq` | `daily-native-v1` | 四选一 deterministic accuracy |
| BEAM | `100k` | `beam-b2da22e-official-rubric` | `daily-native-v1` | rubric mean；event ordering 使用 `tau_norm` |

上述 `evaluation_profile` 和 `qa_prompt_profile` 必须写入每个 source 的 `options`。任一字段
缺失或拼写错误时 materialize 直接失败，不允许回退到通用 prompt 或另一 QA 口径。

### Query 配额

| Source | profile | query 数 |
| --- | --- | ---: |
| LoCoMo Refined | `full` | 60 |
| LongMemEval | `longmemeval_s`（S cleaned） | 70 |
| PersonaMem-v2 | `32k` | 100 |
| BEAM | `100k` | 160 |
| 合计 | - | 390 |

## 4. 校验

`tests/unit/evaluation/benchmark/test_source_registry.py` 固定校验：

- 四个 Source 的 profile 分别为 `full`、`longmemeval_s`、`32k`、`100k`。
- 每个 canonical family 汇总后恰好 30 题。
- 总 query 数为 390。
- `selection_key=daily-v1` 来自配置文件，调用方不能用不同 selection key 覆盖。
- 同一 family 需要多个 history 时，query 数按 history 容量允许的范围尽量均分，而不是先填满一个 history。
- PersonaMem 的 profile policy 和 evaluation profile 不允许在运行入口静默改变。
- judge prompt 不包含本次检索到的 memories；BEAM 分数不得阈值化成 binary pass。
