# daily-v1 题目查阅指南

从[题目总表](daily-v1-queries.csv)开始。每行是一道题，可以按 `source_id`（来源）、
`canonical_family`（能力分类）筛选，或搜索 `question`（题干）。选中一行后，
用 `query_key` 找这道题的答案和评分信息，用 `history_key` 找它对应的对话。多道题可以共用同一段对话。

## 查题目、答案和评分规则

在[题目详情](daily-v1-query-details.jsonl)中搜索完整的 `query_key`。文件每行是一条 JSON 记录，
匹配行的 `query` 对象包含以下字段。

| 想找什么 | 在 `query` 中查看 |
| --- | --- |
| 提问的参考时间、原始题型、期望的回答形式 | `question_time`、`raw_family`、`response_contract` |
| 参考答案、选择题选项、逐项评分细则 | `evaluation.reference_answers`、`evaluation.answer_options`、`evaluation.rubric_items` |
| 使用的评分规则、提示词版本、来源专用评分信息 | `evaluation.profile_id`、`evaluation.qa_prompt_profile_id`、`evaluation.metadata` |
| 支撑答案的消息或会话 | `evidence_event_ids`（消息 ID）、`answer_session_ids`（会话 ID） |

数组为 `[]` 表示这道题没有提供该类标注。

## 查对话原文和证据

1. 在[历史索引](daily-v1-histories.csv)的 `history_key` 列精确匹配总表里的同名值。
2. 打开同一行的 `history_artifact_path`。这是相对于本目录的 JSON 文件路径。文件中的 `events` 数组保存对话原文，每条事件都有 `content`、`role` 和 `timestamp` 字段。
3. 查某条证据时，在 `events` 中按 `event_id` 匹配题目给出的消息 ID。查整个证据会话时，按 `session_id` 筛选该会话的所有事件。

以总表中的 **Did James have a girlfriend during April 2022?** 为例。

| 总表中的键 | 查到的内容 |
| --- | --- |
| `query_key` = `locomo_refined:conv-47#q0007` | 题目详情中的参考答案为 `Presumably not`，消息证据为 `D6:6`。 |
| `history_key` = `locomo_refined:conv-47` | 历史索引指向 [conv-47.json](histories/locomo_refined/conv-47.json)。在文件内搜索 `"event_id": "D6:6"`，同一事件的 `content` 就是 James 的原话。 |

查整个数据包的题量分布、来源版本、评测模型或检索截点，见[数据包清单](daily-v1-manifest.json)中的
`counts`、`selection.source_summaries` 和 `evaluation_alignment`。

各来源数据适用其上游许可及使用条款。
