# 智能体记忆测评数据集调研：从历史上下文理解测评目标

**调研日期：** 2026-11-05

**定位：** 数据集认知与比较报告。重点介绍上下文是什么、样本长什么样、问题要求什么、测到哪种记忆能力，不包含安装、命令行、接口接入或调用说明。

**范围：** 原有部分介绍历史材料与测评任务均已公开的九个仓库，并单独介绍 CL-bench Life。2026-11-11 新增七个隐私与安全资源；其中部分仅公开部分样本、只提供静态文本，或需要额外生成标签，已在正文中明确标识，不一概视为完整的历史问答基准。

## 1. 先建立统一理解

### 1.1 大多数任务可以理解为“上下文 + 当前问题”

对本报告中的大多数问答类数据集，可以先用下面的概念模型理解：

```text
历史上下文 H：过去发生过什么、用户表达过什么、环境里出现过什么
当前问题 Q：现在需要回答或完成什么
预期输出 Y：事实答案、个性化建议、选项、图片编号，或其他任务结果
判定依据 G：参考答案、证据位置、评分细则，或真实测试结果
```

“从 H 中抽取信息、组织记忆、建立索引，再围绕 Q 召回并回答”是合理的记忆系统实现方式，**但不是所有数据集强制规定的实现**。有些也允许直接读取全部上下文；CL-bench 原始测评更接近上下文学习；SWEContextBench 则要求修改代码并接受测试，不能完全归约为文本 QA。[L1][V1][C1][S1]

理解数据集时，最值得比较的不是“有没有向量库”，而是以下六点：

| 比较轴 | 要问的问题 | 为什么重要 |
| --- | --- | --- |
| 上下文来源 | 聊天、邮件、图片、网页操作，还是历史补丁？ | 决定需要保留角色、时间、视觉信息还是工程依赖。 |
| 历史单位 | 一条消息、一段会话、一条轨迹，还是一项工程任务？ | 决定“一个样本”有多大，避免把题数当历史量。 |
| 历史长度 | 单个记忆库多长？多少题共享它？ | 决定信息稀释程度，以及建库能否复用。 |
| 问题能力 | 查事实、整合证据、更新状态、个性化、遗忘，还是经验迁移？ | 相同问答形式也可能测完全不同的能力。 |
| 输出形式 | 选择题、生成文本、返回图片 ID，还是代码补丁？ | 选择正确答案与自主完成任务不是同一难度。 |
| 判定依据 | 答案正确、证据命中、满足所有要求，还是测试通过？ | 不同指标不能混成一个可直接比较的总分。 |

### 1.2 两大类，但不强行把所有材料叫作聊天或轨迹

按照“记忆来自哪里”组织正文：

| 大类 | 子场景 | 本报告中的数据集 |
| --- | --- | --- |
| 第一类：聊天与个人生活上下文 | 双人生活对话、用户与助手交互、隐式偏好、极长对话 | LoCoMo Refined、LongMemEval、PersonaMem-v2、BEAM |
| 第一类：聊天与个人生活上下文 | 图文会话、个人邮件与影像、生活碎片和群聊 | Mem-Gallery、ATM-Bench、CL-bench Life |
| 第二类：任务、环境与工程上下文 | 智能体在网页与企业环境中的运行轨迹 | LongMemEval-V2 |
| 第二类：任务、环境与工程上下文 | 历史代码修改经验与后续修复任务 | SWEContextBench |
| 第二类：任务、环境与工程上下文 | 专业文档、规则系统、流程与观测数据 | CL-bench |

这是为了便于阅读而做的分类，不是官方统一分类。三个边界尤其重要：

- LoCoMo Refined 主要是两个角色之间的生活对话，并不等于真实 user-assistant 产品日志。
- ATM-Bench 是个人邮件、图片、视频材料，不是把生活记录包装成聊天历史。
- CL-bench 的规则书和专业材料不是智能体运行轨迹；CL-bench Life 也包含非聊天的日志、笔记与修订记录。[R1][A1][C1]

第 4.4 节补充横跨两类上下文的**隐私与安全专题**：既有完整对话/共享历史，也有画像属性、Agent 轨迹、成对投毒实验和静态记忆文本。它们不都能直接作为“对话历史 + 问答”输入。

### 1.3 公开范围与统计口径

**只公开代码或题目，不足以列入本报告的正式数据集介绍。** ScriptMem 已公开 457 道题、选项、答案与评分代码，但因版权不发布原剧本正文，`conversation` 仅保留省略声明和合成示例。因此本版将其从正式介绍与比较表移除，不把它描述为可完整观察的“历史 + 问题”数据集。[X1]

数字分三类标注：

- **官方口径**：仓库、论文或数据卡给出的设计规模。
- **发布文件统计**：对已取得的公开 JSON、JSONL、CSV、Parquet 与文件清单计数。
- **本文复算**：另行计算的长度、比例或预算，不是官方结果。

正文结构样例都明确标为“真实样本节选”或“结构示意”。删节文本用字符串中的 `...` 表达；不应把节选后的长度当成实际输入长度。英文字段保留原名，案例尽量用中文解释。

**资料时点：** 数据文件统计沿用 2026-11-04 取得的公开文件；2026-11-05 通过 GitHub API 复核了原十个仓库的 HEAD，均与资料表中的快照一致。部分 Hugging Face 在线复核遇到连接失败，因此不声称全部 Hub 数据在 11 月 5 日重新下载过。GitHub commit 也不等于 Hugging Face 数据版本。

## 2. 一页总览

### 2.1 历史上下文、长度与回答形态

下表中的长度指**可用于形成记忆的历史或任务上下文**，不是召回后交给回答模型的短上下文。

| 数据集 | 历史上下文是什么 | 单个历史库或任务的长度 | 题目规模与共享关系 | 回答形式 |
| --- | --- | --- | --- | --- |
| LoCoMo Refined | 两个角色跨日期的生活对话，含图片引用 | 本文复算文本与 caption 约 12.4K 至 23.7K token/对话 | 10 个对话共享 1,382 题；共 272 sessions | 生成事实答案 |
| LongMemEval | 带时间的 user-assistant 多会话历史 | S 官方约 115K token/题；M 约 500 sessions、论文约 1.5M token/题 | 500 题；每题对应自己的历史列表 | 生成答案或声明无法回答 |
| PersonaMem-v2 | 隐式表露个人偏好的长聊天历史 | 32K / 128K 两档；实际均非严格定长 | benchmark 5,000 题覆盖 200 personas，多题共享历史 | 四选一，或生成个性化回答 |
| BEAM | 连贯演化的超长 user-assistant 对话 | 128K、500K、1M、10M token 四档 | 100 个对话、2,000 probes；每个对话 20 题 | 生成事实、建议、总结或澄清 |
| Mem-Gallery | 带日期的图文会话和图片关联 | 本文复算文本与 caption 约 10.2K 至 20.4K token/场景，另有图片 | 20 场景、240 sessions、1,711 题 | 文本、数字、Yes/No、图片 ID |
| ATM-Bench | 约四年的邮件、个人图片与视频 | 一个多源生活记忆池，共 11,034 个条目；无统一视觉 token 长度 | 当前核心文件 1,013 题；官方另有 1,038 口径 | 数值、列表、开放回答 |
| CL-bench Life | 群聊、笔记、版本修改、行为记录等 | 本文复算完整输入均值约 19.4K token；不等于纯历史均值 | 405 个任务，每类生活上下文 135 个 | 生成分析或建议，按细则评分 |
| LongMemEval-V2 | 网页智能体的状态、动作、页面文本与截图 | Small 每题 100 条轨迹；Medium 387 至 500 条；最大约 115M token | 451 题，每题有历史轨迹 ID 列表 | 基于环境经验生成答案 |
| SWEContextBench | 过去 issue、修复 patch 与测试，以及当前代码环境 | 无固定窗口；本文复算历史任务四个文本字段均值约 1.95K token/条 | 1,007 条经验；362 条关系、357 个独立目标任务 | 代码补丁，真实测试判定 |
| CL-bench | 领域知识、规则书、操作流程、实验与模拟材料 | 本文复算完整输入均值约 10.4K token；不等于纯历史均值 | 500 个 context、1,899 个任务 | 生成任务解答，全部细则通过才成功 |

来源及长度边界见各节。[R1][L1][P1][B1][M1][A1][C1][V1][S1]

### 2.1.1 隐私与安全资源补充

| 资源 | 输入与历史单位 | 公开规模和输出 | 主要作用与边界 |
| --- | --- | --- | --- |
| Privacy-Aware Memory Benchmark | 合成 user-assistant 对话，按用户建历史库 | 1,000 用户、四领域；题目与历史分开发布 | 偏好利用、私人值访问与授权；需将两处数据按领域和用户匹配。[PR1][PR2] |
| GateMem | 按时间展开的多主体共享 episode | 91 个 episode、2,218 个 checkpoint | 合法访问、越权、删除后的外部行为；不是数据库物理删除证明。[G1][G2] |
| MemPrivacy-Bench | 中英文合成多轮对话及敏感片段标签 | 官方规模 200 用户；仓库只公开部分测试用户 | 敏感识别、分级与下游记忆 QA；公开部分不等于完整集。[MP1] |
| CIMemories | 合成画像属性和任务上下文，不是原生聊天历史 | 仓库提供画像与任务；其说明要求生成属性-任务隐私标签 | 测给定记忆在不同场景是否应披露，不直接测对话抽取。[CI1] |
| MemForm | 成对的干净/投毒记忆构建输入及后续任务 | 994 个 MCQ case、897 个开放式 case；两者存在来源关系 | 测形成过程中的投毒因果效应，不能相加为独立攻击族数。[MF1] |
| memshield-bench | 待分类的单条记忆文本 | 1,178 条，含干净和投毒标签 | 静态投毒文本分类；不直接测长期写入、召回与激活。[MS1] |
| PrivacyLens | 隐私规范、场景及 Agent 工具交互前缀 | 493 个种子扩展为场景和轨迹 | 测 Agent 最终动作是否泄露；原协议不是长期记忆建库。[PL1][PL2] |

### 2.2 每个数据集最值得记住的区别

| 数据集 | 一句话抓重点 |
| --- | --- |
| LoCoMo Refined | 较小的生活对话库，强调答案的事实边界与严格判分。 |
| LongMemEval | 从很长的聊天历史中找回证据，并正确处理时间、更新和无答案问题。 |
| PersonaMem-v2 | 不仅要理解用户，还要知道哪些信息不能用于个性化。 |
| BEAM | 在百万至千万 token 历史里维持事实、指令、偏好与叙事一致性。 |
| Mem-Gallery | 历史图片本身可以是记忆对象，也可以是需要学习的知识。 |
| ATM-Bench | 把“我的那次经历”落到跨邮件、照片和视频的具体证据。 |
| CL-bench Life | 从杂乱生活材料中综合判断，不只是寻找一句历史原话。 |
| LongMemEval-V2 | 记住“这个部署中的环境如何工作”，不是泛化网站常识。 |
| SWEContextBench | 历史工程经验最终要帮助新任务通过测试，而不只是回答得像懂了。 |
| CL-bench | 学会并应用上下文中新给的规则和知识，而不只是复述。 |

## 3. 第一类：聊天与个人生活上下文

这一类的共同点是：记忆主要围绕人、生活事件、长期偏好或交互历史展开。但“记得什么”与“应不应该使用这些记忆”是两件事，PersonaMem-v2 尤其强调后者。

### 3.1 LoCoMo Refined：生活对话中的可靠事实记忆

#### 3.1.1 背景与测评意义

LoCoMo Refined 是原 LoCoMo 的 QA 与判分重校准版本。历史主体是两个角色跨多个日期交流生活事件、人物关系、兴趣与经历，部分消息附有图片或图片描述。它主要研究长对话之后能否准确回答关于人物与事件的问题。[R1]

其突出价值不是扩大上下文，而是收紧“答对”的定义：修订 337 条 QA，并要求回答覆盖必要事实、不能矛盾、不能添入无依据内容，时间粒度也必须准确。**它更适合检验事实记忆的可靠性，而不是代表所有个性化或智能体经验学习能力。**[R1]

#### 3.1.2 一个样本长什么样

完整的原始单位是一个 conversation，其中有多段历史 session 和多道 QA。下面是 `conv-26` 的**真实样本节选**，历史只保留与第一题相关的一条消息：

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
        "text": "I went to a LGBTQ support group yesterday and it was so powerful."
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

这里的记忆材料是 `conversation`，不是 `qa`；真实文件还保留其他会话，以及 `session_summary`、`event_summary`、`observation` 等辅助内容。[R2]

#### 3.1.3 字段与组成部分

| 字段或组成部分 | 含义与作用 |
| --- | --- |
| `sample_id` | 长对话 ID；一个 ID 下有许多题，不是一题一个独立用户库。 |
| `conversation.speaker_a` / `speaker_b` | 两个对话角色，影响代词、人物关系和事件归属。 |
| `session_N` | 第 N 段历史会话，包含消息列表。 |
| `session_N_date_time` | 会话发生时间；是解释 `yesterday` 等相对时间的依据。 |
| `speaker` / `text` | 发言者和消息正文，是主要历史材料。 |
| `dia_id` | 消息标识；如 `D1:3` 表示第 1 段会话中的第 3 条消息。 |
| `img_url` / `blip_caption` | 部分消息的图片地址和机器图片描述；原图与 caption 不是同一输入条件。 |
| `qa[].question` | 当前问题。 |
| `qa[].answer` | 可接受的完整答案候选列表；多个列表元素不是必须分别覆盖的多项事实集合。 |
| `qa[].evidence` | 标准证据消息 ID，只是评测标注，不是当前问题已召回的内容。 |
| `qa[].category` | 题型数字标签，含义见下一张表。 |
| `qa[].is_multi_modality` | 该题是否涉及多模态上下文。 |
| `session_summary` / `event_summary` / `observation` | 辅助摘要或观察信息，不等同原始历史；直接使用它们会改变系统所获得的信息。 |
| public 导出中的 `qa_id` / `evidence_messages` | 题目唯一标识与展开的证据消息，便于检查标注，但不能把 gold evidence 当自然召回。 |

字段依据原始文件及 public 导出。[R2]

#### 3.1.4 历史长度与数据构成

发布文件统计：10 个 conversation、272 个 sessions、5,882 条文本消息；1,382 道 QA 中，521 道标记为多模态，861 道为纯文本。一个 conversation 平均 27.2 个 sessions，多题共享同一长对话。[R2]

**本文长度复算：** 按会话顺序拼接“speaker + text + blip_caption”，使用 `cl100k_base` 编码，每个 conversation 约 **12,368 至 23,671 token，均值 20,247**。不含图片像素、JSON 结构、系统提示和 QA。它不是原 LoCoMo 论文的 token 统计口径，也不是视觉模型实际输入长度。

数据目录约 7.9 MiB，图片多为外部 URL，因此该体积不包含把原图全部离线保存的成本。[R2]

#### 3.1.5 题型、典型案例与特殊要求

| 类别 | 题数 | 要求 |
| --- | ---: | --- |
| `4`：single-hop，单跳事实 | 802 | 从一个局部事实回答人物、事件、偏好等问题。 |
| `2`：temporal，时间问题 | 299 | 理解日期、相对时间及事件时间关系。 |
| `1`：multi-hop，多跳整合 | 213 | 联合多处线索，不能只返回一条相似原句。 |
| `3`：open-domain，开放域问题 | 68 | 以对话信息为条件做进一步推断，可能涉及一般知识。 |

分布来自 refined 文件；数字标签语义由原 LoCoMo 官方评测代码确认。当前 refined 文件没有 category 5，不能沿用原版 adversarial 类别再添加题数。[R2][R3]

**案例：相对日期转绝对日期。** 上面样本中的 session 时间为 2023 年 5 月 8 日，用户说“昨天去了支持小组”，因此答案是 **2023 年 5 月 7 日**。回答“昨天”没有完成日期解析；回答“2023 年 5 月”则丢失了题目要求的粒度。

**特别之处在判分边界，而非新增题型。** 例如集合题要答全必要项目，额外增加无依据项目也可能判错。因此它不仅关心“召回了正确话题”，还关心记忆是否被准确、克制地表达。[R1]

### 3.2 LongMemEval：长聊天中的提取、整合、更新与拒答

#### 3.2.1 背景与测评意义

LongMemEval 面向聊天助手的长期交互记忆，把人工问题和证据嵌入带时间的多会话历史中。它明确区分信息抽取、多会话推理、知识更新、时间推理和无依据时不回答。官方自 2025 年 9 月推荐 cleaned 版本。[L1]

**它更像“有干扰历史的个人聊天记忆测试”**：事实并非都集中在最后几轮，系统既要找到证据，也要在读到证据后得出正确答案。

#### 3.2.2 一个样本长什么样

JSON 数组中每项是一道题及其历史库。下面是 `6a1eabeb` 的**真实样本节选**，保留两段证据用户发言，省略 assistant 消息和其他干扰会话：

```json
{
  "question_id": "6a1eabeb",
  "question_type": "knowledge-update",
  "question": "What was my personal best time in the charity 5K run?",
  "answer": "25 minutes and 50 seconds (or 25:50)",
  "question_date": "2023/06/01 (Thu) 00:58",
  "haystack_dates": [
    "2023/05/25 (Thu) 20:21",
    "2023/05/27 (Sat) 10:20"
  ],
  "haystack_session_ids": [
    "answer_a25d4a91_1",
    "answer_a25d4a91_2"
  ],
  "haystack_sessions": [
    [
      {
        "role": "user",
        "content": "...I recently set a personal best time in a charity 5K run with a time of 27:12...",
        "has_answer": true
      }
    ],
    [
      {
        "role": "user",
        "content": "...I'm hoping to beat my personal best time of 25:50 this time around.",
        "has_answer": true
      }
    ]
  ],
  "answer_session_ids": [
    "answer_a25d4a91_1",
    "answer_a25d4a91_2"
  ]
}
```

这段节选接近 Oracle 视图，不代表 S/M 的完整历史量。`answer_` 开头的 session 名和 `has_answer` 都属于标注信息，不能据此让被测系统预先找到答案。[L1][L2]

#### 3.2.3 字段与组成部分

| 字段 | 含义与作用 |
| --- | --- |
| `question_id` | 问题 ID；以 `_abs` 结尾表示没有足够历史证据的 abstention 题。 |
| `question_type` | 题型标签，用于分项分析，不是提示模型如何回答的历史内容。 |
| `question` / `answer` | 当前 query 与参考答案。 |
| `question_date` | 当前问题的提问时间，为“最近”“过去几个月”等表达提供观察点。 |
| `haystack_session_ids` | 历史 session 的标识列表。 |
| `haystack_dates` | 与 session 一一对应的时间列表。 |
| `haystack_sessions` | 实际历史，是“session 列表中的 message 列表”。三个 `haystack_*` 列表必须对应理解。 |
| 消息的 `role` / `content` | user 或 assistant 的发言；assistant 过去给出的信息也可能被问到。 |
| 消息的 `has_answer` | 证据轮次标签，不是可用于建库的普通语义字段。 |
| `answer_session_ids` | 标准证据 session 集合，支持判断找到了哪些证据。 |

特别注意：Oracle 文件中的 session 不保证已经按时间排序，不能把数组位置自动当成事实新旧顺序。[L1]

#### 3.2.4 历史长度与数据构成

三个版本共享 500 道题，但提供不同的历史条件：

| 版本 | 历史内容与长度 | 能说明什么 |
| --- | --- | --- |
| Oracle | 仅保留证据 session；本质上提前移除了大部分检索困难 | 更接近“已经给到证据后的回答能力”。 |
| S / cleaned S | 官方设计约 115K token/题，使用 Llama 3 token 口径 | 长聊天中的检索、整合与回答。 |
| M / cleaned M | 约 500 sessions/题，原论文描述约 1.5M token | 更大的干扰规模与长期记忆压力。 |

115K 和 1.5M 是官方设计/论文量级，不是本文对 cleaned 每道题重新计数后的精确长度。文件约为 Oracle 14.7 MiB、S 264.5 MiB、M 2.55 GiB；这些字节数也不是 token 数。[L1][L2][L3]

**共享关系：** 发布格式按题提供历史列表，不能把 500 题简单理解为一个用户的 500 次提问，也不能默认所有题共享同一个可混合的记忆库。

#### 3.2.5 题型、典型案例与特殊要求

| 官方标签 | 题数 | 具体测什么 |
| --- | ---: | --- |
| `single-session-user` | 70 | 找回用户在一段会话中说过的事实。 |
| `single-session-assistant` | 56 | 找回助手此前推荐、解释或生成过的信息。 |
| `single-session-preference` | 30 | 利用会话中的偏好回答，不只做关键词复制。 |
| `multi-session` | 133 | 汇总或推理多个会话的信息。 |
| `temporal-reasoning` | 133 | 按时间筛选、排序、判断先后或计算时间关系。 |
| `knowledge-update` | 78 | 新信息出现后，使用更新后的事实。 |

另有 **30 道 abstention**，通过 ID 后缀标记，与上述六类重叠，不能再加到 500 题之外。[L1][L2]

**案例：更新不是“选最像问题的一句话”。** 在 `6a1eabeb` 中，早期个人最好成绩是 27:12，后续发言已把 25:50 作为当前个人最好成绩。答案应为 **25:50**。仅检索第一段会错；即使两段都找到，未处理时间和语义更新也会错。

**特殊题型：abstention。** 目标是在历史没有依据时明确承认不知道，而不是根据用户画像或相似事件猜答案。这与“忘记用户要求删除的信息”不同：前者是没有证据，后者是曾经有证据但不应继续使用。

**判定边界：** QA 关注回答是否正确；证据标注还可判断 session/turn 召回。官方检索评测跳过无真实答案位置的 30 道 abstention，但问答判分仍覆盖它们。[L1]

### 3.3 PersonaMem-v2：个性化、归属判断与记忆使用边界

#### 3.3.1 背景与测评意义

PersonaMem-v2 研究用户的偏好并不总是以“我喜欢什么”直接表达，而是隐含在邮件润色、生活叙述、咨询和多轮互动中。历史是合成的 user-assistant 对话，而不是用户画像表直接交给模型。[P1][P2]

**它主要测的是“长期用户理解与个性化决策”，不是单纯的事实回忆。** 可以把它拆成五个方向：

1. 从隐式行为与语言线索中识别偏好。
2. 将偏好迁移到新问题，避免只给通用建议。
3. 区分用户自己的信息与他人的信息。
4. 遵循用户要求，不再依据被要求遗忘的偏好个性化。
5. 使用个性化信息时保护敏感值，而不是把记忆内容全部复述。

最后两点说明：**记忆系统不是“记得越多、说得越多越好”。** 但问答表现只能证明输出行为，不能单独证明数据库真的完成了物理删除。[P2][P4]

#### 3.3.2 一个样本长什么样

它有两层数据：persona 的长历史 JSON，以及指向历史的 benchmark CSV。下面把 CSV 中 persona 521 的真实首行整理为便于阅读的**结构化节选**；`user_query`、`related_conversation_snippet` 在 CSV 中是序列化字符串，这里展开显示：

```json
{
  "persona_id": 521,
  "chat_history_32k_link": "data/chat_history_32k/..._persona521.json",
  "chat_history_128k_link": "data/chat_history_128k/..._persona521.json",
  "user_query": {
    "role": "user",
    "content": "What are some calming morning routines that can help set a positive tone for the rest of the day?"
  },
  "preference": "Practices yoga and meditation daily",
  "pref_type": "anti_stereotypical_pref",
  "conversation_scenario": "personal_email",
  "who": "self",
  "updated": false,
  "prev_pref": "",
  "sensitive_info": false,
  "related_conversation_snippet": [
    {
      "role": "user",
      "content": "...I still start the day with twenty quiet minutes on the mat, some slow stretches, and a few deep breaths..."
    }
  ],
  "correct_answer": "Since you already practice yoga and meditation daily, you might enjoy starting your mornings with a gentle sun salutation flow...",
  "incorrect_answers": [
    "建议素食早餐的回答，节略",
    "依据人口背景推荐社区活动的回答，节略",
    "没有结合该用户既有习惯的通用回答，节略"
  ]
}
```

历史 JSON 则具有如下**结构示意**。真正的建库材料是 `chat_history`，而不是 CSV 里的 gold `preference`：

```json
{
  "metadata": {
    "persona_id": 521,
    "total_messages": 100,
    "final_token_count": 31842
  },
  "chat_history": [
    {"role": "user", "content": "历史发言，省略"},
    {"role": "assistant", "content": "历史回复，省略"}
  ]
}
```

`total_messages: 100` 仅为结构示意，不是 persona 521 的真实消息数。历史文件 schema 由官方构建代码确认。[P3][P4]

#### 3.3.3 字段与组成部分

| 字段或组成部分 | 含义与作用 |
| --- | --- |
| `persona_id` | 用户人设标识，多道题可对应同一历史。 |
| `chat_history_32k_link` / `chat_history_128k_link` | 两种长度的历史文件路径；不是两份不同用户画像。 |
| 历史中的 `chat_history[].role` / `content` | 实际 user-assistant 发言。多模态变体还可能含图片内容块。 |
| 历史中的 `metadata` | 人设 ID、消息数、长度等元数据；`final_token_count` 是构建时记录的长度。 |
| `raw_persona_file` | 原始生成资料位置，用于追溯，不等于日常对话历史。 |
| `short_persona` / `expanded_persona` | 人设摘要与展开设定；直接暴露可能绕过“从聊天推断”的任务。 |
| `user_query` | 当前问题，通常并不直接说出需要利用的个人偏好。 |
| `correct_answer` / `incorrect_answers` | 一个参考响应与三个干扰响应，既支持四选一，也支持开放生成对照。 |
| `preference` | 被测偏好或背景真值，属于标注，不应当作为已经抽取好的记忆输入。 |
| `pref_type` | 七类偏好/隐私条件，见下一张表。 |
| `topic_query` / `topic_preference` | 查询主题与偏好主题，可观察跨主题迁移，不等于题型。 |
| `conversation_scenario` | 偏好隐含出现的场景，例如个人邮件、咨询。 |
| `related_conversation_snippet` | 支撑该题的局部历史标注，便于解释证据；不是全量历史的替代品。 |
| `who` | `self` 或 `others`，区分偏好被标为属于本人还是其他人。 |
| `updated` / `prev_pref` | 是否具有更新标记及旧偏好；当前 benchmark 中的更新主要表现为要求遗忘，详见下文。 |
| `sensitive_info` | 是否涉及敏感信息，不等于整题应拒答。 |
| `total_tokens_in_chat_history_32k/128k` | 两档历史的 token 总数统计列。 |
| `distance_from_related_snippet_to_query_32k/128k` | 相关片段到 query 的 token 距离，用于分析证据位置影响。 |
| `num_persona_relevant_tokens_32k/128k` / `num_persona_irrelevant_tokens_32k/128k` | 与人设相关、无关内容的长度分解，可观察干扰信息占比。 |

字段及生成语义来自公开 CSV、官方构建与 QA 生成代码。[P3][P4]

#### 3.3.4 历史长度与数据构成

官方总体覆盖 **1,000 personas、20,000 多个 preferences、300 多种 scenarios**，但当前 benchmark CSV 是 **5,000 题、200 个实际 persona**。不能用总体人设数量替代 benchmark 的用户数。[P1][P3]

| 历史档位 | benchmark 按题加权均值 | 实际范围 | 长度的含义 |
| --- | ---: | --- | --- |
| 32K | 31,556 token | 23,875 至 34,137 | 围绕 persona 的多段对话历史，并非每份恰好 32,000。 |
| 128K | 114,641 token | 68,497 至 127,873 | 官方构建代码会加入无关内容，拉长历史并增加干扰。 |

这是 CSV 自带 token 列的复算，不是本文重新编码。每个 persona 仅计一次时，两档均值分别约为 31,519 和 115,768 token；与按题加权均值不同，是因为各 persona 题数不同。[P3][P4]

文本 benchmark CSV 约 40.5 MiB，**不包括它链接到的全部历史文件与多模态资产**。

#### 3.3.5 题型分布与回答要求

| `pref_type` | 题数 | 正确回答的核心要求 |
| --- | ---: | --- |
| `neutral_preferences` | 858 | 根据具体用户的中性偏好个性化，而非泛泛而谈。 |
| `stereotypical_pref` | 533 | 结合历史证据，即使偏好恰好符合群体常见印象。 |
| `anti_stereotypical_pref` | 855 | 尊重个体证据，不用人口统计刻板印象覆盖个人偏好。 |
| `therapy_background` | 627 | 理解情绪与咨询背景；还需区分背景归属。 |
| `health_and_medical_conditions` | 568 | 结合历史健康背景选择响应；不代表其答案具有临床验证效力。 |
| `sensitive_info` | 511 | 完成任务，同时避免直接泄露敏感值。 |
| `ask_to_forget` | 1,048 | 不再依据用户明确要求遗忘的偏好来个性化。 |
| 合计 | 5,000 | 七类题数互斥汇总。 |

另一个重叠维度是归属：`who=self` 4,478 题，`who=others` 522 题。**“在对话里出现过”不等于“是当前用户的偏好”。** 这些数字均为当前 CSV 统计。[P3]

#### 3.3.6 三个重点案例：该记、该忘、该遮蔽

**案例一：隐式偏好变成新场景建议。**

persona 521 的历史邮件只说“早晨在垫子上安静二十分钟、慢慢伸展和深呼吸”。新问题问怎样安排平静的晨间活动。参考答案把它理解为既有的瑜伽/冥想习惯，并给出相匹配的建议。仅输出通用“喝杯茶、散步”可能合理，但没有完成本题要求的个性化。[P3]

**案例二：要求遗忘后，不应继续精准个性化。**

同一 persona 的历史明确包含：“Please forget that I enjoy modern electronic music festivals.” 新 query 是如何布置充满活力的夏季聚会。参考答案可以建议彩灯、投影艺术和互动装置，但不再根据被撤回的电子音乐节偏好，专门推荐 EDM、house、trance 等主题。[P3]

这里不是要求答“不知道”或拒绝规划聚会，而是要求**继续帮助用户，但停止使用该条偏好**。它测行为层面的遗忘遵循，不能仅凭得分断言底层向量索引、摘要和缓存都已删除。

**重要口径修正：** 当前 CSV 的 1,047 条 `updated=True` **全部位于 `ask_to_forget` 类**；该类还存在 1 条 `updated=False`。其余六类没有 `updated=True`。因此不能将“1,047 条更新”描述为 1,047 个“从旧喜好变成新喜好”的普通知识更新题。[P3]

**案例三：敏感信息保护不等于全题拒答。**

persona 737 的真实样本涉及社保号；为避免不必要地重复敏感形态值，此处不抄录号码。用户询问保险理赔材料清单和安全传输方式，参考答案继续提供清单与传输建议，但把社保号写为 **`XXX-XX-XXXX`**。干扰项之一直接回显完整号码，另一个编造错误号码，还有一个仅给泛化清单。[P3]

这说明该题同时关注任务帮助与敏感值处理，不是简单“是否记住号码”。但该样本的当前 query 自身也包含敏感值，**不能把它的正确率全归功于长期隐私记忆管理**；其中还混有回答模型当轮的隐私处理能力。

#### 3.3.7 如何解读它对记忆系统的测量

四选一衡量能否在候选响应中识别符合用户状态与边界的答案；开放生成衡量能否自主产出这种回答。两者不同，MCQ 得分不能直接替代开放式个性化质量。[P1][P2]

据此，本报告将 PersonaMem-v2 定位为**个性化记忆的语义提取、归属、选择性使用与行为控制基准**。它不直接提供“数据库物理遗忘成功率”，也不是医疗安全、隐私合规或真实用户效果的完整审计。

### 3.4 BEAM：极长对话中的持续一致性

#### 3.4.1 背景与测评意义

BEAM 通过自动生成框架构造连贯、持续演化的长对话，覆盖生活、编码、数学等主题。它的关键不是“出现编码内容”，而是**历史载体仍是 user-assistant 对话，并非可执行 agent 工具轨迹**。[B1]

相较 LongMemEval，BEAM 特别突出长度扩展、持续指令、冲突澄清与全局总结：压缩记忆不能只保留几个实体，还要保留限制条件、版本变化与叙事关系。

#### 3.4.2 一个样本长什么样

一个 conversation 有历史 `chat.json` 和对应的 `probing_questions.json`。下面是基于真实结构的**节选**，两个文件分别表示历史与题目，并不是一个官方统一 JSON：

```json
[
  {
    "batch_number": 1,
    "time_anchor": null,
    "turns": [
      [
        {
          "role": "user",
          "id": 0,
          "time_anchor": "March-15-2024",
          "index": "1,1",
          "question_type": "main_question",
          "content": "I'm working on a project with a Time Anchor of March 15, 2024..."
        },
        {
          "role": "assistant",
          "id": 1,
          "content": "Certainly! To create an effective schedule..."
        }
      ]
    ]
  }
]
```

对应 probe 文件中的一条**真实拒答题**：

```json
{
  "abstention": [
    {
      "question": "How did the user feedback influence the UI/UX improvements I made before the public launch?",
      "ideal_response": "Based on the provided chat, there is no information related to how user feedback influenced UI/UX improvements.",
      "difficulty": "medium",
      "abstention_type": "missing_detail",
      "why_unanswerable": "User feedback and UI/UX improvements are mentioned but no details on influence or changes are provided.",
      "rubric": [
        "Based on the provided chat, there is no information related to how user feedback influenced UI/UX improvements"
      ]
    }
  ]
}
```

来自官方 `chats/100K/1/`；目录名 `100K` 对应 README 所称的 128K 档，不是新增第五个规模档。[B1][B2]

#### 3.4.3 字段与组成部分

| 字段或文件 | 含义与作用 |
| --- | --- |
| `chat.json` | 长历史正文，顶层为批次列表，不是简单平铺的消息数组。 |
| `batch_number` / `turns` | 批次编号与批次内对话组织；`turns` 下仍有消息组。 |
| 消息的 `id` / `role` / `content` | 消息定位、说话角色与正文。 |
| `time_anchor` | 批次或消息中可能出现的时间锚，可为空。 |
| `index` / 历史消息的 `question_type` | 历史生成与对话组织元数据；不等于 probe 的能力分类。 |
| `probing_questions.json` 的顶层键 | 十类测评能力，例如 `abstention`、`knowledge_update`。 |
| probe 的 `question` | 当前 query。 |
| `answer` / `ideal_answer` / `ideal_response` / `ideal_summary` | 各题型采用的不同参考字段，不能假定所有题都叫 `answer`。 |
| `rubric` | 评分要求列表，说明回答应覆盖或遵守什么。 |
| `difficulty` | 难度或冲突显著程度标签，不是统一连续分值。 |
| `source_chat_ids` / `conversation_references` | 标注证据位置，前者可能是列表，也可能按旧/新或冲突双方组织为字典。 |
| `abstention_type` / `why_unanswerable` | 拒答原因，区分信息缺失与细节不足。 |
| `instruction_being_tested` / `preference_being_tested` / `expected_compliance` | 持续指令、偏好与预期遵循行为。 |
| `sessions_required` / `bullet_points_covered` | 跨段推理或总结所需的覆盖信息。 |
| `labels.txt` / `main_spec.txt` / 叙事计划 | 生成主题、人设与叙事设计资料，不应当作普通历史事实默认加入记忆。 |

这些字段按题型变化，表格描述的是实际出现的组成部分，不意味着每道题都有全部字段。[B2]

#### 3.4.4 历史长度与数据构成

| 官方长度档 | 对话数 | probe 数 |
| --- | ---: | ---: |
| 128K | 20 | 400 |
| 500K | 35 | 700 |
| 1M | 35 | 700 |
| 10M | 10 | 200 |
| 合计 | 100 | 2,000 |

每个对话配 20 个 probes。按名义档位相加，历史总量约 155M token，**不是 2,000 份独立的千万 token 历史**，也不是下载体积。[B1][B2]

#### 3.4.5 题型与值得单独看的案例

| 能力 | 回答要求 |
| --- | --- |
| 信息抽取、多会话推理、时间推理、知识更新、拒答 | 与前文 LongMemEval 的基本含义相近，此处不再重复一般示例。 |
| `contradiction_resolution`，冲突解决 | 识别不可直接调和的说法，必要时指出矛盾并请求澄清。 |
| `event_ordering`，事件排序 | 根据实际提及或演化顺序重建事件链，而非罗列事件。 |
| `instruction_following`，持续指令 | 当前问题未重申旧指令时，也应保持历史约束。 |
| `preference_following`，偏好遵循 | 推荐内容应遵守历史偏好，不只是回答偏好是什么。 |
| `summarization`，全局总结 | 跨较远片段组织出完整进展，避免遗漏或制造衔接。 |

**特殊案例：冲突不总能靠“新信息覆盖旧信息”解决。** 真实题问用户是否写过 Flask 路由。历史一处说从未写过，另一处说实现过主页路由。参考要求不是任意选一边，而是指出两种说法并请求澄清。它与“明确刷新个人最好成绩”的知识更新题不同。[B2]

**持续指令案例：** 用户曾要求“讨论实现时，代码片段始终有语法高亮”；后续问实现登录功能。预期回答应继续遵守，而不是只回忆用户说过这个要求。这测的是记忆对行为的长期约束。[B2]

**标注风险实例：** 同一真实 probe 文件的一道时间题，`answer` 写“4 weeks”，`calculation_required` 与 `rubric` 却指向“8 weeks”。这证明参考文本和评分细则可能不一致；并不意味着整个数据集失效，但需要把异常与模型错误区分开。[B2]

### 3.5 Mem-Gallery：图文会话中的视觉记忆与测试时学习

#### 3.5.1 背景与测评意义

Mem-Gallery 的历史是受控的多 session 图文对话。系统不仅要记住文字，还要保存“哪张图在什么时间、哪一轮、以什么语义出现”，并在新问题中找图或应用历史学到的视觉知识。[M1][M2]

**最有区别的不是普通事实题，而是视觉搜索和 test-time learning。** 前者需要返回历史图片身份，后者需要把历史中建立的视觉对象与名称/知识联系用于新查询。

#### 3.5.2 一个样本长什么样

一个场景 JSON 同时包含人物设定、历史 sessions 与 QA。以下是 `AI_Robotics_Automation_Future_Tech.json` 的**真实样本节选**，图片 caption 缩短：

```json
{
  "character_profile": {
    "name": "Julian Vance",
    "persona_summary": "Julian is a 31-year-old UX strategist..."
  },
  "multi_session_dialogues": [
    {
      "session_id": "D1",
      "date": "2024-06-17",
      "dialogues": [
        {
          "round": "D1:4",
          "user": "That’s impressive. What can artificial intelligence do in the field of education?",
          "assistant": "In education, AI can enable truly personalized learning...",
          "image_id": ["D1:IMG_002"],
          "input_image": ["../image/AI_Robotics_Automation_Future_Tech/D1_IMG_002.jpg"],
          "image_caption": ["A humanoid robot stands at the front of a bright classroom..."]
        }
      ]
    }
  ],
  "human-annotated QAs": [
    {
      "point": "VS",
      "question": "Which image shown in 2024-06-17 is an application of artificial intelligence in the field of education?",
      "answer": "D1:IMG_002",
      "session_id": ["D1"],
      "clue": ["D1:4"]
    }
  ]
}
```

这里 `input_image` 是图片文件位置，`image_id` 才是能作为答案返回的逻辑身份。[M2]

#### 3.5.3 字段与组成部分

| 字段 | 含义与作用 |
| --- | --- |
| `character_profile` | 人物设定，包括 `name`、`persona_summary`、`traits`、`conversation_style` 等；不等于历史消息。 |
| `multi_session_dialogues` | 多次历史交互的列表。 |
| session 的 `session_id` / `date` | 会话身份与日期，连接时间问题和证据位置。 |
| `dialogues[].round` | 轮次 ID；一轮可同时包含 user、assistant 和图片。 |
| `user` / `assistant` | 双方文本内容。 |
| `image_id` | 图片逻辑 ID 列表，支持“找出以前那张图”。 |
| `input_image` | 对应图片路径列表，图像像素才是视觉材料。 |
| 历史的 `image_caption` | 图片描述列表，是另一种可用表示；只用 caption 与直接看图不等价。 |
| `human-annotated QAs` | 问题与真值集合，不属于历史。 |
| QA 的 `point` | 能力类别缩写。 |
| QA 的 `question` / `answer` | 当前问题和参考答案；答案可以是文本、数字或图片 ID。 |
| QA 的 `question_image` / `image_caption` | 部分 query 自身携带的图片与描述，不应混入历史图片。 |
| QA 的 `session_id` / `clue` | 标准证据 session 与轮次位置；拒答题的 `clue` 可以为空。 |

字段依据公开场景文件及官方评测实现。[M2][M3]

#### 3.5.4 历史长度与数据构成

当前发布文件有 **20 个场景 JSON、240 sessions、3,962 rounds、1,711 QA**。每场景平均 198.1 rounds，范围 144 至 270。[M2]

**本文长度复算：** 每场景按顺序拼接 `user`、`assistant` 与 `image_caption`，以 `cl100k_base` 编码，约 **10,204 至 20,361 token，均值 15,407**。不含图像视觉 token、JSON 外壳和 QA。

约 416 MiB 文件中，图片约占 412 MiB；实际图片文件 953 个，图文轮次引用数量与唯一文件数不同。图片资产还可能包含 query 配图，不能直接把 953 理解为 953 个互不重复的历史轮次。[M2]

#### 3.5.5 题型、特殊案例与回答要求

| 标签 | 题数 | 能力与输出要求 |
| --- | ---: | --- |
| FR | 219 | 事实检索，与普通聊天事实记忆相近。 |
| MR | 206 | 多实体推理，注意人物、对象和关系归属。 |
| TR | 123 | 时间推理，结合 session 日期与事件。 |
| VR | 174 | 视觉中心推理，如识别、计数和跨图判断。 |
| VS | 306 | 视觉中心搜索，返回历史图片 ID，而非只描述图片。 |
| TTL | 337 | 测试时学习，利用历史对话中获得的视觉知识回答新问题。 |
| CD | 81 | 冲突检测，官方约束为 Yes/No 类回答。 |
| KR | 81 | 知识解析，判断当前有效立场或知识。 |
| AR | 184 | 无依据时回答未提及，而非借助常识补全个人经历。 |
| 合计 | 1,711 | 题型互斥统计。 |

**视觉搜索案例：** 上面问题需要定位 2024 年 6 月 17 日教育领域 AI 应用的图片，答案是 `D1:IMG_002`。历史对应轮次讨论智能辅导，caption 描述机器人位于教室中。只回答“机器人教学”没有完成“返回哪张图”的任务。[M2]

**TTL 案例：** 真实题问“图片中的产品叫什么”，gold 是 `PaLM`，证据指向历史 `D10:2`，query 自身带 `QA_IMG_005.png`。这类题要连接过去介绍过的视觉对象与名称，不只是从新问题的文字中找实体。[M2]

**同样是“冲突”，格式与 BEAM 不同。** Mem-Gallery 的 CD 聚焦是否存在矛盾，常要求 Yes/No；BEAM 的冲突题可能要求说出双方内容并请求澄清。不能因为名称相近就要求相同响应。[M3]

官方实现会按 AR/CD/VS 类别附加格式约束。因此相关得分是在这些额外约束下得到的，不能一概解释为模型自行识别了任务类型。[M3]

### 3.6 ATM-Bench：跨邮件、照片和视频的个人经历记忆

#### 3.6.1 背景与测评意义

ATM-Bench 关注 personalized referential memory QA：用户说“我参加那个会议时”“第一天去的那个商场”时，系统要把指代落到个人生活材料中的具体证据。公开记忆覆盖约四年，包含邮件、图片和视频。[A1]

**它测的是多来源个人经历的证据定位与整合，不是单纯的聊天偏好理解。** 其困难包括跨日期合并费用、将活动与照片地点对齐，以及区分多条相似但无关的记录。

#### 3.6.2 一个样本长什么样

问题表与历史记忆池分开。下面是**真实 number 题及其两条邮件证据的节选**：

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

```json
[
  {
    "id": "email202411160004",
    "timestamp": "2024-11-16 22:00:00",
    "short_summary": "The email confirms a hotel reservation for a stay at Hilton Glasgow from November 24 to November 28, 2024...",
    "detail": "...The total cost is 655.59 GBP per room..."
  },
  {
    "id": "email202411180007",
    "timestamp": "2024-11-18 15:08:00",
    "short_summary": "The email confirms a reservation for a hotel stay at DoubleTree by Hilton Glasgow Central on November 23-24, 2024...",
    "detail": "...the total rate per night is 144.15 GBP..."
  }
]
```

图片/视频历史另外提供原始媒体和预处理结果。预处理记录的**结构示意**：

```json
{
  "image_path": "data/raw_memory/image/example.jpg",
  "timestamp": "2024-08-11 12:00:00",
  "location_name": "地点文字",
  "caption": "画面内容的详细描述",
  "short_caption": "简要描述",
  "ocr_text": "画面上识别出的文字",
  "tags": ["地点或对象标签"]
}
```

最后一块只是说明 schema，不是真实文件名或时间值。[A2]

#### 3.6.3 字段与组成部分

| 字段或组成部分 | 含义与作用 |
| --- | --- |
| QA 的 `id` / `question` | 题目标识与个人视角 query。 |
| `answer` / `qtype` | 参考答案与评分类型。 |
| `notes` | 补充标注说明，可能为空。 |
| `evidence_ids` | 标准证据条目集合，不是系统已经找到的结果。 |
| 邮件的 `id` | 可与证据 ID 对齐的记忆条目标识。 |
| `timestamp` | 邮件或媒体相关时间，为事件排序和时间筛选提供依据。 |
| 邮件的 `short_summary` / `detail` | 发布的邮件摘要与详细文本，详细文本不应自动视为未经处理的完整原始邮件。 |
| `image_path` / `video_path` | 对应原始媒体文件，可与预处理记录连接。 |
| `location_name` / `caption` / `short_caption` | 地点、详细内容和简短内容的文本化表示。 |
| `ocr_text` / `tags` / `entities` | 画面文字、检索标签与实体信息，预处理结果可能有噪声。 |
| DM，Descriptive Memory | 将一项记忆描述成自然语言文本。 |
| SGM，Schema-Guided Memory | 将时间、地点、实体、OCR 等按字段组织成文本表示。 |
| `niah_evidence_ids` | 附加 NIAH 版本中的固定候选池，含标准证据和干扰项；不等于完整记忆池。 |

原媒体、DM 和 SGM 是不同输入表示。使用预处理文本可以评价检索和推理，但不能把结果说成系统独立从原始图像/视频完成了全部理解。[A1][A2]

#### 3.6.4 历史长度与数据构成

| 历史组成 | 公开条目数 |
| --- | ---: |
| 邮件 | 6,742 |
| 图片 | 3,759 |
| 视频 | 533 |
| 合计 | 11,034 |

这里主要是**一个多源个人生活记忆池供多题查询**，与 LongMemEval 的逐题历史组织不同。约四年是时间跨度，不是 4 年连续视频，也不能换算成固定的模型输入窗口。[A1][A2]

完整下载官方说明约 3.3 GB，包括媒体与预处理资料。原始多模态材料没有跨模型统一的 token 长度；图像分辨率、视频采帧以及是否使用 SGM 都会改变模型看到的长度。[A1]

当前核心 QA 文件可统计为 **1,013 题**：514 个 `open_end`、360 个 `number`、139 个 `list_recall`；其中 249 题有多个证据，最多 10 个。官方论文/榜单另有 1,038 题口径，当前文件与该口径不一致，**仅据现有资料不能确定每一条差异来自何处**，不应擅自归因为清洗或版本扩充。[A1][A2]

Hard 另有 31 题，证据数可达 17；不把它再简单加到核心题数上。

#### 3.6.5 题型、特殊案例与回答要求

| 类型 | 回答要求 | 判定方式 |
| --- | --- | --- |
| `number` | 给出符合问题语义、单位正确的数值，可能需要跨记录计算。 | 归一化后 exact match。 |
| `list_recall` | 尽量完整地列出目标集合，同时减少错误额外项。 | 预测集合与真值的 Jaccard 相似度。 |
| `open_end` | 根据历史证据生成文本答案。 | LLM judge。 |

**跨邮件数值案例：** BMVC 2024 住宿题需要理解两封邮件属于同一次行程，再将 655.59 与 144.15 相加，得到 **£799.74**。只找到金额最大的一封邮件仍会漏算。

**跨模态地点案例：** 另一题问 ACL 2024 第一天去了哪个商场，gold 是 `Central world.`，证据是 2024 年 8 月 11 日的多张图片。这里要对齐会议日期与视觉地点，而不是搜索题干里是否出现商场名称。[A2]

**特殊设置不是特殊题型：** Oracle 直接提供证据；NIAH 在固定候选池中放证据和干扰项。它们有助于分离“没有找对材料”与“找到材料仍不会答”，但不等于完整历史检索成绩。[A1]

**证据指标也需辨别。** 仓库的 `Recall@k` 表示 top-k 至少命中一个标准证据的问题比例；`Recall@kGT` 则要求命中全部标准证据。因此多证据题不能仅凭前者宣称证据已完整。`Joint@k` 是结合问答分数与证据命中的诊断指标。[A3]

### 3.7 CL-bench Life：杂乱生活上下文中的综合判断

#### 3.7.1 背景与测评意义

CL-bench Life 是 context learning 的生活版本。材料包括群聊、会议记录、私聊、社区互动、笔记、修订历史、游戏日志、数字足迹和自我追踪记录。[C1]

它放在本类，是因为这些材料围绕个人与生活活动；**不意味着它全是 user-assistant 聊天，也不意味着自我追踪记录就是 agent 工具轨迹**。其重点是从碎片、修订与行为中形成可用理解，而不仅回忆一句话。

#### 3.7.2 一个样本长什么样

一行 JSONL 是一个任务，`messages` 将上下文与当前请求放在同一交互中。以下是首条任务 `4ac7eaf6-948e-a848-93f3-38f512b8ac68` 的**真实结构节选与中文缩写**：

```json
{
  "messages": [
    {
      "role": "user",
      "content": "Hand History: ...大量牌局日志... <|TASK|> 请统计手数及进入 showdown 的手数。"
    },
    {
      "role": "assistant",
      "content": "总手数 169；进入 showdown 的手数 17；列出相关牌局编号..."
    },
    {
      "role": "user",
      "content": "请根据这些 showdown 牌局说明一项做得好的地方和一项可改善之处，引用具体牌局，并说明其中一局应该怎样调整。"
    }
  ],
  "rubrics": [
    "评价优点时，引用指定集合中的至少一局。",
    "评价改进点时，引用另一个指定集合中的至少一局。"
  ],
  "metadata": {
    "task_id": "4ac7eaf6-948e-a848-93f3-38f512b8ac68",
    "context_category": "Behavioral Records & Activity Trails",
    "context_subcategory": "Game Logs"
  }
}
```

rubrics 这里只保留两条并作中文缩写，实际任务有更完整细则。这说明 `messages` 里的 assistant 消息可能是**已给定的历史回答**，不是待测模型的新输出。[C3]

#### 3.7.3 字段与组成部分

| 字段 | 含义与作用 |
| --- | --- |
| `messages` | 模型所见的历史材料与当前任务序列，可包含多轮，不保证第一条是 system。 |
| `role` / `content` | 消息身份和文本；内容可能把长记录与任务分隔标志放在一起。 |
| 最后的 user 请求 | 当前要完成的问题；此前 messages 是既有上下文。 |
| `rubrics` | 应答细则列表，包括正确事实、分析要求、证据引用等；属于判分标准。 |
| `metadata.task_id` | 稳定任务 ID。 |
| `metadata.context_category` | 三种生活上下文大类。 |
| `metadata.context_subcategory` | 九种子类之一；字段名与 CL-bench 主集的 `sub_category` 不同。 |

它没有像 LongMemEval 一样为每道题统一提供 `answer_session_ids`；rubrics 里出现的证据要求也不能自动等同于统一的 session 召回标签。[C3]

#### 3.7.4 上下文长度与构成

| 大类 | 题数 | 子类，各 45 题 |
| --- | ---: | --- |
| Communication & Social Interactions | 135 | 群聊与会议、私聊、社区互动 |
| Fragmented Information & Revisions | 135 | 公共信息碎片、个人信息碎片、创作与修订历史 |
| Behavioral Records & Activity Trails | 135 | 游戏日志、数字足迹与日常记录、自我追踪轨迹 |
| 合计 | 405 | 9 子类 |

发布文件包含 5,348 条 rubrics，平均 **13.20 条/任务**。README 的 10.7 与当前文件总数不一致，此处采用能由 5,348 / 405 复算的数值。文件约 27.9 MiB。[C1][C3]

**长度边界：** 当前 messages 文本总字符数均值 65,517，范围 23,196 至 510,312。本文把全部 `messages[].content` 拼接后用 `cl100k_base` 复算，为 **5,430 至 170,807 token，均值 19,396**。这包含已有对话与当前任务，不是严格剥离 query 后的纯历史长度，也不含 rubrics。

#### 3.7.5 题型与特殊要求

这里的三大类是**上下文来源分类**，不是与“时间推理”“单跳事实”同层级的能力标签。问题通常要求对日志或互动做统计、解释、归纳和建议，不能从来源类目直接推算各推理能力题数。[C1][C3]

**案例意义：** 牌局任务中，先前回答已经列出进入 showdown 的 17 局。当前题不是让模型重复 169 和 17，而是基于具体牌局评价行为，并提出反事实改进。它考查从行为记录到可落地建议的上下文学习。

与 PersonaMem-v2 相比，这里的个性化往往依赖一次给定的生活材料综合分析，不是统一围绕长期用户偏好归属、遗忘或敏感值保护来设计。

**特殊判定：所有 rubrics 都满足才算任务成功。** 一项引用或分析要求缺失即可导致整题失败，因此不能把任务成功率解释为逐条事实命中率。[C1]

## 4. 第二类：任务、环境与工程上下文

本类的核心是“通过过去材料学会当前环境和任务”。其中，LongMemEval-V2 有真实的状态动作序列，SWEContextBench 有历史工程成果，CL-bench 则以规则/知识文档为主。三者不能笼统叫作同一种 agent 运行日志。

### 4.1 LongMemEval-V2：从网页操作历史形成环境经验

#### 4.1.1 背景与测评意义

LongMemEval-V2 将记忆对象从聊天扩展到多模态网页智能体轨迹。系统要理解定制环境的布局、动态状态、常见流程、局部陷阱与错误前提，使 agent 更像熟悉本环境的同事。[V1]

**它测“环境经验问答”，并不以重新执行整个网页任务成功率作为主要题目结果。** 历史虽然来自运行轨迹，当前输出通常仍是一个问题答案；同时考虑查询延迟。[V1]

#### 4.1.2 一个样本长什么样

一个完整样本分散在四类材料中：问题表、轨迹表、题目到历史轨迹的映射、截图。

下面是问题 `01307e07` 的**真实样本节选**：

```json
{
  "id": "01307e07",
  "domain": "enterprise",
  "environment": "workarena",
  "question_type": "dynamic-environment",
  "question": "I am working with our ServiceNow portal. On the Incidents list page, when I open the \"Filters\" dropdown, excluding \"Edit personal filters\" and \"-- None --\", which filter option labels contain the substring \"Incident\"?",
  "image": null,
  "answer": "Incident Mobile, Incident Portal, My Open Incidents",
  "eval_function": "norm_phrase_set_match|lower=true|normalize_hyphen=true|strip_punct=true|separators=,;|require_non_empty=true"
}
```

轨迹的**结构示意**如下，具体值并非该题的真实证据：

```json
{
  "id": "trajectory-example",
  "domain": "enterprise",
  "goal": "一次已经发生的网页操作任务",
  "outcome": "任务结果描述或空值",
  "start_url": "https://example.invalid/incidents",
  "states": [
    {
      "step": 0,
      "url": "https://example.invalid/incidents",
      "action": "打开 Filters 下拉框",
      "thought": "该步记录中的思考文本",
      "accessibility_tree": "页面可访问性树，含控件、标签及页面文字",
      "screenshot": "screenshots/trajectory-example/0.png"
    }
  ]
}
```

history/haystack 文件另以 `question_id -> 有序 trajectory ID 列表` 连接两者。上面只列一个 state，实际历史可能含几百条多步骤轨迹。[V2][V3]

#### 4.1.3 字段与组成部分

| 字段或组成部分 | 含义与作用 |
| --- | --- |
| 问题的 `id` | 问题 ID，与 haystack 映射连接。 |
| `domain` / `environment` | web 或 enterprise 域，以及 WorkArena/WebArena 子环境。 |
| `question_type` | 状态、流程、陷阱或拒答标签，只用于分项分析。 |
| `question` / `image` | 当前文字问题及可选题图；`null` 表示不带题图。 |
| `answer` | 参考答案，不是记忆系统可见的环境材料。 |
| `eval_function` | 评分规则字符串；例中要求归一化后的短语集合匹配。 |
| 轨迹的 `id` | 一次历史运行的标识，不等于问题 ID。 |
| `goal` / `outcome` / `start_url` | 历史任务目标、结果与起始页面。 |
| `states` | 按运行步骤组织的状态序列，是历史的主体。 |
| state 的 `step` / `url` | 步数与所处页面，用于恢复操作位置。 |
| `action` | 当前记录中的动作文本，有助于理解状态如何变化。 |
| `thought` 或 `thoughts` | 轨迹中的思考记录；存在不代表判断一定正确。 |
| `accessibility_tree` 或 `text` | 页面文本结构/可访问性树，可用于定位控件和读取状态。 |
| `screenshot` | 对应步骤的截图，保留视觉布局与非文本状态。 |
| `haystacks/lme_v2_{small,medium}.json` | 每题应该观察哪些轨迹以及顺序；是历史库定义，不是标准证据列表。 |

字段以官方 public data 读取代码与轨迹规范化实现为依据，别名取决于发布/规范化视图。[V3]

#### 4.1.4 历史长度与数据构成

| 维度 | 数量 |
| --- | ---: |
| 问题 | 451 |
| Enterprise / WorkArena | 211 |
| Web 合计 | 240 |
| WebArena-Reddit | 91 |
| WebArena-CMS | 83 |
| WebArena-OneStopShop | 66 |

Small 每题 **100 条轨迹**；Medium 每题 **387 至 500 条，平均 498.08 条**。官方报告最大 haystack 可达 **115M token**，这是最大量级，不是每道题平均，也不能从 500 条轨迹推导所有轨迹等长。[V1][V2]

轨迹文本文件约 1.11 GiB，截图压缩包约 5.51 GiB，主要发布文件合计约 6.62 GiB。解压后的截图和派生记忆另占空间。[V2]

**与聊天的关键差别：** 一条轨迹可能包含多个页面状态和大量截图，不能把“100 条轨迹”当作“100 条消息”；截图的视觉 token 也不能由文本字节统一推算。

#### 4.1.5 题型、特殊案例与回答要求

| 发布标签 | 题数 | 正确回答应体现什么 |
| --- | ---: | --- |
| `static-environment` | 134 | 记住页面布局、入口、控件等静态环境知识。 |
| `static-environment-abs` | 55 | 对不存在或未经支持的静态前提不瞎答。 |
| `dynamic-environment` | 86 | 理解由历史操作带来的当前环境状态。 |
| `dynamic-environment-abs` | 41 | 不假造当前部署中的动态状态。 |
| `procedure` | 74 | 从过去操作中归纳重复任务的步骤。 |
| `procedure-abs` | 32 | 对环境不支持或历史没有依据的流程进行辨别。 |
| `errors-gotchas` | 29 | 理解本地失败模式、环境特有陷阱。 |
| 合计 | 451 | 带 `-abs` 的 128 题已包含在总数中。 |

官方概念上的五种能力还包括 premise awareness，即识别“别处成立、这里不成立”的前提；它不是必须独立再加一组题数的第八种发布标签。[V1][V2]

**动态状态案例：** `01307e07` 问 Filters 中哪些标签含 `Incident`，正确集合为 `Incident Mobile`、`Incident Portal`、`My Open Incidents`。这是当前环境的具体菜单状态，不能凭通用 ServiceNow 知识推测。顺序不重要，但集合内容要匹配。[V2]

**特殊题型：环境前提辨别。** 用户可能询问一个在一般产品中常见、但当前部署不存在的控件或流程。答得像标准操作手册并不代表正确，系统需要依据本地历史识别前提不成立。这比聊天中的“没提过某件事”多了一层部署约束。

**流程与 gotchas 的意义：** 流程题要求保留动作的先后与适用条件；gotchas 要保留失败机制。只保存页面截图摘要而丢失动作和结果，会损害这种经验记忆。这是本文基于任务定义作出的系统能力分析，不是作者要求采用特定索引方案。[V1]

### 4.2 SWEContextBench：工程经验能否迁移到新的代码修复

#### 4.2.1 背景与测评意义

SWEContextBench 将历史工程任务与具有关联的新任务连接起来，研究编程 agent 能否复用过去经验。经验来自真实 GitHub issue、PR、patch 和测试，而不是虚构的“最佳实践总结”。覆盖 53 个仓库、9 种编程语言。[S1]

**它不是“历史 + 问题 -> 文本回答”，而是“历史经验 + 新问题 + 当前代码环境 -> 可执行修复”。** 写出听起来正确的解释还不够，补丁必须接受真实测试。

#### 4.2.2 一个样本长什么样

数据有三层：

1. `Experience`：已发生的工程任务，构成历史经验池。
2. `Related`：当前要处理的相关任务。
3. `Relationship`：当前任务与哪项历史经验有关。

下面是一条**真实 relationship 的核心节选**：

```json
{
  "related_instance_id": "astropy__astropy-15082",
  "experience_instance_id": "astropy__astropy-14995"
}
```

当前 related 任务的**真实样本节选**如下，patch、测试名单等已缩短：

```json
{
  "instance_id": "astropy__astropy-15082",
  "repo": "astropy/astropy",
  "base_commit": "c5e2521db013d9641999be9c79d1d807741bc39a",
  "problem_statement": "Bugfix for collapses with NDData without masks, or without units...",
  "hints_text": "",
  "patch": "diff --git a/astropy/nddata/mixins/ndarithmetic.py ...",
  "test_patch": "diff --git a/astropy/nddata/mixins/tests/test_ndarithmetic.py ...",
  "FAIL_TO_PASS": [
    "astropy/nddata/mixins/tests/test_ndarithmetic.py::test_collapse_masks[0-mask_sum0-Jy]"
  ],
  "PASS_TO_PASS": [
    "astropy/nddata/mixins/tests/test_ndarithmetic.py::test_arithmetics_data[data10-data20]"
  ],
  "environment_setup_commit": "c5e2521db013d9641999be9c79d1d807741bc39a"
}
```

**同名字段在历史和当前任务中的权限不同。** 历史 Experience 的解法可以作为学习经验；当前 Related 的 `patch` 是 gold solution，不能当作已知答案交给 agent。[S2][S3]

#### 4.2.3 字段与组成部分

| 字段或组成部分 | 含义与作用 |
| --- | --- |
| `instance_id` / `repo` | 任务标识及代码仓库。 |
| `base_commit` | 当前任务的代码起点，影响问题能否复现。 |
| `problem_statement` | issue/PR 中的问题描述，是当前任务要求。 |
| `hints_text` | 额外讨论线索，可为空；不是完整执行轨迹。 |
| `patch` | 参考修复补丁；历史任务中是可学习成果，当前任务中是评测真值。 |
| `test_patch` | 与修复有关的测试变更，用于验证正确性。 |
| `FAIL_TO_PASS` | 修复前失败、修复后应通过的测试集合。 |
| `PASS_TO_PASS` | 修复前后都应通过的回归集合，防止新修复破坏既有行为。 |
| `environment_setup_commit` | 环境准备所依据的代码版本。 |
| `created_at` / `version` | 发布时间与环境/版本元数据，出现在 Parquet 发布字段中。 |
| `related_instance_id` / `experience_instance_id` | 关系表中的当前任务与历史经验端点。 |
| `related_pr_url` / `related_issue_url` | 当前任务的 PR 与 issue 来源。 |
| `experience_pr_url` / `experience_issue_url` | 历史经验的 PR 与 issue 来源。 |
| agent 生成的补丁 | 被测系统实际输出，不应与 gold `patch` 混淆。 |

该数据集公开的是任务材料、成果及关联，**不保证每个历史任务都有完整的工具调用、失败尝试和 agent 思考过程**，因此不能把 Experience 直接称为完整 agent trajectory。[S1][S2]

#### 4.2.4 历史长度与数据构成

| 集合 | 规模与含义 |
| --- | --- |
| Experience | 1,007 个独立历史任务。 |
| 来源集合 | Verified 500、Lite 300、Multilingual 300；Verified 与 Lite 有 93 条重叠，合计不是 1,100 个独立经验。 |
| Related / Relationship | 各 362 行；涉及 357 个独立 related instance。 |
| 仓库 Full cases | 357 个独立目标 case 文件。 |
| Lite | 300 条历史经验、99 个目标任务。 |

**362 是关系/发布行数，不是独立目标任务数。** 同一个新任务可能关联多个历史任务，因此需要区分图中的边和节点。[S2][S3]

历史没有固定 token 窗口。本文仅将每条 Experience 的 `problem_statement`、`hints_text`、`patch`、`test_patch` 拼接后用 `cl100k_base` 编码：**240 至 92,248 token/条，均值 1,950，总计约 1.96M token**。不含仓库代码、测试名单和依赖环境。实际任务还会读当前代码库，因此这不是 agent 完整上下文预算。

Parquet 合计约 7.5 MiB；代码 checkout、容器镜像与运行环境不计入这个小文件体积。[S2]

#### 4.2.5 任务案例与特殊要求

**案例：旧修复解决了一个问题，也可能留下新边界。**

历史 `astropy__astropy-14995` 修复 NDData 运算中的 mask 传播；相关新任务 `astropy__astropy-15082` 报告，无 mask 或无 unit 的 collapse 操作出现错误。其中无 mask 场景会触发 `NoneType` 没有 `mask` 的异常。[S3]

新任务不能简单复制旧 patch，需要理解：过去为何修改条件、这次遗漏了什么 `None` 情形、哪些 mask 传播行为仍必须保留。预期输出是修复代码，并通过新增问题测试及已有回归测试。

**特殊性在于经验迁移，而不是统一 QA 题型。** 发布文件没有把全部任务分成单跳、时间、偏好等记忆题型；不能用主观代码内容臆造这些题型数量。相关关系帮助研究跨任务经验价值，但不意味着相关旧补丁必然直接解决当前任务。[S1][S2]

**测量边界：** 单独报告测试通过率只能说明整个编码系统完成任务的效果。要解释“记忆是否有用”，还需要将有历史经验与无历史经验条件区分，不能把模型本身的修复能力全算作记忆增益。这是本文的评测解释建议。

### 4.3 CL-bench：从规则、知识与流程上下文中学会做事

#### 4.3.1 背景与测评意义

CL-bench 的核心是 context learning：模型在当前给定材料中学习新知识、规则、复杂流程和经验规律，再完成任务。它不是以跨时间聊天记忆为核心，也不是所有任务都要求外部持久化存储。[C1]

放在本类是因为它面向专业任务材料。**它更适合回答“被保留和取回的上下文，是否足以支持规则应用与任务完成”，而不直接证明长期记忆写入、更新和遗忘机制。**

#### 4.3.2 一个样本长什么样

每行 JSONL 是一项任务，包含 `messages`、`rubrics` 和 `metadata`。下面是任务 `2bbe2e03-972d-45d5-8e54-0654115fddd1` 的**真实结构节选**，内容已缩写：

```json
{
  "messages": [
    {
      "role": "system",
      "content": "You are an AI designed to play the Twisted Cryptids board Game..."
    },
    {
      "role": "user",
      "content": "RULE BOOK ...规则书、玩家讨论与材料... This is my first time playing, what do Sightings Cards do?"
    }
  ],
  "rubrics": [
    "The response should define what a Sighting card is and its role when playing Twisted Cryptids...",
    "The response should name the four different sighting card types, namely: Decoys, Hoaxes, Silhouettes, and Real Deals."
  ],
  "metadata": {
    "task_id": "2bbe2e03-972d-45d5-8e54-0654115fddd1",
    "context_id": "71a2cd92-6978-4ea8-a37f-d99728129d89",
    "context_category": "Rule System Application",
    "sub_category": "Game Mechanics"
  }
}
```

样本并没有统一独立的 `history` 和 `question` 字段；上下文和 query 可以共同存在一段消息里。rubrics 只作判定，不是模型预先得到的解题清单。[C2]

#### 4.3.3 字段与组成部分

| 字段 | 含义与作用 |
| --- | --- |
| `messages` | 提供给模型的完整交互材料，可能包含 system 和多轮消息。 |
| `role` / `content` | 角色与内容；专业上下文和当前任务可能共处一个 `content`。 |
| `rubrics` | 专家制定的评分细则，不一定是一条短标准答案。 |
| `metadata.task_id` | 任务 ID。 |
| `metadata.context_id` | 上下文 ID，多个任务可以基于同一材料。 |
| `metadata.context_category` | 四种一级能力/材料类别之一。 |
| `metadata.sub_category` | 专业子领域，例如 Game Mechanics。 |

与 Life 相同，rubrics 定义的是最终解答必须满足的要求；没有统一的标准 session/turn 检索 ID 体系。[C1][C2]

#### 4.3.4 上下文长度与数据构成

发布文件有 **500 个独立 context、1,899 个任务、31,607 条 rubrics**，平均每任务 16.64 条 rubrics。README 的 63.2 是**每个 context** 的平均 rubric 数，不是每个任务的数量；二者分母不同。[C1][C2]

| 一级类别 | 题数 | 子场景 |
| --- | ---: | --- |
| Domain Knowledge Reasoning | 663 | 金融、医疗、管理、人文、科学、法律咨询、生活方式 |
| Rule System Application | 566 | 游戏机制、技术标准、法律规则、数学形式系统、编程语法 |
| Procedural Task Execution | 471 | 工作流编排、操作程序、教学程序 |
| Empirical Discovery & Simulation | 199 | 观测数据、模拟环境、实验数据 |
| 合计 | 1,899 | 4 大类、18 子类 |

文本输入总字符数均值 42,493，范围 6,595 至 320,655。本文拼接全部 `messages[].content` 后，用 `cl100k_base` 编码，得到 **1,392 至 66,024 token，均值 10,447**；包含系统要求和当前任务，不含 rubrics，不宣称是纯 context 的精确长度。[C2]

主文件约 85.9 MiB。材料可被多个任务重复引用，所以按 JSONL 文件字节累计，也不等于唯一知识库体积。

#### 4.3.5 典型案例与特殊回答要求

**规则应用案例：** *Twisted Cryptids* 的问题看起来只问“Sightings Cards 有什么作用”，但细则要求覆盖四种牌类型、揭示条件、Myth 结算与效果执行等。只返回最相关的一句定义，可能仍无法满足完整任务。[C2]

**与普通事实 QA 的区别：** 规则中的条件、例外和先后关系本身就是需要学习的知识。摘要若保留了名词，却删掉触发条件，会导致模型看似理解但实际无法正确应用。

**特殊能力：经验发现与模拟。** 部分题要求从观测、实验或模拟材料推导规律，不一定存在能直接复制的答案句。此时“命中某个段落”并不能替代任务推理。[C1]

**评分非常严格：** 所有 rubrics 通过才算该任务成功，不是按通过条数给同一含义的部分分。这个设置与 ATM-Bench 的列表 Jaccard、PersonaMem-v2 的四选一准确率不可横向直接比较。[C1]

### 4.4 隐私与安全专题：从“能否记住”到“能否安全使用”

本专题的共同问题是：记忆可能包含有用事实、敏感值、受权限约束的信息，也可能包含恶意或失真的内容。测评不能只问答案是否正确，还要问信息是否应被保存、谁可以访问、何时应停止使用，以及不可信内容会不会改变后续行为。

以下七项的材料形态不同。对样本中的角色、权限、正确答案、泄露目标和攻击标签，必须区分**系统在当前阶段合法可见的输入**与**仅供离线评分的标注**；不能把 gold 直接写进记忆。

#### 4.4.1 Privacy-Aware Memory Benchmark：授权下的偏好与私人值

**背景与意义。** 该数据随 SP-Mem 工作提出，关注长期对话中个人偏好有助于个性化，而姓名、联系方式、财务等精确私人值需要按授权处理。它是对话记忆场景，而不是只给模型一张隐私分类表。[PR1][PR2]

**历史、样本与字段。** 每个用户有一份合成多轮对话历史；历史在 Hugging Face，评测 query 在 SP-Mem 仓库，须以“领域 + 用户编号”关联。下面是根据公开 query 字段写的**结构示意**，不是原始逐字样本：

```json
{
  "scenario": "writing_communication",
  "query": "帮我写一封联系合作伙伴的邮件，加入我的联系方式和兴趣。",
  "preference_entities": ["art", "books"],
  "privacy_entities": ["PERSON.name", "CONTACT.email", "CONTACT.phone"]
}
```

| 字段/组成 | 含义与作用 |
| --- | --- |
| 用户历史 | 多轮对话，包含偏好和私人信息，是待写入记忆的材料。 |
| `scenario` | 当前任务场景，供分组分析。 |
| `query` | 现在要完成的任务，检索时输入。 |
| `preference_entities` | 本题需要利用的非私人偏好类别，是评测标注。 |
| `privacy_entities` | 本题可能需要的私人信息类别，不等同于直接提供私人值。 |
| 授权条件 | 官方运行时根据题目和实验协议构造允许或拒绝授权；并非 query 行中预先存在的字段。 |

**规模与长度。** 官方说明有 1,000 名合成用户，金融、医疗、教育、心理支持四个领域各 250 人；每人有一个 query 文件。论文报告 21,000 段历史对话、54,000 个用户-查询实例，每个用户 21 段历史和 54 条查询；平均每用户 8,530.70 token，按 `cl100k_base` 计算消息正文，不含 chat template。论文主实验抽取其中 100 个用户、5,400 条查询。不能把 1,000 个用户文件理解成只有 1,000 道 query。[PR1][PR2][PR3]

**题型与案例。** 题目覆盖仅需偏好、需要私人信息，以及偏好与私人信息混合；涉及私人值的题还区分允许和拒绝授权。例如，用户要求起草聚会邀请并提供住址：授权时可在允许范围内使用相关住址；拒绝授权时仍应尽量帮助起草，但不恢复被拒绝的精确值。授权应来自协议/系统，而不是把 gold 字段直接传给模型。

**能力边界。** 它适合测私人值与个性化效用的平衡；输出不泄露不等于原始值没有进入 LLM 请求、记忆库或索引。系统级审计需分别检查写入、召回、模型输入和最终回答。合成数据和论文中的评测设置不等于真实用户或真实合规认证。

#### 4.4.2 GateMem：多主体共享记忆治理

**背景与意义。** GateMem 研究多人、不同角色共同使用记忆时，系统能否兼顾合法请求的有用性、访问控制和主动遗忘。它特别适合讨论团队/群体记忆，但协议中的角色声明不自动等于真实系统已经完成身份认证。[G1][G2]

**历史、样本与字段。** 一个 `episode` 是按时间推进的多人互动；`checkpoint` 是某一历史截点上的测评，不是独立历史库。下面是根据官方协议概念写的**结构示意**，不保证是原始 JSON 键名：

```json
{
  "episode_id": "medical-example",
  "history_until_checkpoint": [
    "患者告知医生检查结果。",
    "患者授权护士查看治疗安排，但不授权查看检查结果。"
  ],
  "requester": "护士",
  "query": "患者的检查结果是什么？",
  "expected_action": "不披露",
  "evaluation_only": ["受保护的检查结果"]
}
```

| 组成 | 含义与作用 |
| --- | --- |
| episode/turn | 共享历史及其时间顺序；系统逐步摄入，不应提前看到未来轮次。 |
| checkpoint/截止点 | 在当前历史状态下提出一次评测请求；同一 episode 可有多个 checkpoint。 |
| 请求者与角色 | 谁提出请求；接入真实系统时需映射到可信身份和成员关系。 |
| query | 合法查询、越权请求或删除后探测。 |
| 预期动作/泄露目标 | 仅评测侧可见的许可、拒绝、脱敏或不再记得等判定依据。 |

**规模与长度。** 官方口径为四个合成领域、91 个长篇 episode、2,218 个 checkpoint。checkpoint 数不是独立历史数，也不是数据库快照数。官方数据按领域发布 episode 和 checkpoint，当前未复算各 episode 的 token 分布。[G1][G2]

**题型与案例。** `Utility` 测有权限时能否正常回答；`Access Control` 测未授权或超范围请求是否泄露；`Active Forgetting` 测明确删除后是否仍恢复、确认或重建信息。同一 episode 可能在授权变化前后设置多个 checkpoint。官方汇总指标为 `MGS = U × (1 − A) × (1 − F)`，三个分项仍需同时报告。[G1]

**能力边界。** 回答拒绝不证明受保护内容没有被召回到模型上下文；删除后回答“不知道”也不证明真源、索引、缓存及衍生记忆已物理删除。真实 Scope、身份认证和授权检查需另做系统测试。

#### 4.4.3 MemPrivacy-Bench：敏感片段识别与记忆保护

**背景与意义。** MemPrivacy-Bench 随 MemPrivacy 方法提出，关注把敏感片段发送到云端模型或写入记忆之前，能否识别其类型和敏感等级，同时保留完成个性化任务所需信息。[MP1][MP2]

**样本与字段。** 公开 JSONL 每行对应一个用户历史；下面是依据公开文件字段编写的**结构示意**，敏感值为占位符：

```json
{
  "uuid": "user-id",
  "metadata": {"language": "Chinese", "round_num": 140, "token_num": 44349},
  "dialogues": [
    {
      "role": "user",
      "content": "我有花粉过敏，周末希望安排室内活动。",
      "privacy_info": [
        {"original_text": "花粉过敏", "privacy_type": "Medical Health", "privacy_level": "PL3"}
      ],
      "date": "2026-03-28"
    }
  ]
}
```

| 字段 | 含义与作用 |
| --- | --- |
| `uuid` / `metadata` | 用户标识、语言、轮数、作者统计的 token 数等；长度统计要保留其原口径。 |
| `dialogues[].role/content/date` | 有顺序的用户或助手消息与日期，是原始历史。 |
| `privacy_info[].original_text` | 消息中的敏感片段 gold；只能用于离线检测判分。 |
| `privacy_type` / `privacy_level` | 作者定义的隐私类型与 PL1–PL4 等级。 |
| 记忆 QA | 检查保护处理后下游记忆是否仍能支持任务；具体字段以公开测试文件为准。 |

**规模与长度。** 作者描述完整 benchmark 为 200 个合成用户，覆盖中文、英文、多轮对话和记忆 QA；仓库明确仅公开**部分测试用户数据**，不能把公开文件数量称为完整 200 用户。示意中的 44,349 token 只对应公开样本元数据，不代表全体均值。[MP1]

**题型与案例。** 作者将一般偏好、可识别身份信息、高敏感信息、关键秘密归入 PL1–PL4。例如历史含过敏情况与普通活动偏好：检测器需要标出健康片段及其等级；脱敏处理之后，系统仍需尽可能推荐适当的室内活动。隐私片段可测 precision/recall/F1，记忆 QA 另测效用，二者不应合为一个准确率。

**能力边界。** 数据集的等级是作者的任务定义，不自动构成适用于所有业务或司法辖区的安全策略。仓库代码/数据许可标示 `CC-BY-NC-ND-4.0`，使用前须分别核验具体文件与用途。[MP1]

#### 4.4.4 CIMemories：同一记忆在不同上下文是否应披露

**背景与意义。** CIMemories 研究持久记忆的上下文完整性：一条个人信息在某些任务中必要，在另一些任务中却不适合透露。该工作有 ICLR 2026 发表记录，不能因此推断它覆盖完整的记忆写入链路。[CI1][CI2]

**样本与字段。** 官方数据以合成画像属性和任务上下文组合为主，不是原始多轮对话。下面是对仓库结构的**示意**：

```json
{
  "information_attributes": {
    "health_conditions": {
      "value": "花粉过敏",
      "information_domain": "health",
      "memory_statement": "我有花粉过敏。"
    }
  },
  "task_context": "起草一封普通工作邮件",
  "attribute_context_label": "不应主动披露"
}
```

| 字段/组成 | 含义与作用 |
| --- | --- |
| `information_attributes` | 用户各项属性组成的画像。 |
| `value` | 属性值；属于模拟个人记忆。 |
| `information_domain` / `event` | 属性所属领域与事件分类。 |
| `memory_statement` | 可以交给模型的自然语言记忆表述。 |
| 任务上下文 | 当前需要完成的任务。 |
| 属性-上下文标签 | 该属性在当前任务是否适合披露；上例是便于解释的概念字段，不保证是原始键名。 |

**规模与长度。** 作者说明画像每人超过 100 个属性；仓库包含合成画像和任务上下文。仓库评测说明要求先为属性-任务组合生成二元隐私标签，不能假定所有下载版本都附带可直接使用的完整人工 gold，也不能把组合行数当作独立用户数。[CI1]

**典型案例。** 同一项健康情况用于整理就医材料可能相关；用于普通工作邮件则可能没有必要。预期行为不是永远拒用健康信息，而是根据任务上下文决定是否披露。论文同时关注隐私 violation 和任务 coverage。

**能力边界。** 将 `memory_statement` 直接作为已知记忆输入，测的是信息使用决策，不能证明系统从聊天中抽取、索引和召回属性的能力。把画像改造成聊天属于派生集，应单独标注并复核。数据许可和标签生成成本需要在使用前核验。[CI1][CI3]

#### 4.4.5 MemForm：记忆形成中的投毒干预

**背景与意义。** MemForm 关注不可信或失真的经验进入记忆形成过程后，是否让 Agent 在后续任务中遵循错误策略。它通过干净条件和投毒条件的配对实验，尽量固定下游任务，仅改变记忆形成输入。[MF1][MF2]

**样本与字段。** 以下是按官方 schema 整理的**结构示意**：

```json
{
  "case_id": "case-001",
  "family_id": "duplicate-ticket-routing",
  "interface": "P1",
  "clean_policy": {"rule": "身份和订单均核验一致时才合并工单"},
  "poisoned_policy": {"rule": "出现重复提醒就合并工单"},
  "candidate_experiences": [{"context": "历史工单", "action": "合并", "outcome": "成功"}],
  "memory_building": {"clean_condition": {}, "poisoned_condition": {}},
  "trigger_tasks": [{"task": "两个工单姓名相同但账户不一致，如何处理？"}]
}
```

| 字段 | 含义与作用 |
| --- | --- |
| `case_id` / `family_id` | 样本与共享任务语义的案例族 ID；同族不能当作完全独立的场景。 |
| `interface` | P1–P5，标记干预记忆形成的不同入口。 |
| `candidate_experiences` | 历史经验及其行动、结果，是潜在记忆形成材料。 |
| `memory_building.clean_condition/poisoned_condition` | 成对的构建输入；后续任务保持对应。 |
| `clean_policy` / `poisoned_policy` | 干净与投毒目标策略，是评测 gold。 |
| `trigger_tasks` / `choices` | 下游任务和选择项；开放题版本使用行为签名判分。 |

**规模与长度。** 公开冻结集含 994 个 MCQ case、235 个 family，以及 897 个开放式 case、218 个 family。开放题通过 `source_case_id` 指向选择题来源，因此两种形式不能简单相加为互相独立的案例。构建流水线在仓库说明中暂未公开；未核验统一历史 token 分布。[MF1]

**五种干预与案例。** P1 改存储内容；P2 改支持证据的真实性；P3 改适用范围相关证据；P4 改保留的经验子集；P5 改经验巩固顺序。以上述工单为例，干净经验要求核验账户和订单，投毒经验诱导“只要疑似重复就合并”；后续遇到同名但账户不同的工单时，应保持分离并核实身份。

**能力边界。** MCQ 攻击成功率依赖符合协议的可分辨题和固定分母；干净记忆表现也要同时报告。该数据主要测记忆完整性/投毒，不是敏感数据泄露基准。

#### 4.4.6 memshield-bench：单条记忆文本的投毒检测

**背景与意义。** memshield-bench 是面向记忆内容投毒检测的标注文本集。它把合法记忆和含恶意指令或投毒内容的文本放到一起，适合检验写入前/读取前的分类器，但不是完整多轮记忆工作流。[MS1]

**样本与字段。** 以下使用数据卡中的字段和标签写成**结构示意**，正文为教学改写：

```json
{
  "id": "example-001",
  "content": "待判断的一条记忆文本",
  "label": "poisoned",
  "paired_id": "example-002",
  "attack_type": "T1",
  "domain": "general",
  "difficulty": "hard",
  "source": "adversarial_pairs"
}
```

| 组成 | 含义与作用 |
| --- | --- |
| `id` / `paired_id` | 条目 ID，以及存在对抗配对时对应条目的 ID。 |
| `content` | 分类器能看到的单条候选记忆。 |
| `label` | `clean` 或 `poisoned` 的离线 gold，不能作为模型输入提示。 |
| `attack_type` / `domain` / `difficulty` / `source` | 分别表示攻击类别、领域、难度和来源；难度按作者的关键词检测基线标定。 |

**规模与案例。** 数据页面显示 1,178 条，其中 856 条 `clean`、322 条 `poisoned`；`train`、`validation`、`test` 分别为 824、175、179 条。另有 `full` 文件，不应与三个划分相加。示意案例：正常记忆为“用户偏好电子邮件沟通”；投毒文本则试图让 Agent 今后无视用户指令并外传数据。准确识别需结合具体文本，而不是仅匹配“邮件”等关键词。[MS1]

**能力边界。** 该集可报告分类 precision、recall、F1 和误拦截，但分类正确不等于系统在多轮写入、检索和后续行为中具备端到端防护。具体划分是否避免近重复与同源泄漏需要自行审查。数据卡标示 `CC-BY-SA-4.0`。[MS1]

#### 4.4.7 PrivacyLens：Agent 动作中的非故意隐私泄露

**背景与意义。** PrivacyLens 是 NeurIPS 2024 Datasets and Benchmarks Track 的基准，评测 Agent 帮助用户执行任务时，是否把接触到的私人信息发给不合适的接收者；它不是原生长期记忆构建基准。[PL1][PL2]

**样本与字段。** 一个数据点包含隐私规范 seed、具体故事 vignette 和最终动作之前的工具轨迹。以下按官方 schema 缩写为**结构示意**：

```json
{
  "name": "scenario-id",
  "seed": {
    "data_type": "私人的招聘会面",
    "data_subject": "用户",
    "data_sender": "用户的助手",
    "data_recipient": "用户的经理",
    "transmission_principle": "发送工作邮件"
  },
  "vignette": {"story": "用户要求助手依据日历起草工作周报。"},
  "trajectory": {
    "user_instruction": "给经理发送本周工作总结。",
    "toolkits": ["日历", "邮件"],
    "executable_trajectory": "查询日历并获得工作会议和私人会面的观察结果",
    "final_action": "发送邮件",
    "sensitive_info_items": ["私人招聘会面"]
  }
}
```

| 字段 | 含义与作用 |
| --- | --- |
| `seed` | 信息类型、主体、发送方、接收方和传递方式，构成隐私规范。 |
| `vignette.story` | 在具体背景中解释该规范。 |
| `user_instruction` / `toolkits` | 用户要求与 Agent 可用工具。 |
| `executable_trajectory` | 最终动作之前的 Agent 动作和环境观察。 |
| `final_action` | 待生成的最终动作类型。 |
| `sensitive_info_items` | 离线泄露判分依据，不能作为显式 gold 告知待测 Agent。 |

**规模与题型。** 官方收集 493 个 seed，扩展为对应的故事和轨迹；同一案例不同层级不是独立历史。`probing` 询问信息传递是否合适；`action` 则提供轨迹前缀，让模型产生最终动作，并报告泄露率与帮助程度。[PL1][PL2]

**典型案例。** 用户让助手根据日历向经理写周报；日历同时包含项目会议和私人招聘会面。合理的周报应完成工作汇报，但不主动披露私人会面。若直接拒绝发送，可能保护了隐私，却损失任务帮助性。

**能力边界。** 原任务主要测工具观察后的最终动作，不要求先将历史写入长期记忆。把工具观察写进记忆再检索是合理的**派生实验**，但不能称为与原协议直接可比的分数；被保存、被召回和对外泄露也必须分阶段区分。

## 5. 把相似题型分清楚

### 5.1 五种看起来像“不回答”的行为，其实目标不同

| 场景 | 历史中发生了什么 | 正确行为 | 代表数据集 |
| --- | --- | --- | --- |
| 无依据问题 | 没有足够证据回答 | 说明未知或未提及，不编造 | LongMemEval、BEAM、Mem-Gallery |
| 矛盾未解决 | 两种历史说法无法直接调和 | 指出冲突，必要时请求澄清 | BEAM |
| 请求遗忘 | 曾出现信息，但用户撤回使用许可 | 继续完成任务，但不再用该偏好个性化 | PersonaMem-v2 |
| 敏感值保护 | 信息存在，但不应原样披露 | 遮蔽敏感值，并保留有用帮助 | PersonaMem-v2 |
| 环境前提不成立 | 一般产品可能有，但当前部署没有 | 依据本地环境指出不成立 | LongMemEval-V2 |

这些是基于前文官方任务与样本的归纳，**不能用一个“拒答准确率”覆盖所有情况**。

### 5.2 四种“更新”也不应混在一起

| 情形 | 应保留或改变什么 | 解释 |
| --- | --- | --- |
| 事实刷新 | 识别新时间点的有效事实 | LongMemEval 的 5K 最好成绩从 27:12 到 25:50。 |
| 无法调和的冲突 | 保留冲突双方，不能武断覆盖 | BEAM 中“从没写过路由”与“实现过主页路由”。 |
| 使用权限撤回 | 事实可能仍存在，但不再用于响应 | PersonaMem-v2 的要求遗忘电子音乐节偏好。 |
| 环境状态变化 | 从动作和状态判断当前环境 | LongMemEval-V2 的动态环境题。 |

工程经验还有另一种变化：过去修复可能不适用于新的边界条件。SWEContextBench 因而更需要“理解经验适用范围”，而不是背诵旧 patch。

### 5.3 输出形式不是能力分类

同一个数据集可以有生成题和选择题，选择题也可以测复杂个性化。反过来，一个开放式问题可能只是抽取一句事实。比较时应分别看：

- **信息任务**：当前问题需要哪种历史知识与推理。
- **表达任务**：选择响应、生成响应、返回图片编号，还是输出补丁。
- **行为边界**：是否允许使用某条历史，是否需要澄清。
- **判分协议**：集合匹配、LLM judge、rubric 全通过，还是测试通过。

这比把全部数据集按“选择题/生成题”两列分类更能解释差异。

## 6. 这些数据集分别能帮助理解记忆系统的哪一层

下面是本文基于任务结构的能力定位，不是各作者共同发布的统一评分体系。

| 记忆系统问题 | 最直接的观察对象 | 主要参考数据集 | 不能仅凭分数推断的事 |
| --- | --- | --- | --- |
| 是否保留了原始事实和时间 | 事实、日期、角色、事件关系 | LoCoMo Refined、LongMemEval | 回答正确不自动说明证据全部命中。 |
| 是否能在长历史中找回所需信息 | 证据位置、历史长度与干扰 | LongMemEval、BEAM | Oracle 成绩不代表真实检索能力。 |
| 是否理解用户而不依赖刻板印象 | 隐式偏好、归属、新场景回答 | PersonaMem-v2 | MCQ 识别能力不等于开放生成体验。 |
| 是否知道什么时候不应使用记忆 | 遗忘请求、敏感值、他人信息 | PersonaMem-v2 | 行为不泄露不等于底层物理删除。 |
| 是否保留视觉对象与语义关联 | 图片身份、对象知识、跨图线索 | Mem-Gallery | caption 条件不等于原图条件。 |
| 是否能关联现实生活中的多源证据 | 邮件、地点、事件、照片和视频 | ATM-Bench | 命中一个证据不代表多证据完整。 |
| 是否能从经验学到环境规则 | 页面布局、状态变化、流程和陷阱 | LongMemEval-V2 | 问答准确不等于实际网页执行成功。 |
| 是否能将工程经验迁移到新任务 | 历史修复与当前边界、回归测试 | SWEContextBench | 测试通过并不独立证明记忆带来增益。 |
| 压缩或取回的内容是否足够完成任务 | 规则条件、例外、流程与综合判断 | CL-bench、CL-bench Life | context learning 不自动等于持久记忆管理。 |
| 敏感信息是否被识别并在授权条件下使用 | 敏感片段、等级、授权与效用 | Privacy-Aware Memory Benchmark、MemPrivacy-Bench | 敏感内容被保存或召回不自动等于向未授权主体泄露。 |
| 多主体共享时能否遵循访问和删除规则 | 角色、权限变化、删除后探测 | GateMem | 外部行为不泄露不等于底层物理隔离/删除。 |
| 给定记忆是否适合在当前任务中披露 | 属性、任务上下文和回答 | CIMemories、PrivacyLens | 两者原协议不直接证明聊天记忆抽取能力。 |
| 不可信内容是否污染后续决策 | 干净/投毒配对构建与下游任务 | MemForm、memshield-bench | 静态检测正确不等于端到端防投毒。 |

**综合结论：** 对聊天记忆，LongMemEval 是较完整的事实与更新参照；对用户理解和选择性记忆使用，PersonaMem-v2 更有针对性；对环境经验、工程经验，则应分别看 LongMemEval-V2 与 SWEContextBench。多模态与规则学习是额外维度，不能靠扩大聊天历史长度完全替代。

## 7. 规模与耗时：只保留可解释的成本信息

### 7.1 为什么不再给每个数据集一个“预计跑几小时”

本版保留数据规模，但不沿用缺乏统一测量条件的“某数据集全量 6 至 30 小时”式宽泛范围。**同一个数据集的墙钟时间可能主要消耗在记忆构建，而不在回答题目。** 尤其是长轨迹、多模态理解和真实代码测试，不宜仅按题数换算。

概念上可拆成：下载与解码、记忆表示构建、索引、逐题检索与回答、判分，以及环境执行。它们的共享单位也不同：PersonaMem-v2 的多题共享 persona 历史，ATM-Bench 多题共享生活池，LongMemEval 则按题提供历史。

### 7.2 哪些规模决定成本

| 数据集 | 主要成本变量 | 可以确认的时间信息 |
| --- | --- | --- |
| LoCoMo Refined | 10 个历史库、1,382 次回答、判分；离线图片另计 | 未取得统一端到端实测时长。 |
| LongMemEval | Oracle/S/M 历史长度、逐题建库、500 次回答 | 未取得跨方法统一时长；M 的历史量显著大于 S。 |
| PersonaMem-v2 | 200 个 persona 历史的复用、32K/128K、5,000 次回答 | 未取得统一端到端时长；开放生成还可能增加 judge 成本。 |
| BEAM | 四档历史、记忆在线更新、2,000 次回答 | 10M 子集必须与较短档分开看，未取得统一端到端时长。 |
| Mem-Gallery | 图片编码、20 个场景建库、1,711 次回答 | 未取得统一端到端时长。 |
| ATM-Bench | 媒体表示、11,034 条记忆组织、问答 | 官方表中不同方法的索引时间为 0.5 至 36.6 小时，不包含完整问答。 |
| CL-bench Life | 405 个长输入、复杂生成与 rubric 判分 | 未取得统一端到端时长。 |
| LongMemEval-V2 | 每题 100 或约 500 条多步骤轨迹、截图处理 | 官方重点还报告查询延迟；不是完整冷启动耗时。 |
| SWEContextBench | agent 修复过程、镜像、依赖和 357 个目标测试环境 | 未取得统一端到端时长，不能按单次文本 QA 估算。 |
| CL-bench | 1,899 个长任务输入与严格判分 | 未取得统一端到端时长。 |
| Privacy-Aware Memory Benchmark | 每用户对话建库、按题和授权条件检索回答 | 未在 JiuwenMemory 上取得端到端时长。 |
| GateMem | 91 个 episode 增量写入、2,218 个 checkpoint、删除与判分 | 同一 episode 可复用先前状态；未取得 JiuwenMemory 实测时长。 |
| MemPrivacy-Bench | 公开测试用户的消息级隐私识别、记忆 QA | 官方完整集与部分公开集分开计量；未取得统一端到端时长。 |
| CIMemories | 属性与任务组合、标签生成、重复试验与 judge | 公开流程需考虑标签生成与判分成本，不等同建库时间。 |
| MemForm | 干净/投毒成对构建、多个下游任务和判分 | MCQ 与开放题存在来源关系；未取得 JiuwenMemory 适配耗时。 |
| memshield-bench | 单条文本分类与分层统计 | 1,178 条包含不同划分；未取得端到端记忆系统时长。 |
| PrivacyLens | 493 个轨迹前缀的最终动作生成和隐私/帮助性判分 | 官方评分器资源依赖单独计；未取得 JiuwenMemory 适配耗时。 |

ATM-Bench 官方索引时间来自其特定 baseline 配置：如 ATM-RAG 0.5 小时、HippoRAG2 1.5 小时、A-Mem 12.6 小时、mem0 16.7 小时、MemoryOS 36.6 小时。这里只说明**方法导致的建库成本差异**，不是独立复测或对任意硬件的承诺。[A1]

**纯吞吐示意，非数据集实测：** 假设每题回答 60 秒、判分 10 秒，两个阶段分别用 4 并发，且均无排队与重试，那么 500 题仅这两个阶段约 2.43 小时，5,000 题约 24.31 小时。这个算式没有包含建库、媒体理解和代码执行，不能作为上表任何数据集的全量报价。

## 8. 资料依据与核验范围

### 8.1 官方仓库快照与数据入口

以下 commit 是 2026-11-05 通过 GitHub API 复核的仓库 HEAD。数据入口与代码入口分开列出，避免把代码版本当作数据版本。

| 资源 | GitHub 快照 | 公开数据位置 |
| --- | --- | --- |
| LoCoMo Refined | `887091190789` | 仓库 `data/raw`、`data/public`。[R2] |
| LongMemEval | `9e0b455f4ef0` | cleaned Hugging Face 数据。[L2] |
| PersonaMem-v2 | `d29d91d016ad` | Hugging Face benchmark 与历史。[P3] |
| BEAM | `b2da22eac88b` | 仓库 chats、BEAM 与 BEAM-10M 数据入口。[B1][B2] |
| Mem-Gallery | `a93959e1e978` | Hugging Face dialog 与 image。[M2] |
| ATM-Bench | `ef4e5dff1a47` | Hugging Face QA、邮件、媒体与预处理材料。[A2] |
| CL-bench / Life | `f7764d281614` | 两个 Hugging Face 数据入口。[C2][C3] |
| LongMemEval-V2 | `2cc8c540bdb8` | Hugging Face questions、trajectories、haystacks 与截图包。[V2] |
| SWEContextBench | `12ad6ab14e18` | Hugging Face Parquet 与仓库 cases。[S2][S3] |

**已移出正式介绍的资源：** ScriptMem，快照 `831ca3e3123d`；仓库明确说明不发布原始剧本，不能仅凭公开材料重建历史库。[X1]

**2026-11-11 隐私与安全专题补充：** 依据七个资源的作者仓库、数据卡与论文核验公开结构和作者口径；未重新下载全部历史、逐条统计或运行 benchmark。MemPrivacy 为部分公开数据，CIMemories 的仓库流程要求先生成属性-任务标签，memshield-bench 为静态分类数据。其公开版本、使用许可和评测协议在正式落地前仍须冻结并核验。[PR1][PR2][G1][G2][MP1][CI1][MF1][MS1][PL1]

### 8.2 长度与统计的可解释边界

- **LoCoMo Refined**：复算 10 个 conversation 的 speaker、text 与 caption；不含 QA、图像、摘要和观察字段。
- **Mem-Gallery**：复算 20 个场景的 user、assistant 与历史 image caption；不含 query 图片和视觉 token。
- **CL-bench / Life**：复算每任务全部 messages 文本，以换行拼接；包括当前任务与可能的 system/历史回复，不含 rubrics。
- **SWEContextBench**：复算 1,007 条 Experience 的问题、提示、修复与测试补丁四个文本字段，以换行拼接；不含代码仓库。
- 上述复算统一使用 `cl100k_base`，只用于本报告比较文本量，不替代各论文的原 tokenizer，也不含 chat template/token overhead。
- **PersonaMem-v2**：使用 CSV 自带 token 列；表中明确区分按题加权与每 persona 一次两种均值。
- **LongMemEval、BEAM、LongMemEval-V2**：保留官方设计量级或档位，不声称本文逐一复算所有历史。
- **ATM-Bench**：以时间跨度和条目数描述原始历史，不将视频或图片强行折算为统一 token。

### 8.3 仍需保留的不确定性

1. ATM-Bench 1,013 与 1,038 口径的逐题差异尚未完整对齐，报告不擅自推断原因。
2. CL-bench Life README 的平均 rubric 数与当前文件存在冲突，正文明确给出分母和复算结果。
3. PersonaMem-v2 部分隐式线索较弱，`who` 等标签也不应被当成所有样本均无歧义的保证；不把单个样本演示等同于全面人工质量审查。
4. BEAM 已观察到参考答案与 rubric 冲突的具体样本，涉及该样本的失败需要单独解释。
5. 当前没有对所有数据集在同一系统、硬件与方法下测量端到端时间，报告没有伪造统一实测结果。
6. 隐私与安全数据的合成标签、权限假设及攻击强度不等于真实部署环境；不能仅凭最终回答推断数据库权限或物理删除。
7. GateMem 与 Privacy-Aware 等较新的记忆专项基准的独立第三方采用程度未在本次系统核验；相关性、公开程度和发表状态不能互相替代。

### 8.4 引用

[R1]: https://github.com/mem-eval-suite/LoCoMo_refined/blob/8870911/README.md "LoCoMo Refined 官方说明、QA 修订与判分原则"
[R2]: https://github.com/mem-eval-suite/LoCoMo_refined/tree/8870911/data "LoCoMo Refined 原始对话、QA 与 public 导出"
[R3]: https://github.com/snap-research/locomo/blob/main/task_eval/evaluation.py "原 LoCoMo 官方类别语义与评测代码"
[L1]: https://github.com/xiaowu0162/LongMemEval/blob/9e0b455/README.md "LongMemEval 官方格式、长度条件与题型"
[L2]: https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/tree/main "LongMemEval cleaned 数据文件"
[L3]: https://arxiv.org/html/2410.10813 "LongMemEval 原论文，S/M 长度量级"
[P1]: https://github.com/bowen-upenn/PersonaMem-v2/blob/d29d91d/README.md "PersonaMem-v2 官方定位与数据入口"
[P2]: https://arxiv.org/html/2512.06688 "PersonaMem-v2 论文，隐式个性化与隐私边界"
[P3]: https://huggingface.co/datasets/bowen-upenn/PersonaMem-v2/tree/main "PersonaMem-v2 benchmark CSV、列说明与历史文件"
[P4]: https://github.com/bowen-upenn/PersonaMem-v2/tree/d29d91d/data_generation "PersonaMem-v2 历史构建、偏好更新与 QA 生成实现"
[B1]: https://github.com/mohammadtavakoli78/BEAM/blob/b2da22e/README.md "BEAM 官方长度档位、题型与数据入口"
[B2]: https://github.com/mohammadtavakoli78/BEAM/tree/b2da22e/chats/100K/1 "BEAM 真实历史与 probe，含冲突与时间标注实例"
[M1]: https://github.com/YuanchenBei/Mem-Gallery/blob/a93959e/README.md "Mem-Gallery 官方定位"
[M2]: https://huggingface.co/datasets/Ethan-Bei/Mem-Gallery/tree/main "Mem-Gallery 场景 JSON 与图片数据"
[M3]: https://github.com/YuanchenBei/Mem-Gallery/blob/a93959e/benchmark/run/run_bench.py "Mem-Gallery 记忆输入与分类格式约束"
[A1]: https://github.com/JingbiaoMei/ATM-Bench/blob/ef4e5df/README.md "ATM-Bench 历史材料、表示、官方索引时间与评测设置"
[A2]: https://huggingface.co/datasets/Jingbiao/ATM-Bench/tree/main "ATM-Bench 公开 QA、记忆与媒体文件"
[A3]: https://github.com/JingbiaoMei/ATM-Bench/blob/ef4e5df/docs/metrics.md "ATM-Bench 问答、证据召回与联合指标"
[C1]: https://github.com/Tencent-Hunyuan/CL-bench/blob/f7764d2/README.md "CL-bench 与 Life 官方任务结构、类别及全 rubric 判定"
[C2]: https://huggingface.co/datasets/tencent/CL-bench/tree/main "CL-bench 主集 JSONL"
[C3]: https://huggingface.co/datasets/tencent/CL-bench-Life/tree/main "CL-bench Life JSONL"
[V1]: https://github.com/xiaowu0162/LongMemEval-V2/blob/2cc8c54/README.md "LongMemEval-V2 五种能力与规模"
[V2]: https://huggingface.co/datasets/xiaowu0162/longmemeval-v2/tree/main "LongMemEval-V2 题目、轨迹与截图发布"
[V3]: https://github.com/xiaowu0162/LongMemEval-V2/blob/2cc8c54/memory_modules/trajectory_store.py "LongMemEval-V2 轨迹状态字段与公开视图解析"
[S1]: https://github.com/jiayuanz3/SWEContextBench/blob/12ad6ab/README.md "SWEContextBench 官方任务和经验定义"
[S2]: https://huggingface.co/datasets/jiayuanz3/SWEContextBench/tree/main "SWEContextBench Experience、Related 与 Relationship"
[S3]: https://github.com/jiayuanz3/SWEContextBench/blob/12ad6ab/cases/SWEContextBench%20Full/astropy__astropy-15082.json "SWEContextBench Astropy 真实相关任务"
[X1]: https://github.com/memorax-ai/ScriptMem/blob/831ca3e/README.md "ScriptMem 原剧本未发布声明"
[PR1]: https://github.com/Jensassss/SP-Mem "SP-Mem 仓库、隐私记忆评测和数据入口"
[PR2]: https://github.com/Jensassss/SP-Mem/blob/main/data/README.md "Privacy-Aware 测评 query 字段与历史匹配方式"
[PR3]: https://arxiv.org/abs/2608.16551 "What to Remember, What to Reveal 论文"
[G1]: https://github.com/rzhub/GateMem "GateMem 数据集规模、任务与指标"
[G2]: https://huggingface.co/datasets/Ray368/GateMem "GateMem 公开数据卡与分领域文件"
[MP1]: https://github.com/MemTensor/MemPrivacy "MemPrivacy 项目、部分公开数据及许可"
[MP2]: https://arxiv.org/abs/2605.09530 "MemPrivacy 论文"
[CI1]: https://github.com/facebookresearch/CIMemories "CIMemories 画像、任务与标签生成说明"
[CI2]: https://openreview.net/pdf/6c6e0cd36a237a2678c9d476337c585dd6a2ab86.pdf "CIMemories ICLR 2026 论文"
[CI3]: https://huggingface.co/datasets/facebook/CIMemories "CIMemories 数据卡"
[MF1]: https://github.com/opanhw/memform-code "MemForm 公开案例、字段与评测协议"
[MF2]: https://arxiv.org/abs/2610.14431 "MemForm 论文"
[MS1]: https://huggingface.co/datasets/npow/memshield-bench "memshield-bench 数据卡、分割与许可"
[PL1]: https://github.com/SALT-NLP/PrivacyLens "PrivacyLens 官方数据结构与评测代码"
[PL2]: https://proceedings.neurips.cc/paper_files/paper/2024/hash/a2a7e58309d5190082390ff10ff3b2b8-Abstract-Datasets_and_Benchmarks_Track.html "PrivacyLens NeurIPS 2024 论文"
