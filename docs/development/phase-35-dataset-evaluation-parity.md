# Phase 35: Dataset Evaluation Parity

状态：implemented（2026-11-19）

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.2 节职责边界、
  第 4.4 节 LLM 请求路径、第 4.9 节 QA Replay、第 5.1 节 method fingerprint。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3、4、7、8 节。
- 多数据集架构：`docs/research/multi-dataset-memory-evaluation-architecture.md` 第 4、7 节。
- 数据集事实：`docs/research/agent-memory-datasets-context-survey.md` 第 3.1-3.4 节。
- 前置能力：Phase 26 Source Registry、Phase 27 history/query 分离、Phase 28 Task Protocol
  Registry、Phase 29 四个 canonical source、Phase 31 multi-dataset report、Phase 34 QA Replay。
- 本 Phase 替代 Phase 29 当前“统一字段归一化已足够”的假设。Phase 29 的 source parser
  保留，formal answer/judge/evaluate 必须改为本 Phase 的 source-native 协议。

远端官方代码和 prompt 以以下固定版本为准，不在运行时联网读取：

| source | 固定版本 |
| --- | --- |
| LongMemEval | `9e0b455f4ef0e2ab8f2e582289761153549043fc` |
| LoCoMo Refined | `887091190789e8d6760e70b9edd696539923dc4f` |
| PersonaMem-v2 | `d29d91d016add354e459dfeb0d24af08bc402e2a` |
| BEAM | `b2da22eac88bb0874c64665f13457eb99835774a` |

## 2. 目标与不变量

目标：

- formal canonical run 对 LongMemEval、LoCoMo Refined、PersonaMem-v2、BEAM 的 build、search、
  answer、judge 和 evaluate 使用各自官方语义。
- 每条 query 显式解析到一个 `evaluation_profile_id` 和一个协议版本，不使用通用 13 类短 prompt
  兜底。
- answer 输入只包含 query 和检索到的 memories。对于官方 MCQ，answer 输入可包含不标识正确答案的
  选项集合。
- judge 输入只包含官方 prompt 要求的内容。四个正式协议都不得把本次 retrieved memories 送入
  judge。检索证据只用于 IR/session 指标和失败诊断，不能覆盖 gold 或 rubric。
- 同一 source 的分配置结果不能被合并成一个未标注来源的总准确率。
- 当前 build/search 语义也要审计。发现与原始数据集不一致时，本 Phase 一并修复，不能只替换
  answer/judge prompt。

必须保持的不变量：

- `gold`、`rubric`、`answer_options` 的正确答案映射和 evidence ID 不进入 history events。
- `answer` prompt 不暴露 gold、rubric、evidence、正确答案选项。
- `judge` prompt 不包含 retrieved memory contents。
- 一个 query 可以有多个 judge 调用，但每个 business attempt 仍只对应一个本地 proxy request。
- 每个 judge 调用的原始 prompt hash、输出和聚合结果进入 artifact/audit。
- prompt、profile、评分代码、gold 候选数量、rubric 数量和 deterministic judge 算法进入
  `method_fingerprint`。
- 模型、reasoning、thinking、token limit、并发、key、cache 和 retry policy 的现有身份规则不变。

非目标：

- 不修改 SUT extraction、dedup、embedding、index、retrieval 或 fuser 算法。
- 不调整数据采样配额、top-k、Gateway 并发或 key pool。
- 不启动正式 run。
- 不新增在线下载官方 prompt 的运行时依赖。
- 不把 LoCoMo 图片像素接入文本链路；Phase 32 的多模态像素能力不在本 Phase。
- 不用一个“万能 judge”覆盖四个数据集。

## 3. 当前事实与偏差

当前 canonical 调用链：

```text
canonical_job_worker
  -> DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(source_id, canonical_family)
  -> TaskProtocolRunner.execute()
  -> _answer_messages() / _judge_messages()
  -> answer_adapter / judge_adapter
```

已知偏差：

1. `template/evaluation/model_access/task_protocols.py` 注册 13 个通用短指令，
   `task_protocol_runner.py` 再硬编码一套通用 answer/judge system prompt。它们没有 source
   概念，也没有携带官方 rubric、反例、候选答案或题型 judge 分支。
2. `LoCoMoRefinedSource` 使用换行符连接全部 gold answer 候选，把官方“任一候选正确”错误变
   成“覆盖全部候选”。`LoCoMoRefinedSource` 保存的 session 时间不是 ISO，而
   `canonical_job_worker._parse_datetime()` 只接受 ISO，导致抽取消歧时间失真。
3. `BEAMSource` 只保留 gold 字段，丢弃 `rubric`、`expected_compliance`、
   `instruction_being_tested`、`compliance_indicators`、`non_compliance_signs`、
   `bullet_points_covered` 和 `key_elements_tested`。当前 answer/judge 无法按 BEAM 官方题类评价。
4. `PersonaMemSource` 默认 `dialogue_only`，与官方 history 中的 system profile 不一致。
   它保留 `incorrect_answers`、`preference`、`prev_pref` 和 `profile_policy`，但 answer/judge
   没有使用。官方默认是四选一精确判分，当前链路默认 open-ended LLM judge，分数不可直接比较。
5. `LongMemEval` 的 canonical 路径使用通用 prompt，真实运行并未使用官方按题型拆分的 judge
   规则。
6. `template/evaluation/control/identity.py` 仍把 answer/judge prompt hash 指向
   `evaluation/metrics/mem0_longmemeval_prompt.py`，实际 canonical prompt 在
   `model_access/task_protocols.py` 和 `task_protocol_runner.py`，真实 prompt 变化可能不进入
   fingerprint。
7. `TaskProtocolRunner` 当前固定一次 answer 加一次 judge。LoCoMo 多 gold、BEAM 多 rubric 和
   PersonaMem deterministic MCQ 都无法被正确表达。

## 4. 对齐契约

### 4.1 评测数据契约

修改 `template/evaluation/contracts/benchmark.py`：

```text
EvaluationSpec
  profile_id
  reference_answers: tuple[str, ...]
  rubric_items: tuple[str, ...]
  answer_options: tuple[str, ...]
  metadata

QueryCase
  ...existing query/build/search fields...
  evaluation: EvaluationSpec
```

规则：

- `reference_answers` 保留原始候选集合。LoCoMo 的多个答案是 alternative，不是 required set。
- `rubric_items` 保留官方 rubric 顺序，不合并、不重写。
- `answer_options` 只保存完整选项集合。正确项索引只保存在 evaluation metadata，不进入
  answer prompt。
- PersonaMem 的 `preference`、`prev_pref`、`incorrect_answers`、`who`、`updated`、
  `sensitive_info` 和 `profile_policy` 保留在 evaluation metadata。
- BEAM 的题类字段和 rubric 保留在 evaluation metadata。
- source raw family、question type、category 和 ability 继续保留用于报告。
- `history_id`、scope、event content 和 event timestamp 不因评测 metadata 改变。

### 4.2 Prompt 与 judge 执行契约

修改 `template/evaluation/contracts/task_protocol.py`：

```text
ModelPrompt
  messages: tuple[PromptMessage, ...]

TaskProtocol
  protocol_id
  protocol_version
  response_contract
  build_answer_input(query, memories) -> AnswerInput
  parse_answer(raw) -> AnswerResult
  build_judge_plan(query, answer) -> JudgePlan
  parse_judge_results(plan, outputs) -> JudgeResult
  evaluate(judge_results) -> ProtocolEvaluation
```

`JudgePlan` 必须显式携带：

```text
mode: llm | deterministic
requests: tuple[ModelPrompt, ...]
aggregation: any | all | mean | rubric_mean | mcq_exact | event_ordering
metadata
```

规则：

- `TaskProtocolRunner` 不再拼装任何 source prompt，只执行 protocol 返回的 `ModelPrompt`。
- 一个 query 允许 0 个 judge LLM 调用。PersonaMem MCQ 使用 deterministic judge。
- 一个 query 允许多个 judge LLM 调用。LoCoMo 每个 gold candidate 一次；BEAM 每个 rubric item
  一次；BEAM event ordering 的 semantic alignment 调用次数由官方算法固定。
- 所有 judge 调用串行执行，保证顺序、cache key 和审计可复现。
- judge prompt 不得接收 `contexts`。接口层直接删除这个参数，防止错误传回 evidence。
- `TaskProtocolRunner` 返回所有 answer/judge 的 usage 总和、upstream request 总和和各次 judge
  原始输出。`query_execution.json` 从单个 judging string 改为 `judge_outputs[]`。

### 4.3 协议解析

新增 source-native protocol registry：

```text
resolve(source_id, evaluation_profile_id, raw_family, canonical_family)
```

规则：

- 四个正式 source 必须精确命中，不允许 fallback 到 `open_qa.v1`、`summary.v1` 等通用协议。
- LongMemEval abstention override 优先于 question type。
- PersonaMem `official-mcq` 和 `official-open-ended-narrow` 是两个不同 profile。
- BEAM 以 raw ability 为准，不按 canonical family 合并 rubric。
- protocol id 格式为 `<source>.<profile>.<stage>.<variant>.v1`。

## 5. 数据集逐阶段对齐

### 5.1 LongMemEval

Build/add：

- 每题一个 history 和独立 scope。
- add 全部 `haystack_sessions`，保留 session ID、session date、role 和原始 content。
- `has_answer` 只用于 evidence 诊断，不写入模型可见 content。
- `question_date` 固定传给 search `as_of` 和 answer prompt，不随 run 时间变化。

Search：

- 查询文本使用原始 `question`。
- `as_of=question_date`。
- `answer_session_ids`、`has_answer` 只用于 IR/session 指标，不进入 SUT。

Answer：

- profile：`longmemeval-cleaned-2025-09`。
- context mode：`extracted_facts`，对应官方 generation 的 `replace` 模式。
- CoT：`false`。answer prompt 使用官方 fact-only 模板，包含固定的 `Current Date` 和 question。
- abstention 不单独改变 answer prompt；官方 judge 通过 `_abs` 识别。

Judge/evaluate：

- `single-session-user`、`single-session-assistant`、`multi-session` 使用官方 general judge。
- `temporal-reasoning` 使用官方 off-by-one 规则 prompt。
- `knowledge-update` 使用官方 updated-answer rule prompt。
- `single-session-preference` 使用官方 personalized rubric prompt。
- `_abs` query 使用官方 unanswerable prompt，优先于上述 question type。
- 一次 judge 调用，解析最终 `yes`/`no`。
- 报告 overall、task-averaged accuracy、各 question type 和 abstention accuracy。
- 检索指标跳过 30 道 abstention query。

### 5.2 LoCoMo Refined

Build/add：

- 一个 conversation 一个 history 和 scope。
- add 每个 session 的每条 message，content 保留 `[speaker]: text`。
- 有 `blip_caption` 时追加 `[caption] ...`；有 `query` 时追加 `[query] ...`。
- `session.date_time` 必须按官方格式 `h:mm am/pm on d Month, yyyy` 解析。解析失败 fail closed，
  禁止 fallback 为当前时间或 `None` 后继续抽取。
- event 顺序保留 session index、message index 和 `dia_id`。

Search：

- 查询文本使用原始 `question`。
- `evidence` 和 `evidence_messages` 只用于 IR 诊断。
- 不传 question_date，因为 official public question 没有独立提问时间。

Answer：

- official LoCoMo Refined 只规定 prediction schema 和 judge，没有规定唯一 answer prompt。
- 使用固定 `locomo-refined-grounded-answer.v1`：memories + question，要求直接、简洁、只基于
  memories，不附加 LongMemEval 的题型规则。
- 该 profile 的 metadata 必须明确记录 `official_answer_prompt=false`，避免声称官方定义了 answer
  prompt。

Judge/evaluate：

- 使用 `src/llm_judge.py` 的 refined prompt，固定为不修改的本地 prompt 常量。
- 对 `reference_answers` 每个候选分别 judge；任一 CORRECT 即 query 通过。
- judge prompt 只包含 question、gold candidate 和 generated answer，不包含 retrieved memories。
- 主指标是 official refined LLM judge pass。
- 同时计算 official token F1 和 unigram BLEU 作为派生指标，不参与 pass 判定。
- 报告按 category 分组，并记录 `passed_reference_index`。

### 5.3 PersonaMem-v2

Build/add：

- 一个 persona 一个 history 和 scope。
- 默认 `profile_policy=official_system_profile`。官方 `chat_history` 的第一条 system profile
  必须作为一个 event 写入，之后按原顺序写入 user/assistant messages。
- 保留 `dialogue_only` 仅作为显式 alternate profile，不能在正式配置中静默使用。
- benchmark 的 `preference`、`correct_answer`、`incorrect_answers`、`who`、`updated`、
  `prev_pref` 和 `sensitive_info` 不进入 history events。

Search：

- 查询文本使用 `user_query.content` 原文。
- 官方追加语 `Please recall my related preferences from our conversation history to give
  personalized responses.` 只在 answer prompt 添加，不进入 retrieval query。

Answer：

- 正式默认 profile：`personamem-v2-official-mcq`。
- 选项由 `correct_answer + incorrect_answers` 组成，必须恰好 4 项。
- 选项使用基于 source ID、query ID 和 option texts 的 SHA-256 稳定排序，禁止 Python 内置
  `hash()`。稳定 seed 和 option mapping 写入 artifact。
- answer prompt 必须包含官方 recall suffix 和官方 MCQ instruction：
  `Please choose the best answer... Final Answer: [Letter]`。
- answer parser 只提取 A-D 字母；无法提取时标记 protocol failure，由业务层按现有 retry policy
  处理。

Judge/evaluate：

- MCQ deterministic judge 不调用 LLM。将提取字母映射回 option text，与 `correct_answer` 精确比较。
- 报告按 `pref_type`、`who`、`updated`、`sensitive_info`、context profile 分组。
- 额外实现 `personamem-v2-official-open-ended-narrow`，使用官方 narrow prompt、`preference`
  和 generated answer，不传 retrieved memories。该 profile 输出 0-1 分和平均分，但没有官方
  binary threshold，不能伪造成 pass rate。

### 5.4 BEAM

Build/add：

- 一个 profile 的 conversation 一个 history 和 scope。
- 展平官方嵌套的 batch/turn/message。message 无 `time_anchor` 时继承 batch `time_anchor`。
- 保留 role、content、message ID/index 和 question_type metadata。
- 不把 labels、main spec、narrative plan、probe rubric 或 source chat ID 写入记忆内容。

Search：

- 查询文本使用原始 probe `question`。
- source chat IDs 只用于 evidence 诊断。

Answer：

- 使用官方 RAG baseline prompt `answer_generation_for_rag` 的本地固定副本。
- prompt 只包含 retrieved contexts 和 question，要求 direct、concise、without explanation。
- 不注入 rubric、expected compliance 或 gold。

Judge/evaluate：

- 保留全部 rubric items，按官方顺序逐项调用 `unified_llm_judge_base_prompt`。
- 每项分数只能是 0.0、0.5 或 1.0；query score 是 rubric item 平均分。
- `judge_score` 可以为小数，`judge_passed` 保持 `None`，不得把 mean score 私自阈值化成 binary
  accuracy。
- `event_ordering` 实现官方 `tau_norm`：先语义对齐 reference/system items，再计算 Kendall tau-b。
  报告的 event ordering 主分是 `tau_norm`，不是普通 rubric 平均值。
- `event_ordering` 的 LLM semantic alignment prompt 和方法必须与官方实现一致，并单独记录调用数。
- 报告按十种 raw ability 分开，不合并为单一 BEAM 准确率。

## 6. 身份、配置与热更新

### 6.1 配置字段

source selection options 增加：

```yaml
evaluation_profile: <exact profile id>
profile_policy: <source-specific policy>
```

正式配置固定值：

```text
longmemeval:   longmemeval-cleaned-2025-09
locomo_refined: locomo-refined-v1.0.0
personamem:    personamem-v2-official-mcq
beam:          beam-b2da22e-official-rubric
```

规则：

- 配置缺失时 formal run fail closed，不解析到通用协议。
- 配置字段属于 method identity，不可热更新。
- 修改 profile 必须新建 deployment 和 run。
- `profile_policy=official_system_profile` 是 PersonaMem formal 默认值；`dialogue_only` 必须显式
  选择并出现在报告中。

### 6.2 method fingerprint

新增并纳入 fingerprint：

- `evaluation_profile_id` 和 protocol ID/version。
- answer prompt hash。
- 每个 judge prompt hash。
- judge plan aggregation 算法 hash。
- source adapter hash 和 normalized history projection hash。
- LoCoMo refined judge版本和 lexical metric版本。
- PersonaMem deterministic MCQ shuffle 算法版本。
- BEAM rubric/event-ordering metric版本。
- `reference_answers` 数量、rubric item 数量、answer option 数量。
- PersonaMem `profile_policy`。

继续排除：

- worker/lane/concurrency、key identity、cache、cooldown、quota reset 和 runtime state。
- run ID、attempt ID、绝对路径、时间戳和非模型消费的诊断字段。

`template/evaluation/configs/method_sources.txt` 必须包含：

该文件是模板 allowlist。实际内容使用 deployment root 下的 `evaluation/...` 路径：

```text
evaluation/benchmark/longmemeval_source.py
evaluation/benchmark/locomo_refined_source.py
evaluation/benchmark/personamem_source.py
evaluation/benchmark/beam_source.py
evaluation/contracts/benchmark.py
evaluation/contracts/task_protocol.py
evaluation/model_access/task_protocols.py
evaluation/model_access/task_protocol_runner.py
evaluation/model_access/dataset_protocols/longmemeval.py
evaluation/model_access/dataset_protocols/locomo_refined.py
evaluation/model_access/dataset_protocols/personamem.py
evaluation/model_access/dataset_protocols/beam.py
evaluation/metrics/evaluation_report.py
```
release 构建时必须将 `template/evaluation/` 下的文件复制到这些部署路径，并用部署后的实际文件计算 hash，不能用模板路径代替。

`identity.py` 不再从旧 `mem0_longmemeval_prompt.py` 给所有 answer/judge 生成单一 digest。新的 prompt
identity 从协议注册表生成 canonical protocol manifest。

## 7. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 修改 | `template/evaluation/contracts/benchmark.py` | `EvaluationSpec`、多 reference answer、rubric、answer options |
| 修改 | `template/evaluation/contracts/task_protocol.py` | prompt-owned answer 和 multi-call/deterministic judge plan |
| 修改 | `template/evaluation/model_access/task_protocols.py` | source-native registry，删除通用 formal fallback |
| 新增 | `template/evaluation/model_access/dataset_protocols/longmemeval.py` | 官方 answer/judge profiles 和 parser |
| 新增 | `template/evaluation/model_access/dataset_protocols/locomo_refined.py` | refined answer/judge、多 gold 和 lexical score |
| 新增 | `template/evaluation/model_access/dataset_protocols/personamem.py` | MCQ、deterministic judge 和 open-ended narrow profile |
| 新增 | `template/evaluation/model_access/dataset_protocols/beam.py` | rubric judge、score aggregation 和 event ordering |
| 新增 | `template/evaluation/model_access/dataset_protocols/registry.py` | 精确 source/profile/raw-family 解析 |
| 修改 | `template/evaluation/model_access/task_protocol_runner.py` | 删除硬编码 prompt，执行 answer 和 judge plan |
| 修改 | `template/evaluation/benchmark/longmemeval_source.py` | 填充官方 evaluation profile 和 reference answers |
| 修改 | `template/evaluation/benchmark/locomo_refined_source.py` | 多 gold、caption/query、时间留存和 profile |
| 修改 | `template/evaluation/benchmark/personamem_source.py` | official system profile、options 和官方字段 |
| 修改 | `template/evaluation/benchmark/beam_source.py` | 嵌套历史、time anchor 和完整 rubric metadata |
| 修改 | `template/evaluation/scripts/canonical_job_worker.py` | 写入 evaluation profile、judge outputs 和 source parity audit |
| 修改 | `template/evaluation/control/qa_cutoff_replay.py` | 复用 source-native protocol，不修改检索成员 |
| 新增 | `template/evaluation/control/qa_replay_source.py` | 将 schema v1 retrieval artifact 无损投影为带 source-native EvaluationSpec 的 schema v2 replay source |
| 新增 | `template/evaluation/scripts/prepare_qa_replay_source.py` | 物化当前 selection、校验源 run 并原子发布迁移源 |
| 修改 | `template/evaluation/metrics/evaluation_report.py` | source-specific primary score 和 fractional score |
| 新增 | `template/evaluation/metrics/lexical_metrics.py` | LoCoMo official token F1 和 BLEU1 |
| 修改 | `template/evaluation/control/identity.py` | 真实 protocol/prompt hash 进入 fingerprint |
| 修改 | `template/evaluation/configs/method_sources.txt` | allowlist 真实协议、adapter 和 metric 源文件 |
| 修改 | `template/evaluation/configs/longmemeval_0804.yml` | 四个 evaluation profile 和 PersonaMem policy |
| 修改 | `docs/development/new-evaluation-system-implementation-roadmap.md` | Phase 35 状态和依赖 |
| 修改 | `README.md` | 正式配置说明和 QA replay 对齐入口 |
| 删除 | `template/evaluation/model_access/task_protocol_runner.py::_answer_messages` | 通用 prompt 组装 |
| 删除 | `template/evaluation/model_access/task_protocol_runner.py::_judge_messages` | 通用 judge 组装和 evidence 注入 |
| 删除 | `template/evaluation/model_access/task_protocols.py::default_task_protocol_registry` 中 formal 通用协议 | 防止正式 run 静默退化 |
| 删除 | `template/evaluation/metrics/llm_judge.py` 的 LongMemEval 双路径 | 新 canonical path 只保留 source-native protocol |

`mem0_longmemeval_prompt.py` 只有在旧 `run_e2e_eval.py` 迁移完成后删除；删除前不得继续作为
canonical fingerprint 的 prompt 来源。

## 8. 实施步骤

1. 建立 parity fixture：从四个固定版本的官方仓库提取每个题型至少一个 fixture，覆盖
   LongMemEval abstention、LoCoMo 多 gold 和日期、PersonaMem MCQ/forget/sensitive、
   BEAM rubric/event ordering。
2. 先写失败测试：answer prompt 不泄露答案，judge prompt 不含 retrieved memories，LoCoMo 多 gold
   任一通过、BEAM 每个 rubric 独立调用、PersonaMem deterministic MCQ 不产生 LLM judge 请求。
3. 修改 benchmark/task contracts，加入 `EvaluationSpec`、`ModelPrompt`、`JudgePlan`；更新所有构造点
   和 artifact serialization。
4. 修复四个 source adapter 的 build 字段、时间、系统 profile、gold/rubric/options 和 source
   projection；为每个 source 产出 normalized projection checksum。
5. 实现四个 dataset protocol 模块和精确 registry，删除 canonical 通用 prompt 路径。
6. 修改 `TaskProtocolRunner` 支持多 judge 调用和 deterministic judge，并完整记录每次调用。
7. 修改 canonical worker/replay/report，使 source-specific primary score、分项指标和 fractional
   BEAM/PersonaMem score 能落 artifact 和 report。
8. 修改 fingerprint 和 method source allowlist；用固定 fixture 证明任一 prompt、rubric 或评分代码
   变化都会改变指纹。
9. 在已完成的 `20261118_daily-v1_full_r3` 上做 Answer/Judge-only small replay，先验证不重建
   history 和 retrieval。
10. small replay 通过后，再执行 390 query、top10/20/50/100 的隔离 QA replay，确认新协议和
    fingerprint 分离。

## 9. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| LongMemEval 题型 judge 和 abstention override | unit | `uv_test python -m unittest tests.unit.evaluation.model_access.test_longmemeval_protocol -v` | 直接验证官方 prompt 分支和 parser |
| LoCoMo 多 gold、日期和 judge 不读 evidence | unit | `uv_test python -m unittest tests.unit.evaluation.model_access.test_locomo_refined_protocol -v` | 覆盖最高风险的评分语义偏差 |
| PersonaMem official system profile 和 MCQ | unit | `uv_test python -m unittest tests.unit.evaluation.model_access.test_personamem_protocol tests.unit.evaluation.benchmark.test_personamem_source -v` | 覆盖 build 和 deterministic judge |
| BEAM rubric 逐项评分和 event ordering | unit | `uv_test python -m unittest tests.unit.evaluation.model_access.test_beam_protocol -v` | 覆盖多 judge 调用和分数聚合 |
| prompt 身份覆盖真实协议文件 | unit | `uv_test python -m unittest tests.unit.evaluation.control.test_identity -v` | 证明 prompt 改动会改变 fingerprint |
| source build projection 与原始记录一致 | integration | `uv_test python -m unittest tests.integration.evaluation.benchmark.test_source_parity -v` | 覆盖 adapter artifact 到 add plan 的完整边界 |
| canonical worker 写入多 judge outputs | integration | `uv_test python -m unittest tests.integration.evaluation.control.test_canonical_launcher -v` | 覆盖 runner、adapter 和 artifact 序列化 |
| 现有 run 的 QA replay 保持 retrieval membership | unit | `uv_test python -m unittest tests.unit.evaluation.control.test_qa_replay_source tests.unit.evaluation.control.test_qa_cutoff_replay -v` | 证明迁移只改变评测协议，不重建记忆或改变排名 |
| 一格真实协议 smoke | e2e | `uv_test python -m pytest template/evaluation/smoke_test -v` | 只用于证明完整装配和远程边界 |

验收补充：

- 用 gold/reference answer 运行 judge-sanity：
  - LongMemEval 非空 gold 必须判 yes，`_abs` 的官方 explanation 必须判 yes。
  - LoCoMo 任一 gold candidate 必须判 CORRECT。
  - PersonaMem 正确选项必须 deterministic 通过。
  - BEAM 使用官方 fixture 的 reference 与 rubric 期望，不强制所有 ideal answer 都达到 1.0。
- 所有 judge prompt artifact 都必须通过断言：不包含 `memory-1`、`Retrieved evidence`、
  `contexts` 或任何本次检索内容。
- 同一 source 的 report 不得把 MCQ accuracy、LLM judge pass、BEAM rubric mean 和 event ordering
  tau 混合成一个无标识的 `qa_accuracy`。

Phase 收尾验证：

```bash
uv_test python -m unittest \
  tests.unit.evaluation.model_access.test_longmemeval_protocol \
  tests.unit.evaluation.model_access.test_locomo_refined_protocol \
  tests.unit.evaluation.model_access.test_personamem_protocol \
  tests.unit.evaluation.model_access.test_beam_protocol \
  tests.unit.evaluation.model_access.test_task_protocol_registry \
  tests.unit.evaluation.control.test_identity \
  tests.unit.evaluation.metrics.test_evaluation_report \
  tests.integration.evaluation.benchmark.test_source_parity \
  tests.integration.evaluation.control.test_canonical_launcher \
  tests.unit.evaluation.control.test_qa_replay_source \
  tests.unit.evaluation.control.test_qa_cutoff_replay -v
uv_test python -m unittest discover -s tests -v
```

## 10. 验收与回滚

行为验收：

- 四个 source 的 answer/judge prompt 与固定官方版本逐字一致，只有 context 注入位置按
  memory-answer adapter 明确替换。
- LoCoMo temporal query 不再出现 2026 年错误日期。
- LongMemEval task-level judge 分支实际命中。
- PersonaMem 正式结果来自官方 MCQ，不使用通用 open-ended 判断。
- BEAM 每个 query 的 rubric 项数和 judge 调用数可审计，event ordering 使用 tau_norm。
- judge-gold sanity 证明合法参考答案不会被 retrieved evidence 反向判错。

数据/状态验收：

- query execution 记录 evaluation profile、answer prompt hash、judge prompt hashes、judge outputs、
  score components 和 assessment audit。
- 同一 history/query artifact replay 前后检索 unit membership 和顺序不变。
- 新 fingerprint 与旧 run 不同，且仅由方法语义变化驱动。
- 旧 generic-prompt run 和新 parity run 不能续跑或互相冒充。

性能验收：

- 不新增对 SUT/build/retrieval 的重复调用。
- PersonaMem MCQ judge 的 LLM judge 调用数为 0。
- 非 BEAM 多 rubric query 的额外 judge 调用数由协议显式记录，不通过隐藏重试产生。

回滚：

- 回滚 deployment 到上一个 sealed release。
- 不修改已完成 run 的 artifact、fingerprint 或 source store。
- 新 parity run 使用新 run ID、method fingerprint 和 report 目录。
- 旧 run 可作为 QA replay 的固定 construction/retrieval 来源，但不能直接续跑为 parity run。

## 11. 风险与未决事项

风险：

- 官方 prompt 很长，复制到仓库时可能出现不可见字符或换行差异。用固定 prompt hash 测试防止漂移。
- BEAM event ordering 需要额外 LLM 对齐调用，judge 成本高于普通单次评分。按 raw ability 单独报告。
- PersonaMem 官方 MCQ 使用进程相关 shuffle；本 Phase 使用稳定 SHA-256 shuffle 保证可复现，必须在
  report 中明确该确定性改进。
- LoCoMo 官方没有规定唯一 answer prompt。报告必须明确 answer prompt 是本框架的 grounded
  projection，judge 才是官方 refined 口径。
- 旧 `llm_judge.py` 和其他通用 QA 路径仍可能被旧脚本引用。Phase 完成前必须用 `rg` 清理 canonical
  imports，正式 run 只能有一个生产协议路径。

设计未决事项：无。真实 Answer/Judge replay 已完成，结果见下一节。

## 12. 完成记录

- 状态：implemented（2026-11-19）
- 实际偏离：
  - 四个 source-native prompt 和评分算法固定为仓库内常量，运行时不联网拉取官方仓库。
  - LoCoMo Refined 使用 `locomo-refined-grounded-answer.v1` 作为本框架 answer projection；
    artifact 明确记录 `official_answer_prompt=false`，judge 使用官方 refined prompt。
  - PersonaMem MCQ 使用稳定 SHA-256 选项排序，替代官方进程相关 shuffle，并在 protocol metadata
    记录稳定的正确选项字母。
  - canonical report 用每个 protocol 提供的 `primary_score` 取代未标注口径的 `qa_accuracy`。
  - query result/execution、replay result/summary 和 report schema version 提升到 2；旧 schema 不参与新 replay 的 completed 判定。
  - 修复 BEAM summarization 的 `bullet_points_covered` 实际为整数却被按列表物化的问题；该字段保持原始整数类型。
  - PersonaMem MCQ 输出不含 A-D 选项时规范化为 `INVALID` 并按确定性 0 分记录，不把模型未选择题误判为 replay task failure。
  - 同时修复 EvaluationEvolver 未透传 `targets` 导致 dedup batch fallback 从 NOOP 退化成 ADD
    的真实回归。
- 测试结果：
  - `tests/unit/evaluation`：221 passed。
  - `tests/integration/evaluation`：110 passed。
  - `tests/e2e/evaluation`：4 passed。
  - `template/evaluation/smoke_test`：10 passed。
  - `python -m compileall -q template tests`：通过。
  - `tests/test_hybrid91p8_contract.py`：3 passed。
  - 全量 `tests` 的剩余失败只来自既有 competition overlay 环境：本机缺 `aml_adapter`、
    `http://api:8000` 不可达，以及 rerank overlay 与当前 SUT 行为不一致；不属于 Phase 35。
- 真实 replay 结果：
  - source：`20261118_daily-v1_full_r3`，390 query、94 history、schema v1；源 `report.json`
    SHA256 运行前后均为 `eb5591c192eed653e10a2619c00392b1624e8a668485c5d43bf277096ac821cf`。
  - 迁移源：`20261118_daily-v1_full_r3_qa_source_v2_r1`，用当前 source adapter 重新物化
    EvaluationSpec；保留旧 ranked unit、顺序、unit 内容和 context sessions，不修改源 run。
    四个来源为 BEAM 160、PersonaMem 100、LongMemEval 70、LoCoMo Refined 60。
  - replay：`20261119_daily-v1_full_r3_qa_source_v2_r1`，model `DeepSeek-V4.1-Flash-1017`、
    thinking=true、reasoning=low、token limit disabled、workers=20、task attempts=3。
  - top10/20/50/100 各 390/390 succeeded，共 1,560 个 query/cutoff 结果；`task-errors.jsonl` 不存在，
    每档 report 均为 390 succeeded，最终写出 `REPLAY_COMPLETE`。
  - 每个结果保存 source-native protocol binding、完整 answer raw、`judge_outputs[]`、解析后的 judge 和
    score metrics。Smoke 已分别覆盖 LongMemEval、LoCoMo、PersonaMem deterministic MCQ 和
    BEAM 多 rubric 路径。PersonaMem 历史构建为 `dialogue_only`，因此本次只声明为
    retrieval-preserving Answer/Judge replay，不声明为完整 official system-profile reconstruction。
  - GLM replay：`20261119_daily-v1_full_r3_qa_source_v2_glm52-nothink_r1`，model `GLM-5.2`、
    thinking=false、reasoning effort 为空；top10/20/50/100 各 390/390 succeeded，共 1,560 个结果，0 active task error。
    两个 PersonaMem 回答为 `Final Answer: None`；按四选一无效回答记 0 分后补齐。原始 6 条失败尝试保留在
    `task-errors.pre_resume.jsonl`，补齐后的 `task-errors.jsonl` 不存在。
    primary metric：top10/20/50/100 的 BEAM 0.3510/0.4078/0.4451/0.4240，LoCoMo
    0.3000/0.3833/0.4000/0.3500，LongMemEval 0.7000/0.7143/0.7571/0.7571，PersonaMem
    0.3900/0.4000/0.3500/0.4000。
- 遗留项：若要用 `official_system_profile` 重建 PersonaMem history，需要另跑新的 formal run；本次未重建记忆。
