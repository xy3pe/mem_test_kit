# 记忆评测集的离线接入

下表统计两个数据集的完整发布版本。[daily-v1 题目总表](daily-v1/daily-v1-queries.csv)现有 1,174 道题，其中 GroupMemBench 和 HaluMem Medium 各 12 道，另有 320 道中文题。每日子集的查阅方法见[题目指南](daily-v1/README.md)。

| 数据集 | 历史规模 | 可生成的任务 |
| --- | --- | --- |
| GroupMemBench | 4 个领域，120,000 条群聊消息 | 715 道问答，覆盖多跳、更新、时序、提问者指代、术语歧义与拒答 |
| HaluMem Medium | 20 人，1,387 场会话，60,146 条消息 | 3,467 道问答、1,387 次会话抽取检查、3,122 次更新探测 |
| HaluMem Long | 同一批 20 人，2,417 场会话，107,032 条消息 | 三类任务数与 Medium 相同，额外 1,030 场干扰会话参与历史写入 |

## 查阅每日子集

从仓库根目录执行下列命令，可按题目总表中的 `query_key` 读取一道题的原文与参考答案。命令使用 `jq`。

```bash
jq --arg key 'locomo_refined:conv-47#q0007' \
  'select(.query_key == $key) | .query | {question, answers: .evaluation.reference_answers}' \
  datasets/daily-v1/daily-v1-query-details.jsonl
```

## 完整上游数据与可选离线工具

本地原始文件位于 Git 忽略的 `work/benchmark-sources/`。在新机器上将 GroupMemBench 仓库按下列版本检出到 `groupmembench/`，将 HaluMem 两个原始 JSONL 下载至 `halumem/` 即可。使用项目根目录和 Python 3.11。

| 来源 | 固定版本 | 数据许可 |
| --- | --- | --- |
| [GroupMemBench 源数据](https://github.com/UCSB-NLP-Chang/GroupMemBench/tree/461f00c3e8a1a4a3a2ed5814b729014502c4702f) | `461f00c3e8a1a4a3a2ed5814b729014502c4702f` | CC BY 4.0 |
| [HaluMem 数据文件](https://huggingface.co/datasets/IAAR-Shanghai/HaluMem/tree/cb04336aa1b732d4b24f5186c552456b4099806e) | `cb04336aa1b732d4b24f5186c552456b4099806e` | CC BY-NC-ND 4.0 |

HaluMem 原文件的 SHA-256 分别为 Medium 的 `486fbc130a5c8781a2af27ffa508a1d7855245137aa449c193ac4d29c45634e7` 与 Long 的 `dfdbed570b402b7b8c17e0d7808fc6f3ae7a53b6144f18feb16bbdd3f55cb0c9`。

下文的 `inspect`、`export` 和 `score` 示例需要另行提供 Python 模块 `template.evaluation.scripts.offline_memory_bench`。

```bash
bench() { uv run --no-project --python 3.11 python -m template.evaluation.scripts.offline_memory_bench "$@"; }
src=work/benchmark-sources
bench inspect groupmembench "$src/groupmembench"
bench inspect halumem-medium "$src/halumem/HaluMem-Medium.jsonl"
bench inspect halumem-long "$src/halumem/HaluMem-Long.jsonl"
bench export halumem-medium "$src/halumem/HaluMem-Medium.jsonl" work/halumem-medium-tasks
bench score work/halumem-medium-tasks/gold.jsonl work/medium-verdicts.jsonl
```

`inspect` 遍历真实数据并统计。`export` 向新目录写入以下两份 UTF-8 文本。

- `inputs.jsonl` 按顺序交错列出历史写入与只读任务。按 `history_key` 隔离记忆，每次先写入当前 `session_index` 的历史，再处理紧随其后的任务。GroupMemBench 提供发言人、角色、频道和提问者。HaluMem 更新探测以新事实为检索词，这是上游的只读探测输入；问答时只使用当时的历史和自己的题干。
- `gold.jsonl` 通过 `query_key` 关联任务，保存参考答案、证据或抽取目标。此文件仅供评分。抽取准确度使用当前会话原文及 `accuracy_targets`，完整度使用 `integrity_points`。

## 复核离线计分

`score` 接受已经裁决的 JSONL，每条包含一个 `query_key` 以及下表所列字段。必须一题对应一条；重复、漏项、额外键和不合法的裁决值会报错。验证固定子集时，传入相同键集合的 gold 和裁决文件。

| 任务 | 裁决字段 | 输出 |
| --- | --- | --- |
| `group_qa` | `verdict` 取 `Correct`、`Incorrect` 或 `Unclear` | 正确数除以全部题数，同时按领域和题型分组；无法判定计入分母 |
| `halu_qa` | `verdict` 取 `Correct`、`Hallucination` 或 `Omission` | 正确、幻觉、遗漏占比 |
| `halu_update` | `verdict` 同上，也可取 `Other`；检索为空时改传一个 0、1 或 2 的 `integrity` | 有检索结果的更新按类别计数，空检索按上游规则转入完整度 |
| `halu_extract` | `integrity` 为与金标准记忆点逐项对齐的 0–2 整数数组；`accuracy` 每项对应一条实际抽取记忆，如 `{"score":1,"in_gold":true}` | 召回率、重要性加权召回率、干扰抑制率、抽取准确度及 F1 |

HaluMem 的抽取 F1 使用目标记忆准确度与完整召回率的调和平均数。分母为空时输出 `null`。离线入口消费完整有效的裁决；正式语义裁决所需的模型、提示和调用步骤见作者实现。[HaluMem 评分脚本](https://github.com/MemTensor/HaluMem/blob/d653749586bfc7d13f5b68e8851f52155b5b1650/eval/evaluation.py) · [GroupMemBench 评分脚本](https://github.com/UCSB-NLP-Chang/GroupMemBench/blob/461f00c3e8a1a4a3a2ed5814b729014502c4702f/baselines/rag_common/eval_lib.py)

## 已选入 daily-v1 的中文评测集

TimlMemBench 和 LifeBench 各选 10 道，PerLTQA 中文选 300 道。下表列出上游完整题库的规模；题目、历史和评分标注的关联方式见 [daily-v1 查阅指南](daily-v1/README.md)。

| 优先级 | 候选 | 可补的能力与可用标注 |
| --- | --- | --- |
| 1 | TimlMemBench 中文 | 117 个样本、860 场会话、979 道问答。另有 551 个治理案例、411 个激活案例，可测撤销、作用域、主动提及和应当保持沉默的情形。原始会话、证据轮次、禁用答案和预期记忆 ID 均已发布；治理和激活案例按各自口径统计。[中文数据](https://github.com/lyirs/TimlMemBench/tree/447b195344a2feaf995176446379e60632831f94/data/timlmembench/zh) · [评分协议](https://github.com/lyirs/TimlMemBench) |
| 2 | LifeBench 2.0 中文 | 10 名虚拟用户的一年生活记录，3,380 道问答。适合补充短信、通话、日历等跨来源取证、时间推理与冲突检测。中文原始 QA 提供提问时间、参考答案、证据、必需事件 ID 和评分点，也有 LoCoMo 格式。[数据卡与文件](https://huggingface.co/datasets/C1754955896/Lifebenchv2.0) |
| 3 | PerLTQA 中文 | 发布的中文问答 JSON 实数为 8,593 条带问答字段的记录。按人物档案、社会关系、事件和对话关联记忆，可分别测检索与多种记忆的融合。提供参考答案、参考记忆和记忆锚点。[中文题目与记忆](https://github.com/Elvin-Yiming-Du/PerLTQA/tree/8d9e19868e239740ef701e603ec205cd581f221b/Dataset/zh) · [论文与评测方法](https://aclanthology.org/2024.sighan-1.18/) |
