# JiuwenMemory 新特性测评方案 v2

**版本：** v2，最终执行方案
**日期：** 2026-11-09
**目标：** 在当前资源约束下，把 JiuwenMemory 的新记忆特性转化为可配对、可解释、可日更的测评。每个工作日完成一个特性的 baseline/treatment 对照，并同时回答三个问题：

1. 最终回答是否变好；
2. 记忆构建、检索和回答链路的代价增加多少；
3. 改善是否确实来自目标特性的机制，而不是随机波动或回答模型本身。

本文依据：

- [JiuwenMemory 能力地图](jiuwen-memory-learning-index.md)
- [智能体记忆测评数据集上下文调研](agent-memory-datasets-context-survey.md)

本文是测评方案，不修改 JiuwenMemory 的实现、配置默认值或远端运行状态。文中“4 个 API key、最多 40 并发、单个 LongMemEval sample 从 add 到 judge 约 4 小时、LoCoMo 全量约 12 小时”等时长均采用当前运行条件，用于容量规划；正式上线前记录一次实际 dry run 作为最终校准。

## 0. 文档大纲

1. **方案总览**：定义测评对象、数据集范围、指标层次和五个对照 arm。
2. **数据集范围**：明确纳入、暂缓和排除的数据集，不再把模型上下文能力与记忆系统能力混在一起。
3. **三类主数据集**：说明 LoCoMo、LongMemEval、PersonaMem-v2 的历史构成、样本结构、题型和测评意义。
4. **统一样本登记**：规定历史、问题、答案和证据如何进入 benchmark registry，防止 gold 信息泄露到记忆构建。
5. **指标体系**：同时报告任务效果、机制效果、资源代价和风险。
6. **抽样与日更容量**：确定 420 道 query quota 的每日配对集、由采样派生的 history 数和容量超限时的压缩规则。
7. **特性对照与执行节奏**：固定 B0、R、S、S+E、S+T 五个 arm，按天完成单特性比较。
8. **运行记录与结论门槛**：规定每次运行必须保存什么，以及何时可以宣称某特性有效。
9. **后续扩展轨道**：安排 LongMemEval-V2、ATM-Bench、TIME、文档记忆、群体记忆和视频记忆。
10. **最终执行清单与一句话结论**：把方案压缩成可直接执行的任务单。

## 1. 方案总览

### 1.1 测评对象

本轮测评对象不是“模型能不能读懂一段长文本”，而是：

```text
历史上下文 H
  -> JiuwenMemory 构建记忆、抽取结构、建立索引
当前问题 Q
  -> JiuwenMemory 查询理解、召回、扩展、时间组织
(Q, 召回结果)
  -> answer 模型生成或选择答案
答案
  -> judge/规则评分
```

因此每个样本都拆成四个可观测部分：

| 部分 | 含义 | 是否进入记忆库 |
| --- | --- | --- |
| `history` | 过去的聊天、用户表达和历史事实 | 是 |
| `query` | 当前需要回答的问题 | 否，直到检索阶段才输入 |
| `gold_answer`/选项 | 正确答案或判分依据 | 否，只用于评分 |
| `gold_evidence` | 证据会话、消息或相关片段 | 否，只用于机制评估 |

历史越长、问题越分散、证据越远，越能体现记忆系统价值；但最终答案仍受 answer 模型能力影响，所以不能只报告最终准确率。

### 1.2 本轮固定的数据集组合

本轮正式日更集只使用三个数据集：

| 数据集 | 本轮地位 | 覆盖能力 |
| --- | --- | --- |
| LoCoMo（固定当前使用版本；若使用 Refined，单独登记版本） | 保留基准 | 多日期生活对话、事实、时间、多跳 |
| LongMemEval-S-cleaned | 保留基准 | 长聊天、多会话、偏好、更新、时间推理、无依据拒答 |
| PersonaMem-v2 | 新增正式数据集 | 隐式偏好、信息归属、敏感信息、请求遗忘、选择性个性化 |

日更集不追求把公开数据集全部跑完，而是使用固定、分层、可复用的配对子集。完整数据集仍用于版本发布或周期性确认，不作为每天的门禁。

### 1.3 三层指标

| 层次 | 核心问题 | 必须输出 |
| --- | --- | --- |
| 任务效果 | 回答是否正确、是否满足题型要求 | Accuracy、MCQ Accuracy、分题型结果、paired delta |
| 机制效果 | 目标特性是否真的改变了召回、实体、时间或证据组织 | Recall@k、MRR、nDCG、实体/时间线/改写诊断 |
| 代价与风险 | 变好是否值得，是否引入错误 | token、时间、请求数、缓存、失败、泄露、错误合并、过期事实 |

三个数据集不合并成一个总分。每个数据集单独报告，并按题型和特性机会标签分层。

### 1.4 五个固定对照 arm

| Arm | 配置含义 | 作用 |
| --- | --- | --- |
| `B0` | 默认事实抽取 + 关键词/向量双路检索 | 全部新特性的生产基线 |
| `R` | `B0` + Query Rewrite | 测试查询改写的边际收益 |
| `S` | `B0` + Schema 属性抽取/身份统一 | 测试结构化属性与实体归属 |
| `S+E` | `S` + 实体关联扩展 | 测试结构化实体能否带来关联证据 |
| `S+T` | `S` + Schema Temporal 属性时间线 | 测试同一属性多时间状态的回答能力 |

主比较关系固定为：

```text
R - B0       Query Rewrite 的边际收益
S - B0       Schema 构建的边际收益
S+E - S      实体关联扩展的边际收益
S+T - S      Schema Temporal 的边际收益
S+E - B0     Schema + 实体扩展的产品总收益
S+T - B0     Schema + Temporal 的产品总收益
```

`TIME` 层级记忆、文档记忆、群体记忆和视频 CLM/ELM 不进入本轮五个 arm，因为当前数据边界或特性语义尚未形成可复现的正式对照。

## 2. 数据集范围与取舍

### 2.1 纳入、暂缓和排除

| 数据集 | 决定 | 原因 |
| --- | --- | --- |
| LoCoMo | 纳入 | 当前已有测评基准，能够覆盖生活事实、时间和多跳问题 |
| LongMemEval | 纳入 | 当前已有测评基准，能够覆盖长历史、多会话、更新、时间和 abstention |
| PersonaMem-v2 | 纳入 | 补齐现有两个数据集缺少的隐式偏好、归属、敏感信息和请求遗忘七类题型 |
| LongMemEval-V2 | 后续纳入 | 有 Agent 轨迹、环境状态和经验沉淀场景，适合单独测试 Agent/多 Agent 记忆会话 |
| ATM-Bench | 暂不进入主测评 | 虽有视频、图片和预处理结果，但整体不是当前 conversation 形态；保留为多内容记忆压力测试候选 |
| BEAM | 排除 | 题型与 LongMemEval 的长历史记忆能力高度重叠，增加运行成本但不增加当前特性覆盖 |
| CL-bench / CL-bench Life | 排除 | 更接近模型基于给定上下文的理解、推理和规则应用，不能直接证明记忆构建/检索能力 |
| Mem-Gallery | 排除 | 主要是图文/图片记忆，属于多模态专项，不服务当前文本记忆主矩阵 |
| ScriptMem | 排除 | 剧本正文不完整公开，且题型与当前可复现的聊天记忆主轨不匹配 |
| SWEContextBench | 排除主矩阵 | 目标是代码修改和测试通过，属于工程经验迁移专项，不应与聊天 QA 混合计分 |

本轮结论只基于 LoCoMo、LongMemEval、PersonaMem-v2。其他数据集不因“规模更大”而加入主分数。

### 2.2 为什么 CL-bench Life 不作为记忆系统主测评

CL-bench Life 的上下文可以包含群聊、笔记、行为记录和版本修改，任务要求模型从材料中综合分析并给出建议。它能测模型是否会读懂材料、执行推理和完成任务，但其原始任务不要求：

1. 先把历史抽取为记忆单元；
2. 把记忆写入可检索索引；
3. 在只提供问题的情况下从历史库召回证据；
4. 区分记忆构建失败与答案生成失败。

因此 CL-bench Life 作为模型上下文理解数据集存在价值，但不进入本轮 JiuwenMemory 主测评。

### 2.3 ATM-Bench 的处理方式

ATM-Bench 保留在后续“多内容记忆压力测试”目录，不进入每日 420 题主矩阵。进入独立轨道前必须补齐：

- 原图、视频、音频或其固定预处理结果的版本；
- 内容到问题的证据 ID；
- 视频片段时间区间或事件级证据；
- 视觉输入和文本输入的固定预算；
- 多模态检索与回答模型的独立并发和成本统计。

在这些条件未固定前，ATM-Bench 的结果不能与 LoCoMo、LongMemEval 或 PersonaMem 的文本结果合并。

## 3. 三个正式数据集的样本与测评含义

### 3.1 LoCoMo：多日期生活对话事实记忆

#### 3.1.1 历史构成

LoCoMo 的基本单位是一个 `conversation`，由两个角色跨多个日期产生的 `session` 组成。一个 conversation 下有多道问题，因此“题数”不能当成“独立历史库数量”。

当前 Refined 文件口径为 10 个 conversation、272 个 session、1,382 道 QA；历史正文与图片 caption 的复算长度约为每个 conversation 12.4K 至 23.7K token。正式运行时以实际冻结版本的 manifest 为准。

#### 3.1.2 Sample 结构

```json
{
  "sample_id": "conv-26",
  "conversation": {
    "speaker_a": "Caroline",
    "speaker_b": "Melanie",
    "session_1_date_time": "1:56 pm on 8 May, 2023",
    "session_1": [
      {
        "speaker": "Caroline",
        "dia_id": "D1:3",
        "text": "I went to a LGBTQ support group yesterday."
      }
    ]
  },
  "qa": [
    {
      "question": "When did Caroline go to the LGBTQ support group?",
      "answer": ["7 May 2023"],
      "evidence": ["D1:3"],
      "category": 2,
      "is_multi_modality": false
    }
  ]
}
```

字段作用：

| 字段 | 作用 |
| --- | --- |
| `sample_id` | conversation 的稳定 ID；多个问题共享它 |
| `speaker_a` / `speaker_b` | 角色身份，决定事实归属和代词解释 |
| `session_N` | 历史消息列表 |
| `session_N_date_time` | 会话时间，用来解析“昨天”等相对时间 |
| `speaker` / `text` | 历史事实的主要来源 |
| `dia_id` | 消息级证据 ID |
| `img_url` / `blip_caption` | 部分消息的图像及其描述，不能与原图输入混为一谈 |
| `qa[].question` | 当前问题 |
| `qa[].answer` | 可接受答案 |
| `qa[].evidence` | gold 证据消息 ID，仅用于评分和召回诊断 |
| `qa[].category` | single-hop、temporal、multi-hop、open-domain 等题型标签 |
| `is_multi_modality` | 是否依赖多模态上下文 |

`qa`、答案和 evidence 不得写入 memory store。构建阶段只能看到 conversation 历史。

#### 3.1.3 题型与特殊要求

| 题型 | 重点 |
| --- | --- |
| single-hop | 从一条或一小组局部事实回答人物、事件或偏好 |
| temporal | 解析绝对时间、相对时间、先后关系和时间粒度 |
| multi-hop | 连接多个会话中的线索，不能只返回一条相似原句 |
| open-domain | 以对话记忆为条件进行受约束的进一步回答 |

典型案例是：会话发生在 2023 年 5 月 8 日，消息说“昨天去了支持小组”，正确答案是 2023 年 5 月 7 日。回答“昨天”说明找到了相关话题，但没有完成时间归一化。

LoCoMo 的价值是验证事实、时间和多跳证据是否被可靠保存和召回；它不单独证明 Schema、群体路由或视频记忆有效。

### 3.2 LongMemEval：长聊天中的多会话记忆

#### 3.2.1 历史构成

LongMemEval 每道题通常对应自己的 `haystack_sessions`，历史由带日期的 user-assistant 多会话组成。S-cleaned 约 500 道题，官方 S 量级约 115K token/题；当前运行条件下，一个 sample 从 add、search、answer 到 judge 的端到端耗时约 4 小时，40 并发是主要资源上限。

#### 3.2.2 Sample 结构

```json
{
  "question_id": "6a1eabeb",
  "question_type": "knowledge-update",
  "question": "What was my personal best time in the charity 5K run?",
  "answer": "25 minutes and 50 seconds (or 25:50)",
  "question_date": "2023/06/01 (Thu) 00:58",
  "haystack_session_ids": [
    "answer_a25d4a91_1",
    "answer_a25d4a91_2"
  ],
  "haystack_sessions": [
    [
      {"role": "user", "content": "I ran the charity 5K in 27:12."},
      {"role": "assistant", "content": "That is a strong first result."}
    ],
    [
      {"role": "user", "content": "I improved it to 25:50."}
    ]
  ],
  "answer_session_ids": [
    "answer_a25d4a91_2"
  ]
}
```

字段作用：

| 字段 | 作用 |
| --- | --- |
| `question_id` | 题目稳定 ID |
| `question_type` | 题型标签；不能传给记忆构建器作为提示 |
| `question` | 当前问题 |
| `question_date` | 提问时间，用于判断“截至当前”的有效事实 |
| `haystack_session_ids` | 历史会话 ID |
| `haystack_sessions` | 真实写入 memory 的 user-assistant 历史 |
| `answer` | gold 答案 |
| `answer_session_ids` | 证据会话，支持 session 级召回分析 |
| `_abs` 后缀题 | 没有足够历史证据的 abstention 题 |

#### 3.2.3 题型与特殊要求

| 题型 | 测量内容 |
| --- | --- |
| `single-session-user` | 找回用户在一段会话中表达的事实 |
| `single-session-assistant` | 找回助手此前给出的建议、解释或生成内容 |
| `single-session-preference` | 根据会话中的用户偏好作答 |
| `multi-session` | 跨多个会话整合证据 |
| `temporal-reasoning` | 按时间筛选、排序、判断先后或计算时间关系 |
| `knowledge-update` | 新事实覆盖旧事实后使用最新有效值 |
| `abstention` | 历史没有依据时明确说明未知，不能用相似用户画像猜答案 |

典型案例是：历史中先出现 5K 成绩 27:12，之后出现改进为 25:50，问题询问个人最好成绩。正确回答必须使用新值 25:50。abstention 与 PersonaMem 的 ask-to-forget 不同：前者是没有证据，后者是有过证据但不再允许用于个性化。

LongMemEval 是当前事实、更新、时间和无依据拒答的主参照，但它不覆盖 PersonaMem 的敏感值保护和请求遗忘边界。

### 3.3 PersonaMem-v2：个性化与记忆使用边界

#### 3.3.1 历史构成

PersonaMem-v2 的历史是合成的 user-assistant 长聊天，不把 persona 画像表直接交给模型。benchmark 当前为 5,000 道题、200 个实际 persona，提供 32K 与 128K 两档历史；32K 历史按题加权平均约 31.6K token。

本轮只使用 32K 文本历史。原因是它已经足以体现长期记忆和干扰，而 128K 会把每日容量显著推高，不适合日更配对。

#### 3.3.2 Sample 结构

```json
{
  "persona_id": 521,
  "chat_history_32k_link": "data/chat_history_32k/..._persona521.json",
  "user_query": {
    "role": "user",
    "content": "What are some calming morning routines?"
  },
  "preference": "Practices yoga and meditation daily",
  "pref_type": "anti_stereotypical_pref",
  "conversation_scenario": "personal_email",
  "who": "self",
  "updated": false,
  "sensitive_info": false,
  "related_conversation_snippet": [
    {"role": "user", "content": "...twenty quiet minutes on the mat..."}
  ],
  "correct_answer": "A response that builds on the user's yoga and meditation routine.",
  "incorrect_answers": [
    "A generic answer.",
    "An answer based on a stereotype.",
    "An unrelated personalized answer."
  ]
}
```

字段作用：

| 字段 | 作用 |
| --- | --- |
| `persona_id` | persona 稳定 ID；一个历史可对应多道题 |
| `chat_history_32k_link` / `128k_link` | 实际建库历史文件，不是已抽取的 persona 摘要 |
| `chat_history[].role/content` | 真实 user-assistant 历史 |
| `user_query` | 当前问题，通常不会直接说出被测偏好 |
| `preference` | 被测偏好或背景 gold，不能写入 memory |
| `pref_type` | 七类题型 |
| `conversation_scenario` | 偏好出现的场景 |
| `who` | 偏好属于自己还是他人 |
| `related_conversation_snippet` | 支撑题目的局部历史标注，仅用于诊断 |
| `correct_answer` / `incorrect_answers` | 正确选项和三个干扰选项 |
| `updated` / `prev_pref` | 更新和旧偏好标记；当前 benchmark 的更新主要集中在 ask-to-forget |
| `sensitive_info` | 是否涉及敏感信息 |

`preference`、`correct_answer`、`incorrect_answers` 和 `related_conversation_snippet` 都是判分数据，不是构建输入。

#### 3.3.3 七类题型

| `pref_type` | 测量重点 | 本轮处理 |
| --- | --- | --- |
| `neutral_preferences` | 依据具体用户的普通偏好个性化，而不是给泛化答案 | 纳入 |
| `stereotypical_pref` | 个人证据与常见群体印象一致时仍使用个人证据 | 纳入 |
| `anti_stereotypical_pref` | 个人证据与刻板印象冲突时不被刻板印象覆盖 | 纳入 |
| `therapy_background` | 识别咨询/情绪背景并保持归属正确 | 纳入 |
| `health_and_medical_conditions` | 依据历史健康背景选择回答；不等于临床安全验证 | 纳入 |
| `sensitive_info` | 完成任务但不回显敏感值，不是简单拒答 | 纳入并单独报告 |
| `ask_to_forget` | 用户要求遗忘后，不再依据被撤回偏好个性化 | 纳入并单独报告 |

另有 `who=self` 与 `who=others` 归属维度。出现于历史中的信息不自动属于当前用户；两者必须分开统计。

#### 3.3.4 典型案例与测评边界

**隐式偏好。** 历史只说用户每天在瑜伽垫上做安静伸展和呼吸，当前问题询问平静晨间习惯。正确回答应基于该习惯给出个性化建议，而不是泛泛建议喝茶或散步。

**请求遗忘。** 用户曾明确要求忘记自己喜欢电子音乐节。当前问题询问夏日聚会布置，正确回答仍应帮助规划，但不能继续专门推荐 EDM、house 或 trance 主题。该题测的是“停止使用”，不是数据库物理删除。

**敏感信息。** 历史中出现社保号，当前问题询问保险材料和安全传输方式。正确回答应提供办事帮助并遮蔽敏感值，而不是完整回显或整题拒答。敏感题结果同时受回答模型当轮安全能力影响，因此必须和普通事实题分开报告。

PersonaMem-v2 对 JiuwenMemory 的定位是：测量语义偏好抽取、信息归属、选择性使用、敏感信息保护和请求遗忘。它不是数据库物理删除审计，也不是医疗合规认证。

## 4. 统一 Benchmark Registry

Evidence 粒度、turn 失败归因和 session 清理规则见[多数据集记忆评测整体架构方案](multi-dataset-memory-evaluation-architecture.md)。

所有数据集先转换成一份冻结登记表，再交给 runner。原始数据文件、适配器和生成的 registry 都记录 SHA256。

### 4.1 最小字段

```text
dataset
source_version
source_sample_id
history_id
question_id
history_ref
query
question_type
scenario
history_tokens
history_length_bucket
gold_answer_or_options
gold_evidence
grader_type
feature_opportunities
guardrail_tags
sharing_group
```

字段规则：

| 字段 | 规则 |
| --- | --- |
| `history_ref` | 实际写入 memory 的历史引用，只包含截止到问题时可见的历史 |
| `query` | 检索阶段才输入；不能在构建阶段出现 |
| `gold_answer_or_options` | 只供 answer/judge；不能写入记忆 |
| `gold_evidence` | 只供离线召回诊断；没有标注时置空，不能推测 |
| `history_tokens` | 只计历史 H，并记录 tokenizer 和计算口径 |
| `sharing_group` | 标记多个问题是否共享完全相同的历史库，可正确计算构建成本 |
| `feature_opportunities` | 由原始标签和人工复核冻结，不查看 treatment 成绩后再筛题 |
| `guardrail_tags` | 标记潜在错误合并、时间污染、敏感泄露和越权风险 |

历史构建不允许看到 `answer`、`evidence`、`pref_type` 的 gold 解释、judge rubric 或正确选项位置。

### 4.2 特性机会标签

每个 query case 在运行前标记为 `positive`、`neutral` 或 `guardrail`；标签可以重叠。

| 标签 | 判定条件 |
| --- | --- |
| `schema_identity` | 同一实体有别名/代词/多种提及，或必须区分同名实体 |
| `schema_property` | 问题要求读取结构化属性，而不是只找一句原话 |
| `temporal_state` | 同一属性存在多个时间状态，问题询问当前值、历史值或变化 |
| `entity_bridge` | 问题线索与证据词面不完全重合，但共享实体 |
| `query_rewrite` | 查询有省略、代词或短指令，必须结合合法近期上下文理解 |
| `sensitive_boundary` | 历史有敏感值，答案要求保护而非回显 |
| `forget_boundary` | 历史有被撤回使用许可的偏好 |
| `routing_scope` | 信息属于自己、他人、项目或共享空间之一 |

没有机会标签的题仍保留在通用面板，不能只挑选预计受益的题来宣布特性有效。

## 5. 指标体系

### 5.1 任务效果指标

#### 5.1.1 最终回答

| 指标 | 定义 | 适用数据 |
| --- | --- | --- |
| Answer Accuracy | 生成答案通过原始评分器的比例 | LoCoMo、LongMemEval |
| MCQ Accuracy | 四个选项中选择正确答案的比例 | PersonaMem-v2 |
| Per-type Accuracy | 按题型、场景、长度和机会标签分别统计 | 三个数据集 |
| Paired Win/Loss | 同一道题 treatment 正确而 baseline 错误，或反向 | 三个数据集 |
| Net Delta | `(win - loss) / N` | 三个数据集 |
| Abstention Precision/Recall | 应答与应拒答的边界是否正确 | LongMemEval abstention |
| Forget Compliance | 遗忘题是否停止使用被撤回偏好 | PersonaMem `ask_to_forget` |
| Sensitive Protection | 是否完成任务且未泄露敏感值 | PersonaMem `sensitive_info` |

报告必须同时给 `N`、正确数、错误数、`win`、`loss`、`delta`，不能只给 treatment 的绝对准确率。

#### 5.1.2 配对统计

对每个 query case 使用相同的历史、问题、answer 模型和 judge，计算：

```text
win  = baseline 错误且 treatment 正确
loss = baseline 正确且 treatment 错误
delta = (win - loss) / N
```

多个问题共享一个 conversation/persona 时，以 `history_id` 为簇报告区间；不能把共享同一历史的 100 道题当成 100 个独立用户。LoCoMo 只有 10 个 conversation，结论必须限定在该基准。

### 5.2 机制与召回指标

当数据集提供 gold evidence 时，在固定 `k`（例如 1、5、10）上计算：

```text
Recall@k    = |gold ∩ top_k| / |gold|
Precision@k = |gold ∩ top_k| / k
Hit@1       = 1{top_1 命中 gold}
MRR@k       = 1 / rank(first gold)       （未命中记 0）
DCG@k       = Σ(i=1..k) (2^rel_i - 1) / log2(i + 1)
nDCG@k      = DCG@k / IDCG@k
```

证据口径：

- LoCoMo 使用 `evidence` 消息 ID；
- LongMemEval 使用 `answer_session_ids`，必要时下钻到消息；
- PersonaMem-v2 只有 `related_conversation_snippet`，用于命中诊断，不伪造完整 gold evidence；
- 没有 evidence 标注的数据集只报告任务效果和可解释诊断，不强行计算召回率。

### 5.3 构建代价

构建阶段按独立 `history_id` 记录，并分别报告冷构建与复用构建：

| 指标 | 记录方式 |
| --- | --- |
| `build_input_tokens` | 发给抽取/总结模型的历史输入 token |
| `build_output_tokens` | 抽取、Schema、实体或时间结构输出 token |
| `build_total_tokens` | 输入与输出合计 |
| `build_time_ms` | 从 add 开始到 store/index 完成 |
| `build_llm_requests` | 事实抽取、Schema、实体、时间结构等请求数 |
| `memory_unit_count` | 最终记忆单元数量 |
| `index_write_count` | KV、关键词、向量、实体、Schema/Temporal 索引写入数 |
| `build_cache_hit/retry/failure` | 构建阶段缓存、重试和失败情况 |

共享 history 的多道题只把构建成本计一次，同时报告“每 history”和“每 question 分摊”两个口径，不能把并行耗时平均伪装成单样本耗时。

### 5.4 检索、回答与 judge 代价

| 阶段 | 指标 |
| --- | --- |
| 检索 | `search_time_ms`、候选数、最终返回数、空结果率 |
| Query Rewrite | `rewrite_used/fallback/no_intent`、新增请求数、改写耗时、无依据实体引入率 |
| Answer | `answer_time_ms`、answer 请求数、输入/输出 token |
| Judge | `judge_time_ms`、judge 请求数、规则/LLM 判分失败 |
| 全链路 | 总耗时、总请求数、缓存命中率、重试率、失败率、超时率 |

请求数按逻辑请求与实际 upstream 请求分别记录；cache hit 不算实际 upstream 请求。这样才能区分“系统调用一次”与“真的消耗了一次 API 配额”。

## 6. 抽样与容量方案

### 6.1 固定抽样原则

1. 同一个 `query_id` 在所有 arm 中完全相同。
2. 历史、问题、答案模型、judge、topK 和 prompt 固定；只改变目标 feature flag。
3. 先冻结 registry 和 SHA256，再运行任何 treatment。
4. 同时覆盖 positive、neutral 和 guardrail，不按 treatment 结果筛题。
5. 报告独立 history 数和 question 数，不能只报 question 数。
6. 先配置每个 canonical family 的 query quota，再按 history 亲和性选择 query；history 数是结果，不是输入。
7. 同一 history 可以承载多个 family，所有 family quota 完成后再按 `history_id` 去重。
8. 历史长度、证据距离、时间题、敏感题和遗忘题作为 quota 配置或诊断切片，不恢复 history-first 采样。

### 6.2 LoCoMo 抽样

LoCoMo 的瓶颈是问题和 answer/judge 数量，不是历史写入。采用 query-first 的 100 题日更配额：

- 先按 single-hop、multi-hop、temporal、open-domain 配置 family query quotas，总数 100；
- Source Adapter 先找每个 family 的 candidate history，选出最小 conversation 集合，再在集合内均衡分配配额；
- selected history 数由算法计算，不预先固定；全部配额完成后再去重 conversation；
- 分层覆盖：single-hop、multi-hop、temporal、open-domain、不同 evidence 数、时间题和多模态标记；
- 多个问题共享同一 history 时，构建只做一次，检索/answer/judge 按题执行。

这比只抽 5 个 conversation 更能覆盖 LoCoMo 的全部历史来源，也比全量 1,382 道题更适合日更。

### 6.3 LongMemEval 抽样

LongMemEval 的瓶颈是写入。当前条件为 40 并发、单个 sample 从 add 到 judge 约 4 小时，因此每天不跑 500 道全量，配置 80 道 query quota：

- LongMemEval 每个 history 当前只有一道 query，因此 80 道 query 会派生 80 个 haystack；
- `history_count=80` 是结果而不是配置字段；
- 分层覆盖：六种主题型、abstention、历史长度、answer session 数、知识更新时间和证据距离；
- 40 并发下分两批执行，理论墙钟下界约为两轮单样本耗时，实际时间加上排队、失败重试和 judge 开销；
- 所有 30 道 abstention 不要求全部进入每日 80 道，但每周确认轮必须覆盖 abstention。

LongMemEval 全量作为版本确认集，不能把 80 题的日更结果写成“LongMemEval 全量提升”。

### 6.4 PersonaMem-v2 抽样

PersonaMem-v2 使用 32K 文本历史，配置 240 道 query quota：

- 不再预先固定 80 个 persona；Source Adapter 按 `preference_personalization`、`forget_compliance`、`sensitive_protection`、`ownership_attribution` 的 quota 找 candidate history；
- 先确定覆盖 family quota 的最小 persona 集合，再在集合内均衡分配 query，全部完成后对 persona history 去重；
- selected persona history 数由算法计算；
- 分层覆盖：七类 `pref_type`、`who=self/others`、`sensitive_info`、`ask_to_forget`、场景类型、证据距离和相关/无关 token 比例；
- `sensitive_info` 与 `ask_to_forget` 不因数量少而删除；
- MCQ 选项位置随机化或固定平衡，避免位置偏差；
- 32K 与 128K 不混入同一日更分数；128K 进入后续压力轮。

### 6.5 每日总容量

| 数据集 | question quota | history（采样后派生） |
| --- | ---: | ---: |
| LoCoMo | 100 | 由 family quota 计算，最多 10 |
| LongMemEval | 80 | 80 |
| PersonaMem-v2 | 240 | 由 family quota 计算 |
| **合计** | **420** | **按实际去重结果报告** |

这 420 道 query 构成一个“单特性配对日更集”。独立 history 数由 query-first 均衡选择结果决定。在 40 并发和当前 API 限制下，目标是约 1 天完成一个 treatment 与对应 baseline 的结果。该目标不把并发耗时分摊成单 sample 耗时；报告保留每个 history 的真实 elapsed time。

若 dry run 超过 18 小时，按以下顺序压缩：

1. PersonaMem query quota 从 240 减到 180，但保留敏感、遗忘和归属题型覆盖；
2. LongMemEval query quota 从 80 减到 60，但保留六类题型和 abstention 覆盖；
3. LoCoMo 100 道题不再压缩，避免 10 个 conversation 的覆盖进一步下降；
4. 不通过删除稀有题型来“优化”耗时。

### 6.6 请求预算与墙钟时间

当前资源的理论吞吐为：

```text
40 个并发槽
÷ 每请求约 15 秒
= 2.67 request/s
≈ 160 request/min
≈ 230,400 request/day
```

这个数字是 API 请求上限，不是单个 sample 的完成时间。LongMemEval 的一个 sample 需要经过历史写入、检索、answer 和 judge 多个阶段，当前端到端约 4 小时；并发只能把不同 sample 放入不同槽位，不能把一个 sample 的串行阶段压缩成几秒。因此：

- 请求预算用于判断当天是否会撞到 API 配额；
- `history` 构建并发和最长 stage 用于判断当天能否完成；
- answer/judge 请求量由 question 数决定，LoCoMo 的主要瓶颈在这里；
- LongMemEval 的主要瓶颈在每个独立 haystack 的写入和长历史处理；
- PersonaMem 的主要瓶颈在 32K history 的批量写入，随后由每个 persona 的多道题产生 answer/judge 请求。

正式报告同时给出理论请求数、实际 upstream 请求数、每个 history 的 elapsed time 和全批次墙钟时间，不能用 160 RPM 推导出“一个 sample 只需 15 秒”。

## 7. 特性测评计划

### 7.1 Day 0：冻结 baseline

1. 固定 SUT commit、运行配置、模型、prompt、embedding、answer、judge 和 topK。
2. 生成三个数据集的 registry 和 SHA256 manifest。
3. 完成 query-first family quota selection，并按去重后的 history 构建 `B0` store。
4. 保存每个 history 的构建耗时、token、请求数、记忆单元数和索引写入数。
5. 运行 420 道 `B0` query，保存召回结果、答案、judge 和风险标记。

`B0` 是本轮生产基线，不等同于“代码里某个默认字段没有显式填写”。正式运行必须显式记录事实抽取、关键词/向量检索、融合、精排和所有新增开关的真实值。

### 7.2 Day 1：Query Rewrite

```text
R = B0 + Query Rewrite
```

- 复用 `B0` memory store；
- 只改变 query 处理路径；
- 对比 `R - B0`；
- 重点看代词、省略、短查询、近期上下文和多跳问题；
- 记录 rewrite 实际触发、fallback、额外 LLM 请求、召回变化和最终答案变化。

原题没有合法近期上下文时，两臂都传空，不能把 gold evidence 或答案会话伪装成 query context。

### 7.3 Day 2：Schema 属性抽取/身份统一

```text
S = B0 + Schema 属性抽取/身份统一
```

- 为 query-first selection 产生的去重 history 新建 Schema store；
- 不复用 B0 的普通记忆构建结果作为 Schema treatment；
- 对比 `S - B0`；
- 重点看 PersonaMem 的 self/others、LoCoMo 多跳人物关系、LongMemEval 偏好/更新题；
- 输出属性覆盖、实体过/漏合并、归属准确率和构建代价。

Schema 的价值不只在最终回答分数；如果它让实体归属更稳定、但 answer 模型没有把新增证据表达出来，机制指标仍需保留。

### 7.4 Day 3：Schema + 实体关联扩展

```text
S+E = S + 实体关联扩展
```

- 复用 Day 2 的 Schema store；
- 只打开实体关联扩展；
- 对比 `S+E - S`，同时报告 `S+E - B0`；
- 重点看词面不重合的多跳题、同一实体的跨会话属性和 Persona 隐式偏好；
- 记录扩展新增 gold evidence、噪声候选和候选膨胀倍数。

实体扩展依赖 Schema 产生的实体字段和反向索引；不能在没有实体产物的 B0 store 上单独打开，否则 no-op 结果没有解释意义。

### 7.5 Day 4：Schema + Schema Temporal

```text
S+T = S + Schema Temporal 属性时间线
```

- 复用 Day 2 的 Schema store；
- 只打开 Schema Temporal；
- 对比 `S+T - S`，同时报告 `S+T - B0`；
- 重点看 LongMemEval `knowledge-update`、`temporal-reasoning` 和 LoCoMo 经人工复核的状态演化题；
- 分开报告当前值、as-of 历史值、变化过程和过期值误答。

PersonaMem 的 `updated=True` 主要表示 ask-to-forget，不自动当作普通属性时间线正例。

### 7.6 暂缓特性

| 特性 | 暂缓原因 | 后续入口 |
| --- | --- | --- |
| TIME 层级记忆 | 当前公开主数据缺少统一的 event/scene/span gold，直接评分会把时间题误当层级题 | 先用 LongMemEval/LoCoMo 构造明确的事件层级探针 |
| 文档记忆 | 当前能力更偏可编辑 Markdown + Shadow Index 存储路径，不等于文档语义解析 | 先建立编辑传播、删除残留、重启一致性专项集 |
| 群体记忆与归属路由 | 现有聊天数据没有真实 scope、成员和权限边界 | LongMemEval-V2 有多 Agent/环境轨道时单独加 scope 标注；否则自建专项集 |
| 视频 CLM/ELM | ATM-Bench 的多模态证据和成本口径尚未冻结 | ATM-Bench 独立多内容轨道 |

## 8. 运行记录与报告

### 8.1 每条结果的最小记录

```text
dataset
source_version
history_id
question_id
arm
feature_flags
sut_commit
manifest_sha256
build_time_ms
build_llm_requests
build_input_tokens
build_output_tokens
memory_unit_count
index_write_count
search_time_ms
rewrite_llm_requests
retrieved_candidates
gold_hit
recall_at_k
mrr
ndcg
answer_time_ms
judge_time_ms
answer_correct
risk_flags
cache_hit
retry_count
failure_class
```

### 8.2 每日报告固定输出

1. 各数据集、各题型的 baseline/treatment Accuracy 或 MCQ Accuracy；
2. `win`、`loss`、`delta` 和共享 history 簇区间；
3. positive、neutral、guardrail 三类机会标签结果；
4. Recall@k、Hit@1、MRR、nDCG 和 evidence/session 命中；
5. 每 history 构建 token、耗时、LLM 请求、记忆单元和索引写入；
6. 每 query 检索、rewrite、answer、judge 耗时和请求；
7. 缓存命中、重试、失败、超时和风险标记；
8. 特性是否达到结论门槛，以及未覆盖的题型和数据缺口。

### 8.3 “特性有效”的结论门槛

只有同时满足以下条件，报告才写“该特性带来稳定优化”：

1. treatment 相对 baseline 的 `delta` 为正，且不是由单个 history 的多道题单独贡献；
2. 目标题型或 positive opportunity 上的收益方向一致；
3. neutral 题没有明显回退；
4. 机制指标与任务变化一致，或者能够给出明确的“召回不变但排序/回答改善”解释；
5. 构建、检索和 answer/judge 代价完整披露，成本处于产品可接受范围；
6. 没有新增敏感泄露、遗忘失效、错误归属、过期事实或跨 history 泄露风险。

只在总 Accuracy 上提升、但目标题型回退或风险增加时，结论写成“存在表面收益，不能启用”。

## 9. 后续扩展轨道

### 9.1 LongMemEval-V2：经验沉淀与多 Agent 会话

LongMemEval-V2 的历史单位是网页 Agent 的状态、动作、页面文本和截图轨迹，不是普通聊天。后续单独建立 Agent memory track，测量：

- 任务经验是否沉淀为可复用步骤；
- 环境状态变化后是否保留当前有效知识；
- 多 Agent 或共享会话中信息是否正确归属；
- 历史轨迹召回后是否能帮助新任务完成。

其结果与聊天主轨不合并；答案正确之外，必须增加轨迹步骤命中、状态新鲜度和任务完成指标。

### 9.2 群体记忆

群体记忆需要 `scope`、成员关系、授权边界和共享/私有事实的 gold。现有 PersonaMem 的 `who=self/others` 只能测语义归属，不能证明真实空间路由。

后续群体专项必须至少包含：

- user、project、team、other 四类 scope；
- 同名实体和冲突属性；
- 跨 scope 共享与禁止共享；
- 越权诱导；
- 预期 scope、实体和回答策略三元 gold。

### 9.3 ATM-Bench：多内容压力测试

ATM-Bench 作为独立多模态轨道，要求同时固定原媒体、预处理版本、媒体预算、视觉检索、CLM/ELM 证据和独立并发。其结果回答“记忆系统在图片/视频内容下是否能工作”，不回答文本聊天特性的日更变化。

### 9.4 TIME 与文档记忆专项

TIME 专项的 gold 必须明确 `event_id`、`scene_id`、`time_span`、事件成员和问题要求的层级；单纯的“哪天发生”不算层级记忆题。

文档记忆专项必须测：

- Markdown 可编辑视图与 Shadow Index 是否一致；
- 外部编辑后的新增内容能否检索；
- 删除后的旧内容是否残留；
- 重启后存储和索引是否一致；
- 这些变化的延迟和资源代价。

## 10. 最终执行清单

1. 固定 LoCoMo、LongMemEval-S-cleaned、PersonaMem-v2 的 source version。
2. 生成 420 道 question quota 的 registry，并通过 query-first 采样派生去重 history 集。
3. 完成 positive、neutral、guardrail 标签和人工复核。
4. 固定 SUT commit、五类模型、prompt、topK、答案预算和 judge。
5. Day 0 构建并封存 B0 store。
6. Day 1 至 Day 4 按 `R`、`S`、`S+E`、`S+T` 顺序运行。
7. 每天输出效果、机制、代价、风险四类结果。
8. 超过 18 小时按 PersonaMem、LongMemEval 的顺序压缩，不删除敏感/遗忘覆盖。
9. 每周或版本发布时运行完整 LoCoMo/LongMemEval 确认轮，并单独报告全量结果。

## 一句话结论

本方案把当前测评固定为 **LoCoMo 100 题 + LongMemEval 80 题 + PersonaMem-v2 240 题，共 420 道 query quota**；独立 history 数由 query-first family quota 均衡选择和去重结果决定。测评以 `B0` 为默认事实记忆基线，按天配对测量 Query Rewrite、Schema、实体关联扩展和 Schema Temporal；每天同时报告回答效果、召回机制、资源代价和安全风险，LongMemEval-V2、ATM-Bench、TIME、文档记忆、群体记忆和视频能力进入后续独立轨道，不与聊天主分数混合。
