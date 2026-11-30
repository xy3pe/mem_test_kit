# Evaluation 模块

`template/evaluation/` 是评测控制面和 canonical 多数据集数据面。代码部署后该目录映射为
部署根目录下的 `evaluation/`，CLI 通过 `python -m evaluation.scripts.<command>` 运行。

## 1. 当前架构

Jiuwen 三组配置可在仓库根目录生成（通过根 AGENTS 的 `uv_test` 环境）：

```bash
uv_test python template/evaluation/scripts/prepare_jiuwen_arms.py \
  --schema /absolute/path/to/entity_schema.json \
  --output work/local-daily-v1/jiuwen-arms
```

生成 `jiuwen-st.yml`、`jiuwen-st-rewrite.yml`、`jiuwen-raw.yml` 与冻结 Schema 副本。
A/B 的 infer、schema、temporal 均为 true，rewrite 分别 false/true；C 均为 false，
使用原生 keyword classifier 避免 raw 默认路径调用 LLM。字符串 true/false 在 canonical
加载时转换为布尔值，组件覆盖与 arm 冲突直接失败。配置生成不启动测评。

每个新 deployment 应将对应配置保存为 `evaluation/configs/longmemeval_0804.yml`，同时放置
其引用的 `entity_schema.json`，重新生成 method identity；CLI 拒绝配置与冻结身份不符。
B 是仅检索的实验组。启动时同时传入 A 的 state root 和 run id：

```bash
python -m evaluation.scripts.run_canonical_eval ... \
  --memory-config evaluation/configs/jiuwen-st-rewrite.yml \
  --reuse-result-root /absolute/path/to/arm-a/state \
  --reuse-run-id <source-run-id>
```

B 的 history job 不调用 Add；它逐 history 校验 A 的 terminal run、成功 job、输入 hash、
sealed manifest、unit 内容、SUT commit、scope 和三个 live backend，再把 source build
以带 hash 的只读复用记录写入 B artifact。B 的 query job 恢复 source scope/locators 后执行
真实 Search、Answer 和 Judge。source run 可因少量失败处于 `failed`，但只有成功的
A history 可被复用，对应失败 history 的 B query 会被阻断。B 报告分别列出 inherited A
construction cost、B query cost 和按 stage 分组的 token/upstream/cache/latency。

三组完成后生成统一结果：

```bash
python -m evaluation.scripts.compare_canonical_runs \
  --arm A=/absolute/path/to/arm-a/state/experiment \
  --arm B=/absolute/path/to/arm-b/state/experiment \
  --arm C=/absolute/path/to/arm-c/state/experiment \
  --output-json /absolute/path/to/comparison.json \
  --output-markdown /absolute/path/to/comparison.md
```

对比器拒绝 selection、query manifest 或 frozen manifest 不一致的 report。

```text
YAML sampling config
  -> benchmark.source.SourceRegistry
  -> LongMemEval / LoCoMo Refined / PersonaMem / BEAM adapters
  -> contracts.benchmark BenchmarkBundle
  -> benchmark.selection query-first selection
  -> contracts.benchmark SelectedBenchmarkBundle
  -> control.canonical_launcher
       history_build jobs
       query_eval jobs
  -> sut SUT Adapter + Observer
  -> model_access TaskProtocolRunner
  -> model_access.dataset_protocols source-native protocols
  -> metrics.evaluation_report
```

关键边界：

- `benchmark` 只读取和归一化数据，不调用 SUT、模型、Gateway 或 RunStore。
- `selection` 只按 family quota 选择 query 和复用 history，不执行评测。
- `control` 负责 run、history/query job、lease、resume、finalize 和报告装配。
- `model_access` 独占业务 attempt、timeout、retry、backoff、错误分类和模型调用审计。
- `gateway` 只做认证、准入、key 调度、单次转发和 response cache。
- `sut` 只封装 JiuwenMemory 公共 API，并通过 observer 采集内部观测。
- `storage` 提供 ArtifactStore、RunStore 和 SQLite transaction/lease。
- `metrics` 只聚合 artifact，不成为第二份运行状态。

## 2. 模块地图

| 模块 | 职责 | 主要入口 |
| --- | --- | --- |
| `contracts/` | history/query、identity、event、protocol、memory-store schema | `contracts/benchmark.py`、`contracts/task_protocol.py` |
| `benchmark/` | Source Registry、dataset adapters、family mapping、query-first selection | `benchmark/source.py`、`benchmark/selection.py` |
| `control/` | canonical launcher、history/query scheduler、identity、finalize、replay | `control/canonical_launcher.py` |
| `model_access/` | LLM/Embedding adapter、Task Protocol runner、QA adapter factory | `model_access/task_protocol_runner.py` |
| `storage/` | artifact、RunStore、evaluation jobs、turn checkpoint | `storage/run_store.py`、`storage/evaluation_jobs.py` |
| `sut/` | JiuwenMemory、MemOS LoCoMo 和 schema-temporal adapter | `sut/harness.py`、`sut/schema_temporal.py` |
| `metrics/` | IR、session、QA、usage、多数据集 report | `metrics/evaluation_report.py` |
| `scripts/` | 薄 CLI 和组件装配 | `scripts/run_canonical_eval.py` |
| `smoke_test/` | 独立 smoke fixture | `smoke_test/` |

新逻辑不进入迁移期 `core/`；`core/` 只保留尚未被替换的旧 sample pipeline 组件。

## 3. 支持的数据集与协议

| Source ID | Adapter | Context profile | Evaluation profile |
| --- | --- | --- | --- |
| `longmemeval` | `benchmark/longmemeval_source.py` | `longmemeval_s` | `longmemeval-cleaned-2025-09` |
| `locomo_refined` | `benchmark/locomo_refined_source.py` | `full` | `locomo-refined-v1.0.0` |
| `personamem` | `benchmark/personamem_source.py` | `32k` | `personamem-v2-official-mcq` |
| `beam` | `benchmark/beam_source.py` | `100k` | `beam-b2da22e-official-rubric` |

协议由 `model_access/dataset_protocols/registry.py` 按
`(source_id, evaluation_profile_id, qa_prompt_profile_id)` 精确解析。未知组合直接失败，
不存在通用 13 类短 prompt 的 formal fallback。

LongMemEval 和 LoCoMo Refined 的 canonical answer/judge prompt 与 JiuwenMemory
`evaluation/longmemeval`、`evaluation/locomo` 对齐，并有固定 SHA256 测试防止漂移。
PersonaMem 和 BEAM 的 `daily-native-v1` 继续使用各自来源原生 prompt。

同一数据集还支持 `aml-competition-v1`，冻结来源为
`AML-memory/agent-memory-leaderboard@44c725793fec72b9c9e90a1e85cc1093377d39c8`。
PersonaMem 的 MCQ/open-ended 两个 evaluation profile 都支持 daily 和 AML，因此四数据集共注册
10 个正式组合。AML 只改变 Answer/Judge 口径与执行结构，不改变 retrieval、cutoff、模型或
Gateway policy。

## 4. Sampling 配置

正式 daily 配置：

```text
configs/multi_dataset_sampling.daily.yml
```

最小结构：

```yaml
sampling:
  selection_key: daily-v1
  sources:
    longmemeval:
      context_profile_id: longmemeval_s
      options:
        evaluation_profile: longmemeval-cleaned-2025-09
        qa_prompt_profile: daily-native-v1
      family_query_quotas:
        single_fact_recall: 10
        temporal_reasoning: 10
```

规则：

- `selection_key` 必须稳定，不能按运行日期生成。
- 每个 source 必须显式写 `qa_prompt_profile`；缺失、未知或 source 不支持时 fail closed。
- `family_query_quotas` 是 query 配额，不是 history 数量。
- 候选 query 不足时 fail closed。
- 同一 history 的多个 query 只构建一次 memory store。
- 相同 source、配置和算法版本必须产生相同 selection digest。
- daily 配置共 390 条 query：LoCoMo 60、LongMemEval 70、PersonaMem 100、BEAM 160。

可用配置：

| 用途 | 文件 | `qa_prompt_profile` |
| --- | --- | --- |
| 日常测评 | `configs/multi_dataset_sampling.daily.yml` | `daily-native-v1` |
| AML 竞赛口径 | `configs/multi_dataset_sampling.aml-competition.yml` | `aml-competition-v1` |

日测与 AML 使用不同 `selection_key` 和 query identity。切换 profile 后必须新建 run，不能续跑或
复用另一口径的 completed job/cache result。

## 5. 主要 CLI

在 sealed deployment 中执行：

规范要求先以 `--prepare-only` 物化并校验 frozen selection，再启动 worker：

```bash
export PYTHONPATH=/path/to/deployment
$PYTHON_BIN -m evaluation.scripts.run_canonical_eval \
  --exp /path/to/run \
  --run-store /path/to/run/runtime/run_store.sqlite3 \
  --artifact-root /path/to/run/artifacts \
  --run-id RUN_ID --attempt-id 1 \
  --identity-file /path/to/.release/identity.json \
  --sampling-config /path/to/evaluation/configs/multi_dataset_sampling.daily.yml \
  --selection-manifest /path/to/daily-v1/manifest.json \
  --longmemeval-data /path/to/longmemeval_s_cleaned.json \
  --locomo-questions /path/to/questions.jsonl \
  --locomo-conversations /path/to/conversations.jsonl \
  --personamem-root /path/to/PersonaMem-v2-hf \
  --beam-parquet /path/to/100K.parquet \
  --sut-config /path/to/evaluation/configs/sut.jiuwen.yml \
  --evaluator-config /path/to/evaluation/configs/evaluator.comparison.yml \
  --memory-config /path/to/evaluation/configs/longmemeval_0804.yml \
  --workers 40 --prepare-only
```

Jiuwen 配置使用本次 release 的实际 commit 与语义摘要；第三方的固定模板为
`sut.resurface.yml`、`sut.mnemotree.yml`、`sut.starwing.yml`，已绑定原生服务的语义摘要，
服务 identity 不一致会拒绝启动任务。安装、服务、冻结 A/B/C 数据和端到端 smoke 见
[第三方统一模型运行指南](../../docs/development/third-party-sut-comparison.md)。

`identity.json` 必须使用与这次 `--selection-manifest` 对应的
`--sample-selection-sha256` 构建；launcher 会验证该绑定，并从 identity 读取
`method_fingerprint` 和 `runtime_deployment_id`。

检查 `selection.json`、history/query 数和 raw input hash 后，去掉 `--prepare-only` 才启动 job。
需要真实启动、smoke 参数和恢复流程时，以
[Phase 33](../../docs/development/phase-33-feature-campaign-formal-acceptance.md) 为准。


```bash
export PYTHONPATH=/path/to/deployment
$PYTHON_BIN -m evaluation.scripts.run_canonical_eval --help
$PYTHON_BIN -m evaluation.scripts.canonical_job_worker --help
$PYTHON_BIN -m evaluation.scripts.canonical_retry --help
$PYTHON_BIN -m evaluation.scripts.run_qa_cutoff_replay --help
$PYTHON_BIN -m evaluation.scripts.export_qa_replay_report --help
$PYTHON_BIN -m evaluation.scripts.evalctl --help
```

职责：

- `run_canonical_eval`：物化四源、校验 frozen selection、enqueue history/query jobs、执行并生成报告。
- `canonical_job_worker`：只执行一个 history build 或一个 query eval 子进程。
- `canonical_retry`：对 terminal run 的失败 job 做只读预览或显式重排。
- `run_qa_cutoff_replay`：复用固定 construction/retrieval，重跑 Answer/Judge。
- `export_qa_replay_report`：把 replay 结果导出为统一 JSON、Markdown、CSV 和详情 JSONL。
- `evalctl`：RunStore、scheduler、Gateway、campaign、doctor 和 memory-store 运维入口。

## 6. Canonical 产物

```text
<run>/artifacts/canonical/selection.json
<run>/artifacts/canonical/histories/<history-id>.json
<run>/artifacts/canonical/queries/<query-id>.json
<run>/artifacts/canonical/history-builds/<history-id>.json
<run>/artifacts/canonical/query-results/<query-id>.json
<run>/runtime/canonical-launcher.json
<run>/runtime/run_store.sqlite3
<run>/report.json
<run>/report.md
<run>/EXPERIMENT_COMPLETE
```

`canonical-launcher.json` 和 RunStore projection 都是观测/恢复状态；artifact file + hash 是内容权威。
只有所有 job 终态成功时才写 `EXPERIMENT_COMPLETE`。`--allow-partial` 只允许生成部分报告，不能把
failed/blocked 结果改成 formal 成功。

## 7. QA Replay

QA replay 与 formal run 隔离：

```text
source run
  -> stored ranked units + history-build content
  -> selected cutoffs
  -> source-native Answer / Judge
  -> <replay>/topN/report.json + report.md
  -> REPLAY_COMPLETE
```

不重建记忆、不重新检索，也不覆盖源 run。每档读取独立的 `query/N` retrieval snapshot
并校验 SHA256。旧 schema 源需要先通过 `prepare_qa_replay_source` 生成隔离的 schema 4
retrieval source。

Schema Temporal 全量 run 使用 `run_qa_cutoff_replay --ranked-snapshot`，
并传入冻结的 `--sampling-config`、`--selection-manifest`、`--locomo-questions`
和 `--locomo-conversations`。指定 `--cutoffs 10,20,50,100,200` 重跑五档，
只使用原 Search 快照。缺快照的题记录在 replay manifest；报告按数据集和 K 分开，
准确率分母为实际成功评分题。源 run 保持只读。

## 8. 扩展新数据集

新增数据集至少需要：

1. 实现 `DatasetSource`，把原始记录转换为 `BenchmarkBundle`。
2. 在 launcher 装配处显式注册 source；禁止动态插件扫描。
3. 声明 family、context profiles、source version 和原始输入 hash。
4. 实现 `(source_id, evaluation_profile, qa_prompt_profile)` 对应的
   answer/judge/score protocol，并显式定义支持的 prompt profile。
5. 更新 sampling YAML、frozen manifest 生成流程、文档和最小 fixture。

YAML 只能选择已实现的 source/profile，不能单独定义新的数据解析逻辑。

## 9. 测试

Python 测试统一使用根 `AGENTS.md` 定义的 `uv_test` 环境：

```bash
uv_test python -m unittest discover -s tests/unit/evaluation -v
uv_test python -m unittest discover -s tests/integration/evaluation -v
uv_test python -m unittest discover -s tests/e2e/evaluation -v
uv_test python -m pytest template/evaluation/smoke_test
```

单元测试不得访问真实网络、真实模型或真实 Redis/ES/Milvus。进程、SQLite、HTTP 和协议边界使用
临时目录或 fake upstream。
