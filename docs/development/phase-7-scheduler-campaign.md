# Phase 7: Scheduler 与 Campaign

状态：implemented（2026-10-26）

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.2、4.8、4.10、6、7、8、12 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 12 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3、4、5、7-10 节。
- 前置 Phase：Phase 0 的 contracts、ArtifactStore、RunStore；Phase 1 的四层身份；Phase 2 的
  business attempt；Phase 3 的共享 Gateway；Phase 4 的 response cache；Phase 5 的 Stage
  checkpoint、RunStore、SUT adapter 和 retained memory store；Phase 6 的 run mode 隔离接口。

## 2. 目标与不变量

目标：

- 用 RunStore 持久 job 替代 `run_affinity.py` 的内存 lane 队列和 `SHARD_DONE` 完成标记。
- 提供 lease、idempotency、priority、bounded queue、tail policy、pause/drain/cancel/resume 和
  worker crash recovery。
- 提供 Campaign Controller 的 active-run admission、总 worker 上限、per-run worker budget、
  priority/fairness 和 warm-cache 准入。
- worker 只调用一个 sample attempt；失败重试通过 scheduler 事务生成下一 attempt job。
- 正式启动入口只装配并调用 control CLI；RunStore job/task 是调度和恢复的唯一状态真源。

必须保持的不变量：

- 所有 worker 共享同一个 LLM Gateway 和 Embedding Gateway；scheduler/campaign 不读取 key、
  不绑定 key、不计算 provider 并发。
- Cache hit 由 Gateway 在 worker 发起请求后判定，不占 scheduler worker budget，也不占 provider
  capacity。
- 同一 `(run_id, sample_id, sample_attempt, kind)` 只有一个 job；重复 enqueue 是幂等操作。
- 一个 queued job 同一时刻最多由一个有效 lease owner 执行；过期 lease 的旧 owner 不能完成 job。
- `pause` 只阻止新 claim，在飞 job 继续完成；`drain` 阻止新 claim 并等待在飞清零；
  `cancel` 取消 queued jobs，在飞 job 可完成但不能派发后继 attempt。
- `resume` 只恢复 paused/draining run；cancelled run 不可 resume。
- 所有 run 的 RunStore、artifact、报告、marker、SUT scope 和 memory store 隔离。
- 一个 run 的 pause/drain/cancel 不修改另一个 run 的 schedule。
- `method_fingerprint` 不包含 scheduler、worker、priority、queue、lease 或 campaign 参数。
- 不再使用 `SHARD_DONE`、`AFFINITY_MODE` 或 `run_affinity.py` 决定新 run 的完成和恢复。

非目标：

- 不实现跨进程 dedup singleflight。
- 不扫描全量 extraction cache 生成精确覆盖率；Campaign 使用显式 cache readiness 输入，未知时
  fail closed。
- 不在 scheduler 中实现 token pool、provider RPM/TPM、Gateway admission 或 upstream retry。
- 不新增 Redis、Postgres、Kafka、消息队列或独立 scheduler 服务。
- 不迁移旧 run 的 marker 或旧 affinity 队列。

## 3. 实现后入口

```text
start_nightly.sh
-> template/runtime_tools/launch.sh
-> evalctl scheduler init/enqueue/status/configure
-> evaluation/scripts/scheduler_worker.py
-> evaluation/scripts/run_e2e_eval.py
-> evaluation.control.sample_pipeline.SamplePipeline
-> evalctl scheduler finalize
```

- RunStore 的 `run_schedules` 和 `scheduler_jobs` 是唯一调度/恢复事实源；job id 同时作为 task id。
- `launch.sh` 只做 identity、Gateway、初始化、enqueue 和进程启动；不再运行 affinity lane queue。
- sample 终态由 `scheduler_worker.py` 调用 Stage pipeline、attempt 校验和 canonical sample 发布后提交。
- `finalize.sh` 只 source `run.env` 并调用 `evalctl scheduler finalize`；不存在 shell recovery round。
- Campaign Controller 通过 `evalctl campaign plan/apply` 分配 worker budget，不启动 Gateway。
- 旧 `run_affinity.py`、`run_shard.sh`、attempt 工具和 `SHARD_DONE` 状态源已删除。

## 4. 设计与契约

### 4.1 RunStore schema

新增两张表，均在 run 自己的 RunStore 内：

```text
run_schedules
  run_id             PK
  state              running | paused | draining | cancelled
  max_workers        per-run worker budget
  queue_limit        maximum queued+running jobs
  priority           scheduler ordering priority, larger first
  max_attempts       total sample attempt jobs allowed
  created_at
  updated_at

scheduler_jobs
  job_id             PK; canonical run/sample/attempt/kind digest
  run_id
  sample_id
  sample_attempt
  kind
  status             queued | running | succeeded | failed | blocked | cancelled
  priority
  payload_sha256
  available_at
  lease_owner
  lease_token
  lease_epoch
  lease_expires_at
  created_at
  updated_at
  UNIQUE(run_id, sample_id, sample_attempt, kind)
```

job id 同时作为 `tasks.task_id`。enqueue 在同一个 SQLite transaction 中 upsert pending task；
claim 写 running task；finish 写终态 task。这样 `run_status()`、sample pipeline 和 scheduler
不会形成第三个状态源。

### 4.2 Scheduler API

`evaluation.control.scheduler.Scheduler`：

```text
configure(max_workers, queue_limit, priority, max_attempts)
enqueue(sample_ids, payload_sha256, tail_sample_ids=())
claim(worker_id, lease_seconds) -> SchedulerJob | None
renew(job, lease_seconds)
finish(job, status, failure_class="") -> FinishResult
recover_expired()
pause()
drain()
cancel()
resume()
status()
```

排序规则：

1. schedule 必须为 `running`。
2. 过期 running job 先在同一 claim transaction 内回到 queued，保留 attempt 和 payload。
3. 只有 `available_at <= now` 的 queued job 可 claim。
4. 高 priority 在前；同 priority 按 `created_at, sample_id, job_id`。
5. tail sample 使用较低 priority，不改变 sample 数据或方法论。
6. claim 受 run 的有效 running job 数量与 `max_workers` 限制。

失败重试：

- `blocked` 是终态，不重试。
- `failed` 在 `sample_attempt < max_attempts` 时，于 finish transaction 中创建
  `sample_attempt + 1` 的 queued job。
- `cancel` 后终态 job 不创建后续 attempt。
- retry 计数来自 scheduler job，不由 shell recovery round 再生。

### 4.3 Campaign API

`evaluation.control.campaign` 输入 campaign policy 和 run admission descriptors，输出纯 allocation：

```text
CampaignPolicy(max_active_runs, total_workers)
CampaignRun(run_id, priority, requested_workers, cache_ready, cache_hit_estimate,
            cold_cache_authorized, llm_gateway_url, embedding_gateway_url)
CampaignPlan(admitted, rejected, per_run_workers, total_workers, gateways)
```

规则：

- 所有 admitted run 必须声明完全相同的 LLM/Embedding Gateway URL。
- `cache_ready=false` 或 `cache_hit_estimate is None` 的 run 默认拒绝进入 warm-cache campaign；
  `cold_cache_authorized=true` 才可 admitted，并在 plan 中显式标记。
- active run 按 priority、run_id 确定性选择，不超过 `max_active_runs`。
- worker budget 在 admitted runs 间 round-robin 分配，单 run 不超过 requested budget，总和不超
  `total_workers`。
- 每个 admitted run 至少获得 1 个 worker；可用 run 数超过 `total_workers` 时，按 priority/run_id
  接纳前 `min(max_active_runs, total_workers)` 个 run，其余以 `total_worker_limit` 拒绝。
- controller 只把 budget 写入各自 `run_schedules.max_workers`；不启动 per-run Gateway，不产生
  provider quota。

### 4.4 Worker 执行

`scheduler_worker.py` 只做参数解析、环境装配和 control API 调用。worker：

1. claim 一个 sample attempt job。
2. 为该 attempt 生成独立 Redis database、ES indexes、Milvus collections 和 artifact 目录。
3. 调用一次 `run_e2e_eval.py`；取消由外部进程信号处理，不在业务代码中加隐式 retry。
4. rc=86 记为 blocked；成功但 finalize/validate 失败或非零 rc 记为 failed。
5. 成功后依次执行 retrieval health、attempt manifest、`validate_sample_attempt`、
   `prepare_completed_sample` 和 `publish_completed_sample`。
6. 用 lease token 调 `finish`；旧 lease 的 finish fail closed。

worker 的线程数来自 scheduler/campaign budget。线程只代表 sample 进程槽位，不绑定 API key。

### 4.5 状态与事务

- configure、enqueue、claim、finish、pause/drain/cancel/resume 都使用短 `BEGIN IMMEDIATE`。
- claim/finish 使用 job lease token + epoch；过期 owner 不能写终态。
- `drain` 不等待；调用方通过 `status()` 观察 `queued=0, running=0`。
- `cancel` 只把 queued jobs 置 cancelled；running jobs 保持 running，由 worker 完成或 lease 过期。
- sample Stage 和 memory store 事务继续由 Phase 5 的 StageExecutor/lifecycle 负责。
- finalize 只读取 scheduler projection 和 RunStore Stage 状态，不反向读取 marker。

`finalize.sh` 只 source 冻结的 `run.env` 并执行一次
`evalctl scheduler finalize`。以下动作全部由 `evaluation.control.finalize` 编排：

1. recover expired lease 并等待 scheduler terminal。
2. 从 RunStore projection 生成 stage summary，并对 expected samples 做严格完整性检查。
   在生成 summary 前，按每个 sample 的最高 `sample_attempt` 检查 scheduler 终态；历史 failed
   attempt 可被后续 succeeded attempt 取代，但最新 failed/blocked/cancelled 必须阻止 finalize。
3. 校验 RunStore Stage artifact，生成 canonical artifact manifest、最终 hash 和完成 marker。
4. 更新 nightly state、执行可选发布，并在退出前停止本 run 的 Gateway/Redis 进程。

任何失败都写 `EXPERIMENT_FAILED`、把 RunStore run 和 nightly state 标为 failed；成功 marker 只能在
全部校验和 canonical freeze 完成后写入。

### 4.6 身份与 fingerprint

- scheduler、campaign、worker budget、priority、queue limit、lease、pause/drain/cancel 状态全部是
  runtime policy/state，不进入 `method_fingerprint`。
- Gateway URL 是 deployment identity 的既有输入，不由 campaign 改写。
- job payload hash 只用于审计和 idempotency 检查，不替代 method fingerprint。
- Phase 7 不改变 prompt、模型、reasoning、token 语义、数据集或评分代码。
- `SCHEDULER_MAX_ATTEMPTS` 只控制同一 sample 的 scheduler job attempt，不属于 provider policy，也不
  用于 `ProviderPolicy.business_attempts`。
- LLM business attempt 预算按 stage 从 canonical method config 读取，作为 LLM provider policy 的
  stage-to-attempt mapping；embedding 使用自己的 attempt 预算。旧 `SAMPLE_ATTEMPTS` 配置删除，
  不再承载模型调用或 sample 重试语义。

### 4.7 配置和热更新

新增运维配置：

```text
SCHEDULER_MAX_WORKERS=32
SCHEDULER_QUEUE_LIMIT=2048
SCHEDULER_LEASE_SECONDS=43200
CAMPAIGN_MAX_ACTIVE_RUNS=4
CAMPAIGN_TOTAL_WORKERS=32
```

- 默认值写入 `config.env.example` 和部署 `run.env`。
- `max_workers` 可通过 `evalctl scheduler configure` 在 run 未 terminal 时调整；降低预算只阻止新
  claim，不杀死在飞 worker。
- 其他 scheduler 参数通过 CLI 显式传入，不进入 method fingerprint。
- campaign 配置只在 controller 启动时读取；不热改正在运行的 allocation。

### 4.8 错误、超时和退出码

- SQLite busy/lease conflict 是 control 错误，不转成模型 retry。
- expired lease 由下一次 claim 或显式 `recover` 回队列；不创建重复 job。
- worker 子进程 timeout 由 worker CLI 参数控制；超时记为 failed，由 scheduler 决定是否下一 attempt。
- `evalctl scheduler claim` 使用退出码 `0` 返回 job，`1` 表示当前没有可 claim job；
  配置/事务错误返回 `2`。
- `scheduler finish` 遇到 stale lease 返回非零，不覆盖其他 owner 的终态。

### 4.9 迁移和删除

- `run_affinity.py` 删除，由 `scheduler_worker.py` 替代。
- `run_shard.sh`、`finalize_attempt.py`、`validate_sample.py`、`check_attempt_health.py` 中的
  sample attempt/finalize 逻辑迁入 `evaluation.control.finalize` 和 control CLI；旧脚本删除。
- `finalize.sh` 改为薄包装，只调用 `evalctl scheduler finalize`。
- `launch.sh` 不再写 `SHARD_DONE`，不再启动 affinity/finalizer shell 组合，改为启动 scheduler
  worker 和 finalize CLI。
- `status.sh`/`metrics.sh`/`project_mem2_state` 的进度读取改为 RunStore scheduler projection；
  `SHARD_DONE` 不再参与新 run 判断。
- `tests/test_affinity_scheduler.py` 删除，测试迁入
  `tests/unit/evaluation/control/` 和 `tests/integration/evaluation/control/`。
- 旧 sealed run 继续由其 sealed deployment 运行，不迁移 marker、queue 或状态。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/control/scheduler.py` | persistent job queue、lease、控制命令和 worker pool |
| 新增 | `template/evaluation/control/campaign.py` | active-run admission、worker budget 和 gateway 一致性 |
| 新增 | `template/evaluation/control/finalize.py` | attempt manifest、artifact validation、scheduler finalize gate |
| 新增 | `template/evaluation/metrics/run_summary.py` | 从 RunStore projection 生成 stage summary |
| 新增 | `template/evaluation/storage/canonical_artifacts.py` | 生成 canonical artifact manifest 和最终 hash |
| 新增 | `template/evaluation/scripts/scheduler_worker.py` | 薄 worker CLI、环境装配和 sample 子进程执行 |
| 新增 | `tests/integration/evaluation/control/test_launch_resume_contract.py` | 验证 resume 使用新 worker budget/skip 参数且不改写冻结身份文件 |
| 修改 | `template/evaluation/scripts/evalctl.py` | scheduler/campaign/finalize 子命令 |
| 修改 | `template/evaluation/storage/run_store.py` | schedules/jobs schema 和原子控制 API |
| 修改 | `template/evaluation/control/run_status.py` | scheduler projection 状态和 sample 状态查询 |
| 修改 | `template/runtime_tools/launch.sh` | 启动新 scheduler/finalizer，删除 affinity/recovery shell 状态 |
| 修改 | `template/runtime_tools/finalize.sh` | 只调用 control CLI |
| 修改 | `template/evaluation/contracts/specs.py` | provider policy 保存 stage 级 business attempt 预算 |
| 修改 | `template/evaluation/control/identity.py` | 从 canonical method config 构造 provider policy |
| 修改 | `config.env.example` | scheduler/campaign 默认配置 |
| 修改 | `README.md`、canonical docs、模块 `AGENTS.md` | 新操作入口和边界 |
| 删除 | `template/runtime_tools/run_affinity.py` | 被 persistent scheduler 替代 |
| 删除 | `template/runtime_tools/run_shard.sh` | sample attempt 逻辑迁入 control/worker |
| 删除 | `template/runtime_tools/finalize_attempt.py` | 迁入 `control/finalize.py` |
| 删除 | `template/runtime_tools/validate_sample.py` | 迁入 `control/finalize.py` |
| 删除 | `template/runtime_tools/check_attempt_health.py` | 迁入 `control/finalize.py` |
| 删除 | `tests/test_affinity_scheduler.py` | 被 scheduler/campaign 目标测试替代 |
| 删除 | `template/runtime_tools/summarize.py` | 迁入 `evaluation.metrics.run_summary` |
| 删除 | `template/runtime_tools/freeze_canonical_artifacts.py` | 迁入 `evaluation.storage.canonical_artifacts` |
| 重写 | `docs/development/manual-two-phase-sample-checkpoint.md` | 改为 persistent scheduler 人工 checkpoint、边界和部署 smoke，不再使用 affinity/marker |

## 6. 实施步骤

1. 先写 scheduler lease/idempotency/backpressure/tail、campaign admission/allocation 和
   finalize 迁移测试，确认当前缺失行为失败。
2. 扩展 RunStore schema 和事务化 schedule/job API。
3. 实现 Scheduler 状态机、worker pool 和 expired lease recovery。
4. 实现 Campaign plan 和 apply budget，并拒绝 0-worker admitted run。
5. 迁移 attempt manifest、health check、sample validation 和 finalize gate 到
   `evaluation.control.finalize`。
6. 扩展 `evalctl` 并实现 `scheduler_worker.py`。
7. 接通 `launch.sh`、`finalize.sh` 和新入口，删除 affinity、shard 和旧 finalize 逻辑。
8. 从 canonical method config 构造 stage 级 provider business attempt policy，删除旧
   `SAMPLE_ATTEMPTS` 身份输入。
9. 更新 status/metrics/health 读取路径，迁移旧测试。
10. 更新 canonical docs、Phase checklist、README 和模块 `AGENTS.md`。
11. 重写两阶段 manual checkpoint runbook：保留 persistent scheduler 的 phase manifest、幂等 enqueue 和 smoke，删除旧 affinity/marker 操作，并明确自动启动器尚不支持 selective enqueue。
12. 运行相关测试、全量 unittest、smoke、shell syntax 和文档检查。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 重复 enqueue 不产生重复 job | integration | `tests/integration/evaluation/control/test_scheduler_lease.py` | 验证 SQLite 唯一约束和事务幂等 |
| stale owner 不能 finish | integration | `test_scheduler_lease.py` | 验证 lease token/epoch 的 fencing |
| 过期 running job 可恢复且不丢 attempt | integration | `test_scheduler_lease.py` | 直接覆盖 crash recovery |
| queue limit 拒绝超额 enqueue | unit/integration | `test_scheduler_backpressure.py` | 验证有界队列和明确错误 |
| tail sample 延后、高 priority 优先 | integration | `test_scheduler_tail.py` | 验证 claim 顺序稳定 |
| pause/drain/cancel 隔离在飞 job | integration | `test_scheduler_pause_drain.py` | 验证状态转换和不丢结果 |
| 一个 run pause 不影响另一个 run | integration | `test_parallel_runs.py` | 验证 RunStore 和 schedule 隔离 |
| Campaign 不超 active/total/per-run budget | unit | `test_campaign_admission.py` | 纯分配规则可完全覆盖 |
| total worker 不足时不接纳 0-worker run | unit | `test_campaign_admission.py` | 防止 plan/apply 生成非法 scheduler budget |
| 冷 cache 无授权拒绝、共享 Gateway 校验 | unit | `test_campaign_admission.py` | 验证 fail-closed admission |
| 新入口不读取 SHARD_DONE/run_affinity | integration | `test_parallel_runs.py` + shell grep | 验证旧状态源和旧入口已删除 |
| failed job 自动生成下一 attempt | integration | `test_scheduler_lease.py` | 验证重试由 scheduler 而非 shell 产生 |
| resume 可用新 worker budget 和 skip 参数 | integration | `test_launch_resume_contract.py` | 验证 source 冻结 `run.env` 前后正确捕获/恢复运维控制 |
| finalizer 成功 marker 晚于完整校验和 freeze | integration | `test_scheduler_finalize.py` | 验证不能从 partial summary 伪造完成 |
| 历史 failed 被后续 success 取代后可 finalize | integration | `test_scheduler_finalize.py` | 防止 run-level failed counter 错杀已重试成功样本 |
| 最新 failed attempt 在 summary/freeze 前阻断 finalize | integration | `test_scheduler_finalize.py` | 防止 partial artifact 被冻结或写出成功 marker |
| sample retry 与 provider business attempts 分离 | unit | `test_identity.py` | 验证两套 retry 预算不混用 |

Phase 收尾验证：

```bash
uv_test python -m unittest discover -s tests/unit/evaluation/control -v
uv_test python -m unittest discover -s tests/integration/evaluation/control -v
uv_test python -m unittest discover -s tests -v
uv_test python -m pytest template/evaluation/smoke_test
for f in mem2-lme doctor.sh host_storage.sh infra.sh metrics.sh report.sh \
  schedule.sh setup.sh start_nightly.sh status.sh stop.sh \
  template/runtime_tools/*.sh; do bash -n "$f" || exit 1; done
```

## 8. 验收与回滚

- 行为验收：新 run 的 sample 由 persistent scheduler claim/finish；pause/drain/cancel/resume 可查询；
  worker crash 后可重新 claim；tail/priority 顺序稳定。
- 数据/状态验收：job、task、Stage 和 sample acceptance 在同一 RunStore；重复 enqueue 不重复执行；
  cancelled queued job 不运行；成功 sample 不因 resume 重跑。
- 并行验收：Campaign plan 不超过 active/total/per-run 三个上限；两个 run 使用同一 Gateway URL，
  RunStore/artifact/SUT scope 不混写；一个 run pause 不改变另一个 run。
- 性能验收：32 worker 只改变 sample 进程槽位，不改变 LLM/BGE Gateway 并发；cache hit 不占
  upstream capacity 由既有 Gateway 测试继续保证。
- 回滚：新 run 通过上一 sealed deployment 启动；不保留运行时双 scheduler 或双 marker 读取。
  已开始的 RunStore 保留供诊断，不回迁到旧 affinity 状态。

## 9. 风险与未决事项

- 风险：SQLite 多 worker claim 热点。缓解：单条短 transaction、WAL、busy timeout、bounded queue；
  不以进程内锁替代数据库 lease。
- 风险：长 sample 超过 job lease。缓解：默认 12 小时 lease，worker 可显式 renew；过期只允许
  recovery 重新 claim，不产生两个终态。
- 风险：Campaign cache readiness 输入可能误报。缓解：未知默认拒绝，cold-cache 必须显式授权。
- 风险：shell 迁移不完整会形成双状态源。缓解：同一 Phase 删除 affinity、SHARD_DONE 真源和
  旧 sample shell，测试扫描入口。

未决事项：无。

## 10. 实施结果

- 状态：implemented（2026-10-26）。
- 实际偏离：finalize 的 scheduler gate 按每个 sample 的最高 `sample_attempt` 判断终态，而不是使用
  RunStore 的历史 failed attempt 总数；这样已经重试成功的 sample 可以完成 run，而最新
  failed/blocked/cancelled attempt 仍会阻断 finalize。
- 实际偏离：resume 启动在 source 冻结 `run.env` 前捕获本次请求的 `WORKERS` 和
  `SKIP_PREFLIGHT`，source 后恢复这两个运维控制；冻结 identity、manifest 和 run.env 仍不改写。
  新增 `test_launch_resume_contract.py`，在非 Linux 环境也能覆盖该 shell 边界。
- 实际偏离：Campaign 在 `total_workers < candidate runs` 时只接纳
  `min(max_active_runs, total_workers)` 个 run，其余以 `total_worker_limit` 拒绝，杜绝生成
  0-worker 的非法 scheduler budget。
- 实际偏离：重写 `manual-two-phase-sample-checkpoint.md`，只保留 persistent scheduler 的 phase
  manifest、幂等 enqueue、drain/resume 和部署 smoke；明确自动启动器仍全量 enqueue，避免提供失效
  或伪造 marker 的两阶段命令。
- 测试结果：Phase 7 identity/scheduler/finalize 目标测试通过；新增低推理 effort 门禁测试；control
  单测 14 个、control 集成测试 39 个通过；全量 unittest `184` 个通过，`8` 个 Linux-only nightly launcher 测试跳过；smoke
  `10 passed`；全部 shell syntax 通过；`git diff --check` 和 Markdown 结构/相对链接检查通过。
- 遗留项：32-worker 实机运行、真实多 run Campaign 和 warm-cache upstream capacity 尚未在真实
  Linux 夜跑环境验收；当前只完成单进程、临时 RunStore/mock upstream 和静态入口验证。8 个
  Linux-only nightly launcher 测试也需在目标机执行。
