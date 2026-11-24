# Phase 33: Canonical Daily Launcher 与真实验收

状态：ready（2026-11-17）

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 5、6、7、8、11 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md`。
- 工程结构：`docs/architecture/engineering-structure.md`。
- 多数据集架构：`docs/research/multi-dataset-memory-evaluation-architecture.md`。
- 统一路线图：`docs/development/new-evaluation-system-implementation-roadmap.md` Phase 33。
- 前置能力：Phase 25-31 的 canonical bundle、history/query scheduler、Task Protocol、Source
  Adapter、observer、retention、cache metrics 和 reporter 已实现。

## 2. 目标与不变量

目标：

- 把 `multi_dataset_sampling.daily.yml` 真正装配到 `mem2-lme start` 的生产链。
- 启动时重新 materialize LoCoMo、LongMemEval、PersonaMem、BEAM，校验 frozen selection；
  不读取旧 `--dataset longmemeval --samples N` 路径作为替代。
- 一个 history 只 ingest 一次；同一 history 的 query 在独立 job 中执行 search、answer、judge。
- 每个 query 按 canonical family 解析 Task Protocol，并写入 canonical `QueryEvaluation`。
- run 终态生成 `report.json`、`report.md` 和 query/job/selection 审计产物。
- 提供单 history、单 turn、单 query 的隔离 smoke 参数；正式 run 默认完整 materialize。
- 支持进程重启后按 `evaluation_jobs` 继续，不重建已成功 history。

不变量：

- history/query job 的依赖、lease 和终态只由 `EvaluationJobStore` 管理。
- 每个 job 在自己的 Python 子进程中执行；不同 history 的 locator 环境变量和 SUT 进程状态
  不共享。
- history build 完成后才允许 query job claim。
- query 结果只能引用对应 history 的 key→unit 映射；找不到证据映射时保留显式空标注，不伪造相关。
- `selection_digest`、`query_manifest_sha256`、四源 raw input hash、method fingerprint、SUT commit
  在 ingest 前校验；不一致 fail closed。
- answer/judge 的 timeout、retry、缓存状态和 usage 由业务层记录；Gateway 仍只做单次转发。
- 正式结果和 smoke 结果目录隔离；smoke 不得写正式报告或完成 marker。
- worker 数、key、cache、timeout 不进入 method fingerprint；模型、prompt/protocol、数据集
  selection、context profile 和 family mapping 进入身份或 selection digest。

非目标：

- 本 Phase 不实现多模态 asset 执行、coding domain、自动结果发布或 feature campaign 全矩阵。
- 本 Phase 不重新设计 Gateway、cache key、Task Protocol schema 或 memory store schema。
- 本 Phase 不删除历史 run；成功 attempt store 继续保留，失败 run 的 store 由现有 lifecycle 管理。

## 3. 当前事实

- `mem2-lme start` -> `start_nightly.sh` -> `launch.sh`；当前 `launch.sh` 仍初始化旧
  `control.scheduler` 并调用 `scheduler_worker.py --dataset longmemeval --samples`。
- `scheduler_worker.py` 只执行 LongMemEval sample，不理解 canonical history/query job。
- Phase 25-31 已有 `SelectedBenchmarkBundle`、四类 `DatasetSource`、`HistoryQueryScheduler`、
  `EvaluationJobStore`、Task Protocol、`EvalHarness`、memory store lifecycle 和 reporter。
- `work/daily-sampling/daily-v1/manifest.json` 已冻结 390 query、selection digest 和四源 raw hash；
  `queries.jsonl` 仅是可读派生清单，不是启动真源。
- `EvalHarness` 可对单一 scope ingest 多 query，但 `_key2ids` 和 `_unit_sessions` 是实例状态；
  query 子进程必须从 history artifact hydrate。
- 四源原始数据位于远端 `/home/agent-memory/datasets/memory-eval-taxonomy/`；
  LongMemEval cleaned 数据位于现有 `work/formal91p8/data/longmemeval_s_cleaned.json` 或其 frozen
  config 路径。

## 4. 设计与契约

### 4.1 接口和数据

新增 coordinator CLI：

```text
python -m evaluation.scripts.run_canonical_eval
  --exp PATH --run-store PATH --artifact-root PATH
  --run-id ID --run-attempt-id ID --method-fingerprint SHA256
  --deployment-id ID
  --sampling-config PATH --selection-manifest PATH
  --longmemeval-data PATH --locomo-questions PATH --locomo-conversations PATH
  --personamem-root PATH --beam-parquet PATH
  --memory-config PATH
  --workers N --lease-seconds N
  [--smoke-history-events 1 --smoke-queries 1]
```

新增单 job CLI：

```text
python -m evaluation.scripts.canonical_job_worker history
  --job-file PATH --history-artifact PATH --output-dir PATH

python -m evaluation.scripts.canonical_job_worker query
  --job-file PATH --history-artifact PATH --query-artifact PATH --output-dir PATH
```

失败 history 的受控重试入口默认只输出计划；只有显式 `--confirm` 才清理失败 attempt store
并原子重排 history 和 blocked query：

```text
python -m evaluation.scripts.canonical_retry
  --experiment-root PATH --artifact-root PATH --run-store PATH
  --run-id ID --attempt 1 --history-id ID [--confirm]
```

Coordinator 产物：

```text
artifacts/canonical/selection.json
artifacts/canonical/histories/<history_job_id>.json
artifacts/canonical/queries/<query_job_id>.json
artifacts/canonical/history-builds/<history_job_id>.json
artifacts/canonical/query-results/<query_job_id>.json
runtime/canonical-launcher.json
report.json
report.md
```

`selection.json` 保存按 source 分组的 `SelectedBenchmarkBundle`、daily manifest 校验字段和每个
history/query 的 job id。history artifact 包含 `HistoryCase` 和 runtime scope；query artifact 包含
`QueryCase`、source id 和 protocol binding。

### 4.2 身份与 fingerprint

- daily manifest 的 `selection_digest` 和 `query_manifest_sha256` 在 materialize 后重新计算并比对。
- `start_nightly.sh` 把 frozen selection manifest SHA 作为 dataset identity，把 query manifest SHA
  作为 sample-selection identity；不再使用 `samples_subset0.txt`。
- `method_fingerprint` 继续由现有 identity builder 计算；本 Phase 增加并发装配检查和 fingerprint
  对比测试，不新增 runtime 字段。
- smoke 使用独立 run id 和结果目录，不进入 fingerprint 比较。

### 4.3 配置和热更新

新增持久配置：

```text
CANONICAL_SAMPLING_CONFIG=template/evaluation/configs/multi_dataset_sampling.daily.yml
CANONICAL_SELECTION_MANIFEST=work/daily-sampling/daily-v1/manifest.json
LONGMEMEVAL_DATA=<frozen longmemeval_s_cleaned.json>
LOCOMO_QUESTIONS_PATH=<questions.jsonl>
LOCOMO_CONVERSATIONS_PATH=<conversations.jsonl>
PERSONAMEM_ROOT=<PersonaMem-v2-hf root>
BEAM_PARQUET_PATH=<100K parquet>
```

这些字段只决定数据集来源，不允许在一个已 sealed run 内热更新。worker、Gateway concurrency、
key pool、cache mode 和 timeout 仍按现有 runtime policy 处理。

### 4.4 错误、重试和超时

- coordinator 只重试 scheduler claim；history/query 业务失败不在 coordinator 内重发。
- history job 失败：job terminal `failed`，依赖 query 由 scheduler 标记 `blocked`，失败 attempt
  store 使用现有 lifecycle 清理并审计。
- query job 失败：只标记该 query failed；同 history 的其他 query 继续。
- content policy：job 返回 blocked；不得删除成功 history，除非治理结果明确整个 history 不可用。
- answer/judge retry 由 `LLMAdapter` 的业务 CallPolicy 执行；Gateway 最多转发一次。
- history/query 子进程有外层 timeout；超时映射为 job failed，不伪装成业务 answer。

### 4.5 状态、事务和恢复

- coordinator 先原子写 selection/history/query artifacts，再 enqueue jobs。
- history build 成功后才写 history-build artifact 并调用 `EvaluationJobStore.finish(succeeded)`。
- query 成功后才写 query-result artifact 并 finish；相同 bundle 重复启动不重复 enqueue。
- 已 succeeded 的 history/query 不重跑；running lease 过期由 scheduler recover。
- coordinator 仅在所有 job terminal 后生成 report 和 `EXPERIMENT_COMPLETE`；存在 failed/blocked 时
  生成 report 但仍返回非零，除非显式 `--allow-partial`。
- launcher 状态写 `runtime/canonical-launcher.json`，它只作观测投影，不是恢复真源。

### 4.6 迁移和删除

- `launch.sh` 改为启动 canonical coordinator；旧 sample0 scheduler preflight 和
  `scheduler_worker.py` 不再由日常入口调用。
- `samples-file` 从日常入口删除；单 history smoke 使用 `--smoke-*` 参数或隔离环境变量。
- `scheduler_worker.py`、旧 LongMemEval-only `_sample_payload_hashes` 和对应入口测试在 canonical
  run 通过后删除，不保留双路径。
- `run_e2e_eval.py` 可继续保留给显式单数据集诊断，但不得被 `mem2-lme start` 调用。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/control/canonical_launcher.py` | materialize、frozen 校验、artifact 编排、job→subprocess 执行、report 收口 |
| 新增 | `template/evaluation/scripts/run_canonical_eval.py` | coordinator 薄 CLI |
| 新增 | `template/evaluation/scripts/canonical_job_worker.py` | history/query 单 job 子进程入口 |
| 修改 | `template/evaluation/core/harness.py` | 从 history artifact hydrate key→unit 和 session provenance |
| 新增 | `template/evaluation/model_access/task_protocol_runner.py` | Task Protocol answer/judge 装配、usage/cache 捕获和解析 |
| 修改 | `template/evaluation/model_access/__init__.py` | 导出 protocol runner |
| 修改 | `template/evaluation/control/history_query_scheduler.py` | 记录 job 子进程失败分类和可恢复 outcome |
| 修改 | `template/evaluation/metrics/evaluation_report.py` | QueryEvaluation 与 artifact payload 的 canonical 转换 |
| 修改 | `template/runtime_tools/launch.sh` | 启动 canonical coordinator，不再启动旧样例 worker |
| 修改 | `start_nightly.sh` | frozen selection/data 复制、identity 输入和 canonical 参数装配 |
| 修改 | `mem2-lme` | 删除每日 `samples-file` 语义，新增 smoke 参数 |
| 修改 | `config.env.example` | 声明 canonical sampling 与四源路径 |
| 修改 | `README.md` | 新启动、smoke、resume、report 和监控命令 |
| 删除 | 旧 sample-only 入口路径 | canonical run 验收后移除，避免双真源 |

## 6. 实施步骤

1. 先为 frozen selection 校验、history/query artifact、query 不重建 history 和 report 转换写失败测试。
2. 实现 Task Protocol runner 与 `EvalHarness` hydrate，使用 fake model/SUT 验证 usage/cache/parse。
3. 实现单 history build 子进程和单 query eval 子进程；验证同一 history 两个 query 共用一个 store。
4. 实现 coordinator materialize、enqueue、worker subprocess pool、resume 和 report。
5. 接入 `launch.sh`/`start_nightly.sh`，替换旧 sample0 preflight 与 `scheduler_worker.py`。
6. 在远端运行单 history、单 turn、单 query smoke；验证 cache miss/hit、Gateway metrics、report 和恢复。
7. smoke 通过后按 40 workers 启动 daily-v1 正式 run，按目标监控节奏验收。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 四源 materialize 与 frozen digest 一致 | integration | `uv_test python -m unittest tests.integration.evaluation.control.test_canonical_launcher -v` | 真实 adapter 输入和 canonical hash 一起验证 |
| history 只 build 一次，query 独立执行 | integration | 同上 | 临时 SQLite/artifact/子进程 fake worker 可证明依赖和恢复 |
| Task Protocol answer/judge/usage/cache | unit | `uv_test python -m unittest tests.unit.evaluation.model_access.test_task_protocol_runner -v` | 纯 fake adapter 可精确验证 payload 和解析 |
| query result 到 report 不混合 source/arm | integration | `uv_test python -m unittest tests.integration.evaluation.metrics.test_canonical_report_conversion -v` | 包含 canonical bundle 和 QueryEvaluation 文件边界 |
| launch 参数冻结和 smoke 隔离 | unit/shell | `bash -n` 加 launcher 单元测试 | 不启动真实服务即可验证命令装配 |
| 真实 add/search/answer/judge/cache | e2e | 远端隔离 smoke | 只有部署边界能证明真实 SUT/Gateway 全链路 |

Phase 收尾验证：

```bash
uv_test python -m unittest \
  tests.unit.evaluation.model_access.test_task_protocol_runner \
  tests.integration.evaluation.control.test_canonical_launcher \
  tests.integration.evaluation.metrics.test_canonical_report_conversion -v
uv_test python -m unittest discover -s tests -v
bash -n mem2-lme doctor.sh infra.sh start_nightly.sh status.sh stop.sh \
  template/runtime_tools/*.sh
git diff --check
```

## 8. 验收与回滚

- 行为验收：`mem2-lme start` 使用 daily-v1 四源 bundle；一个 history 只 ingest 一次；report
  按 source/family/protocol 分组。
- smoke 验收：单 turn 对话可完成写入、检索、answer、judge、cache miss→hit、usage 和 report。
- 数据验收：selection digest、raw hash、SUT commit、method fingerprint 和 deployment identity 可追溯。
- 恢复验收：终止 coordinator 后重启，不重建 succeeded history，只补 queued/running query。
- 性能验收：40 worker 下 Gateway 全局并发不超过 40，单 key inflight 不超过 10，RPM 不超过 1200。
- 回滚：停止 canonical run，保留 RunStore/artifact/cache；恢复使用已 sealed deployment，不修改运行中
  文件。代码回滚只删除 canonical launcher 装配，不影响 Gateway 和历史结果。

## 9. 风险与未决事项

- 风险：BEAM/PersonaMem 部分样本没有可直接 judge 的 gold；协议必须把无法判分样本标为
  excluded/quarantined，而不是伪造零分。
- 风险：四源完整 materialize 的峰值内存和 artifact 体积较大；必须逐 source 写 artifact，不能把
  所有 history events 常驻一个 report payload。
- 未决事项：无。
