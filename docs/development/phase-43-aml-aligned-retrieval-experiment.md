# Phase 43: AML 检索配置对齐实验

状态：implemented

## 1. 权威上下文

- [最终架构](../architecture/longmemeval-final-architecture.md)：方法身份、隔离运行和 Gateway 单次转发。
- [实施计划](../architecture/longmemeval-implementation-plan.md)：身份与运行门禁。
- [工程结构](../architecture/engineering-structure.md)：SUT 请求适配、control 身份和薄 CLI。
- 前置：Phase 40–42 的多 SUT、Top100 指标和并发观测。

## 2. 目标与不变量

在原 daily-v1 S+T+改写实验上新增独立实验：60 workers，从头建库，开启
BAAI/bge-reranker-v2-m3，recall_max=400、rerank_max=100、Schema 选择和竞赛 Temporal 策略。
冻结原抽样、Add 输入、Top100、内部 Qwen3.8-Flash、Answer/Judge GLM-5.2 和 bge-m3。
所有 LLM 关闭思考。旧结果和运行中的服务保留。

## 3. 当前事实

`evaluation.sut.schema_temporal.temporal_extensions` 当前只按问题规则进入 history。
`canonical_job_worker._query_job` 消费该 extension；有 extension 时不传 as_of。
`control.identity.build_method_manifest` 的 Jiuwen 协议当前硬编码 rerank=false。
竞赛适配 backend 的 `_temporal_search_extension` 使用原生 SchemaTimeExtractor：
无窗口 history/include_undated=true；有窗口 range/include_undated=false，传 precision/from/to。
竞赛 simulation memory profile 提供候选和属性预算，但其 mock 上游不是正式服务证据。

## 4. 设计与契约

- `temporal_extensions(question, enabled, force=False)`：force=true 时采用上述竞赛规则，
  enabled=false 始终返回空映射。沿用 SUT 原生时间提取，不引入 LLM 时间推断。
- worker 从 `globals.schema_temporal_force_enabled` 读取 force；默认 false。
- 新实验不冒用固定的 `jiuwen-st-rewrite` arm（该 arm 强制复用旧库且禁止 rerank）；
  使用普通 Jiuwen 自定义配置入口，完整配置哈希进入方法身份。
- Jiuwen method protocol 从实际 memory YAML 读取 rerank、recall_max；比较配置的 top_ns
  绑定 reported/answer cutoffs。reranker 模型用 literal 配置冻结，凭证和 URL 仅引用环境。
- Schema 使用原 person catalog，extractor 开启 enable_schema_selection=true、
  schema_validation_attempts=2。其余构建与模型参数沿用基准。
- Temporal auto/force 开启；entity_top_k=20、property_top_k=50、property_top_n=25、
  rrf_k=60、max_properties_per_entity=20、property_extension_step=3、formatting=true、
  formatting_max_chars=16000、source_fallback=true、source_policy=missing_or_incomplete、
  source_top_k=20、source_ratio=0.3、source_max_chars=1200、property_rerank=true、
  direct_property_rerank=false、entity_rerank=false。
- Gateway 复用现有透明 rerank 实现；上游必须以本地配置和真实短请求核验。
  不在 Gateway 增加 payload 变换或重试。沿用原生 reranker 错误语义并记录 trace。
- 每个实验独立 RunStore/artifact/Redis scope/ES index/Milvus collection；ES 一分片零副本。
  使用新 sealed deployment 和可追溯的本地 release 快照，不修改旧 sealed deployment。
- 复用现有 LLM response cache；逻辑 Token 和实际上游成本分别统计。
  Schema 选择改变构建语义，禁止复用旧 memory store。
- 现有状态事务、重试和失败清理不变。无需数据迁移或新增兼容层。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 修改 | `template/evaluation/sut/schema_temporal.py` | 竞赛式强制 Temporal 请求 |
| 修改 | `template/evaluation/scripts/canonical_job_worker.py` | 消费 force 配置 |
| 修改 | `template/evaluation/control/identity.py` | 协议反映有效检索参数 |
| 修改 | `tests/unit/evaluation/sut/test_schema_temporal.py` | disabled/history/range 回归 |
| 修改 | `tests/unit/evaluation/control/test_identity.py` | 实际检索参数进入协议 |
| 修改 | `docs/development/README.md` | 指南索引 |

运行配置、启动器、launch gate 和探针证据存放忽略的 work 目录；不提交凭证或运行产物。

## 6. 实施步骤

1. 核验 rerank 上游和实际模型请求。
2. 先补路由和身份测试，再实现最小改动并运行定向测试。
3. 冻结独立 release/config/selection，验证身份和抽样一致。
4. 独立 smoke 证明 Schema selection、改写、Temporal 和 rerank 生效；保留指标证据。
5. 门禁通过后按用户授权启动 60 workers，检查初始健康和指标完整性。

## 7. 最小充分测试

- `uv_test python -m unittest discover -s tests/unit/evaluation/sut -p test_schema_temporal.py -v`
- `uv_test python -m unittest discover -s tests/unit/evaluation/control -p test_identity.py -v`
- `uv_test python -m unittest discover -s tests/integration/evaluation/sut -p test_jiuwen_feature_arms.py -v`
- 独立真实 smoke：Add、Search、Answer/Judge、非空 Schema 和 Temporal、rerank trace、
  模型 usage、检索耗时、上下文 Token、provenance artifact。

## 8. 验收与回滚

门禁记录有效配置、模型和数据哈希、隔离 allocation、指标采集证据及启动命令。
正式实验必须有 94 histories/390 queries、60 workers，并保留相同样本身份。
采集 QA、事件/Session Recall@100、Add LLM/Embedding Token、构建及检索时延、
返回上下文 Token、rewrite usage、rerank trace、Temporal 视图和 provenance。
回滚使用原 sealed release；不改旧实验配置或删除其资产。

## 9. 风险与未决事项

Temporal 强制投影与属性预算可能降低证据覆盖，这是本实验要测量的行为。
真实 rerank 或存储不可用时门禁阻塞，不以配置开关替代执行证据。
本轮只对齐用户指定配置，未更换 SUT commit 或竞赛 chunk-fusion overlay。
未决事项：无。

## 10. 实施结果

Temporal 路由、worker force 参数和有效检索参数的方法身份已实现。定向测试共 24 项通过，
identity CLI 集成测试 3 项通过。全量回归运行 671 项，存在 2 failures、4 errors、16 skipped：
涉及旧竞赛 rerank overlay 断言、未配置 aml_adapter 导入路径、不可达 E2E API 和缺失 sample60
测试数据；全量回归未通过，不据此宣称所有测试通过。

真实独立探针完成 Add、Search、Answer、Judge，证明 Schema selection、改写、主 rerank、
Temporal range 与 history 视图执行，Token、时延、上下文 Token 和 provenance 均有落盘证据。
rerank 使用既有 SiliconFlow 上游，启动前短请求返回 HTTP 200 和有效分数。

已通过启动门禁并启动隔离正式实验，冻结原抽样 94 histories/390 queries，实际 60 个构建 worker
同时运行。ES 索引检查均为一分片零副本。初始阶段出现少量上游 429，审计保留失败 attempt，
已观察到业务重试成功；失败请求缺失 usage 保持显式未知，不计为已知零成本。
完整正式结果和配对比较仍待运行完成，尚未声称正式实验全部完成或无失败。
详细身份、门禁、探针与启动检查存放本地忽略的 `work/local-daily-v1/arm-aml-aligned/`。
