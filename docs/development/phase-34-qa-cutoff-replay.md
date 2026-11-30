# Phase 34: QA Cutoff Replay

状态：implemented（2026-11-19）

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.2 节（控制面与模型访问边界）、
  第 4.4 节（Answer/Judge 请求路径）和第 5.1 节（方法身份）。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 6 节和
  `docs/development/phase-31-multidataset-cache-metrics-reporter-campaign.md`。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3、4、7、8 节。
- 前置能力：Phase 27 的 history/query artifact、Phase 28 的 task protocol、Phase 31 的
  top-k 分组报告，以及当前 canonical completed run 的 390 份 query execution。

## 2. 目标与不变量

目标：对一个已完成的 canonical run 复用同一份 200 条检索排序和原始 `MemoryUnit` 内容，分别以
前 10、20、50、100 条作为 answer/judge 上下文，重新执行 Answer/Judge，并生成按 cutoff 隔离的
可审计报告。

必须保持的不变量：

- 不重新构建记忆、不重新执行 embedding、不重新检索，也不修改源 run。
- 每个 cutoff 严格使用源 query execution 中 `ranked_unit_ids` 的前 N 个 unit，不重新排序。
- unit 内容只从该 query 对应 history-build artifact 的 `persisted_units` 恢复，缺失时 fail closed。
- Answer/Judge 使用源 run 相同的模型、prompt 协议、thinking 和 token 配置；只改变上下文条数。
- 源 run 必须已完成，query execution 必须完整且与 query artifact 一一对应。
- replay 输出与 formal run 隔离，只写 `REPLAY_COMPLETE`，不写 `EXPERIMENT_COMPLETE`。
- 单 task 成功后原子提交结果；中断后重跑跳过已有成功结果。
- 任一 query/cutoff 失败时不得生成该 cutoff 的完成标记，CLI 返回非零。

非目标：

- 不重跑 top 200；源 run 已提供该结果。
- 不生成 Gateway cache、key 调度或 SUT 观测数据。
- 不修改 method fingerprint、正式 RunStore 或源 memory store。
- 不引入新的数据库或常驻服务。

## 3. 当前事实

当前 canonical query worker 在 `template/evaluation/scripts/canonical_job_worker.py` 中每次检索
200 条，然后只对该完整上下文执行一次 Answer/Judge。`query_execution.json` 已保存完整
`ranked_unit_ids` 和每项对应的 `context_session_ids`；history-build artifact 已保存每个 unit 的
原始内容。当前正式 run 中 94 个 history、390 个 query execution 完整，且 390 个 query 的前
100 个 ranked unit 都能映射到对应 history 内容。

## 4. 设计与契约

### 4.1 接口和数据

新增 `template/evaluation/control/qa_cutoff_replay.py`：

```text
load_qa_cutoff_cases(source_result, cutoffs) -> tuple[ReplayCase, ...]
execute_qa_cutoff_replay(cases, cutoffs, output_root, adapter_factory, workers)
```

`ReplayCase` 保存 query、source/context profile、完整 ranked unit ids、完整 contents 和完整
context session ids。执行时只取 `[:cutoff]`。每个 cutoff 写：

```text
<output>/topN/artifacts/canonical/query-results/<query-id-sha256>.json
<output>/topN/report.json
<output>/topN/report.md
```

输出 root 另写 `manifest.json`、`api_audit.jsonl`、`task-errors.jsonl`、`summary.json` 和
`REPLAY_COMPLETE`。

### 4.2 身份与 fingerprint

不创建 formal method identity，也不覆盖源 `method_fingerprint`。manifest 记录源 run id、
源 report hash、source method fingerprint、cutoffs、模型名和 replay 工具代码 hash。不同 cutoff
是该 replay 的显式结果维度，不进入源 run fingerprint。

### 4.3 配置和热更新

CLI 从源 deployment 的 `longmemeval_0804.yml` 读取 `llm_token_limit_enabled` 和 QA retry policy，
从环境读取 `ANSWER_JUDGE_MODEL`、`JUDGE_BASE_URL`、`JUDGE_API_KEY`、
`ANSWER_JUDGE_THINKING_ENABLED`、`ANSWER_JUDGE_REASONING_EFFORT`、`ANSWER_MAX_TOKENS` 和
`JUDGE_MAX_TOKENS`。这些值在启动时冻结，不支持热更新。

### 4.4 错误、重试和超时

业务调用继续使用 `LLMAdapter` 的 rate/quota/auth/transient/empty/protocol retry 和 timeout。
replay 对单 task 额外提供受控的整 task 重试，只处理业务 adapter 最终抛出的异常；每次尝试都写
独立 business audit。达到 task attempt 上限仍失败时记录 query、cutoff、error 和 traceback。

### 4.5 状态、事务和恢复

每个 query/cutoff 结果使用临时文件加 `os.replace` 原子提交。已有成功结果在 resume 时跳过。
所有 query/cutoff 完成后才重建对应 cutoff report；全部 cutoff report 成功后才写
`REPLAY_COMPLETE`。

### 4.6 迁移和删除

本 Phase 不替代 canonical query worker。它只提供 completed-run 的隔离 QA replay 入口；源 run
和旧 formal 路径保持不变。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/control/qa_cutoff_replay.py` | 加载并校验源 artifact、重建 cutoff context、并发执行和报告 |
| 新增 | `template/evaluation/model_access/qa_adapter_factory.py` | 从冻结 memory config/environment 构建 Answer/Judge adapter |
| 新增 | `template/evaluation/scripts/run_qa_cutoff_replay.py` | 薄 CLI |
| 修改 | `template/evaluation/scripts/canonical_job_worker.py` | 复用统一 QA adapter factory |
| 新增 | `tests/unit/evaluation/control/test_qa_cutoff_replay.py` | context 恢复、校验、重试/resume 边界 |
| 新增 | `tests/unit/evaluation/model_access/test_qa_adapter_factory.py` | 模型/stage/thinking/token policy 契约 |

## 6. 实施步骤

1. 先写 context 恢复测试，证明 cutoff 严格按源排名截断且 unit 缺失 fail closed。
2. 写 adapter factory 测试，证明 Answer/Judge stage、thinking 和 token limit 与源配置一致。
3. 实现 loader、并发 replay、原子结果和 per-cutoff report。
4. 实现 CLI 和完成标记。
5. 在真实 run 上先跑单 query 的四档 smoke，再跑 390 query 全量。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| cutoff 顺序和 unit 内容恢复 | unit | `uv_test python -m unittest tests.unit.evaluation.control.test_qa_cutoff_replay -v` | 纯 artifact 投影，不需要真实 SUT/Gateway |
| adapter 配置复用 | unit | `uv_test python -m unittest tests.unit.evaluation.model_access.test_qa_adapter_factory -v` | 直接断言 provider payload 和 policy |
| canonical worker 不回归 | unit/integration | `uv_test python -m unittest tests.integration.evaluation.control.test_canonical_launcher -v` | 覆盖共享 adapter factory 后现有 job 行为 |

Phase 收尾验证：

```bash
uv_test python -m unittest \
  tests.unit.evaluation.control.test_qa_cutoff_replay \
  tests.unit.evaluation.model_access.test_qa_adapter_factory \
  tests.integration.evaluation.control.test_canonical_launcher -v
```

## 8. 验收与回滚

- 行为验收：top10/20/50/100 各 390 个 query 均为 succeeded，且每档总数为 390。
- 数据/状态验收：每个结果可追溯到源 run、query execution、history unit 和 cutoff；源 run 文件不变。
- 性能验收：使用 Gateway 全局 40 并发，不额外启动模型代理。
- 回滚：停止 replay 进程并删除隔离 replay 输出；源 run、cache 和 memory store 不受影响。

## 9. 风险与未决事项

- 风险：answer/judge 仍有少量不可恢复的协议失败；由 task retry、独立错误日志和最终非零退出暴露。
- 风险：源 query execution 是 worker 输出而非 canonical report 字段；loader 必须校验 390 个 query
  一一对应，缺失即拒绝启动。
- 未决事项：无。

## 10. 实施结果

- 状态：implemented
- 实际偏离：无。额外修复了 `evaluation_report.py` 中 `judge.pass_count` 误用样本数的问题；现在统计实际 pass 数。
- 测试结果：cutoff loader/adapter/report/canonical launcher 共 18 项定向测试通过；`tests/unit/evaluation/model_access` 67 项通过。
- 真实运行：源 run `20261118_daily-v1_full_r3` 的 top10/20/50/100 各 390 题全部完成，共 1,560 个 answer+judge 组合；无 task failure，报告 hash 全部可复算。
- 输出：`work/results/20261119_daily-v1_full_r3_qa10-20-50-100_r1`；源 report SHA256 在运行前后均为 `eb5591c192eed653e10a2619c00392b1624e8a668485c5d43bf277096ac821cf`。
- 遗留项：无。

## 11. Phase 36 排名快照的 Prompt Replay

状态：implemented（2026-11-28）

- 使用 `run_qa_cutoff_replay.py` 的显式 `--ranked-snapshot` 模式。读取冻结
  `selection.json`、LoCoMo 原始输入和已经落盘的 schema v3 `query_execution.json`；
  复用原始 `ranked_items[].content`、事件和会话映射。支持 Top 10/20/50/100/200，
  不足 K 时使用全部候选。禁止用 `persisted_units` 重建 Schema Temporal 上下文。
- 从同一冻结 LoCoMo 数据用当前 source adapter 取得 reference date；核对新旧 query
  除日期外完全一致，LongMemEval 直接使用冻结 query。用当前 registry 和原用模型配置
  重跑 Answer/Judge；通过 replay identity 固定源证据和运行代码。不同身份禁止续跑到同一目录。
- 源 run 可以未完成。逐来源统计冻结、可回放和缺快照题数；逐题记录缺失 ID。
  replay 报告的准确率分母仅含成功评分题，禁止把缺失或失败题当成答错或混入旧评分。
  `REPLAY_COMPLETE` 只代表所选可回放任务执行完整。源 RunStore、旧结果、后端均只读。
- 实现涉及 `control/qa_cutoff_replay.py`、`scripts/run_qa_cutoff_replay.py`、
  对应用例和 `template/evaluation/README.md`。不增加运行配置或改动 formal worker。
- 验证：定向测试一个冻结选择中同时存在快照和缺失题、保持原始排名和时间线文本、
  Top 200 截断、回放身份变化拒绝恢复；真实 Gateway 每个数据集各跑一题再放量。
- 回滚：停止独立 replay 进程，保留日志；源 run 和存储不受影响。未决事项：无。

验证记录：17 项定向单测通过；远端 dry-run 核对冻结输入及 1,834 份排名快照；
LoCoMo 和 LongMemEval 各一题的五档真实 Gateway 冒烟全部通过。用已完成的
冒烟目录验证改变 query 选择时拒绝续跑，原有 manifest 和 audit 保持不变。
