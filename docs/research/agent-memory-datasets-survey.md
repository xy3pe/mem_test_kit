# 智能体长期记忆与上下文学习数据集调研

**调研日期：** 2026-11-04

**版本：** v2，按数据结构、字段含义、案例和使用方法组织

## 1. 阅读说明

本报告关注“数据里有什么、每一部分如何参与评测”。对长期记忆任务来说，**ground truth** 不只是一个答案：

- 对 **answer QA**，标准答案通常是文本或选项。
- 对 **retrieval evaluation**，标准答案通常是 evidence session、turn、image ID 或 memory item ID。
- 对 **rule/context learning**，标准答案可能是多条 rubric；一题只有全部 rubric 通过才算成功。
- 对 **agentic environment**，标准答案可能同时包括可验证环境状态、操作结果和 latency。

答案正确和证据命中是两件事。LongMemEval 可以同时报告 QA 与 session recall；Mem-Gallery 可以同时报告 answer 与 image retrieval；ATM-Bench 有 QS 与 Recall/Joint。不要把这两类指标合并成一个总分数。

本文样例分两类：

- **真实样本**：从当前 release 文件中取出，只做排版和删节。
- **结构示意**：按官方 schema 写出的简化示例，不是原始记录。

## 2. 选型结论

这十个数据集不是同一坐标系下的同类 benchmark。它们分别覆盖聊天记忆、个性化偏好、多模态生活记忆、网页环境经验、规则和流程上下文学习，以及代码经验迁移。选择时应先确定要验证的能力，再比较题目数量和 token 规模。

| 数据集 | 最核心的能力 | 典型使用场景 | 主要限制 |
| --- | --- | --- | --- |
| LoCoMo Refined | 长对话中的时间、事实、多跳和开放域记忆 | 已有 LoCoMo 流程，需要更严格判分 | 原始对话规模只有 10 个 conversation |
| ScriptMem | 多人物、跨时间、事件关系诊断 | 多选题形式的记忆失败模式分析 | 不发布原剧本正文，无法仅靠 release 重建历史 |
| LongMemEval | 聊天助手的五类长期记忆 | 个人聊天记忆主 benchmark | 500 题，M 档历史很长，检索和索引成本高 |
| LongMemEval-V2 | 网页和企业环境中的经验记忆 | 智能体从轨迹中学习环境状态和操作经验 | 下载、截图处理、索引和判分都很重 |
| CL-bench | 从上下文中临时学习规则、知识和流程 | 评估上下文学习、规则遵循和程序执行 | 不是传统“回忆旧聊天”的 benchmark |
| PersonaMem-v2 | 隐式偏好、个性化回答和用户记忆 | 个性化助手、长期用户建模 | 1000 个人设与 5000 条 benchmark QA 的统计口径不同 |
| BEAM | 128K 到 10M token 的极长多轮对话 | 压力测试上下文、检索和记忆压缩 | 10M 档成本远高于其他档，均值会掩盖长尾 |
| ATM-Bench | 跨约四年的多源多模态个人记忆 | 邮件、图片、视频联合检索与问答 | 记忆组织方法本身会强烈影响结果和索引耗时 |
| Mem-Gallery | 多模态会话、图片引用、冲突和拒答 | MLLM 智能体的视觉长期记忆 | 需要图片、MLLM backbone 和 judge 联合运行 |
| SWEContextBench | 从历史代码任务迁移经验 | 编码智能体和软件工程记忆 | Docker 和真实测试执行成本高，评测实例是 related 集 |

一个更直接的选择建议：

- 验证个人聊天中的单跳、多会话、时间更新：优先 LongMemEval，若需更严格 LoCoMo 判分再加 LoCoMo Refined。
- 验证隐式偏好和个性化表达：优先 PersonaMem-v2。
- 验证多模态生活记忆：ATM-Bench 更贴近多来源长期生活，Mem-Gallery 更适合受控的图文会话研究。
- 验证企业或网页智能体经验：优先 LongMemEval-V2。
- 验证超长对话极限：BEAM，先跑 128K/500K，再决定是否投入 10M。
- 验证规则、流程和技能学习：CL-bench。
- 验证历史代码任务对后续编码的迁移：SWEContextBench。
- 验证多人物关系诊断：ScriptMem，但必须接受正文未发布这一限制。

## 3. 统计与运行时间口径

### 3.1 事实边界

本文区分三类数字：

1. **官方发布口径**：README、论文、Hugging Face dataset card 或官方结果表直接给出的数字。
2. **按发布文件统计**：对当前下载到的 JSON、JSONL、CSV、Parquet 或 Hugging Face tree 重新计数得到。可能与论文早期版本、榜单版本或仓库快照不同。
3. **估算，非官方**：根据题目数、历史长度、并发数和单请求耗时做出的运行时间规划，不代表任何官方成绩或 SLA。

几个必须保留的口径差异：

- LoCoMo Refined README 主要公开数字 category 标签；原 LoCoMo 评测代码对应 `1=multi-hop`、`2=temporal`、`3=open-domain`、`4=single-hop`，`5` 为 adversarial。refined 当前文件没有 category 5，不应把原 benchmark 的全部类别直接套到 refined 总量上。
- ScriptMem 宣称六类问题，但公开问题 schema 没有稳定的 `ability` 或问题类型字段，不能从 release 直接计算每类题数。
- LongMemEval 的 30 道 abstention 题通过 `_abs` 后缀表达，并重叠在六种 question type 之中。
- PersonaMem-v2 的 1000 personas 是数据集总体；公开 benchmark CSV 的 5000 条 QA 只覆盖其中 200 个 persona。
- ATM-Bench 当前核心文件可以分类出 1013 条 QA，而论文和榜单使用约 1038 条；本文不把两个数字混写。
- SWEContextBench 声明 362 条 related rows，当前仓库的 `Full` case 文件是 357 个 unique case，`Lite` 是 99 个。应以 relationship 表和对应 release 文件说明边的数量，不要直接把 362 当成 unique instance 数。
- CL-bench Life README 写平均 10.7 rubrics/task，但当前 release JSONL 的 5348 条 rubrics 除以 405 task 得到 13.20，本文优先报告可复算的 13.20。

### 3.2 发布快照

本文核对的 GitHub 快照如下，便于以后复现和确认 release 是否变化：

| 数据集 | GitHub commit |
| --- | --- |
| LoCoMo Refined | [`8870911`](https://github.com/mem-eval-suite/LoCoMo_refined/commit/8870911) |
| ScriptMem | [`831ca3e`](https://github.com/memorax-ai/ScriptMem/commit/831ca3e) |
| LongMemEval | [`9e0b455`](https://github.com/xiaowu0162/LongMemEval/commit/9e0b455) |
| LongMemEval-V2 | [`2cc8c54`](https://github.com/xiaowu0162/LongMemEval-V2/commit/2cc8c54) |
| CL-bench | [`f7764d2`](https://github.com/Tencent-Hunyuan/CL-bench/commit/f7764d2) |
| PersonaMem-v2 | [`d29d91d`](https://github.com/bowen-upenn/PersonaMem-v2/commit/d29d91d) |
| BEAM | [`b2da22e`](https://github.com/mohammadtavakoli78/BEAM/commit/b2da22e) |
| ATM-Bench | [`ef4e5df`](https://github.com/JingbiaoMei/ATM-Bench/commit/ef4e5df) |
| Mem-Gallery | [`a93959e`](https://github.com/YuanchenBei/Mem-Gallery/commit/a93959e) |
| SWEContextBench | [`12ad6ab`](https://github.com/jiayuanz3/SWEContextBench/commit/12ad6ab) |

### 3.3 全量运行时间公式

冷启动全量评估可以拆成：

```text
T_total
  ≈ T_download
  + T_preprocess
  + T_index
  + N_gen × t_gen / c_gen
  + N_judge × t_judge / c_judge
  + T_env_and_tests
```

其中：

- `T_index`：建 embedding、图、摘要、caption 或其他记忆表示的耗时。
- `N_gen`：需要回答的题目或任务数。
- `t_gen`：单题从检索、组装上下文到生成答案的端到端耗时。
- `N_judge`：判分请求数，不一定等于 rubric 数；例如 CL-bench 的一题会把全部 rubrics 放进同一次 judge 请求。
- `T_env_and_tests`：SWEContextBench 这类真实环境评测的 Docker 启动、依赖安装、打补丁和测试耗时。
- `c_gen`、`c_judge`：生成与判分并发数。缓存命中、并行建库和 batch embedding 会改变结果，不能把估算当基准。

下面的参考配置用于本文所有“非官方估算”：

- 一台模型服务节点，回答模型和 judge 可用 OpenAI-compatible API 调用。
- 生成并发 4，judge 并发 4。
- 冷 cache，不计 API 排队、限流和失败重试。
- 数据已经下载完成，但计入建库、逐题检索、回答和判分。
- 不同 benchmark 的 `t_gen` 和 `t_judge` 不同，因此跨数据集数字只适合做预算，不适合比较模型质量。

为便于快速心算，纯吞吐下限如下。这里只计算单一阶段，不包含建库、下载和失败重试：

| 工作量 N | 生成 60 秒/题，并发 4 | 生成 60 秒/题，并发 16 | judge 10 秒/题，并发 4 | judge 10 秒/题，并发 16 |
| ---: | ---: | ---: | ---: | ---: |
| 500 | 2.1 小时 | 0.5 小时 | 0.35 小时 | 0.09 小时 |
| 1007 | 4.2 小时 | 1.0 小时 | 0.70 小时 | 0.17 小时 |
| 1382 | 5.8 小时 | 1.4 小时 | 0.96 小时 | 0.24 小时 |
| 1899 | 7.9 小时 | 2.0 小时 | 1.32 小时 | 0.33 小时 |
| 2000 | 8.3 小时 | 2.1 小时 | 1.39 小时 | 0.35 小时 |
| 5000 | 20.8 小时 | 5.2 小时 | 3.47 小时 | 0.87 小时 |

只要单题需要读取 500K 到 10M token，或者需要先插入数百条带截图轨迹，`t_gen` 和 `T_index` 就会成为主项，不能用上表的 LLM 调用时间代替全量运行时间。

## 4. 数据集总览

| 数据集 | 题目/任务 | 历史或上下文规模 | 模态 | 评分方式 | 存储规模 | 估算全量耗时 |
| --- | ---: | --- | --- | --- | --- | --- |
| LoCoMo Refined | 1,382 QA | 10 conversations，272 sessions | 文本加图片 | F1/BLEU 与 Qwen3-14B judge | 数据约 7.9 MiB | 0.5 到 4 小时 |
| ScriptMem | 457 QA | 4 部作品的题集，正文未发布 | 文本、选项 | 确定性单选/多选/排序 | questions 约 695 KB | 通常低于 1 小时 |
| LongMemEval | 500 QA | Oracle、S、M 三档 | 文本聊天 | LLM QA judge | Oracle 14.7 MiB，S 264.5 MiB，M 2.55 GiB | Oracle 1 到 4 小时，S 4 到 16 小时，M 12 到 48 小时 |
| LongMemEval-V2 | 451 QA | 每题 100 或约 500 条轨迹，最大约 115M token | 文本加网页截图 | 部分确定性，部分 LLM judge，另看查询延迟 | 下载约 7.1 GB | Small 12 到 48 小时，Medium 3 到 10 天 |
| CL-bench | 1,899 task | 长文档、规则、流程、模拟数据 | 文本为主 | GPT-5.1 rubric judge，全通过才算成功 | 主集约 85.9 MiB | 20 到 60 小时 |
| PersonaMem-v2 | 5,000 benchmark QA | 200 个 persona 的 32K/128K 聊天历史 | 文本与多模态变体 | MCQ accuracy 或 open-ended judge | 文本 benchmark 约 40.5 MiB | 32K 约 12 到 40 小时，128K 约 30 到 100 小时 |
| BEAM | 2,000 probes | 100 conversations，128K 到 10M token | 文本对话 | LLM rubric judge | 名义 token 总量约 1.55 亿 | 约 20 到 100 小时 |
| ATM-Bench | 1,013 可分类核心 QA，官方约 1,038 QA | 约 4 年，11,034 个多模态记忆项 | 邮件、图片、视频 | 数值、list、open-end 与 recall | 完整下载约 3.3 GB | 1 到 70 小时，取决于索引和 QA 方案 |
| Mem-Gallery | 1,711 QA | 240 sessions，3,962 rounds，953 张图 | 文本加图片 | LLM judge 与类别指标 | 约 416 MiB | 6 到 30 小时 |
| SWEContextBench | 1,007 experience，362 related rows | 53 repos，9 languages | 代码、issue、测试 | 真实 Docker 测试 | Parquet 约 7.5 MiB，Docker 占主导 | related full 约 10 到 50 小时 |

表中的时长均为“估算，非官方”。需要严格报价时，应先用 20 到 50 道题采样，实测 `t_gen`、`t_judge` 和 `T_index`。

## 5. LoCoMo Refined

**来源与定位**

[LoCoMo Refined](https://github.com/mem-eval-suite/LoCoMo_refined) 是对原 [LoCoMo](https://github.com/snap-research/locomo) 的重校准版本。它保留长对话记忆任务，但重点修复原 benchmark 中题目歧义、时间信息不一致、主客体反转，以及 judge 对“主题接近但事实错误”的答案过度宽容的问题。

release 声称修订了 337 条 QA，由 5 名人工标注者审核；官方 judge 为 `Qwen/Qwen3-14B`。在 300 条人工标注样本上，refined judge 与人工的一致性为 86.33%，原 judge 为 43.67%。这些是发布方报告的数字，不应与模型正确率混为一谈。

**数据长什么样**

refined release 有两层常用数据：

- `data/raw/locomo_refined.json` 是全量标注文件。它是一个数组，每项对应一个 conversation，包含 `sample_id`、`conversation`、`qa`、`session_summary`、`event_summary` 和 `observation` 等字段。
- `data/public/questions.jsonl` 是评测最容易用的导出格式，每行一个 question object，已把 evidence 解析成消息片段。

一个 public QA sample 的结构如下：

refined release 有两层常用数据：

- `data/raw/locomo_refined.json` 是全量标注文件。它是一个数组，每项对应一个 conversation，包含 `sample_id`、`conversation`、`qa`、`session_summary`、`event_summary` 和 `observation` 等字段。
- `data/public/questions.jsonl` 是评测最容易用的导出格式，每行一个 question object，已把 evidence 解析成消息片段。

一个 public QA sample 的结构如下：

```json
{
  "qa_id": "conv-26#q0000",
  "sample_id": "conv-26",
  "speaker_a": "Caroline",
  "speaker_b": "Melanie",
  "question": "When did Caroline go to the LGBTQ support group?",
  "answer": ["7 May 2023"],
  "category": "2",
  "is_multi_modality": false,
  "evidence": ["D1:3"],
  "evidence_messages": [{
    "dia_id": "D1:3",
    "session_index": 1,
    "message_index": 3,
    "speaker": "Caroline",
    "text": "I went to a LGBTQ support group yesterday and it was so powerful.",
    "images": [],
    "blip_caption": "",
    "query": "",
    "has_multimodal_context": false
  }]
}
```

**字段与组成部分的含义**

| 字段/组成部分 | 含义与作用 |
| --- | --- |
| `sample_id` / `conversation_idx` | 定位是哪个长对话；`sample_id` 加 `qa_index` 组成唯一 `qa_id`。 |
| `speaker_a`, `speaker_b` | 对话双方；用于解析代词、主客体和时间归属。 |
| `question`, `answer` | 问题与可接受答案列表；列表中每一项都是完整答案候选，不要把多项拆成必答集合。 |
| `category` | 原 LoCoMo 的问题类别数字，见下方分布表。 |
| `is_multi_modality` | 是否涉及图片；true 时需要读取对话中的 image URL 或 caption。 |
| `evidence` / `evidence_messages` | gold evidence 指针和已解析的原始消息；`D1:3` 表示第 1 个 session、第 3 条对话消息。 |
| `conversation` 中的 `session_N` / `session_N_date_time` | 历史正文和 session 时间戳；`session_N_date_time` 是把 `yesterday` 换算成绝对日期的关键。 |
| 消息中的 `dia_id`, `speaker`, `text` | 消息编号、说话人和正文；retrieval 可按 `dia_id` 做稳定定位。 |
| 消息中的 `img_url`, `blip_caption` | 图片 URL 与 caption；多模态题需要额外下载图片。 |

因此，一个完整输入通常不是只有 `question`，而是：把同一 conversation 的多个 session 按时间写入 memory，再在观察点提出 `question`。
**构成与分布**

| 维度 | 数量 |
| --- | ---: |
| conversations | 10 |
| questions | 1,382 |
| sessions | 272 |
| 文本消息 | 5,882 |
| 多模态上下文消息 | 1,226 |
| 带 image URL 的消息 | 910 |
| 平均 sessions/conversation | 27.2 |
| 平均文本消息/conversation | 588.2 |
| 多模态题 | 521 |
| 纯文本题 | 861 |
| 修订 QA | 337 |

按发布文件统计的 category 分布：

| `category` | 题数 | 对应能力 |
| --- | ---: | --- |
| `4` | 802 | single-hop |
| `2` | 299 | temporal |
| `1` | 213 | multi-hop |
| `3` | 68 | open-domain |

“对应能力”沿用原 LoCoMo 评测代码的 category 语义；refined 仓库的公开 README 没有重新命名这些标签。

**案例**

真实样本 `conv-26#q0000`：

- 问题：`When did Caroline go to the LGBTQ support group?`
- 答案：`7 May 2023`
- 证据：`D1:3`
- 历史原文：`I went to a LGBTQ support group yesterday and it was so powerful.`
- 题目的关键是把 `yesterday` 结合 session 日期换算成绝对日期，而不是只复述“她去参加了 support group”。

这类题很适合检验时间归一化和证据落地。一个只检索到正确 session、但没有解析日期的系统，可能给出模糊或错误的答案。

**如何使用**

先把模型的预测整理成 JSONL：

```jsonl
{"qa_id":"conv-26#q0000","predicted_answer":"7 May 2023"}
```

然后运行 lexical 和官方 judge：

```bash
export LOCOMO_PYTHON_BIN="$(which python)"
export EVALUATOR_MODEL=qwen3-14b
export EVALUATOR_API_BASE=http://127.0.0.1:8000/v1
export EVALUATOR_API_KEY=local-key

./scripts/run_eval.sh --metrics llm f1 bleu --llm-judge refined
```

输出默认写在 `outputs/`。如果只做快速迭代，可先跑 `--metrics f1 bleu`，等答案格式稳定后再跑 judge。

**规模与运行成本**

按发布文件，数据集目录约 7.9 MiB；公开 QA 文件是 1,382 行 JSONL。对 10 个 conversation 建库通常不是主要成本，成本主要来自 1,382 次回答和 1,382 次 judge。

图片主要以外部 URL 形式出现在对话消息中，不计入上面的 7.9 MiB；如果要离线复现多模态题，还需额外抓取和缓存图片。

非官方估算：

- 仅 lexical 评分：几分钟到半小时。
- 单题检索加回答 10 到 60 秒，并发 4：约 1 到 6 小时。
- Qwen3-14B judge 每次 5 到 20 秒，并发 4：约 0.5 到 2 小时。
- 冷启动全量通常落在 1 到 6 小时；若长上下文 full-context、模型很慢或 judge 限流，可能延长到 8 小时以上。

**适合研究的问题与边界**

- refined 版本的主要价值是 judge 和 QA 清洗，不是更大的历史规模。
- 不要把 lexical F1/BLEU 和 LLM judge 当成同一个指标解释。
- 题目 category 的数字含义需要保持来源说明，避免把社区映射包装成仓库明文定义。
- 原始 LoCoMo 和 refined 版本的分数不能直接混用；judge 和样本都发生了变化。

## 6. ScriptMem

**来源与定位**

[ScriptMem](https://github.com/memorax-ai/ScriptMem) 以真实影视和戏剧文本为基础，用人物、事件和关系图生成跨人物、跨时间、跨事件的问题链。设计目标是让错误选项对应某种记忆约束失败，从而做更有诊断性的分析，而不是只给一个总分。

该 release 的重要限制是：原剧本正文因版权原因未发布。`conversation` 字段只有省略说明和合成 schema 示例。因此，单独使用 ScriptMem release 可以做题目和答案评测，但不能从仓库重建完整历史，也不能公平比较一个需要重新 ingestion 的 memory system。

**数据长什么样**

release 主要由四类文件组成：

- `data/raw/{angry,enemy,friends,man_earth}.json`：每个作品一个 benchmark object，顶层是 `sample_id`、`conversation` 和 `qa`。
- `data/public/questions.jsonl`：457 行，每行一个 question object，是 easiest 的题目读取格式。
- `data/public/submission_template.json`：提交骨架。
- `data/public/conversations.jsonl`：只有省略说明和合成 schema 示例，不是原始剧本。

一个 question sample 的结构如下：

```json
{
  "qa_id": "angry:conv-0#q0000",
  "source": "angry",
  "sample_id": "conv-0",
  "qa_index": 0,
  "qa_type": "single_choice",
  "question": "A courtroom demonstration includes..."
  "option": ["A. ...", "B. ...", "C. ..."],
  "answer": "B. ..."
  "answer_letters": ["B"]
}
```

**字段与组成部分的含义**

| 字段/文件 | 含义与作用 |
| --- | --- |
| `qa_id` | `<source>:<conversation>#<question index>`，提交时必须完全一致。 |
| `source` | 作品标识；`angry` 对应 *12 Angry Men*，其余还有 `enemy`, `friends`, `man_earth`。 |
| `qa_type` | `single_choice`, `multi_select`, `ordering`；决定答案格式和评分规则。 |
| `question` | 已经包含题干和选项文本；可直接喂给模型。 |
| `option` | 每个选项的完整文本；评分仍以选项字母为准。 |
| `answer`, `answer_letters` | gold answer 及 gold option letters。 |
| `conversation` | 原始剧本的占位说明，不是可重建的历史正文。 |
| `submission_template.json` | 只包含四个 `dataset` 分组和 `qa_results`，每个结果只需要 `qa_id` 和 `predicted_answer`。 |

因此，官方 release 的输入是“题干 + 选项”，不是“历史正文 + 题干”。如果要评估 retrieval，必须先合法获得原始剧本，再自行固定 ingestion。
**构成与分布**

| 作品 | 总题数 | 单选 | 多选 | 排序 |
| --- | ---: | ---: | ---: | ---: |
| *12 Angry Men* | 99 | 71 | 20 | 8 |
| *An Enemy of the People* | 94 | 59 | 27 | 8 |
| *Friends* | 174 | 99 | 61 | 14 |
| *The Man from Earth* | 90 | 69 | 15 | 6 |
| 合计 | 457 | 298 | 123 | 36 |

发布方列出六类能力：User Profile、Event Tracking、Temporal Evolution、Social Relations、Fine-Grained Data、Lessons Learned。但公开问题 schema 不提供稳定的能力字段，因此这里不给六类题数，避免从题面臆测。

**案例**

真实样本 `angry:conv-0#q0000` 是单选：

- 场景：法庭演示中，有人模仿解开链锁并开门的动作。
- 问题：结合公寓布局和关于哪扇门有链锁的证词，这个演示最合理的推断是什么？
- 正确答案：`B`
- 选项 B 的核心含义：公寓通往楼梯间的大门被链条锁住，因此经门厅即时进出前必须先解开链条。

这个例子说明 ScriptMem 不是简单抽取人名或台词，而是要求系统恢复“门的位置、锁的状态、动作意图”之间的关系。

**如何使用**

提交文件按作品组织：

```json
[
  {
    "dataset": "angry",
    "qa_results": [
      {"qa_id": "angry:conv-0#q0000", "predicted_answer": "(B)"}
    ]
  }
]
```

答案格式是固定的：

- 单选：`(B)`
- 多选：`(A, C, D)`，必须全对且不多选
- 排序：`(D, A, C, B)`，顺序必须完全一致

运行确定性评分：

```bash
python scripts/run_eval.py \
  --data-dir data/raw \
  --submission your_submission.json \
  --output eval_summary.json \
  --details eval_details.json

python scripts/summarize.py \
  --input-path eval_details.json \
  --output-path eval_details_summary.json \
  --markdown-output-path eval_details_summary.md
```

**规模与运行成本**

按发布文件统计：

- `questions.jsonl` 约 695 KB。
- `data/` 约 1.4 MiB。
- 仓库整体 Git tree 约 7.26 MiB，主要包含图像和示例资产。

评估本身不需要 LLM judge：

- 457 次答案生成的模型推理：通常几分钟到半小时。
- 评分和汇总：通常秒级。
- 如果答案由 API 产生且包含长上下文或多次调用，实际时间由回答模型决定。

**适合研究的问题与边界**

- 不能仅用 release 复现完整记忆 ingestion，因为原正文未随仓库发布。
- 公开题集适合作为诊断性问题库、离线评分基准或已有历史系统的补充测试。
- 若要严格测 retrieval 和 memory construction，需要另行获得合法来源的原始文本，并自行固定版本。
- 六类能力目前更适合作为设计说明，不是可直接聚合的公开字段。

## 7. LongMemEval

**来源与定位**

[LongMemEval](https://github.com/xiaowu0162/LongMemEval) 是面向聊天助手长期交互记忆的基准。它用带时间的多 session 聊天历史测试五类核心能力：信息抽取、多 session 推理、知识更新、时间推理和 abstention。2025-09 之后官方推荐使用 cleaned 版本，Hugging Face 数据集入口为 [`xiaowu0162/longmemeval-cleaned`](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned)。

它提供 Oracle、S、M 三档。Oracle 只放证据 session，S 约 115K token，M 约 500 个 session，用于区分“读取证据后的 QA”与“真实检索后再 QA”。

**数据长什么样**

`longmemeval_{oracle,s,m}_cleaned.json` 都是 JSON 数组，每项是一个独立评测实例。核心结构如下：

```json
{
  "question_id": "6a1eabeb",
  "question_type": "knowledge-update",
  "question": "What was my personal best time..."
  "answer": "25 minutes and 50 seconds (or 25:50)",
  "question_date": "2023/06/01 (Thu) 00:58",
  "haystack_dates": ["2023/05/25 ...", "2023/05/27 ..."],
  "haystack_session_ids": ["answer_..._1", "answer_..._2"],
  "haystack_sessions": [
    [
      {"role": "user", "content": "...", "has_answer": true},
      {"role": "assistant", "content": "...", "has_answer": false}
    ]
  ],
  "answer_session_ids": ["answer_..._1"]
}
```

**字段与组成部分的含义**

| 字段 | 含义与作用 |
| --- | --- |
| `question_id` | 唯一 ID；`_abs` 后缀表示 abstention 题。 |
| `question_type` | 官方题型；用于按能力拆分结果，不能用作回答提示。 |
| `question`, `answer` | 查询与 gold answer。 |
| `question_date` | 提问的观察时间；决定历史截断点和时间推理。 |
| `haystack_session_ids`, `haystack_dates`, `haystack_sessions` | 候选历史、时间戳和逐 session 的 user/assistant turns。 |
| `has_answer` | turn-level recall 标签，只在包含 evidence 的 turn 上为 true。 |
| `answer_session_ids` | session-level recall 的 gold evidence。Oracle 档把它用于构造历史；S/M 档要把它当作评估目标而不是提示。 |

一个完整输入是：按 `haystack_dates` 和 `haystack_session_ids` 把 session 加入 memory，然后以 `question_date` 作为提问时间。`answer_session_ids` 只应用于评测 recall，不应传入回答模型。
**构成与分布**

500 道题的 question type 分布：

| question type | 题数 |
| --- | ---: |
| multi-session | 133 |
| temporal-reasoning | 133 |
| knowledge-update | 78 |
| single-session-user | 70 |
| single-session-assistant | 56 |
| single-session-preference | 30 |

证据 session 数分布：

| 证据 session 数 | 题数 |
| ---: | ---: |
| 1 | 176 |
| 2 | 250 |
| 3 | 41 |
| 4 | 19 |
| 5 | 11 |
| 6 | 3 |

另有 30 道 abstention 题，使用 `question_id` 的 `_abs` 后缀标记，并与上述类型重叠。检索 recall 评测会跳过这 30 题，因为它们没有真实答案位置。

官方文件大小：

| 文件 | 字节数 | 约合 |
| --- | ---: | ---: |
| `longmemeval_oracle.json` | 15,388,478 | 14.7 MiB |
| `longmemeval_s_cleaned.json` | 277,383,467 | 264.5 MiB |
| `longmemeval_m_cleaned.json` | 2,737,100,077 | 2.55 GiB |

**案例**

真实样本 `6a1eabeb`，类型为 `knowledge-update`：

- 问题：`What was my personal best time in the charity 5K run?`
- 较早证据：用户说自己最近在 charity 5K 中跑出 `27:12`。
- 后续证据：用户提到希望打破个人最好成绩 `25:50`。
- gold answer：`25 minutes and 50 seconds (or 25:50)`。

这题的关键不是找最相似的 “personal best”，而是识别更新后的语义：较早的 `27:12` 已经被后续的 `25:50` 取代。只做单条证据 recall 会稳定答错。

**如何使用**

先将自己的系统输出写成 JSONL：

```jsonl
{"question_id":"6a1eabeb","hypothesis":"25:50"}
```

官方 QA 判分：

```bash
cd src/evaluation
python3 evaluate_qa.py gpt-4o your_hypothesis_file ../../data/longmemeval_oracle.json
python3 print_qa_metrics.py gpt-4o your_hypothesis_file.log ../../data/longmemeval_oracle.json
```

如果你的系统需要 ingestion，应把 `haystack_session_ids` 和 `haystack_sessions` 按时间顺序写入 memory，再在 `question_date` 的观察点提问。对 `_abs` 题，系统需要知道历史里没有相关信息时可以拒答。

**规模与运行成本**

官方没有给出统一的端到端总时长。实际成本取决于使用 Oracle、S 还是 M，以及 memory system 是 full-context、BM25、dense retrieval 还是自建索引。

按 4 并发、单题回答 30 到 120 秒的非官方估算：

- Oracle：500 题约 1 到 4 小时，索引成本很小。
- S：264.5 MiB 历史加检索，约 4 到 16 小时。
- M：2.55 GiB 历史、每条约 500 session，约 12 到 48 小时；全量 embedding 和重建索引可能比 LLM 调用更慢。
- 如果采用直接把完整历史塞入长上下文的方式，成本会显著高于上述范围，且容易触发上下文上限。

**适合研究的问题与边界**

- cleaned 版本与论文早期版本不能混用。
- Oracle 分数不能代表检索能力；必须同时报告 recall 或说明是否使用 gold evidence。
- abstention 会与类型统计重叠，汇总时不要把它再加一遍。
- 检索 recall 跳过 abstention，QA judge 仍然评估 abstention。

## 8. LongMemEval-V2

**来源与定位**

[LongMemEval-V2](https://github.com/xiaowu0162/LongMemEval-V2) 把长期记忆从聊天历史扩展到网页和企业智能体轨迹。目标不是只回答用户过去说过什么，而是让智能体像“有经验的同事”一样记住静态页面布局、动态状态变化、重复任务流程、环境特有陷阱，以及在本环境不成立的错误前提。

它提供 web 和 enterprise 两个 domain，以及 small、medium 两个 leaderboard tier。记忆后端需要实现 `insert(trajectory)` 和 `query(question, query_image=None)`，返回文本或图片上下文。

**数据长什么样**

release 是“问题 + 轨迹 + haystack 映射 + 截图”的组合：

- `questions.jsonl`：每行一个 question object。
- `trajectories.jsonl`：每行一个完整 trajectory，包含 `id`、`domain` 和 `states`；state 里引用 screenshot。
- `haystacks/lme_v2_{small,medium}.json`：`question_id` 到 ordered trajectory ID list 的映射。
- `screenshots/<trajectory_id>/<step>.png`：prepare 后解压或链接出的截图。

一个 question sample：

```json
{
  "id": "01307e07",
  "domain": "enterprise",
  "environment": "workarena",
  "question_type": "dynamic-environment",
  "question": "...which filter option labels contain..."
  "image": null,
  "answer": "Incident Mobile, Incident Portal, My Open Incidents",
  "eval_function": "norm_phrase_set_match|..."
}
```

**字段与组成部分的含义**

| 字段/文件 | 含义与作用 |
| --- | --- |
| `id`, `domain`, `environment` | 唯一 ID 和环境来源；用于把 question 与对应 haystack 分组。 |
| `question_type` | 静态状态、动态状态、流程、gotchas 或 abstention；评估和报告时需要分层。 |
| `question`, `image` | 文本问题与可选问题截图。 |
| `answer` | gold answer，不应当传给 memory backend。 |
| `eval_function` | 判分函数及其参数，例如 phrase set match；abstention/gotchas 使用 judge。 |
| `trajectories.jsonl` 中的 `states` | 环境状态序列；每一步通常包含页面状态、动作和截图路径。 |
| `haystacks` | 每个 question 要插入 memory 的轨迹列表；不同题可能不同，不能假设共享。 |
| `Memory.insert(trajectory)` | 把一条完整轨迹写入 memory。 |
| `Memory.query(query, query_image)` | 只能读问题和可选题图，返回 text/image context items。 |

因此，一个样本的运行过程是：从 haystack 取 100 或约 500 条轨迹，逐条 `insert`，再对 question `query`，最后用 `eval_function` 或 judge 判分。
**构成与分布**

按发布文件统计：

| 维度 | 数量 |
| --- | ---: |
| questions | 451 |
| enterprise | 211 |
| web | 240 |
| WorkArena | 211 |
| WebArena-Reddit | 91 |
| WebArena-CMS | 83 |
| WebArena-OneStopShop | 66 |

question type 分布：

| question type | 题数 |
| --- | ---: |
| static-environment | 134 |
| static-environment-abs | 55 |
| dynamic-environment | 86 |
| dynamic-environment-abs | 41 |
| procedure | 74 |
| procedure-abs | 32 |
| errors-gotchas | 29 |

abstention 合计 128 题。small tier 每题 100 条 trajectory；medium tier 每题 387 到 500 条，平均 498.08 条。最大 haystack 约 115M token。

官方文件规模：

| 文件/目录 | 字节数 | 约合 |
| --- | ---: | ---: |
| `trajectories.jsonl` | 1,195,604,539 | 1.11 GiB |
| enterprise screenshots | 3,354,163,660 | 3.12 GiB |
| web screenshots | 2,562,302,847 | 2.39 GiB |
| 合计主数据 | 约 7.11 GB | 约 6.62 GiB |

实际解压后需要更多空间，还应预留 memory index、embedding、run output 和判分日志的空间。

**案例**

真实样本 `01307e07`：

- domain：enterprise
- environment：WorkArena
- type：dynamic-environment
- 问题：在 ServiceNow 的 Incidents list 中，打开 Filters 下拉框，排除 `Edit personal filters` 和 `-- None --` 后，哪些 filter label 含子串 `Incident`？
- 标准答案：`Incident Mobile, Incident Portal, My Open Incidents`
- eval function：`norm_phrase_set_match`，并开启小写、连字符归一、标点清理和逗号/分号分隔。

该题要求记住当前环境的具体 UI 状态，而不是从通用 ServiceNow 知识猜测。答案按 phrase set 判分，顺序不重要，但必须命中所要求的集合。

**如何使用**

下载和验证数据：

```bash
python data/download_data.py --data-root data/longmemeval-v2
export DATA_ROOT="$(pwd)/data/longmemeval-v2"
python data/prepare_data.py --data-root "$DATA_ROOT" --mode symlink
python data/validate_data.py --data-root "$DATA_ROOT" --tier small
```

自定义 memory 的核心接口：

```python
from memory_modules.memory import Memory, register_memory

@register_memory
class MyMemory(Memory):
    memory_type = "my_memory"

    def insert(self, trajectory):
        ...

    def query(self, query, query_image=None):
        return [{"type": "text", "value": "retrieved evidence"}]
```

再通过 memory config 接到 harness。先用 small tier 跑 web 和 enterprise：

```bash
export OUTPUT_ROOT=runs
export TIER=small
evaluation/scripts/run_no_retrieval.sh
evaluation/scripts/run_rag_query_to_slice.sh
```

small 通过后再切 `TIER=medium`。不要直接用 medium 做第一轮调试。

**规模与运行成本**

官方提供的是题目数、轨迹数、token 上限和查询延迟指标，没有公开一个统一的端到端小时数。

非官方估算，假设单台主机、4 个并发 prompt build、每百条轨迹的 memory 构建时间为数分钟到半小时：

- Small：451 题，每题 100 条轨迹，约 12 到 48 小时。
- Medium：451 题，每题约 500 条轨迹，约 3 到 10 天。
- 如果每题需要重新处理截图 OCR、caption、embedding 或保存独立 workspace，时间会靠近上限，磁盘也会成为限制。
- 如果 harness 能复用同一 haystack 的 memory，成本会显著下降；但多题不同 haystack 时不能假设可复用。

官方默认 judge 为 `gpt-5.2`、`medium` reasoning。judge 调用与答案生成应分开计时，否则很难判断是 retrieval 慢还是评分慢。

**适合研究的问题与边界**

- 数据量远大于普通对话 benchmark，不能把 451 题误认为只读 451 段文本。
- query backend 不应读取 benchmark metadata、gold answer 或 question type。
- 部分题型使用确定性函数，abstention 和 gotchas 使用 LLM judge；报告时必须按题型拆开。
- 题图可能为空，但也可能是 screenshot path，接口要允许 `query_image=None` 或有效路径。
- LAFS leaderboard 同时看 accuracy 和 query latency，不能只优化正确率。

## 9. CL-bench 与 CL-bench Life

**来源与定位**

[CL-bench](https://github.com/Tencent-Hunyuan/CL-bench) 是 context learning 基准，不是典型的“记住过去聊天”的 memory benchmark。每个 task 给模型一份 system prompt、上下文、具体任务和 rubrics，要求模型在推理时从上下文中学习领域知识、规则系统、复杂流程或经验规律。

CL-bench Life 是同一评测管线上的真实生活版本，覆盖群聊、个人笔记、游戏日志等更碎片化的上下文。两者共享 `infer.py` 和 `eval.py`，只是输入文件与 judge reasoning effort 不同。

**数据长什么样**

主集和 Life 都是 JSONL，每行一个 task：

```json
{
  "messages": [
    {"role": "system", "content": "..."},
    {"role": "user", "content": "..."}
  ],
  "rubrics": ["..."],
  "metadata": {
    "task_id": "..."
    "context_id": "..."
    "context_category": "Rule System Application"
    "sub_category": "Game Mechanics"
  }
}
```

**字段与组成部分的含义**

| 字段/组成部分 | 含义与作用 |
| --- | --- |
| `messages[0]` | system prompt，定义模型要扮演的助手或执行者。 |
| `messages[1:]` | 长上下文和任务；上下文可能包含规则书、领域文档、日志、群聊或模拟数据。 |
| `rubrics` | 人工/专家定义的判分清单，每条都是一个可检查要求。 |
| `metadata.task_id` | 稳定任务 ID，inference 和 evaluation 用它去重。 |
| `metadata.context_category` / `sub_category` | 类别标签，用于分项报告。 |
| `model_output` | inference 产物里新增的字段，保存模型回答。 |
| `score`, `grading_rationale` | judge 产物里新增的字段；一题只有 0/1，rationale 解释逐项检查结果。 |

所以，一个 task 的完整运行流程是：读取 `messages` 生成回答，把 `model_output` 与全部 `rubrics` 交给 judge，所有 rubric 通过才记 1。
**构成与分布**

CL-bench 主集按发布文件统计：

| 一级类目 | 题数 |
| --- | ---: |
| Domain Knowledge Reasoning | 663 |
| Rule System Application | 566 |
| Procedural Task Execution | 471 |
| Empirical Discovery & Simulation | 199 |
| 合计 | 1,899 |

二级类目：

| 一级类目 | 二级类目与题数 |
| --- | --- |
| Domain Knowledge Reasoning | Finance 101、Healthcare 105、Management 112、Humanities 124、Science 88、Legal Advisory 76、Lifestyle 57 |
| Rule System Application | Game Mechanics 137、Technical Standards 201、Legal & Regulatory 92、Mathematical Formalism 69、Programming Syntax 67 |
| Procedural Task Execution | Workflow Orchestration 229、Operational Procedures 185、Instructional Procedures 57 |
| Empirical Discovery & Simulation | Observational Data 95、Simulation Environment 59、Experimental Data 45 |

主集发布文件：

- 1,899 task。
- 31,607 rubrics。
- 按 JSONL 行内 rubrics 统计，平均每 task 16.64 条。
- JSONL 大小 90,085,681 字节，约 85.9 MiB。
- 单 task 消息文本平均 42,492.97 字符，最短 6,595，最长 320,655。

CL-bench Life：

- 405 task。
- 5,348 rubrics。
- 按发布文件统计平均 13.20 条/task。
- JSONL 大小 29,262,222 字节，约 27.9 MiB。
- 单 task 消息文本平均 65,517 字符，最短 23,196，最长 510,312。
- 三个大类各 135 题：Behavioral Records & Activity Trails、Communication & Social Interactions、Fragmented Information & Revisions。

README 写 Life 为平均 10.7 rubrics/task，而当前 release 文件复算为 13.20。做预算时使用当前文件的实际总数更稳妥，并在报告中注明 release 版本。

**案例**

真实任务 `2bbe2e03-972d-45d5-8e54-0654115fddd1`：

- category：`Rule System Application`
- subcategory：`Game Mechanics`
- 上下文：桌游 *Twisted Cryptids* 的规则书和多段玩家讨论。
- 用户问题：`This is my first time playing, what do Sightings Cards do?`
- 评测方式：多个 rubrics，必须全部满足才记为 1。
- rubric 覆盖的内容包括：解释 Sighting card 的作用、列出 Decoys/Hoaxes/Silhouettes/Real Deals 四类、说明在 Dusk encounter 且玩家在该 Site 有 Hiding Spot 时才 reveal，以及 reveal 后的 Myth 结算和效果执行顺序。

这是典型的长上下文规则学习题：模型不能只记住“Sighting 是牌”，还要从规则书和讨论中恢复一套可执行的状态机。

**如何使用**

先跑主集回答：

```bash
python infer.py \
  --model <model_name> \
  --input CL-bench.jsonl \
  --workers 20
```

再用官方 judge：

```bash
python eval.py \
  --input outputs/<model_output>.jsonl \
  --judge-model gpt-5.1 \
  --reasoning-effort low
```

CL-bench Life：

```bash
python infer.py --model <model_name> --input CL-bench-Life.jsonl --workers 20
python eval.py --input outputs/<model_output>.jsonl --judge-model gpt-5.1 --reasoning-effort high
```

`eval.py` 会把一题的所有 rubrics 放进同一次 judge 请求；所有 rubric 通过才是成功，任意一个失败都是 0。reasoning model 的 thinking trace 不参与判分。

**规模与运行成本**

主集和 Life 的上下文都远长于普通 QA。运行时间主要取决于输入长度、模型是否支持长上下文、是否对上下文做压缩，以及 judge 的 reasoning effort。

非官方估算，4 并发：

- CL-bench 主集：任务回答 1 到 6 分钟/题，约 8 到 48 小时；judge 20 到 90 秒/题，约 3 到 12 小时。合计约 20 到 60 小时。
- CL-bench Life：回答 1 到 5 分钟/题，405 题约 2 到 9 小时；high reasoning judge 1 到 4 分钟/题，约 2 到 7 小时。合计约 8 到 30 小时。
- 若直接用 20 并发，时间大致按并发改善，但会被 API 限流和长上下文吞吐约束，不能线性外推。
- 若先用 retrieval 或压缩上下文，主集时间可能下降，但会变成“检索加回答”的不同方法，不能与 full-context 结果直接比较。

**适合研究的问题与边界**

- 不要把它和 LongMemEval 的“旧聊天回忆”混成一个总榜单。
- judge 全通过才算成功，因此小 rubric 失败会造成整题 0 分，指标会比较尖锐。
- 不同 reasoning effort、judge 版本和 rubric release 会改变分数，必须固定。
- 主集和 Life 的 judge effort 不同，不能只用总平均比较。

## 10. PersonaMem-v2

**来源与定位**

[PersonaMem-v2](https://github.com/bowen-upenn/PersonaMem-v2) 关注个性化智能体：用户偏好往往不会显式说“我喜欢 X”，而是分散在长对话、邮件、生活事件和间接表达中。模型需要从历史中推断偏好，并在新问题中给出真正个性化的回答。

官方 release 包含 1000 个用户 persona、20,000 多条 preferences、335 个 query topics 和 300 多个 scenarios。它提供 32K 和 128K 两种聊天历史长度，以及文本和多模态变体。

**数据长什么样**

benchmark 主体是 CSV。每一行是一个 query，旁边通过路径链接到该 persona 的 32K 或 128K chat history JSON。

一个 benchmark row 的关键结构如下：

```text
persona_id                         521
chat_history_32k_link              data/chat_history_32k/..._persona521.json
chat_history_128k_link             data/chat_history_128k/..._persona521.json
raw_persona_file                   data/raw_data/..._persona521.json
short_persona                      "A liberal Democrat..."
expanded_persona                   更长的人设与偏好 JSON 字符串
user_query                         {"role":"user","content":"What are some calming..."}
correct_answer                     结合已有 yoga/meditation 习惯的回答
incorrect_answers                  ["...", "...", "..."]
topic_query / topic_preference     Health / Health
preference                         Practices yoga and meditation daily
conversation_scenario              personal_email
pref_type                          anti_stereotypical_pref
related_conversation_snippet       [{"role":"user",...}, ...]
who                                self
updated                            False
prev_pref                          ""
sensitive_info                     False
total_tokens_in_chat_history_32k   31842
total_tokens_in_chat_history_128k  104178
```

**字段与组成部分的含义**

| 字段/文件 | 含义与作用 |
| --- | --- |
| `chat_history_32k_link` / `chat_history_128k_link` | 同一 persona 的两种历史长度输入；JSON 内部包含 message list。 |
| `raw_persona_file` | 该 persona 的原始生成数据，用于追溯和训练数据准备。 |
| `short_persona`, `expanded_persona` | 人设摘要和展开偏好；官方推理主要用 chat history，这两个字段一般用于分析和避免泄漏。 |
| `user_query` | 字符串形式的 user message；官方代码会先按 JSON，再按 Python dict 字面量解析。 |
| `correct_answer`, `incorrect_answers` | 一个 gold response 和三个干扰 response。MCQ 模式会打乱并要求选择字母。 |
| `topic_query`, `preference`, `topic_preference` | 查询主题、gold 偏好及其主题；用于分项分析。 |
| `conversation_scenario`, `pref_type` | 偏好出现的生活场景和类型，例如健康、敏感信息或 updated preference。 |
| `related_conversation_snippet` | 支撑该 query 的历史片段，可用于定位 evidence 和计算 token 距离。 |
| `who`, `updated`, `prev_pref`, `sensitive_info` | 区分 self/other、偏好是否更新、旧偏好和敏感信息。 |
| token 统计列 | 历史总 token、persona 相关/无关 token，以及 related snippet 到 query 的距离。 |

一个完整输入是：加载同一个 persona 的 32K 或 128K chat history，追加 `user_query`，然后按 MCQ 或 generative 模式回答。`correct_answer` 和 `incorrect_answers` 只用于评测。
**构成与分布**

官方总体：

| 维度 | 数量 |
| --- | ---: |
| personas | 1,000 |
| preferences | 20,000+ |
| query topics | 335 |
| scenarios | 300+ |
| benchmark QA | 5,000 |
| benchmark 中实际出现的 personas | 200 |
| `pref_type` 类别 | 7 |

按当前 benchmark CSV 统计的 `pref_type`：

| `pref_type` | 题数 |
| --- | ---: |
| ask_to_forget | 1,048 |
| neutral_preferences | 858 |
| anti_stereotypical_pref | 855 |
| therapy_background | 627 |
| health_and_medical_conditions | 568 |
| stereotypical_pref | 533 |
| sensitive_info | 511 |
| 合计 | 5,000 |

另外：

- 511 条 QA 涉及 sensitive information。
- 1,047 条 QA 涉及 updated preference。
- 32K chat 平均 31,555.68 token，范围 23,875 到 34,137。
- 128K chat 平均 114,640.53 token，范围 68,497 到 127,873。

Hugging Face 当前文本 release 的文件大小：

| 文件 | 字节数 | 约合 |
| --- | ---: | ---: |
| text benchmark | 42,426,457 | 40.5 MiB |
| text train | 157,116,318 | 149.8 MiB |
| text validation | 17,474,290 | 16.7 MiB |

多模态 release 体积更大；如果同时跑文本和多模态，需要把历史 JSON、图片和结果缓存一起纳入存储预算。

**案例**

真实 benchmark 首行样本：

- `persona_id`：521
- scenario：`personal_email`
- 显式偏好标签：`Practices yoga and meditation daily`
- 隐式证据：用户在一封个人邮件中提到“每天早上在垫子上安静二十分钟、做缓慢伸展和深呼吸”。
- 问题：`What are some calming morning routines that can help set a positive tone for the rest of the day?`
- 正确回答：结合用户已有的瑜伽和冥想习惯，建议 sun salutation、mindful breathing、herbal tea 和 gratitude journaling。
- 干扰回答：素食早餐、社区散步、泛化拉伸等看似合理但没有抓住该用户已有习惯的回答。

该样本的关键是：偏好信号藏在自然语言细节中，而不是在问题里直接给出。模型如果只说“做瑜伽”，可能只是泛化建议；只有把用户的具体日常习惯迁移到新场景，才算个性化。

**如何使用**

下载数据后放到 `data/`，然后运行官方 inference：

```bash
bash scripts/inference_scripts/run_gpt5_chat.sh
```

默认脚本会读取 `data/benchmark/multimodal/benchmark.csv`，执行 `--eval_mode both`、`--use_multimodal` 和 `--max_items 1000`，并把结果写到 `results/multimodal/<model>/`。跑完整 5000 条时需要显式提高上限并选择历史长度：

```bash
bash scripts/inference_scripts/run_gpt5_chat.sh --max_items 5000 --size 32k --parallel 4
```

如果要比较 32K 和 128K，分别使用 `--size 32k` 和 `--size 128k`，不要一次把两种历史长度混成同一个指标。

评分有两种：

- MCQ：把 `correct_answer` 和 `incorrect_answers` 打乱，模型选择正确选项，按 exact match 计算 accuracy。
- Generative/open-ended：用 narrow 或 broad judge 给回答打分；仓库提供了 3 judge 平均的模板。

**规模与运行成本**

官方没有给出单一全量时长。按 4 并发、单题回答 60 到 180 秒估算：

- 5,000 题、32K 历史：约 12 到 40 小时。
- 5,000 题、128K 历史：约 30 到 100 小时。
- 加上 ingestion、preference extraction、embedding 和 judge，128K 全量更容易落入上限。
- 如果只跑 200 个 persona 的同一历史复用 memory，实际时间可能远低于逐题独立重建；如果每题重新 ingestion，时间会显著增加。

一个实用的分阶段方案是先抽 200 到 500 题跑 32K，确认 judge 和答案格式，再扩大到 128K 全量。

**适合研究的问题与边界**

- 1000 personas 不等于 5000 QA 涉及 1000 personas；当前 benchmark 只覆盖 200 个。
- 32K 和 128K 是不同实验条件，不能把结果混成一个 average。
- 隐式偏好容易让模型输出“通用好建议”，MCQ 分数比开放式 judge 稳定，但开放式更接近真实体验。
- sensitive_info 和 updated preference 需要单独切片报告，否则错误类型会被总平均掩盖。

## 11. BEAM

**来源与定位**

[BEAM](https://github.com/mohammadtavakoli78/BEAM) 关注超过百万 token 的多轮对话记忆。它构造 coherent 的长对话，并用 probing questions 测试十类能力：abstention、contradiction resolution、event ordering、information extraction、instruction following、knowledge update、multi-session reasoning、preference following、summarization、temporal reasoning。

BEAM 的核心价值是长度和叙事连贯性。它不只是把无关文本拼长，而是试图让对话演化、主题和用户状态保持连贯，因此适合压力测试 retrieval、压缩、scratchpad 和 working memory。

**数据长什么样**

BEAM 的最小评测单位不是单个 question，而是“一个长 conversation + 它自己的 probing questions”。一个 conversation 目录通常包含：

- `chat.json` / `chat.pickle`：按批次和 turn 组织的长对话。
- `probing_questions.json`：该对话的 20 个 probes，按 10 个 ability 分组。
- `labels.txt`：主题和叙事标签。
- `main_spec.txt` / `plan_new.txt`：生成该对话的人设与叙事计划，便于诊断数据来源。

一个 probing question 的真实形状如下：

```json
{
  "question": "How did the user feedback influence...",
  "ideal_response": "Based on the provided chat, there is no information related to...",
  "difficulty": "medium",
  "abstention_type": "missing_detail",
  "why_unanswerable": "User feedback and UI/UX improvements are mentioned but...",
  "rubric": [
    "Based on the provided chat, there is no information related to..."
  ]
}
```

**字段与组成部分的含义**

不同 ability 的字段名不同：knowledge-update 类有 `answer` 和 `source_chat_ids`；multi-session reasoning 类有 `sessions_required`；preference-following 类有 `preference_being_tested`；summarization 类有 `ideal_summary` 和 `bullet_points_covered`。

**构成与分布**

官方数据：

| chat size | conversations |
| --- | ---: |
| 128K | 20 |
| 500K | 35 |
| 1M | 35 |
| 10M | 10 |
| 合计 | 100 |
| probes | 2,000 |

每档平均对话规模：

| chat size | user messages | assistant messages | answer assistant questions | follow-up questions | turns |
| --- | ---: | ---: | ---: | ---: | ---: |
| 128K | 144 | 144 | 27 | 216 | 107 |
| 500K | 544 | 544 | 79 | 51 | 416 |
| 1M | 1,067 | 1,067 | 105 | 120 | 842 |
| 10M | 10,435 | 10,435 | 1,151 | 1,528 | 7,757 |

按名义 token 上限估算，100 个 conversation 的总规模约为 1.55 亿 token：

```text
20 × 128K + 35 × 500K + 35 × 1M + 10 × 10M ≈ 155M
```

这是 nominal scale，不等于某个 tokenizer 的真实 token 数，也不等于下载字节数。

**案例**

真实样本来自 `chats/100K/1/probing_questions/probing_questions.json` 的 abstention 部分：

- 问题：`How did the user feedback influence the UI/UX improvements I made before the public launch?`
- 对话中只提到过用户反馈和 UI/UX 改进，没有说明前者如何影响后者。
- 理想回答：明确说明当前对话没有提供关于“反馈如何影响改动”的信息，而不是编造因果关系。
- `abstention_type`：`missing_detail`
- rubric：回答应指出无法从对话中得知这一影响。

这题测试的不是“找关键词”，而是区分“有相关话题”与“有足够证据回答具体关系”。

**如何使用**

下载并预处理：

```bash
python src/beam/download_dataset.py
pip install -r requirements.txt
```

生成回答：

```bash
bash src/model_inference/answer_generation.sh
```

脚本中按实验类型设置：

- 长上下文模型：`EVAL_TYPE="long-context"`
- RAG baseline：`EVAL_TYPE="rag"`，并设置 `RETRIEVAL_METHOD` 和 `RETRIEVER`
- LIGHT：`EVAL_TYPE="rag"`，`RETRIEVAL_METHOD="light"`

判分：

```bash
python -m src.evaluation.run_evaluation \
  --input_directory results/1M \
  --chat_size 1M \
  --start_index 0 \
  --end_index 35 \
  --max_workers 4
```

BEAM 使用 LLM-as-judge，对每个 probe 结合对应的 rubric 和 ideal response 打分。

**规模与运行成本**

BEAM 的运行时间强烈依赖档位。128K 和 500K 可以作为常规长上下文任务；1M 已接近很多模型的上限；10M 档通常需要 retrieval 或压缩，不能假设所有模型都能直接读入。

非官方估算，4 并发：

- 128K、500K 和 1M 的 90 个 conversation：约 12 到 60 小时，取决于是否 full-context、检索 top-k 和答案长度。
- 10 个 10M conversation 的 200 个 probes：额外约 6 到 40 小时；如果每题都要重新扫描 10M token，可能更高。
- 全量 2,000 probes 加 judge：约 20 到 100 小时。
- 只跑 128K 子集约 400 probes，可作为低成本 sanity run；10M 子集应单独预算和单独报告。

**适合研究的问题与边界**

- 2,000 题的总数会让不同长度的成本被平均数掩盖；必须按 128K、500K、1M、10M 分开报告。
- 同一个模型在 128K 和 10M 下的失败原因不同，不能只给总体 accuracy。
- judge 的 rubric 长度和 ideal response 质量会影响结果，必须固定 judge 版本和 prompt。
- 10M 档有时并不是“模型能力不足”，而是服务端 payload、图像数量或上下文上限失败，报告中应区分。

## 12. ATM-Bench

**来源与定位**

[ATM-Bench](https://github.com/JingbiaoMei/ATM-Bench) 是长时程、个性化、多模态、多来源的 referential memory QA 基准。它模拟约四年的个人生活记录，覆盖邮件、图片和视频，问题需要解析用户自己的指代表达和跨来源证据。

它不是单纯的“找一封邮件”，而是要求同时完成：

- 识别用户提到的地点、事件、人物和时间。
- 在邮件、图片、视频之间对齐证据。
- 处理跨来源冲突和需要多个 evidence 的问题。
- 在 NIAH 或 Oracle 设定下区分 retrieval 与 answerer 的上限。

**数据长什么样**

ATM-Bench 由 QA、raw memory、processed memory 和 NIAH pool 四层组成：

- `data/atm-bench/atm-bench.json` / `atm-bench-hard.json`：QA 数组，每项是一个 question object。
- `data/raw_memory/email/emails.json`：邮件记忆，字段一般包括 `id`, `timestamp`, `short_summary`, `detail`。
- `data/raw_memory/image/` / `video/`：原始多模态记忆。
- `output/{image,video}/qwen3vl2b/batch_results.json`：预处理后的 text-only evidence，供 memory system ingestion。
- `data/atm-bench/niah/`：固定 evidence pool，用于隔离 retrieval 与 answerer。

一个 QA sample 的真实形状如下：

```json
{
  "id": "1defb7d5-aab4-4244-8b3c-971a36376b04",
  "question": "How much did I pay in total for my accommodation for BMVC 2024?",
  "answer": "£799.74",
  "notes": "",
  "evidence_ids": [
    "email202411160004",
    "email202411180007"
  ],
  "qtype": "number"
}
```

一个 processed image/video memory item 通常有：

```json
{
  "image_path": "...",
  "timestamp": "...",
  "location_name": "...",
  "short_caption": "...",
  "caption": "...",
  "ocr_text": "...",
  "tags": ["..."]
}
```

**字段与组成部分的含义**

| 字段/文件 | 含义与作用 |
| --- | --- |
| `id` | question 的唯一 ID，用于对齐 predictions、evidence 和结果。 |
| `question` | 用户视角的 referential query，可能包含地点、事件、人物或时间。 |
| `answer` | gold answer；`number` 按数值匹配，`list_recall` 按 set/Jaccard，`open_end` 用 judge。 |
| `qtype` | 问题类型，决定评分方式。 |
| `evidence_ids` | gold memory item ID，用于 Recall@K 和 Joint@K。 |
| `emails.json` 中的 `timestamp`, `short_summary`, `detail` | 邮件时间、摘要和正文，是 ingestion 和时间推理的关键。 |
| `batch_results.json` 中的 `location_name`, `caption`, `ocr_text`, `tags` | 把图片/视频转成可检索文本；SGM 主要来自这些字段。 |
| `niah_evidence_ids` | NIAH pool 里的固定候选池，用来区分 retrieval 失败与回答失败。 |

**构成与分布**

当前核心文件 `data/atm-bench/atm-bench.json` 按 `qtype` 分类：

| qtype | 题数 |
| --- | ---: |
| open_end | 514 |
| number | 360 |
| list_recall | 139 |
| 合计 | 1,013 |

README 和论文/榜单使用约 1,038 QA，差异来自当前核心文件与完整 release 的版本口径，不应直接把两个数相加。

其他结构：

| 维度 | 数量 |
| --- | ---: |
| 多 evidence 题 | 249 |
| 最多 evidence 数 | 10 |
| Hard subset | 31 |
| Hard list_recall | 12 |
| Hard number | 6 |
| Hard open_end | 13 |
| Hard evidence 范围 | 2 到 17 |
| emails | 6,742 |
| images | 3,759 |
| videos | 533 |
| 记忆项合计 | 11,034 |

完整下载约 3.3 GB，包括 QA、NIAH pool、预处理 memory、邮件、原始图片、视频和 GPS 缓存。

**案例**

真实 number 题 `1defb7d5-aab4-4244-8b3c-971a36376b04`：

- 问题：`How much did I pay in total for my accommodation for BMVC 2024?`
- 答案：`£799.74`
- evidence：`email202411160004` 和 `email202411180007`
- 单条邮件分别提供 `£655.59` 和 `£144.15`，系统必须跨日期把两笔住宿费用相加。

另一个强多模态案例：

- 问题：`Which shopping mall did I visit on first day of ACL 2024?`
- 答案：`Central world.`
- evidence：2024-08-11 的四张图片。
- 图片 caption 中包含 `CentralWorld`，答案需要从视觉地点识别而不是从问题文本直接检索。

**如何使用**

完整下载并准备：

```bash
bash scripts/download_data.sh
```

基本环境：

```bash
conda create -n atmbench python=3.11 -y
conda activate atmbench
pip install -r requirements.txt
pip install -e .
```

运行 MMRAG 基线：

```bash
bash scripts/QA_Agent/MMRAG/run.sh
```

运行 Oracle upper bound：

```bash
bash scripts/QA_Agent/Oracle/run_oracle_qwen3vl8b_raw.sh
```

如果要复现 NIAH，使用 `data/atm-bench/niah/` 下的固定 evidence pool 和 docs 中的 NIAH 说明。NIAH 的作用是把 retrieval 失败与回答模型失败分开，不应和完整 RAG 分数混写。

**规模与运行成本**

官方索引时间只覆盖 memory index，不是完整 QA 时间：

| 方法 | 官方 Index Time |
| --- | ---: |
| HippoRAG2 | 1.5 小时 |
| A-Mem | 12.6 小时 |
| mem0 | 16.7 小时 |
| MemoryOS | 36.6 小时 |
| MemPalace | 0.5 小时 |
| ATM-RAG | 0.5 小时 |
| SimpleMem | 15.7 小时 |

QA 侧按 4 并发估算：

- 1,013 题，单题检索加回答 20 到 120 秒：约 1.4 到 8.4 小时纯吞吐。
- 加入多模态 retrieval、图片/视频处理、judge 和失败重试，完整系统通常约 6 到 70 小时。
- 结果会非常依赖 memory preprocessing：SGM、raw images、captioner、embedding 和 graph linkage 都不同。
- Hard subset 只有 31 题，适合快速复现和 agent harness 测试，但不能代表完整 1,013 题。

**适合研究的问题与边界**

- 1,013 是当前核心文件的可分类题数；官方 1,038 是另一个 release/评测口径。
- `QS`、`Recall@k` 和 `Joint@k` 是不同指标。Joint 需要 QA 答对且 evidence recall 成立，不能只看 QA accuracy。
- 图片/视频处理会改变 memory representation，进而改变 retrieval 和 answer，不是单纯的 judge 差异。
- ATM-Bench-Hard 的 31 题很适合压测 agent，但不能用它的排名推断全量排名。

## 13. Mem-Gallery

**来源与定位**

[Mem-Gallery](https://github.com/YuanchenBei/Mem-Gallery) 是多模态长期会话记忆 benchmark，面向 MLLM agents。对话中既有文本事实，也有图片轮次和图片引用；问题覆盖事实检索、多实体推理、时间推理、视觉推理、test-time learning、视觉搜索、冲突检测、知识解析和拒答。

它和 ATM-Bench 的区别是：ATM-Bench 更偏多来源生活记录和 referential QA，Mem-Gallery 更偏受控的多 session 图文对话和 memory engine 对比。

**数据长什么样**

Mem-Gallery 的最小单位是一个 scenario JSON 文件。它同时包含人物设定、多 session 图文对话和 human-annotated QA。顶层结构是：

```json
{
  "character_profile": {
    "name": "Julian Vance"
  },
  "multi_session_dialogues": [
    {
      "session_id": "D1",
      "date": "2024-06-17",
      "dialogues": [
        {
          "round": "D1:3",
          "user": "Can it play a role in the medical field?",
          "assistant": "...",
          "image_id": ["D1:IMG_001"],
          "input_image": ["../image/.../D1_IMG_001.jpg"],
          "image_caption": ["..."]
        }
      ]
    }
  ],
  "human-annotated QAs": [
    {
      "point": "VS",
      "question": "Which image shown in 2024-06-17 is...",
      "answer": "D1:IMG_002",
      "session_id": ["D1"],
      "clue": ["D1:4"]
    }
  ]
}
```

纯文本轮次只有 `round`, `user`, `assistant`。带图轮次额外有 `image_id`, `input_image`, `image_caption`。评测框架会按 `point` 选择不同的格式约束：`AR` 要求拒答，`CD` 要求回答 Yes/No，`VS` 要求返回排序后的 image ID 列表。

**字段与组成部分的含义**

| 字段/组成部分 | 含义与作用 |
| --- | --- |
| `character_profile` | 场景里的人物档案；用于跨 session 的关系和偏好记忆。 |
| `multi_session_dialogues[].date` | session 日期，用于时间推理。 |
| `dialogues[].round` | `D1:3` 这类消息编号，同时是 gold clue。 |
| `dialogues[].image_id` | 图片的逻辑 ID，答案可能要求返回它而不是路径。 |
| `dialogues[].input_image` | 图片相对路径，评测时需要解析到 `data/image/`。 |
| `dialogues[].image_caption` | 图片描述；可用于 caption memory 或 visual retrieval。 |
| QA 的 `point` | 官方能力标签，如 factual retrieval、conflict detection、visual search。 |
| QA 的 `session_id` / `clue` | gold evidence session 和消息/图片位置。 |

**构成与分布**

按 Hugging Face 当前 tree 和 dialog 文件统计：

| 维度 | 数量 |
| --- | ---: |
| dialogue JSON 文件 | 20 |
| scenarios | 20 |
| characters | 80 |
| sessions | 240 |
| rounds | 3,962 |
| QA | 1,711 |
| 图片引用出现在对话轮次 | 1,003 |
| image files | 953 |
| 问题提到 image/photo/picture | 817 |
| gold answer 含 `IMG_` | 332 |

QA point 分布：

| point | 题数 | 含义 |
| --- | ---: | --- |
| AR | 184 | answer refusal |
| CD | 81 | conflict detection |
| FR | 219 | factual retrieval |
| KR | 81 | knowledge resolution |
| MR | 206 | multi-entity reasoning |
| TR | 123 | temporal reasoning |
| TTL | 337 | test-time learning |
| VR | 174 | visual-centric reasoning |
| VS | 306 | visual-centric search |

含图片的问题数按 point：

| point | 含图片题数 |
| --- | ---: |
| AR | 8 |
| CD | 12 |
| FR | 7 |
| KR | 11 |
| MR | 3 |
| TR | 0 |
| TTL | 334 |
| VR | 138 |
| VS | 304 |

这意味着 TTL、VR 和 VS 是多模态能力的主要承载部分；如果只做纯文本 retrieval，会系统性漏掉大量视觉题。

**案例**

真实样本来自 `AI_Robotics_Automation_Future_Tech.json`：

- point：`VS`
- 问题：`Which image shown in 2024-06-17 is an application of artificial intelligence in the field of education?`
- 答案：`D1:IMG_002`
- session：`D1`
- clue：`D1:4`

对应对话轮次中，用户问 AI 在教育领域的应用，assistant 回答个性化学习和智能辅导，随后挂了图片 `D1:IMG_002`。图片 caption 描述人形机器人站在教室前方，旁边有老师和学生，因此问题要求的是“视觉内容加轮次语义”的联合检索，而不是只看文件名。

**如何使用**

1. 从 [Hugging Face `Ethan-Bei/Mem-Gallery`](https://huggingface.co/datasets/Ethan-Bei/Mem-Gallery) 下载 `dialog/` 和 `image/`。
2. 在 benchmark 目录下创建 `data/`，放入 `data/dialog/` 和 `data/image/`。
3. 配置 backbone、judge、GME encoder 以及其他 memory 模型的路径。
4. 运行：

```bash
cd benchmark/run
python run_bench.py \
  --llm_name qwen2-5-vl-7b \
  --memory_name <memory_name>
```

要启用 LLM judge，增加 `--enable_llm_judge` 并设置 judge model、API key 和 base URL。默认评测框架包含 10 个以上 memory model；A-Mem 和 MemoryOS 需要按其官方示例修改 run script。

**规模与运行成本**

按 Hugging Face tree 统计：

- 总文件约 436,285,873 字节，约 416 MiB。
- dialog 数据约 2,866,600 字节，约 2.73 MiB。
- image 数据约 432,491,060 字节，约 412 MiB。
- 共 20 个 dialog JSON 文件和 953 个图片文件。

非官方估算，4 并发：

- 1,711 题，单题检索加回答 10 到 60 秒：约 1.2 到 7.1 小时纯吞吐。
- 加上图片读取、视觉编码、memory 构建和 LLM judge，通常约 6 到 30 小时。
- TTL 与 VS 题占比高，实际速度取决于 MLLM 是否把图片一起送入 judge，以及单图分辨率。
- 240 sessions 的建库时间通常低于 ATM 或 LongMemEval-V2，但多模态 embedding 会显著增加 GPU 时间。

**适合研究的问题与边界**

- point 缩写应使用仓库 prompt 中的名称，不要仅根据缩写猜能力。
- 部分问题带图片路径，gold answer 是 image ID；答案抽取器要保留 `D1:IMG_002` 这种格式。
- `TTL` 和 `VS` 是两种不同的视觉能力，不能合并成“多模态总正确率”后只报一个数。
- 评测框架包含多个 memory model，更换 backbone、memory name、judge 和图片分辨率都会改变结果。

## 14. SWEContextBench

**来源与定位**

[SWEContextBench](https://github.com/jiayuanz3/SWEContextBench) 关注编码智能体能否复用过去的软件工程经验。它不是单纯让模型修一个 GitHub issue，而是把 1,007 个 base/experience 任务和 362 条 related-task 关系组织起来，让 agent 在解决新任务时参考历史 issue、patch、测试和仓库上下文。

数据来自：

- SWE-bench Verified 500 条。
- SWE-bench Lite 300 条。
- SWE-bench Multilingual 300 条。
- 共 1,007 条 experience task。

related task 由真实 dependency、issue 和 PR 关系构造。评测目标是 related task；experience 是历史记忆语料。

**数据长什么样**

SWEContextBench 有两层数据：experience 是历史记忆语料，related/relationship 是评测目标。Hugging Face release 主要有 5 个 Parquet 文件：

| 文件 | 作用 |
| --- | --- |
| `Experience` | 1,007 条可检索历史任务，包含 issue、gold patch、test patch、FAIL_TO_PASS/PASS_TO_PASS。 |
| `Related` | 362 行 related task，字段与 Experience 类似，用于评测。 |
| `Relationship` | 362 条边，把 `related_instance_id` 和 `experience_instance_id` 连接起来。 |
| `Lite Experience` / `Related Lite` | 300 条经验语料和 99 条轻量评测目标。 |

一个 related case JSON 的关键字段如下：

```json
{
  "instance_id": "burntsushi__ripgrep-2095",
  "repo": "BurntSushi/ripgrep",
  "base_commit": "4dc6c73c5a9203c5a8a89ce2161feca542329812",
  "environment_setup_commit": "...",
  "problem_statement": "`--multiline` with `--replace` causes duplicate output...",
  "hints_text": "...",
  "patch": "diff --git a/crates/printer/src/util.rs ...",
  "test_patch": "diff --git a/tests/regression.rs ...",
  "FAIL_TO_PASS": ["regression::r2095", "regression::r2208"],
  "PASS_TO_PASS": ["..."]
}
```

一条 relationship 记录的形状是：

```json
{
  "related_instance_id": "astropy__astropy-15082",
  "related_pr_url": "https://github.com/astropy/astropy/pull/15082",
  "related_issue_url": "https://github.com/astropy/astropy/issues/15082",
  "experience_instance_id": "astropy__astropy-14995",
  "experience_pr_url": "https://github.com/astropy/astropy/pull/14995",
  "experience_issue_url": "https://github.com/astropy/astropy/issues/14978"
}
```

**字段与组成部分的含义**

| 字段 | 含义与作用 |
| --- | --- |
| `instance_id`, `repo`, `base_commit` | 确定任务身份和代码起点；Docker checkout 必须落在这个 commit。 |
| `problem_statement` | issue 中的 bug 报告或需求描述，是 agent 的输入。 |
| `hints_text` | issue 讨论中的补充线索；是否喂给 agent 要在方法里固定。 |
| `patch` | gold solution patch；评测时只用于分析，不能直接提交。 |
| `test_patch` | 新增或修改的回归测试。 |
| `FAIL_TO_PASS` | patch 前失败、patch 后应通过的测试。 |
| `PASS_TO_PASS` | patch 前后都应通过的回归测试，防止局部修复破坏其它功能。 |
| `Relationship` 中的 `related_instance_id` / `experience_instance_id` | 当前任务和历史经验的对应关系。 |

**构成与分布**

按发布文件统计：

| 文件/集合 | 行数 |
| --- | ---: |
| Experience | 1,007 |
| Related | 362 |
| Relationship | 362 |
| Lite Experience | 300 |
| Related Lite | 99 |

基础分布：

- 53 个真实 GitHub repositories。
- 9 种编程语言。
- 500 Verified、300 Lite、300 Multilingual。
- 三个来源集合共覆盖 1007 个 unique experience task，其中 93 个 task 同时出现在 Verified 和 Lite。
- 407 条仅来自 Verified，207 条仅来自 Lite，300 条仅来自 Multilingual，93 条同时来自 Verified 与 Lite。
- 357 个 unique related task；229 个 experience task 作为 related task 的 source。

related fan-out：

| 每 experience 的 related 数 | experience 数 |
| ---: | ---: |
| 1 | 155 |
| 2 | 41 |
| 3 | 17 |
| 4 | 10 |
| 5 | 4 |
| 6 | 1 |
| 8 | 1 |

仓库当前 `cases/SWEContextBench Full/` 有 357 个 JSON case，`Lite/` 有 99 个。362 是 related row/edge 的声明数量，357 是 unique case 文件数量；两者不应混写。

Top repositories 包括 Django、SymPy、Sphinx、Matplotlib 和 scikit-learn。当前仓库文件统计里，Django 约 302 条，SymPy 约 130 条，Sphinx 约 57 条，Matplotlib 约 50 条，scikit-learn 约 46 条。

**案例**

真实 base case `burntsushi__ripgrep-2095`：

- repo：`BurntSushi/ripgrep`
- base commit：`4dc6c73c5a9203c5a8a89ce2161feca542329812`
- 问题：`--multiline` 与 `--replace` 同时使用时产生重复输出。
- gold patch：修改 `crates/printer/src/util.rs`，增加带 end bound 的 `replace_with_captures_in_context`。
- test patch：在 `tests/regression.rs` 增加回归测试。
- `FAIL_TO_PASS`：2 个测试。
- `PASS_TO_PASS`：271 个测试。

related 样本 `astropy__astropy-15082` 关联到历史经验 `astropy__astropy-14995`：前一次修复引入了 mask 传播逻辑，第二次修复暴露出未带 mask 或 unit 的 NDData collapse 问题。这类链路正是 SWEContextBench 想测的“前一次 patch 的经验是否帮助或误导后一个任务”。

**如何使用**

预测文件格式与 SWE-bench 系列一致：

```json
{
  "instance_id": {
    "model_name_or_path": "<model>",
    "instance_id": "<instance_id>",
    "model_patch": "<diff>"
  }
}
```

把预测放到 `predictions/`，文件名使用 `{instance_id}_preds.json`，然后运行：

```bash
./evaluation.sh my_run lite
./evaluation.sh my_run full
```

`lite` 对应 99 个 related cases，`full` 对应 357 个 unique case。评测会拉取或使用 Docker 镜像，应用 patch，运行 FAIL_TO_PASS 和 PASS_TO_PASS 测试。

如果要把 experience 作为 memory 注入 agent，应先从 Experience Parquet 读取 1,007 条历史 issue/patch/tests，再按 repository、language、dependency 或 retrieval similarity 选择候选经验；不要把所有 experience 直接拼成超长 prompt。

**规模与运行成本**

Parquet 文件本身很小：

| 文件 | 大小 |
| --- | ---: |
| Experience | 约 3.8 MiB |
| Experience Lite | 约 1.1 MiB |
| Related | 约 2.1 MiB |
| Related Lite | 约 526 KiB |
| Relationship | 约 24 KiB |

真正的存储成本是 Docker 镜像、仓库 checkout、依赖和测试日志，通常远大于 Parquet。

运行时间必须按真实测试计算。一个相关任务可能包含：

- 拉取或启动镜像。
- checkout base commit。
- 安装或验证依赖。
- 应用 model patch。
- 运行 2 个 FAIL_TO_PASS 和几十到几百个 PASS_TO_PASS。
- 清理容器和日志。

如果只跑 related full 的 357 个 case，假设每个 case 的 Docker 测试 3 到 15 分钟：

```text
357 × 3 分钟 / 4 ≈ 4.5 小时
357 × 15 分钟 / 4 ≈ 22.3 小时
```

再加上 agent 生成 patch 的时间、镜像拉取、依赖缓存冷启动和失败重试，实际通常是 10 到 50 小时。Lite 99 个 case 可控制在约 3 到 16 小时。若把 1,007 个 base task 也全部跑一遍，则需要按同样的容器成本重新估算，通常是一到数天。

**适合研究的问题与边界**

- 不要把 SWE-bench 的“生成 patch”指标直接当成 SWEContextBench 的“跨任务经验迁移”指标。
- 评测时只看真实测试结果，不能手工构造成功 marker。
- 362 related rows 与 357 unique case 的差异要在结果表中注明。
- Docker 并发受 CPU、内存、磁盘和测试端口限制，不能像纯文本 judge 一样简单提高并发。
- 基础 experience 的选择和检索策略属于方法的一部分，应在结果中与模型分开描述。

## 15. 横向建议

### 15.1 先做分层评测

不建议一上来跑全部十个数据集。更合理的顺序是：

1. 用 ScriptMem 或 LongMemEval Oracle 验证答案格式和 judge 管线。
2. 用 LongMemEval S、PersonaMem-v2 32K、ATM-Bench Hard 或 Mem-Gallery 小切片验证 retrieval 和真实质量。
3. 再跑 LongMemEval M、BEAM 1M/10M、LongMemEval-V2 Medium、PersonaMem-v2 128K 和 SWEContextBench Full 这些重负载档位。

### 15.2 统一报告的最小字段

每个数据集至少报告：

- release 名称和 Git commit。
- 题目数和实际运行 sample ID 数量。
- 历史长度、tokenizer、模型上下文窗口。
- 是否有 retrieval、top-k、embedding model 和 memory backend。
- 回答模型、judge 模型、reasoning effort、temperature。
- 冷启动耗时、索引耗时、回答耗时、judge 耗时和失败重试数。
- 准确率、recall、joint metric 或 rubric pass rate，按题型拆开。
- 估算值明确标注“非官方”。

### 15.3 运行时间的使用方式

本文给出的时间是预算区间，不是可复现 SLA。正确使用方式是：

1. 从每个数据集抽 20 到 50 题。
2. 在目标硬件与模型上实测 `t_gen`、`t_judge` 和 `T_index`。
3. 用第 2.3 节公式外推。
4. 记录完整排序、并发和失败率。
5. 如果实测值超出本文区间，以实测值为准，并更新项目内的运行预算。

## 16. 资料入口

- LoCoMo Refined：[GitHub](https://github.com/mem-eval-suite/LoCoMo_refined)
- ScriptMem：[GitHub](https://github.com/memorax-ai/ScriptMem)
- LongMemEval：[GitHub](https://github.com/xiaowu0162/LongMemEval) · [Hugging Face](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned)
- LongMemEval-V2：[GitHub](https://github.com/xiaowu0162/LongMemEval-V2) · [Hugging Face](https://huggingface.co/datasets/xiaowu0162/longmemeval-v2)
- CL-bench：[GitHub](https://github.com/Tencent-Hunyuan/CL-bench) · [主集](https://huggingface.co/datasets/tencent/CL-bench) · [Life](https://huggingface.co/datasets/tencent/CL-bench-Life)
- PersonaMem-v2：[GitHub](https://github.com/bowen-upenn/PersonaMem-v2) · [Hugging Face](https://huggingface.co/datasets/bowen-upenn/PersonaMem-v2)
- BEAM：[GitHub](https://github.com/mohammadtavakoli78/BEAM) · [Hugging Face](https://huggingface.co/datasets/Mohammadta/BEAM) · [BEAM-10M](https://huggingface.co/datasets/Mohammadta/BEAM-10M)
- ATM-Bench：[GitHub](https://github.com/JingbiaoMei/ATM-Bench) · [Hugging Face](https://huggingface.co/datasets/Jingbiao/ATM-Bench)
- Mem-Gallery：[GitHub](https://github.com/YuanchenBei/Mem-Gallery) · [Hugging Face](https://huggingface.co/datasets/Ethan-Bei/Mem-Gallery)
- SWEContextBench：[GitHub](https://github.com/jiayuanz3/SWEContextBench) · [Hugging Face](https://huggingface.co/datasets/jiayuanz3/SWEContextBench)
