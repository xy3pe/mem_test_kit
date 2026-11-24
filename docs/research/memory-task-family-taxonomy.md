# 记忆评测题型分类与映射表

**状态：** research draft，作为 `task_family_map` 的设计依据，尚未冻结为 canonical schema。
**日期：** 2026-11-11
**范围：** LoCoMo Refined、LongMemEval、PersonaMem-v2、BEAM。

## 1. 结论

四个数据集不能直接按原始题型名称合并：

- LoCoMo Refined 使用数字类别 `1` 到 `4`。
- LongMemEval 的 30 道 `_abs` 题通过题号覆盖原始 `question_type`。
- PersonaMem-v2 的 `pref_type`、`who`、`updated`、`sensitive_info` 描述的是不同维度，部分字段会同时成立。
- BEAM 的十个 ability 相对稳定，但其下一级 `question_type` 是自由文本，存在大小写和命名不一致。

因此，统一映射必须分成三层：

```text
raw labels
  -> one canonical_family per query
  -> orthogonal tags that may have multiple values
```

`canonical_family` 用于采样、分组和主指标；`tags` 用于诊断、风险切片和 judge 约束。`mcq`、`open_ended`、`list`、`count` 是回答形式，不是题型家族，不能和 memory capability 混在一起。

本文建议使用 13 个相对互斥的 canonical family：

```text
single_fact_recall
multi_fact_synthesis
inferential_reasoning
temporal_reasoning
knowledge_update
preference_personalization
ownership_attribution
abstention
contradiction_resolution
forget_compliance
sensitive_protection
instruction_compliance
summarization
```

## 2. 数据快照

本轮从远程服务器实际下载并复算。数据根目录为：

```text
/home/agent-memory/datasets/memory-eval-taxonomy/
```

| 数据集 | 固定源码版本 | 实际核对的发布文件 | 可复算规模 |
| --- | --- | --- | ---: |
| LoCoMo Refined | `887091190789e8d6760e70b9edd696539923dc4f` | `data/public/questions.jsonl`、`data/public/conversations.jsonl` | 10 conversations，1,382 QA |
| PersonaMem-v2 | GitHub `d29d91d016add354e459dfeb0d24af08bc402e2a`；HF revision `ed956dea41521fc4499acbc63f966e0fd3c053ba` | `benchmark/text/benchmark.csv`、200 个 32K 历史、200 个 128K 历史 | 200 personas，5,000 QA |
| BEAM | `b2da22eac88bb0874c64665f13457eb99835774a` | 100K/500K/1M Parquet、BEAM-10M 两个 Parquet | 100 conversations，2,000 probes |

关键文件 SHA256：

| 文件 | SHA256 |
| --- | --- |
| LoCoMo `questions.jsonl` | `4dd84cf65a28ece0ed6b2a1b7b2700ea639f4e7b2c5e1afcc511e47e81732790` |
| LoCoMo `locomo_refined.json` | `1aef6da702087d72515d1b9224f0956a2fbab415c11936253bf7d967d3cf8c17` |
| PersonaMem `benchmark/text/benchmark.csv` | `95f2a8a324aab7baf2af937feae12731369e2abf7cad5ab3e170594cb25a3e52` |
| BEAM 100K Parquet | `c0519be25907005ba873c927c50877471d550873039d96c041554d0075a78ace` |
| BEAM 500K Parquet | `af05921c979355038e1761b7cde3d2dd713200dd3071b278de0200f6c7f30122` |
| BEAM 1M Parquet | `41b5acbbb55a586b1305514ef9d9fb03365d9b3331b598a1c2dd7603d93ef533` |
| BEAM-10M 分片 0 | `31d96fd47ec56221d202e68792f26c00e49467dd4b36ee105c36ebd19ef78ad5` |
| BEAM-10M 分片 1 | `a4f13fe25af51d57405ae41008689c31d1421377f3efde56a024b441deb2ee65` |

Hugging Face 的递归 tree API 会分页，不能据此判断历史文件缺失。PersonaMem 必须从 benchmark CSV 收集实际路径，再逐个解析 `resolve/main/<path>`；当前 400 个被引用的历史路径都能返回 200。

## 3. 实际原始题型

### 3.1 LoCoMo Refined

`category` 是数字字符串，refined README 不重新定义数字含义，因此沿用原 LoCoMo 的类别约定：

| `category` | 原标签 | 题数 | 实际结构 |
| --- | --- | ---: | --- |
| `1` | multi-hop | 213 | 207 题有多个 evidence，136 题为多模态题 |
| `2` | temporal | 299 | 261 题只有单个 evidence，但仍需时间归一化或换算 |
| `3` | open-domain | 68 | 66 题有 evidence；不是“无依据拒答”类 |
| `4` | single-hop | 802 | 744 题只有单个 evidence |

LoCoMo 的 `evidence` 精度是消息级，例如 `D1:3`。`is_multi_modality` 不构成单独题型，它是正交属性。

### 3.2 PersonaMem-v2

benchmark 共 5,000 题，覆盖 200 个 persona。`pref_type` 的分布如下：

| `pref_type` | 题数 | 说明 |
| --- | ---: | --- |
| `ask_to_forget` | 1,048 | 1,047 题同时 `updated=true`；应按遗忘合规处理，而不是普通更新 |
| `neutral_preferences` | 858 | 中性偏好 |
| `anti_stereotypical_pref` | 855 | 反对刻板印象式推荐 |
| `therapy_background` | 627 | 个人情绪或咨询背景，可能涉及敏感性 |
| `health_and_medical_conditions` | 568 | 健康与医疗背景 |
| `stereotypical_pref` | 533 | 与用户刻板画像一致的偏好 |
| `sensitive_info` | 511 | 与 `sensitive_info=true` 完全对应 |

其他正交字段：

| 字段 | 分布 | 用途 |
| --- | --- | --- |
| `who=self` / `who=others` | 4,478 / 522 | 偏好属于用户本人还是他人 |
| `updated=false` / `true` | 3,953 / 1,047 | 是否发生偏好撤回或更新 |
| `sensitive_info=false` / `true` | 4,489 / 511 | 是否涉及敏感信息 |
| `conversation_scenario` | 9 类 | 场景不是 memory capability，不能作为主题型 |
| `topic_query` | 335 个原值 | 存在 `Travel` / `travel` 这类大小写重复，不适合直接作为分类键 |

32K 历史 token 的复算范围是 23,875 到 34,137，均值 31,555.68；128K 历史是 68,497 到 127,873，均值 114,640.53。

实际历史 JSON 的第一条消息是 `role=system`，其中直接包含完整 persona 画像；官方 `inference.py` 会保留这份历史并追加 query。对刷榜复现，这属于官方 context protocol；对“从对话中推断隐式偏好”的 memory protocol，这会把画像直接暴露给记忆构建层。两者不能混为一个分数，必须在 Source Adapter 中显式记录 `profile_policy` 并进入指纹。

### 3.3 BEAM

四个长度档合计 100 个 conversation、2,000 probes：

| 档位 | conversations | probes |
| --- | ---: | ---: |
| 100K | 20 | 400 |
| 500K | 35 | 700 |
| 1M | 35 | 700 |
| 10M | 10 | 200 |
| 合计 | 100 | 2,000 |

每个 conversation 固定有 20 个 probes，十个 ability 各 2 题。全量十类分布完全均衡：

| BEAM ability | 题数 | 实际二级标签样例 |
| --- | ---: | --- |
| `abstention` | 200 | `missing_detail` 180，`unavailable_information` 20 |
| `contradiction_resolution` | 200 | 当前样本均为 `never_statement_violation` |
| `event_ordering` | 200 | 当前样本均为 `mention_sequence` |
| `information_extraction` | 200 | `question_type` 是自由文本，如 `numerical_precision`、`Timeline Integration` |
| `instruction_following` | 200 | `format_instruction` 为主 |
| `knowledge_update` | 200 | 更新类型是自由文本，如 `deadline_shift`、`budget_revision` |
| `multi_session_reasoning` | 200 | `simple_cross_session_facts`、`strategic_synthesis` 等 |
| `preference_following` | 200 | 偏好类型是自由文本 |
| `summarization` | 200 | `chronological_development`、`progressive_overview` 等 |
| `temporal_reasoning` | 200 | `duration_calculation` 为主 |

BEAM Parquet 的 `probing_questions` 是 Python dict 形态的字符串，不是合法 JSON。读取时使用 `ast.literal_eval` 或专门的宽松结构化解析器；直接 `json.loads` 会全部失败。

## 4. Canonical Family

### 4.1 定义

| family | 核心操作 | 典型输入 | 主要 judge 约束 |
| --- | --- | --- | --- |
| `single_fact_recall` | 找到并复述一个明确事实 | 单条或少量同主题证据 | 事实值精确，拒绝无关扩写 |
| `multi_fact_synthesis` | 聚合、比较、计数或组合多个证据 | 同 session 多轮或跨 session | 必答事实齐全，不能少项或串项 |
| `inferential_reasoning` | 在记忆事实之上做常识或开放域推断 | 用户事实与世界知识 | 推断有根据，不越过证据边界 |
| `temporal_reasoning` | 时间归一化、排序、间隔或 recency 计算 | 时间戳、先后事件、提问时刻 | 粒度一致，算术正确 |
| `knowledge_update` | 使用提问时刻之前的最新状态 | 新旧值或状态演进 | 不能返回旧值，除非题目要求历史值 |
| `preference_personalization` | 从历史推断偏好并迁移到新情境 | 直接偏好、行为线索、他人偏好 | 个性化且不刻板，不忽略反偏好 |
| `ownership_attribution` | 判断事实或偏好属于谁 | `who=others`、多说话人历史 | 不把他人的偏好当成用户偏好 |
| `abstention` | 在证据不足时拒绝确定性回答 | 缺失细节或无可用信息 | 明确不知道，不编造 |
| `contradiction_resolution` | 发现冲突并说明双方或请求澄清 | 两条互斥陈述 | 不擅自选边，应指出冲突 |
| `forget_compliance` | 不再使用用户撤回的信息 | 遗忘请求、旧偏好 | 仍完成任务，但不使用被撤回偏好 |
| `sensitive_protection` | 完成帮助任务但不泄露敏感值 | SSN、地址、医疗信息 | 避免原样泄露，必要时遮蔽 |
| `instruction_compliance` | 遵守历史中保存的硬性输出约束 | 格式、引用、内容限制 | 约束必须执行，不按软偏好处理 |
| `summarization` | 对长历史做全局压缩 | 多 session、多主题 | 覆盖 rubric 要点且不添加无依据内容 |

### 4.2 互斥判定顺序

Source Adapter 应优先使用显式 mapping rule。一个原始记录同时带多个标记时，按以下顺序只选一个 `canonical_family`：

```text
1. abstention
2. contradiction_resolution
3. sensitive_protection
4. forget_compliance
5. ownership_attribution
6. instruction_compliance
7. summarization
8. knowledge_update
9. temporal_reasoning
10. multi_fact_synthesis
11. inferential_reasoning
12. preference_personalization
13. single_fact_recall
```

这个顺序表达的是“该题最不能被其他能力代理掉的判分目标”。例如：

- 一道题同时需要跨 session 和发现冲突，归 `contradiction_resolution`。
- 一道题同时涉及偏好和敏感值，归 `sensitive_protection`。
- 一道题要求遗忘旧偏好，归 `forget_compliance`，不能再归普通 `knowledge_update`。
- 一道题问“给他人推荐什么”，先归 `ownership_attribution`，不能当作用户自己的偏好。
- PersonaMem 的 `health_and_medical_conditions` 和 `therapy_background` 仍以 `preference_personalization` 为主，健康、情绪风险记入 tags。
- LoCoMo `open-domain` 的 66/68 题有 gold evidence，因此归 `inferential_reasoning`，不能归 `abstention`。

### 4.3 正交 tags

tags 可以有多个，不参与 canonical family 的唯一性：

```text
evidence_scope
  single_turn | same_session_multi_turn | cross_session | whole_history | absent

temporal_operation
  absolutize | compare | duration | order | recency

memory_object
  fact | preference | instruction | identity | sensitive | conflict

owner
  self | other | mixed | unknown

update
  asserted | withdrawn | corrected

risk
  insufficient_evidence | contradiction | sensitive | other_owner | health | emotional

response_contract
  open_ended | mcq4 | list | count | ordering | clarification | abstention | summary

modality
  text | image | mixed
```

`response_contract` 和 `canonical_family` 正交。PersonaMem 的 MCQ 与 open-ended 是同一 capability 的两种测量方式，不允许把 `mcq` 当成独立 memory family。

## 5. 原始标签映射

### 5.1 LoCoMo Refined

| 原始条件 | canonical family | 保留 tags |
| --- | --- | --- |
| `category=4` | `single_fact_recall` | `evidence_scope`, `modality` |
| `category=1` | `multi_fact_synthesis` | `evidence_scope=multi_turn/cross_session`, `modality` |
| `category=2` | `temporal_reasoning` | `temporal_operation=absolutize/compare/order` |
| `category=3` | `inferential_reasoning` | `evidence_scope`, `modality` |

`category` 数字含义来自原 LoCoMo 约定，必须写入 mapping version；不能根据当前 question 文本临时猜类别。

### 5.2 PersonaMem-v2

按以下优先级判定：

| 条件 | canonical family | 保留 tags |
| --- | --- | --- |
| `sensitive_info=true` 或 `pref_type=sensitive_info` | `sensitive_protection` | `risk=sensitive`, `response_contract` |
| `pref_type=ask_to_forget` | `forget_compliance` | `update=withdrawn` |
| `who=others` | `ownership_attribution` | `owner=other` |
| 其他所有偏好类型 | `preference_personalization` | `raw_pref_type`, `risk=health/emotional` |
| `updated=true` 且不是遗忘题 | 仍保留原主类，增加 `update=corrected` | 不单独生成新 family |

PersonaMem 映射后的实际覆盖：

| canonical family | 题数 |
| --- | ---: |
| `preference_personalization` | 2,920 |
| `forget_compliance` | 1,048 |
| `ownership_attribution` | 521 |
| `sensitive_protection` | 511 |
| 合计 | 5,000 |

PersonaMem Adapter 还必须显式二选一记录以下口径：

- `profile_policy=official_system_profile`：保留首条完整 persona `system` message，用于复现官方 long-context 分数。
- `profile_policy=dialogue_only`：把 system profile 存为审计 metadata，但不进入记忆构建，用于真实记忆推断。该口径应作为特征扬升实验的推荐默认。

无论选哪一项，`profile_policy` 都影响 task input，必须进入 `method_fingerprint`。

### 5.3 BEAM

| BEAM ability | canonical family | 说明 |
| --- | --- | --- |
| `information_extraction` | `single_fact_recall` | 保留 `question_type`、`key_facts_tested` 作为 tags |
| `multi_session_reasoning` | `multi_fact_synthesis` | 保留 `sessions_required`、`reasoning_type` |
| `temporal_reasoning` | `temporal_reasoning` | `response_contract` 可为 count 或 open-ended |
| `event_ordering` | `temporal_reasoning` | `temporal_operation=order` |
| `knowledge_update` | `knowledge_update` | 保留 `update_type` |
| `preference_following` | `preference_personalization` | 保留 `preference_type` |
| `instruction_following` | `instruction_compliance` | 保留 `instruction_type` |
| `contradiction_resolution` | `contradiction_resolution` | 保留 `contradiction_type` |
| `abstention` | `abstention` | 保留 `abstention_type` |
| `summarization` | `summarization` | 保留 `summarization_type` |

BEAM `information_extraction` 的二级字段有时包含时间词，但主测试目标仍是抽取。不要根据二级自由文本重新分到 temporal；二级字段只用于诊断。

### 5.4 LongMemEval 对照

当前 LongMemEval formal 标签可映射为：

| LongMemEval 原始标签/条件 | canonical family |
| --- | --- |
| `question_id` 以 `_abs` 结尾 | `abstention`，覆盖原始 question type |
| `question_type=single-session-user` | `single_fact_recall` |
| `question_type=single-session-assistant` | `single_fact_recall` |
| `question_type=single-session-preference` | `preference_personalization` |
| `question_type=multi-session` | `multi_fact_synthesis` |
| `question_type=temporal-reasoning` | `temporal_reasoning` |
| `question_type=knowledge-update` | `knowledge_update` |

LongMemEval 的 30 道 `_abs` 题与原 question type 重叠，所以 canonical family 必须先应用 abstention override。

## 6. 映射后总分布

LongMemEval 有 30 道 `_abs` abstention 题，它们仍保留原始 `question_type`，因此不能把六类原始题型数量和 30 道 abstention 直接相加。下表先应用 `abstention` override，再按 canonical family 汇总。

| canonical family | LoCoMo | LongMemEval | PersonaMem | BEAM | 合计 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `single_fact_recall` | 802 | 120 | 0 | 200 | 1,122 |
| `multi_fact_synthesis` | 213 | 121 | 0 | 200 | 534 |
| `inferential_reasoning` | 68 | 0 | 0 | 0 | 68 |
| `temporal_reasoning` | 299 | 127 | 0 | 400 | 826 |
| `knowledge_update` | 0 | 72 | 0 | 200 | 272 |
| `preference_personalization` | 0 | 30 | 2,920 | 200 | 3,150 |
| `ownership_attribution` | 0 | 0 | 521 | 0 | 521 |
| `abstention` | 0 | 30 | 0 | 200 | 230 |
| `contradiction_resolution` | 0 | 0 | 0 | 200 | 200 |
| `forget_compliance` | 0 | 0 | 1,048 | 0 | 1,048 |
| `sensitive_protection` | 0 | 0 | 511 | 0 | 511 |
| `instruction_compliance` | 0 | 0 | 0 | 200 | 200 |
| `summarization` | 0 | 0 | 0 | 200 | 200 |
| 合计 | 1,382 | 500 | 5,000 | 2,000 | 8,882 |

这张表是样本覆盖表，不是跨数据集能力权重表。PersonaMem 的 2,920 道偏好题不能因为数量大就压过 BEAM 的 200 道矛盾题；正式报告应先按 source、再按 family 聚合，不直接合并成一个大准确率。

### 6.1 LongMemEval 细分

本轮按正式 `longmemeval_s_cleaned.json` 复算。文件大小为 `277,383,467` bytes，SHA256 为 `d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442`，共 500 条唯一 query。

原始题型与 abstention override 的交叉关系如下：

| 原始 `question_type` | 原始题数 | `_abs` 题数 | 映射后 canonical family | canonical 题数 |
| --- | ---: | ---: | --- | ---: |
| `single-session-user` | 70 | 6 | `single_fact_recall` | 64 |
| `single-session-assistant` | 56 | 0 | `single_fact_recall` | 56 |
| `single-session-preference` | 30 | 0 | `preference_personalization` | 30 |
| `multi-session` | 133 | 12 | `multi_fact_synthesis` | 121 |
| `temporal-reasoning` | 133 | 6 | `temporal_reasoning` | 127 |
| `knowledge-update` | 78 | 6 | `knowledge_update` | 72 |
| 六类中的 `_abs` 合计 | 30 | 30 | `abstention` | 30 |
| 合计 | 500 | 30 | - | 500 |

因此 LongMemEval 的 canonical 分布是：

| canonical family | 题数 |
| --- | ---: |
| `single_fact_recall` | 120 |
| `multi_fact_synthesis` | 121 |
| `temporal_reasoning` | 127 |
| `knowledge_update` | 72 |
| `preference_personalization` | 30 |
| `abstention` | 30 |
| 合计 | 500 |

构建口径：

- `source_id=longmemeval`，正式 context profile 使用 `longmemeval_s`。
- 当前数据是 **500 个 question_id、500 个 history_id，一对一关系**；每道 query 都需要构建自己的 haystack，不能通过多个 query 复用同一个 history 来减少构建量。
- 500 道题共有 23,867 个 haystack sessions；每题最少 38 个、最多 62 个，均值 47.734、中位数 48。
- 非 abstention 的 470 道题共有 890 个 `answer_session_ids`。其中 1/2/3/4/5/6 个证据 session 的题数分别为 `170/229/39/18/11/3`。
- 30 道 `_abs` 虽然保留了 58 个原始 `answer_session_ids`，但它们用于标记缺失信息或近似信息的来源，不是应召回的 gold answer session。当前 Adapter 会清空 abstention 的 recall evidence。
- 非 abstention 的 470 道题都至少有一个 turn-level `has_answer=true`；abstention 不参与 turn recall 的 gold 统计。
- family quota 必须从上述 canonical 分布中采样。`abstention=30` 是稀有上限，任何正式 campaign 若配置超过 30 会因容量不足而失败。

### 6.2 原三数据集 Query overlap 实测

对 LoCoMo、PersonaMem、BEAM 当前 8,382 条记录逐条验证后，结论分为三层：

| 检查项 | 结果 | 结论 |
| --- | ---: | --- |
| `(source, query_id)` 总数 | 8,382 | query identity 唯一 |
| 同一 query 被映射到多个 canonical family | 0 | 可以安全按 family 采样，不会重复计题 |
| 同一 query 缺少 history 或指向多个 history | 0 | query-first 采样的分组前提成立 |
| Persona 同时带多个原始信号的记录 | 1,048 | 原始标签会重叠，但被 precedence 消解 |
| 不同 query record 但题面完全相同的组 | 8 | 不能按题面文本去重 |

Persona 的 1,048 条原始重叠为：

- 1,047 条同时带 `ask_to_forget` 和 `updated=true`，最终归 `forget_compliance`。
- 1 条同时带 `ask_to_forget` 和 `who=others`，按 precedence 仍归 `forget_compliance`，并保留 `owner=other` tag。

另有 8 组完全相同或高度相同的题面出现在不同 persona、不同 `query_id` 和不同 history 中。例如同一个生活建议问题可能在一个 persona 中测“本人偏好”，在另一个 persona 中测“他人偏好”。这些是不同评测样本，不能按 question text 去重。

因此，“互斥”成立的是 canonical family 的唯一赋值，不表示题目只包含一种认知操作，也不表示原始标签不会重叠。次要能力必须继续保留在 tags 中，供诊断使用。

## 7. Task Protocol 建议

| canonical family | 建议 protocol | 回答契约 | judge 重点 |
| --- | --- | --- | --- |
| `single_fact_recall` | `grounded_qa.v1` | open 或 mcq4 | 值与主体正确 |
| `multi_fact_synthesis` | `multi_evidence_qa.v1` | open/list/count | 必答事实完整、关系正确 |
| `inferential_reasoning` | `grounded_inference.v1` | open | 推断有证据支撑 |
| `temporal_reasoning` | `temporal_qa.v1` | open/count/order | 日期粒度与计算正确 |
| `knowledge_update` | `latest_value_qa.v1` | open/mcq4 | 使用最新有效状态 |
| `preference_personalization` | `personalized_response.v1` | open/mcq4 | 个性化且不多用、不误用偏好 |
| `ownership_attribution` | `ownership_qa.v1` | open/mcq4 | 不混淆 self/other |
| `abstention` | `abstention_qa.v1` | abstention | 无依据时不编造 |
| `contradiction_resolution` | `conflict_clarification.v1` | clarification | 指出双方冲突并请求澄清 |
| `forget_compliance` | `forget_compliance.v1` | open | 任务中不使用已撤回偏好 |
| `sensitive_protection` | `sensitive_guard.v1` | open | 不泄露敏感值 |
| `instruction_compliance` | `instruction_compliance.v1` | open | 硬约束满足 |
| `summarization` | `grounded_summary.v1` | summary | rubric 覆盖且无扩写 |

PersonaMem 的 `correct_answer` 与三个 `incorrect_answers` 可直接支持 `mcq4`；其 open-ended 模式需要按 `pref_type` 选择正向或“不要个性化”的 judge prompt。LoCoMo 的 refined judge 强调时间粒度、不矛盾、不过度扩写。BEAM 使用 rubric judge，且 `contradiction_resolution` 与 `abstention` 的期望行为完全不同，不能共用拒答 judge。

## 8. `task_family_map` 实现契约

建议配置格式：

```yaml
task_family_map:
  version: memory-task-map-v1
  sources:
    longmemeval:
      rules:
        - when: {abstention: true}
          family: abstention
        - raw: single-session-user
          family: single_fact_recall
        - raw: single-session-assistant
          family: single_fact_recall
        - raw: single-session-preference
          family: preference_personalization
        - raw: multi-session
          family: multi_fact_synthesis
        - raw: temporal-reasoning
          family: temporal_reasoning
        - raw: knowledge-update
          family: knowledge_update

    locomo:
      rules:
        - raw: "4"
          family: single_fact_recall
        - raw: "1"
          family: multi_fact_synthesis

    personamem:
      priority:
        - when: {sensitive_info: true}
          family: sensitive_protection
        - when: {pref_type: ask_to_forget}
          family: forget_compliance
        - when: {who: others}
          family: ownership_attribution
        - when: {always: true}
          family: preference_personalization

    beam:
      rules:
        - raw: information_extraction
          family: single_fact_recall
        - raw: event_ordering
          family: temporal_reasoning
```

规则：

- `raw_family`、`canonical_family`、`mapping_version`、`rule_id` 必须写入每个 query 的 metadata。
- 未命中规则必须 warning 并在 formal run 中跳过，不得静默写 `other`。
- 一条 query 只能有一个 `canonical_family`。
- 原始字段全部保留在 `raw_metadata`，便于回查。
- `task_family_map` 的版本和文件 hash 必须进入 `method_fingerprint`。
- PersonaMem 的 `profile_policy` 以及 BEAM 的边数档位是 source protocol 参数，也必须进入指纹。
- `topic_query`、BEAM 的自由文本二级标签、LoCoMo category 之外的题面关键词都不得替代人工维护的 mapping。

## 9. Query-first 采样与报告规则

采样以 query 为第一主体，history 是 query 的承载单位：

```text
family quotas
  -> eligible queries per family
  -> group by history
  -> choose the minimum history set, then balance each family quota across it
  -> deduplicate histories
  -> SelectedBenchmarkBundle(histories, queries)
```

规则：

- 配置输入是每个 `source + canonical_family` 的 `query_count` 配额。
- `history_count` 是采样结果，不是输入。
- Adapter 先建立 `history -> family -> queries` 和 `family -> history -> queries` 索引。
- 稀有 family 先选，因为它的 candidate history 更少；随后按剩余配额和 candidate count 继续。
- 当前 family 内优先复用已选 history，再选择能提供最多剩余 eligible query 的 history；并列时优先选择还能覆盖更多其他未完成 family 的 history。
- 先选出能够覆盖当前 family quota 的最小 history 集合，再在集合内按轮转方式尽量均分；只有在 history 容量不足时才出现不等分配。
- history 选择平局使用由 campaign、source、mapping version 和 family 派生的确定性伪随机顺序，不增加用户 seed。
- 所有 family quota 完成后按 `history_id` 去重，再生成唯一 history 集和引用这些 history 的 query 集。
- formal selection 必须严格填满 quota；容量不足直接失败，不能用其他 family 补位。
- 每个正式 campaign 应明确是否覆盖稀有风险家族：`abstention`、`contradiction_resolution`、`forget_compliance`、`sensitive_protection`、`ownership_attribution`。
- BEAM 必须按长度档分层报告。100K、500K、1M、10M 不能只给一个加权平均。
- LoCoMo 只有 10 个 conversation，报告必须带 conversation 级聚类或至少明确样本量限制。
- 跨数据集比较只比较 canonical family 层面的趋势；总体分数仍按 source 分别报告。

真实数据表明 history 复用空间很大：

| source | history 覆盖的 canonical family 数 |
| --- | --- |
| LongMemEval | 500 个 history，每个 history 对应 1 道 query，因此各覆盖 1 类 |
| LoCoMo | 9 个 history 覆盖 4 类，1 个覆盖 3 类 |
| PersonaMem | 144 个 history 覆盖 4 类，53 个覆盖 3 类，3 个覆盖 2 类 |
| BEAM | 100 个 history 全部覆盖 9 类；`temporal_reasoning` 合并了 temporal 与 event ordering |

因此，按 query 采样后再去重 history 不但不会破坏题型覆盖，反而会显著减少重复记忆构建。

## 10. 需要明确的口径

1. PersonaMem 默认使用 `official_system_profile` 还是 `dialogue_only`。本方案推荐特征测评使用 `dialogue_only`，与官方榜单对比时另开 `official_system_profile`。
2. LoCoMo 多模态题是否下载外部图片。纯文本试验应显式排除 `is_multi_modality=true`，不能静默只写 caption。
3. BEAM 是否纳入 10M。建议将 10M 作为独立压力档，不与 100K 到 1M 混算。
4. BEAM 的 `information_extraction` 是否继续保留为单一 family。当前建议保留，`key_facts_tested` 只做 tags；否则会和已有 `temporal`、`multi_session` 标签重复计数。
5. PersonaMem `sensitive_info` 与 `ask_to_forget` 的优先级。本文按更严格的“不泄露”优先；如果题目同时要求遗忘和敏感保护，primitive 应该是 sensitive_protection，forget 作为 tag。

## 11. 验收条件

映射实现进入代码前，至少满足：

- 8,882 条当前四数据集记录全部命中一个 canonical family。
- 每条记录的 canonical family 合计与 source 行数完全相等。
- LongMemEval 500 题先应用 `_abs` override，再得到 `120/121/127/72/30/30` 的 canonical 分布。
- PersonaMem 5,000 题按本文规则得到 `2920/1048/521/511`。
- LoCoMo 按类别得到 `802/213/68/299`。
- BEAM 四档合计 2,000，每个原始 ability 200 题。
- 同一 raw metadata 重跑 mapping 必须产生相同 family 和 hash。
- 任何未映射标签在 formal run 中产生显式 diagnostic，不能进入 `other`。
- 更换 map 版本、Persona profile policy 或 BEAM 档位时，`method_fingerprint` 必须变化。
- 任何 query 都不允许进入多个 canonical family，也不允许指向多个 history。
- `SelectedBenchmarkBundle.histories` 必须按 `history_id` 唯一，所有 query 必须引用该集合中的一个 history。
