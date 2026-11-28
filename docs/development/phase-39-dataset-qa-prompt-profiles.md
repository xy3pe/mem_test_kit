# Phase 39: Dataset QA Prompt Profiles

状态：implemented

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 4.4、4.9、5.1 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3、4、7、8 节。
- 前置能力：Phase 28 Task Protocol Registry、Phase 35 Dataset Evaluation Parity、
  Phase 37 Source Prompt Parity。
- 日常 prompt 基线：JiuwenMemory 的 LoCoMo/LongMemEval prompt，以及当前
  PersonaMem/BEAM source-native protocol。
- AML 竞赛 prompt 基准：
  `AML-memory/agent-memory-leaderboard@44c725793fec72b9c9e90a1e85cc1093377d39c8`
  下的 `data/locomo-refined/pipeline.py`、`data/longmemeval-s/pipeline.py`、
  `data/personamem/pipeline_v2.py` 和 `data/beam/pipeline.py`。

## 2. 目标与不变量

- 同一数据集通过 sampling YAML 的 `options.qa_prompt_profile` 选择
  `daily-native-v1` 或 `aml-competition-v1`。
- `daily-native-v1` 保持 Phase 37 的 LoCoMo/LongMemEval prompt，以及当前
  PersonaMem/BEAM source-native Answer/Judge 语义。
- `aml-competition-v1` 使用固定 AML 版本的 Answer/Judge 文本和执行结构。
- query 只在 `(source_id, evaluation_profile_id, qa_prompt_profile_id)` 三元键精确命中时
  解析协议；未知组合直接失败。
- prompt profile 是方法语义，进入 `EvaluationSpec`、query artifact、selection/query manifest、
  replay manifest 和 Gateway 请求。不同 profile 不能复用 completed result。
- Answer prompt 不包含 gold、rubric 或正确答案选项；Judge prompt 不包含 retrieved memory。
- 不启动、恢复或发布正式 run。

非目标：

- 不修改 retrieval、cutoff、模型、reasoning、token、Gateway、cache 或 retry policy。
- 不引入 prompt DSL、远程 prompt 下载、热更新或多层注册体系。
- 不声称本地检索证据与 AML 上游完整 `chat_history` 输入在数据层面完全相同。

## 3. Prompt Profile 契约

新增 `template/evaluation/contracts/qa_prompt_profiles.py` 保存 profile ID、source allowlist
和纯身份校验；新增
`template/evaluation/model_access/dataset_protocols/qa_prompt_profiles.py` 保存冻结 prompt 和
渲染函数。benchmark adapter 只依赖 contracts，不依赖 model_access。

```text
DAILY_NATIVE_PROFILE_ID = daily-native-v1
AML_COMPETITION_PROFILE_ID = aml-competition-v1

QAPromptProfile
  source_id
  profile_id
```

该模块同时冻结 AML prompt 文本和来源 commit。四个 source 仅允许两个 profile ID，不支持
wildcard。PersonaMem 的 MCQ deterministic judge 和 BEAM 的 batch rubric judge 由现有
`JudgePlan`/`TaskProtocol` 表达，不给 profile 增加通用的 `single|batch` 开关。

## 4. 协议与身份

- `EvaluationSpec` 增加必填 `qa_prompt_profile_id`。
- `TaskBinding` 增加 `qa_prompt_profile_id`。
- `DatasetProtocolResolver` 以三元键注册：

| Source | Evaluation profile | QA prompt profiles |
| --- | --- | --- |
| LoCoMo Refined | `locomo-refined-v1.0.0` | daily, AML |
| LongMemEval | `longmemeval-cleaned-2025-09` | daily, AML |
| PersonaMem | `personamem-v2-official-mcq` | daily, AML |
| PersonaMem | `personamem-v2-official-open-ended-narrow` | daily, AML |
| BEAM | `beam-b2da22e-official-rubric` | daily, AML |

四个 dataset protocol 在构造时接收具体 `QAPromptProfile`。`protocol_id` 保持数据集协议身份，
prompt 口径由独立字段表达。

## 5. 数据集行为

### 5.1 LoCoMo Refined 与 LongMemEval

- AML Answer/Judge 使用相同的冻结 `OPEN_ENDED_ANSWER_TEMPLATE` 和 `ACCURACY_PROMPT`。
- 没有可靠逐条 speaker 归属时，全部 retrieved contexts 放入 `speaker_1_memories`，
  `speaker_2_memories` 为空，和 AML flat-context fallback 一致。
- LoCoMo 继续对每个 reference answer 单独 judge，任一通过即通过。
- AML Judge 输出 JSON `label`；LongMemEval daily 继续解析 `yes/no`。

### 5.2 PersonaMem

- MCQ 和 open-ended-narrow 各自保留 evaluation profile。
- daily MCQ 保持现有确定性判分；AML MCQ 使用 AML `MCQ_PROMPT_TEMPLATE`，仍不调用 Judge 模型。
- open-ended Answer 使用 retrieved memories，并保留 AML query、recall suffix、消息和输出指令结构；
  MCQ 消息顺序为检索证据、query＋suffix、MCQ instruction。
- AML narrow Judge 与 daily 共用冻结 positive/negative prompt，避免复制漂移。

### 5.3 BEAM

- daily 保持逐 rubric judge 和当前 event-ordering alignment。
- AML rubric Judge 使用 AML question-aware base prompt 和 indexed batch output format，
  一次返回全部 rubric scores。
- AML event-ordering equivalence 使用 AML `EQUIVALENCE_SYSTEM_PROMPT`。
- 主指标仍为本地既有 metric；prompt 对齐不改变外部流水线的 `tau_norm * F1` 聚合合同。

## 6. 配置、状态与恢复

- `multi_dataset_sampling.daily.yml` 和 example 显式加入 `daily-native-v1`。
- 新增 `multi_dataset_sampling.aml-competition.yml`，`selection_key=aml-competition-v1`，
  四个 source 显式加入 `aml-competition-v1`。
- 缺少 `qa_prompt_profile`、未知值或 source 不支持的组合 fail closed。
- `query_from_mapping` 必须读取 `qa_prompt_profile_id`；旧 schema 不提供双读兼容。
- QA replay source manifest 记录每个 source 的 prompt profiles。
- `qa_cutoff_replay` 在同一输出目录发现不同 prompt profile 时拒绝续跑。
- replay manifest 按 source/query 冻结 profile 映射；允许同一映射下的 query 子集补跑，拒绝跨题
  交换 profile。
- canonical launcher 从 sealed identity 读取 method/deployment 身份，并要求 identity 中的
  `sample_selection_sha256` 等于实际 selection manifest hash。

## 7. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/contracts/qa_prompt_profiles.py` | profile 身份和 source allowlist |
| 新增 | `template/evaluation/model_access/dataset_protocols/qa_prompt_profiles.py` | 冻结 AML prompt 和渲染 |
| 新增 | `template/evaluation/configs/multi_dataset_sampling.aml-competition.yml` | AML 竞赛配置 |
| 修改 | `template/evaluation/contracts/benchmark.py` | `EvaluationSpec.qa_prompt_profile_id` |
| 修改 | `template/evaluation/contracts/task_protocol.py` | `TaskBinding.qa_prompt_profile_id` |
| 修改 | `template/evaluation/benchmark/{locomo_refined,longmemeval,personamem,beam}_source.py` | 配置校验和透传 |
| 修改 | `template/evaluation/model_access/dataset_protocols/{locomo_refined,longmemeval,personamem,beam,registry}.py` | 双 profile 构造和三元解析 |
| 修改 | `template/evaluation/control/{canonical_launcher,qa_cutoff_replay,qa_replay_source}.py` | 序列化、manifest 和混用保护 |
| 修改 | `template/evaluation/control/identity.py`、`configs/method_sources.txt` | prompt 模块进入方法身份 |
| 修改 | `template/evaluation/configs/multi_dataset_sampling.{daily,example}.yml` | daily 显式选型 |
| 修改 | `tests/unit/evaluation/**`、`tests/integration/evaluation/**` | 定向覆盖 |
| 修改 | `README.md`、`template/evaluation/README.md` | 使用说明 |

## 8. 最小充分测试

| 风险 | 测试 |
| --- | --- |
| resolver 仍按二元键选中错误 prompt | 10 个正式组合解析成功，未知组合失败 |
| daily prompt 被改写 | 现有 daily protocol 文本和渲染断言继续通过 |
| AML prompt 漂移 | Answer/Judge 常量 SHA256 与固定来源一致 |
| LoCoMo speaker 被猜测 | AML 渲染仅填充 speaker 1 |
| 配置缺失时静默回退 | 四个 source 缺字段或非法值均失败 |
| 同 query 不同 profile 复用 result | query identity 和 replay manifest 不同 |
| BEAM AML 仍逐 rubric 调用 | 单次 batch request 包含 question 并解析全部 index |
| LongMemEval AML label 落入 yes/no parser | 解析 JSON `CORRECT`/`WRONG` |
| BEAM daily 单 rubric 被当作 batch | daily 单 rubric 使用 individual parser |
| replay 交换两题 profile 后集合不变 | 逐 query profile 映射不一致时拒绝 |
| query 子集补跑被完整 manifest 误拦 | 子集映射一致时跳过已完成结果 |
| method fingerprint 与实际 selection 脱钩 | identity selection hash 与实际 manifest 不一致时失败 |
| PersonaMem MCQ 误调 Judge | daily/AML 均保持 deterministic |

定向命令：

```bash
uv_test python -m unittest \
  tests.unit.evaluation.model_access.test_task_protocol_registry \
  tests.unit.evaluation.model_access.test_locomo_refined_protocol \
  tests.unit.evaluation.model_access.test_longmemeval_protocol \
  tests.unit.evaluation.model_access.test_personamem_protocol \
  tests.unit.evaluation.model_access.test_beam_protocol \
  tests.unit.evaluation.benchmark.test_locomo_refined_source \
  tests.unit.evaluation.benchmark.test_longmemeval_source \
  tests.unit.evaluation.benchmark.test_personamem_source \
  tests.unit.evaluation.benchmark.test_beam_source \
  tests.unit.evaluation.control.test_qa_cutoff_replay \
  tests.unit.evaluation.control.test_qa_replay_source -v
```

## 9. 验收与回滚

- daily YAML 渲染结果与 Phase 37/当前 source-native 行为一致。
- AML YAML 可按四数据集精确解析，prompt hash 与固定 AML 来源一致。
- artifact、binding 和 replay manifest 可见实际 profile ID。
- fingerprint 纳入新 prompt profile 模块；新旧 prompt 口径不共用 completed result。
- 回滚使用上一个 sealed release，不恢复旧 query schema 双读。

## 10. 风险与未决事项

- 风险：AML LoCoMo 的 flat speaker fallback 是上游公开实现，不等价于真实 speaker 分组。
- 风险：PersonaMem AML 上游把完整 chat history 作为消息输入；本地使用检索证据，但保持 query、
  suffix、Answer/Judge prompt 结构。
- 未决事项：无。

## 11. 实施结果

- 状态：implemented
- 实际偏离：profile identity/source allowlist 放在 `contracts/qa_prompt_profiles.py`，
  benchmark adapter 只依赖 contracts；冻结 prompt 和渲染仍位于 model_access。这样保持
  `benchmark -> contracts` 的依赖方向。
- AML prompt 冻结 SHA256：
  - LoCoMo/LongMemEval answer：`4b0b989c9a10f8103e4b999065e1abfb66a20f074e91920e3724f5e0e1cc24ec`
  - LoCoMo/LongMemEval accuracy：`44b751660e4e0950ee640b14207a0ab7d519c4558374d429b6bf262d9871d6ff`
  - PersonaMem recall suffix：`ae790c38a31a4136ffe0b8aa1f8a441666d18a010dc1b191a33d923093e15f2a`
  - PersonaMem MCQ instruction：`075d4aadf336f9af0ada074f14c7a70882f419c37d9c0b90ef7652a6477d8950`
  - PersonaMem narrow positive/negative：`f462671eceeb4ef07610b3e13afc8312c6622def032539062951b584375e87b5` /
    `1f0d8e0276fd4059e2364fb1da57ce89a12550629933901f96aaa84493427a0f`
  - BEAM base/batch/equivalence：`d349c9a8559bed9c14bfe2e624212225b09218ff864258a739229c15f4c8e869` /
    `8e9e4389ab97005cf6411ec1641919b0b22437eb2cee4da5fc39d0a83357599e` /
    `8973ee9865910dfb4a7aa798f9be32692080962d171c92c98a2e66e3363c0825`
- query artifact、selection summary、TaskBinding 和 replay profile manifest 均记录实际
  `qa_prompt_profile_id`。
- 定向验证：89 tests passed，覆盖 10 个正式 resolver 组合、四 source fail-closed、daily/AML
  prompt、PersonaMem deterministic MCQ、BEAM AML batch judge、canonical artifact 和 replay
  混用拒绝。
- review 修复：LongMemEval AML label parser、BEAM daily 单 rubric、PersonaMem AML 消息顺序、
  replay 逐题 profile 映射、query 子集补跑和 canonical selection 身份绑定已补齐定向测试。
- 未执行全量回归、正式 run、replay 启动或远端发布。
