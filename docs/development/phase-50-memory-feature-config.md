# Phase 50 日评 Agent Memory 特性配置

状态：implemented

## 依据

沿用 [最终架构](../architecture/longmemeval-final-architecture.md) 的方法身份、[实施计划](../architecture/longmemeval-implementation-plan.md) 第 1 节和[工程结构](../architecture/engineering-structure.md)的控制面边界。Phase 49 已有草稿、KV、suite 和独立运行目录。对照[特性测评方案](../research/jiuwen-memory-feature-evaluation-upgrade-plan.md)、上游 mem2.0 的 docs/features 和 f70df2a80e16becace3ada391f69440641ee9c76 的工厂，以及当前 longmemeval_0804.yml、EvaluationEvolver 工厂。

## 接口与落点

- template/evaluation/control/memory_overrides.py 维护类型、控制台范围、日评默认值、分组、前置条件和源码入口。daily_console.defaults 通过 GET /api/defaults 输出同一份目录。仅在核验过的融合器枚举中选择实现；BM25 复用已装配的分词器。次级排序器参数绑定具名实例。新调参不改变代理、存储和重试策略。
- 通过原有 overrides 保存显式选择，数值、布尔与枚举校验复用于保存和装配；去重中高阈值须有序。任务模板的初值、一题流程、已存草稿与终态报告保留。与当前装配相关的条件在表单中提示。Schema、层级、文档、经验、群体等涉及其他模型、索引、调用协议和策略的组合在页面列出依赖与来源。
- local-mini8/console-ui/console.js 和 console.css 提供按写入、查询、召回、融合、精排、阈值及次级排序分组的编辑器，已保存的已知 KV 回填对应控件，提交合并显式值并拒绝重复。Worker 归入任务配置。更新 local-mini8/README.md 与就近 AGENTS.md。
- 已有 run.py 的 _apply_target_memory_config 在计算配置哈希前应用目录设置；未设置的值继承模板或 SUT。无额外数据库、发布、外部服务或评测方法迁移。

## 验证与回滚

tests/integration/local_mini8/test_daily_console.py 验证目录与模板、保存/复制、布尔/枚举/数值边界、去重阈值顺序、原生工厂消费与无修改默认装配。直接运行 local_mini8 测试，再运行全量 unittest。浏览器验收查看选项、切换条件、保存/复制。回滚可还原控制台代码，已有的运行配置快照与报告均可读取。未决事项为零。

### 多叉树交互

根下并列写入构建、查询解析、召回融合和结果排序。控制台默认使用宽屏工作区，配置节点从左向右展开，连接线表示父子关系。节点按钮管理分支可见性，圆拨片控制功能启用，逐级应用前置条件，关闭父项保留草稿中的子项值。每个开关就地显示一句功能说明。配置页省去外部文档和源码链接。浏览器验收覆盖宽屏、窄屏、键盘展开、表单校验与草稿回显。

生成 suite 时按同一棵树筛出激活的覆盖值，草稿单独保留休眠分支。运行身份仅包含提交到当前分支的配置。memory-editor.js 根据服务端目录渲染控件与依赖。

### 样本多选

按用户补充要求，评测样本新增数据集和 canonical_family 两种列表视图，每行使用圆拨片。两种视图编辑同一份「来源 × 测试维度」配额，切换视图保留选区并显示部分选中、已选题数和总题数。保留 1/8/390/422/444 题快捷预设，新建任务维持单题。template/evaluation/control/console_sampling.py 读取五份真实 sampling 配置，校验正整数、来源、维度、容量与非空选择。sample 兼容既有预设名以及带 view、quotas 的选择对象。匹配预设时使用原始契约，其他组合在任务目录生成 sampling.json，以同一全量模板的来源协议及稳定 selection_key 交给现有 materialize / freeze_selection；视图不进入方法身份。启动前 planned 与 manifest.query_count 核对。sample-editor.js、任务详情及测试同步更新；复用日报中文标签。验证跨视图不重复计数、旧任务复制、局部选择、空选/越界拒绝及真实中文样本物化。无新增外部依赖。

日报按 selection_key 分组。自选组合使用由基准配置 ID 和规范化配额推导的独立 key。为避免改选维度时从原始大数据集换出全量日评范围以外的题，console_sampling 在各来源 options.selection_pool 中记录既有 full 配额及抽样 key。benchmark/source.py 的 select_source_bundle 先复用 select_query_first 物化该来源的全量池，再在其题目中按所选配额物化；原有预设仍直接物化。测试比较实际题目 ID 的子集关系和不同配额的报告身份。

## 验收结果

- 官方 mem2.0 HEAD 为 f70df2a80e16becace3ada391f69440641ee9c76。树中有 41 项设置。用该 checkout 的 assemble_runtime 在内存后端分别构建四种融合器，检查其实际算法与参数，以及抽取置信度、去重、预切分、查询清洗、精排和次级排序器。
- 在浏览器清空选区、选中 PerLTQA 的 10 题，切到维度后加入知识更新，保存并重新打开，仍为 47 题。关闭写入推理后保留 0.63 的抽取阈值，再开启即可编辑。使用该草稿执行实际 run.py prepare，在 7 个来源中冻结 47 个唯一题目 ID。休眠抽取阈值未写入 worker 的 mini8-memory.json。本次仅验证准备阶段，没有对这 47 题调用模型。
- 根目录 uv 环境中 local_mini8 集成测试 29 项通过。控制台与 query-first 的针对性测试 13 项通过。全量 unittest 共 725 项，703 项通过、16 项跳过；2 项失败、4 项错误与此前 master 的竞赛服务、rerank 回退和 LongMemEval 样本异常一致。三个前端文件的 node --check 及 git diff --check 通过。
