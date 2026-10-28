# Phase 12: Failed Source Run 的逐样本只读复用

状态：implemented（2026-10-28）

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 5.10、5.11、10 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` Phase 5、Phase 9。
- 工程结构：`docs/architecture/engineering-structure.md` 的 `evaluation.control` 边界。
- 前置能力：Phase 9 retained memory store 只读复用、Phase 11 query rewrite 测评接线。

## 2. 目标与非目标

目标：允许 treatment 从 terminal `failed` 的 source run 复用其中已明确成功的样本 store。选择集合仍由
treatment `samples_active.txt` 决定；每个被选样本必须恰好有一个 succeeded task，并满足 Phase 9 已有的
sealed manifest、SUT commit、adapter contract、artifact hash 和三后端 live measurement 校验。
seal 时 backend measurement 为 `incomplete` 不构成永久失效；复用前 live measurement 必须全部成功且非空。

非目标：

- 不把 source run 改写成 `completed`，不伪造 sample 成功。
- 不自动复用 failed/blocked/cancelled sample。
- 不改变 scheduler、fingerprint、Gateway、缓存或 query rewrite 协议。
- 不保留 completed-only 的兼容分支。

## 3. 接口与状态语义

`source run` 的允许状态改为 terminal `completed|failed`。`running`、`paused`、`draining`、`cancelled`
继续 fail closed。

source run 状态只表示整轮汇总；实际复用资格由 task 级事实决定：

Redis locator 的 `database` 字段是数据库编号唯一权威。`url_identity` 可能因历史 `sanitize_backend_url` 已含 `/N`，连接时必须替换该 path 而不是再次追加，否则会出现 `/19/19` 并被 redis-py 解析为 DB 1919。

1. 当前 sample 恰有一个 succeeded `longmemeval.sample` task。
2. 对应 attempt 恰有一个 succeeded `sample.ingest` Stage 和 sealed non-empty/non-missing store。
3. source manifest SUT commit 与 adapter contract 与当前 treatment 一致。
4. ingestion artifact、persisted unit ids、content hash 和三后端 live measurement 全部通过现有校验。

复用证据新增 `source_run_status`，使报告能区分“完整 baseline 复用”与“失败 run 的部分成功 store 复用”。

storage locator 的应用必须先于 SUT config 解析。复用分支恢复 source allocation 后重新装载当前 treatment 的
memory config，使 query rewrite 等 treatment 参数保留，同时 Redis/ES/Milvus 地址和集合使用 source store。

## 4. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/development/phase-12-partial-source-memory-store-reuse.md` | 本阶段契约与验收 |
| 修改 | `template/evaluation/control/memory_store_reuse.py` | 允许 terminal failed source，记录 source status |
| 修改 | `template/evaluation/control/sample_pipeline.py` | 使用正式 MemoryUnit segments 正文生成未来 seal content hash；应用 source locator 后重载 SUT config |
| 修改 | `tests/integration/evaluation/control/test_memory_store_reuse.py` | failed source 正向、非 terminal source 反向测试 |
| 修改 | `template/runtime_tools/launch.sh` | 命令行 samples file 不被 runtime config 同名变量覆盖 |
| 修改 | `tests/integration/evaluation/control/test_launch_resume_contract.py` | 启动器 samples file 优先级回归测试 |
| 修改 | `docs/development/phase-9-memory-store-readonly-reuse.md` | 同步当前 source run 状态契约 |
| 修改 | `README.md` | 记录不完整 baseline 的成功样本复用方式 |

## 5. 实施步骤

1. 修改 resolver，仅允许 terminal `completed|failed`；sample 级校验保持不变。
2. 在 reuse evidence 与 Stage artifact 中记录 `source_run_status`。
3. 增加 failed source 成功复用和非 terminal source 拒绝测试。
4. 增加 source locator 应用后重载 SUT config 的回归测试，防止查询落到新 run 的空索引。
5. 跑直接集成测试与全量回归。
6. 同步远端，生成当前 baseline 的成功 sample 清单，启动 query rewrite treatment。

## 6. 最小充分测试

| 风险 | 层级 | 测试 | 预期 |
| --- | --- | --- | --- |
| 误放开非终态源 | integration | failed-source 复用测试 | `failed` source 的成功 sample 可复用 |
| 非 terminal run 被误用 | integration | `running` source 测试 | resolver 明确拒绝 |
| sample 事实被 run 级状态绕过 | integration | 既有 sample/task/store 校验 | 任一 sample 不成功仍 fail closed |
| 证据无法区分部分复用 | integration | Stage artifact 断言 | 记录 `source_run_status=failed` |
| 查询仍使用新 run 空索引 | integration | config factory 测试 | factory 在 source locator 应用后执行 |
| 回归 | full | `uv_test python -m unittest discover -s tests -v` | 全部通过 |

## 7. 验收与回滚

- 验收：52 个成功 sample 能引用当前 failed baseline 的 sealed stores；失败/blocked sample 不在样本清单中。
- 验收：treatment 不产生新的 `memory_store.allocated`/`memory_store.sealed` event。
- 验收：treatment 的 `query_rewrite` audit 存在，且 source reference 在样本结束后释放。
- 回滚：停止 treatment，继续保留 source stores；恢复 Git commit 后从新 run 启动，不迁移 RunStore。

## 8. 完成记录

- 状态：implemented（2026-10-28）。
- Locator 修复：seal 时 Elasticsearch measurement 报错且当前 runtime `ES_URL` 不同时，resolver 使用当前
  endpoint 做实跑校验；source manifest locator、effective locator 和调整原因进入 reuse evidence。
- 接线修复：scheduler worker 同时传播 `ES_HOSTS` 与 `ES_URL`，避免 SUT 写索引和 retained locator 记录不同 endpoint。
- 实现：source run 允许 terminal `completed|failed`；sample/task/Stage/manifest/SUT/adapter/三后端校验保持不变；reuse
  evidence 和 ingest Stage artifact 记录 `source_run_status`。
- 启动器修复：`launch.sh` 在加载 runtime config 前保存命令行 `--samples-file`，加载后恢复；避免 config 中
  的默认样本清单覆盖 partial source 的 52 项显式清单。
- Content schema 修复：resolver 支持正式 MemoryUnit snapshot 的 `segments[].content`；sealer 对未来 store 使用同一正文提取规则，避免继续生成空字符串 content hash。
- Redis locator 修复：历史 manifest 的 `url_identity` 可含数据库 path，连接与恢复环境统一使用 `database` 权威字段生成唯一 `/N`，避免 `/N/N` 被 redis-py 解析成错误 DB。
- 历史兼容：只接受全部 unit 均为 segmented snapshot 且 manifest hash 精确等于同数量空字符串数组 hash 的旧 artifact，并记录 `content_hash_compatibility=legacy-segmented-empty-hash`；其他 hash 不匹配继续 fail closed。
- Config 装载修复：复用分支在应用 source locator 后重新装载 SUT config；防止 worker 启动时解析的新 run ES indexes/Milvus collections 被继续用于 source store 查询。
- 启动器测试：`tests/integration/evaluation/control/test_launch_resume_contract.py` 2 项通过。
- 测试结果：`tests/integration/evaluation/control/test_memory_store_reuse.py` 15 项通过，覆盖 canonical segmented hash、旧空 hash 精确兼容、非法 hash 拒绝和 source locator 应用后重载 SUT config。
- 回归结果：`uv` 管理环境下全量 unittest 通过，`265 tests OK, 9 skipped`。
