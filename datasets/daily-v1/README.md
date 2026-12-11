# daily-v1 题目查阅指南

从[题目总表](daily-v1-queries.csv)开始，每行一道题。按 `source_id`（来源）或
`canonical_family`（中文能力分类）筛选，再看 `test_focus`（中文测试点）了解这道题具体考什么。
例如，同属「遵循历史指令」，有声书推荐题看是否提供朗读者信息，电影推荐题看是否说明播放平台。

程序遍历总表时，用 `query_key` 从[题目详情](daily-v1-query-details.jsonl)取出
`query.question` 作为评测题干，用 `history_key` 从[历史索引](daily-v1-histories.csv)定位对话。
多道题可以共用同一段对话。详情中的 `query.canonical_family` 是英文标识，
其中文名称见[清单](daily-v1-manifest.json)的 `catalog_family_labels_zh`。

## 查题目、答案和评分规则

在[题目详情](daily-v1-query-details.jsonl)中搜索完整的 `query_key`。文件每行是一条 JSON 记录，
匹配行的 `query` 对象包含以下字段。

| 想找什么 | 在 `query` 中查看 |
| --- | --- |
| 完整评测题干（保留原文和换行） | `question` |
| 提问的参考时间、原始题型、期望的回答形式 | `question_time`、`raw_family`、`response_contract` |
| 参考答案、选择题选项、逐项评分细则 | `evaluation.reference_answers`、`evaluation.answer_options`、`evaluation.rubric_items` |
| 使用的评分规则、提示词版本、来源专用评分信息 | `evaluation.profile_id`、`evaluation.qa_prompt_profile_id`、`evaluation.metadata` |
| 支撑答案的消息或会话 | `evidence_event_ids`（消息 ID）、`answer_session_ids`（会话 ID） |

数组为 `[]` 表示这道题没有提供该类标注。

LoCoMo 的 `question_time` 为 `null`，题目可使用整段对话。首场对话日期保存在
`evaluation.metadata.reference_date`，供原生问答提示使用。每条消息证据各占一个数组元素。

## 查对话原文和证据

1. 在[历史索引](daily-v1-histories.csv)的 `history_key` 列精确匹配总表里的同名值。
2. 打开同一行的 `history_artifact_path`。这是相对于本目录的 JSON 文件路径。文件中的 `events` 数组保存对话原文，每条事件都有 `content`、`role` 和 `timestamp` 字段。
3. 查某条证据时，在 `events` 中按 `event_id` 匹配题目给出的消息 ID。查整个证据会话时，按 `session_id` 筛选该会话的所有事件。

以总表中测试点为「判断詹姆斯在2022年4月是否有女友」的一行为例。

| 总表中的键 | 查到的内容 |
| --- | --- |
| `query_key` = `locomo_refined:conv-47#q0007` | 详情中的 `query.question` 为 “Did James have a girlfriend during April 2022?”，参考答案为 `Presumably not`，消息证据为 `D6:6`。 |
| `history_key` = `locomo_refined:conv-47` | 历史索引指向 [conv-47.json](histories/locomo_refined/conv-47.json)。在文件内搜索 `"event_id": "D6:6"`，同一事件的 `content` 就是 James 的原话。 |

查整个数据包的题量分布、来源版本、评测模型或检索截点，见[数据包清单](daily-v1-manifest.json)中的
`counts`、`selection.source_summaries` 和 `evaluation_alignment`。
`selection` 中的题目与选集摘要对应当前数据包，`source_run` 记录原始运行的身份和摘要。

各来源数据适用其上游许可及使用条款。

扩展数据的本地读取方式和中文候选集见[离线评测集指南](../offline-memory-benchmarks.md)。

## 查 320 道中文题

筛选下面三个 `source_id` 可查看中文题，其中 TimlMemBench、LifeBench 各 10 道，PerLTQA 有 300 道。题干和参考答案沿用上游中文原文。表内能力分类按该题主要考查的能力映射，上游题型保存在 `query.raw_family` 或 `query.tags` 中。

| 总表中的来源 | 选题与历史范围 | 评分信息与出处 |
| --- | --- | --- |
| `timlmembench_zh` | 从授权撤回、群聊边界、主动提醒、信息更新等场景选题。历史含同一场景从开头到该题截止会话的全部发言。同一场景若截止会话不同，使用不同的 `history_key`。 | `evaluation.metadata` 保存回答策略、可接受及禁止答案、证据轮次等标注。[TimlMemBench 作者发布的中文数据](https://github.com/lyirs/TimlMemBench/tree/447b195344a2feaf995176446379e60632831f94/data/timlmembench/zh/canonical) · [CC BY 4.0](licenses/timlmembench_zh.txt) |
| `lifebench_zh` | 选于晓雯、冯浩然两个虚拟用户的年末题，覆盖全年事件排序、行为规律、冲突和决策更新。各自保留整年的生活记录。上游一条证据有时包含多轮对话，逐轮 ID 在 `evidence_event_ids`，原始记录编号在 `evaluation.metadata.source_evidence`。 | `evaluation.metadata.score_points` 保存逐项评分要求和原始分值。[C1754955896 发布的 LifeBench 2.0](https://huggingface.co/datasets/C1754955896/Lifebenchv2.0/tree/3d06052d5ef2d94d9042bd2845787bfd37ba925d/locomo_format) · [Apache 2.0](licenses/lifebench_zh.txt) |
| `perltqa_zh` | 张小红、王小明各 150 题，每人含档案 10 题、关系 10 题、事件 65 题、对话 65 题。每份历史含该人物的全部档案、人物关系、事件和对话，证据按原始记忆条目定位。 | `evaluation.metadata` 保留原始 `Reference Memory` 和 `Memory Anchors`。[Du 等发布的中文题库和人物记忆](https://github.com/Elvin-Yiming-Du/PerLTQA/tree/8d9e19868e239740ef701e603ec205cd581f221b/Dataset/zh) · [CC BY-NC 4.0，仅限非商业使用](licenses/perltqa_zh.txt) |

中文题的 `daily-zh-grounded-qa-v1` 表示根据题目对应的历史用中文作答，证据不足时说明无法确定。评分者再对照参考答案及该来源的标注。按消息 ID 查证据时，应同时使用本题的 `history_key`。

清单的 `selection.sampling_config.added_query_keys` 列出首批固定选入的 30 道题。PerLTQA 在这批题目基础上新增 290 道，完整名单可在题目总表中按来源筛选。两份原始中文数据文件的 SHA-256 和新增题号摘要记录在 `additional_selections` 中。历史索引中的 `source_artifact_sha256` 是上游对应会话前缀、全年会话对象或人物记忆对象的规范 JSON 摘要。

## 查 GroupMemBench 和 HaluMem 的 24 道英文题

总表共 1,174 道题。筛选 `source_id` 为 `groupmembench` 或 `halumem`，每个来源各有 12 道题。`query.raw_family` 保存上游题型，每种各选两道。清单的 `selection.sampling_config.additional_selections` 列出本批选入的键。

| 来源 | 选题与可见历史 | 答案、证据和评分 |
| --- | --- | --- |
| `groupmembench` | 金融、制造业各 6 题，各覆盖多跳、知识更新、时序、提问者指代、术语歧义和拒答。每个领域共用一份完整的 30,000 条群聊消息历史。详情中 `query.question` 开头的 `Asking user` 标明“我”指谁，上游问题原文在 `query.metadata.source_question`。 | 按参考答案的语义判对错。上游问答文件提供参考答案和提问者，未标注支持消息 ID。历史保留发言人、角色、频道、时间和回复关系。[源数据与题型说明](https://github.com/UCSB-NLP-Chang/GroupMemBench/tree/461f00c3e8a1a4a3a2ed5814b729014502c4702f) · [CC BY 4.0](licenses/groupmembench.txt) |
| `halumem` | 从 Medium 版选事实回忆、多跳推理、泛化应用、动态更新、记忆冲突、记忆边界各 2 题。两位用户各有两个提问会话，每份历史只含该用户截至当场结束的对话。 | `query.evaluation.metadata.evidence` 保存上游记忆点，`answer_session_ids` 按记忆类型和原文匹配到可见会话。两道记忆边界题按上游标注保留空证据。问答按正确、幻觉、遗漏三类裁决。[Medium 固定版本](https://huggingface.co/datasets/IAAR-Shanghai/HaluMem/tree/cb04336aa1b732d4b24f5186c552456b4099806e) · [CC BY-NC-ND 4.0](licenses/halumem.txt) |

本批 `source_artifact_sha256` 对 GroupMemBench 记录领域会话源文件的 SHA-256，对 HaluMem 记录该历史所含各场原始对话数组的规范 JSON 摘要。两者均可从固定版本的源数据复核。

## LoCoMo Refined 的 500 道题

正式日评预设 `daily_1152` 和完整预设 `full` 使用相同的 500 个 LoCoMo 题号。单事实回忆 190 题、多事实综合 128 题、时间推理 134 题、隐含信息推理 48 题，覆盖 6 段完整对话。原题包的 60 题全部保留。用固定版本的原始数据、上述配额和来源选择键 `daily-v1-422:locomo_refined` 即可复算题号。

新增历史的 `source_artifact_sha256` 是上游 `conversations.jsonl` 对应会话行解析为规范 JSON 后的 SHA-256。题包沿用原来的问答提示配置，日评运行使用预设中声明的 `daily-native-v1`。题包清单按来源、历史 ID 和题号排序，从包内历史、题目和来源诊断重算选择摘要。
