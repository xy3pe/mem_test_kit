# Daily Multi-Subject Evaluation Suite (`local-mini8`)

可每日自动运行的四数据集记忆评测工程，统一支持 **Agent Memory（自研）** 与 **竞品（Resurface、mnemotree 等）**，共享 SQLite LLM 响应缓存与 Embedding 向量缓存，并为**每个测试对象的每次测试**输出一份**固定 6 段式结构化报告**。

## 本地任务控制台

控制台使用当前 checkout 的评测链路及报告模板。先准备要测试的 Agent Memory 源码，再将独立源码目录传给服务。下面的命令从仓库根目录执行，首次准备时拉取官方 `mem2.0` 当前提交。

```bash
git clone --depth 1 --branch mem2.0 https://gitcode.com/openJiuwen/agent-memory.git work/console-sut
/Volumes/data1/agent-memory-daily-bench/env/venv/bin/python local-mini8/console.py \
  --sut work/console-sut --ask-key
```

打开 `http://127.0.0.1:8744/`。可用 `--port` 更换监听端口，`--bench` 指定包含 `env/venv` 和 `datasets` 的本地依赖目录，`--root` 更换任务目录（默认 `work/console-tasks`），`--daily-reports` 指定定时日评报告目录（默认 `<bench>/reports`），`--max-concurrent` 限制同时运行的任务数（默认 `2`）。多人通过 HTTPS 反向代理（如 Nginx Basic Auth）共享访问时，追加 `--public-origin https://<host>` 显式放行精确来源并记录代理透传的 `X-Remote-User` 作为任务创建人；`--ask-key` 或 `--credential-env <VAR>` 只向默认模型地址提供凭据（不下发到浏览器），其他模型地址在配置页启动时输入自己的 Key。运行中的任务可在详情页点击“停止任务”终止进程组并回收临时容器。任务文件、报告和配置副本只保存公开配置。

- **配置管理**在 `#/configs` 列出记忆方案。新建、编辑、复制及双方案 YAML 对比分别在新标签页打开。点击页首的「编辑名称」可修改方案名。检索器配置主评 Top K 和附加评测档位。独立单任务使用主评档位，日评与多方案对比按最大 K 检索，再按各档取前 K 条结果评测。接入方式、模型预设和插件参数在各自节点配置。三个评测对象的方案都须在 LLM 组件选择具体的模型预设后保存。历史未绑定方案在启动时沿用默认模型，在下次编辑保存时补选。参数扫描继承基准方案的模型。新建 Agent Memory 方案时须选择写入推理、混合召回和查询改写的开启或关闭状态。保存后原列表会更新，也可点击「刷新列表」。
- **原生 YAML 与任务快照**。在画布中点击「查看纯文本」可以打开、编辑或下载 Agent Memory 原生 `.yml`，点击「载入画布」查看对应实例。方案保存在任务根目录的 `system-profiles/<方案 ID>/<SHA-256>.yml`。同名 JSON 索引记录内容摘要、版本和评测设置。单任务启动及批次派发时，工作台冻结选中版本，在各目标运行目录保存 `config-<UTC 时间>-<摘要前缀>.yml`。从目标报告点击配置组名称，会在新窗口看到该次任务的只读画布、原始 YAML、方案名称和冻结时间。所有只读详情页均可点击「查看纯文本」。仅有摘要的历史任务会列出可从归档还原的参数，YAML 首行标记「部分配置」。
- **任务管理**提供状态、开始时间、耗时、执行成功率及评测均分。执行成功率按成功执行题数除以计划题数计算，均分来自现有日报的已评分题。
- **评测样本配置**提供按数据集和按测试维度两种列表，两种视图共用同一选区。组内有已选题时拨片开启，旁边显示已选题数和总题数。关闭清空该组，重新开启选入整组。新建任务默认选一题，旧草稿保留其题量。自选范围从全量日评各来源的已选题池物化，具体题目 ID 随任务冻结在 `mini8-selection-manifest.json`。
- **Agent Memory 配置**的第一级单选 InMemoryEngine（默认）、CloudEngine 或 AgentEngine，右侧按写入与构建、查询解析、召回与融合、过滤与排序配置对话评测。切换引擎保留当前参数。三种实现均接入任务选择的存储组件：Redis 保存记忆记录，Elasticsearch 提供全文检索，Milvus 提供向量检索。AgentEngine 的这一评测配置使用 KV 写入，文档模式还需 Markdown 存储与影子索引。选定引擎随任务配置保存并写入日报。点击树节点可展开或收起下级功能，每个圆拨片配有一句功能说明。关闭父项会保留草稿中的子项设置，运行时仅注入激活分支。四种融合算法各有独立参数。精排成功后可以启用重要度与时效性排序。图下方可展开查看其他能力的接入条件。
- **日评 JSON 纯文本配置**位于日评参数树上方。“图形转文本”将当前引擎、开关、树参数和自定义 KV 写入 JSON 文本框。“文本转图形”校验并应用编辑。可直接修改 `defaults` 中的数值或开关，应用后会移入 `overrides`。删除覆盖项可恢复该参数的默认行为。保存草稿或启动前，先应用编辑好的文本。
- **单任务配置草稿**按 Agent Memory、Resurface 和 mnemotree 分页，可保存、编辑和复制各自的草稿。Agent Memory 页首支持三选一**代码来源**：`本机默认源码`、`官方 / Fork 分支`（支持直接粘贴浏览器 `/tree/<branch>` 链接）或 `MR 号 / 链接`（如 `!559`、`MR#559` 或 `/pull/<id>` / `/merge_requests/<id>`），并内置基于 `git ls-remote` 的快速校验；所有自定义仓/分支均隔离检出到 `<bench>/env/sut-checkouts/<sha12>/`，不修改共享 `env/sut`。评测样本区提供 `8 题冒烟` 与 `422 题日评池` 快捷预设。该页还可配置存储端口、并发和相对于 `memory_api` 的 KV 参数。Resurface 可配置重排、英语词干、相邻候选、向量并发与写入批大小。mnemotree 可配置分块大小、重叠长度与写入批大小。两个竞品使用各自的原生适配器和任务独享的 SQLite 存储，检索深度、样本与模型按所选标签保存。
- 在**任务管理**中可按完整或部分任务 ID 搜索，若当前有每日例行正在运行会在顶部显示实时进度提示条。“查看报告”在新标签页打开该任务的原生日报，“浏览存储”按同一个 ID 定位记忆。任务完成后自动匹配同样本池与同 Top K 的最新官方正式日评，在任务列表与详情页提供**一键「对比最新日评 Diff ↗」**（`GET /task-vs-daily-diff/<task_id>/<date>/<run_name>`）。依次勾选两个已有报告的任务后，也可发起“报告对比”（`daily_summary.py`）或“配对 Diff”（`daily_diff.py`），先选的任务是基线。
- **日评趋势**位于一级导航（`#/daily`），接入定时日评报告目录（默认 `<bench>/reports`，可用 `--daily-reports` 指定），提供跨天趋势看板（`daily-trend.html`）内嵌预览、按批次归档的历史报告列表与跨日/同日“配对 Diff”，并支持**可视化触发与监控每日例行**：
  - 点击右上角「触发例行评测」可选择测试目标、采样档位（`422 题正式日评` / `8 题快速冒烟`）、截止时间（默认 `08:00`）与 Agent Memory 代码来源（默认`本机默认源码`，支持随时切到`官方 / Fork 分支`或`MR 号 / 链接`）；每次启动前自动更新 `mem_test_kit` 至最新代码，且与定时 cron 共享 `.daily-suite.lock` 防止撞车。
  - 运行期间自动展示实时进度条（聚合 `run_store.sqlite3` 与竞品评分进度）、实时 LLM/Embedding 缓存命中率、已耗时与距截止倒计时、最近 40 行日志；由控制台启动的例行支持一键「优雅停止」（向进程组发送 `SIGTERM` 并自动产出阶段报告与回收临时容器）。
  - 命令行亦支持 `daily_runner.py run --sut-repo <url> --sut-branch <ref>`（或 `--sut-ref`）指定 Fork 仓/分支/MR；所有非官方 `mem2.0` 主干的运行自动标记 `is_official_main: false`，隔离于官方主趋势与自动回归门禁基线之外，但在「历史批次与 Diff」中保留标签并支持配对对比。
- **存储浏览器**位于一级导航（`/#/storage`）。选择 Agent Memory 任务和对话历史后，可查看写入阶段封存的记忆记录、实时检索轨迹、Redis 键、Elasticsearch 文档、Milvus 向量和任务日志。Elasticsearch 与 Milvus 支持切换 L0 摘要、L1 概览和 L2 正文。任务内的即时检索走 L2 全文索引，命中项可打开关联记忆，日志可向前翻阅或实时跟随。只有执行日志的任务也可打开日志页。

  如需原生多通道检索及其轨迹，可在启动控制台时追加 `--explorer-mcp-url http://127.0.0.1:8139`（端口取自实际 MCP 服务），再在数据来源中选择“本机 MCP 运行时”。该服务须使用 HTTP 传输并启用 `MCP_EXPLORER=1`，提供 agent-memory `951df80b` 的 Explorer 接口。可用诊断后端和服务日志取决于其配置。
- **环境管理与后端/缓存策略**列出登记的执行机、bench 依赖目录中的 Python 解释器及检索镜像的组件版本。三个对象的基本配置均可保存执行机、Python 环境和检索后端镜像的选择，竞品页首从其本机适配器 checkout 读取完整提交号。Agent Memory 存储后端支持两种启动模式：`external`（默认，连接本机已启动端口）与 `ephemeral-docker`（按任务自动拉起所选后端镜像并分配随机回环端口，任务结束后自动回收容器与卷，记忆快照与日志仍保留于存储浏览器）。
- **缓存管理**在环境页分别显示 LLM 响应库和 Embedding 向量库的数量、文件占用（含 SQLite WAL 和 SHM），可刷新日评共享目录及各控制台任务的合计。两个拨片设置新任务默认值，首次均开启；每个对象的基本配置还可选择**缓存目录策略**：`任务独立缓存`（`isolated`，默认写至 `work/console-tasks/<task_id>/cache`）、`复用日评共享缓存（只读，推荐）`（`shared_ro`，以 `read-only` 模式复用 `<bench>/cache` 历史大缓存且不写入污染）或 `复用日评共享缓存（读写）`（`shared`）。编辑或复制任务时沿用该任务保存的设置。

新建 Agent Memory 配置默认打开“插件流程画布 · SDK YAML”。画布下方可导出或导入完整 YAML。该模式使用整份检查后的 SDK 配置。引擎、评测 Top K 和样本属于任务本身。Schema 文件随 SUT 版本解析，选择实体 Schema 时同步开启写入推理。全局模型与地址的占位符沿用所选任务及部署环境，外部精排需填写实际地址和模型。凭据框仅在启动时提交。ES 索引和 Milvus 集合接受前缀，执行器添加任务及历史标识并记录实际名称。原生 OpenAI 兼容模型通过日评适配器调用，保留现有业务重试、缓存与用量统计。

从左侧插件库拖动实现到画布空白处或同类节点，可装入或替换对应插件。选择节点可编辑实例参数、查看共享默认值和关联节点。箭头从调用方指向依赖方。精排器和时序检索可单独移除或装回；“空白拼装”支持逐个搭建，“补齐必需插件”恢复剩余必需节点。方向键配合 Alt 可移动聚焦节点，Ctrl / ⌘ 配合滚轮可缩放。布局和缩放保存在当前浏览器中。

“流程总览”按主路径排列节点，卡片上的“＋”表示已收起的直接引用数。点选插件可查看它的调用方和依赖项，指向右侧“直接关联”中的一项即可追踪单条线。“全部连线”可显示当前可见节点之间的每条依赖。已有手动布局可用“自动布局”重新排列。

单击画布空白处返回流程总览，拖动空白处可以平移。初始画布只展示记忆引擎按当前配置引用的节点。开启实体或 Schema 功能时，对应的索引和存储会自动出现。手动放入但尚未接入流程的节点标为“游离”，可以拖回组件库、在节点面板移除，或在画布上方批量清理。方案说明和每日例行开关位于「全局设置」。

画布里的“记忆全文索引”和“Schema 实体全文索引”共用 Elasticsearch 服务。前者供关键词检索召回记忆正文，后者供时序检索通过实体名称等文本召回候选实体。两张卡片分别配置 `fulltext_store.default` 和 `fulltext_store.schema_entities` 的索引。

默认单题使用 TimlMemBench 的中文撤回授权题、完整的 39 条历史事件、Top 10、1 个 worker、关键词分类及直接写入。模型和存储调用沿用现有执行器。控制台任务拥有独立运行目录、模型缓存和存储命名空间；单题验证与原有定时日评分别管理。

## 固定每日报告格式

每个 `(测试对象, 配置组)` 每次运行在其独立批次目录 `<MINI8_REPORTS_ROOT>/<YYYY-MM-DD_HH-MM-SS>/<subject_id>__<config_group>/`（兼容历史 `<YYYY-MM-DD>/`）下原子生成 3 份同步文件：

- `daily_eval_report.json`（机器可读真源，`schema_version: 1`，含 `report_content_sha256`）
- `daily_eval_report.md`（固定 6 段 Markdown 报告）
- `daily_eval_report.html`（自包含可离线浏览 HTML 报告）

报告固定包含以下 6 个一级章节：

1. **测试对象（`1_test_subject`）**：对象名称、`subject_id`、类型（`agent_memory` / `competitor`）、代码仓库与 commit、评测工具 commit、`run_id`、测试日期、起止与墙钟耗时、固定样本集信息。
2. **配置组（`2_config_group`）**：配置组名称与说明、检索深度档位（`cutoffs` 与 `primary_cutoff`）、LLM 与 Embedding 模型参数、系统参数（`infer` / `classifier` / `query_rewrite` / 竞品原生参数）、缓存策略、方法指纹。
3. **每道题的结果与总正确率（`3_question_results_and_accuracy`）**：主评与全档位总正确率（综合均分、对错题正确率、按点打分题均分、按数据集评分汇总）、**错题根因分布与金标证据召回率**，以及**唯一统一逐题工作台**（每行融合结果/根因、检索耗时与冷暖、用户 E2E 与查询/均摊 Token，支持默认每页 50 条分页、按耗时/Token/得分排序、`仅看慢检索 (>=P95)`/错因/数据集/搜索筛选，点击任意行就地展开分阶段耗时/Token 拆解条、标准答案、模型作答与召回证据）。
4. **每道题的 Token 消耗（分阶段）（`4_question_token_usage_by_stage`）**：JSON 保留全量逐题明细并按 `history_build`（原始值与均摊值）、`retrieval`、`answer`、`judge` 严格对账；HTML/MD 展示分阶段总消耗与可点击跳转的 **Top-10 最高 Token 消耗热点榜**。
5. **每道题的执行时间（分阶段）（`5_question_duration_by_stage`）**：JSON 保留全量逐题耗时与结构化 `latency_profile`（`P50/P90/P95/P99`、同步/异步写入双口径、冷暖与本地引擎拆解、不含判分的用户侧 E2E）；HTML/MD 展示检索耗时构成堆叠条、可比性能画像、分阶段统计与可点击跳转的 **Top-10 最慢检索热点榜**。
6. **LLM 缓存与 Embedding 缓存命中率统计（`6_cache_hit_rate_stats`）**：
   - LLM 响应缓存：查库数、命中数、未命中数、绕过数、命中率、上游实发请求、节省请求与节省 Token（总体 + 分 stage + 分 phase + 分数据集）。
   - Embedding 向量缓存：按文本条数命中率（`item_hits / item_lookups`）与按批次整批命中率（`fully_cached_batches / batch_lookups`）、部分命中批数、上游提交文本数（总体 + 分 phase + 分数据集）。

同一批次运行多个测试对象/配置组时，额外在 `<MINI8_REPORTS_ROOT>/<YYYY-MM-DD_HH-MM-SS>/` 下生成：
- **只追加不覆盖（Append-Only）**：同日重跑同一 `(subject_id, config_group)` 时（非 `--retry-failed`），若基础目录已有产物则自动追加 `__<HHMMSS>` 时间后缀，物理报告永久留存、永不覆写。`--retry-failed` 仅支持竞品目标原位重跑未完成/失败题（若需重试带 `__<HHMMSS>` 后缀的目录，配合 `--run-tag <HHMMSS>` 使用）；Agent Memory 失败任务请走 `template/evaluation/scripts/canonical_retry.py`（先清理失败 store 并封存审计记录）或不带 `--retry-failed` 开启新追加目录重跑。
- **当日横向汇总对比报告** `daily-summary.{json,md,html}`（按 `selection_key` 分组：主表默认只展示每个 `(subject_id, config_group)` 当日最新一次有效运行，其余同日历史/未完成尝试折叠归档至分组底部；差异题支持行内就地展开并排根因对照；如需平铺全部尝试可传 `--include-all-runs`）。
- **当日索引** `daily-suite-index.{json,md}`。
- 同时**永久保留所有历史每日报告**，并在 `<MINI8_REPORTS_ROOT>/daily-trend.{json,md,html}` 自动聚合跨天趋势与零 CDN 交互式 SVG 趋势看板（主趋势表默认按每日最新完整运行展示，支持按样本集过滤、展示 commit 变更锚点与根因分布，同日被替代重跑及未完成/失败记录折叠归档留证）。

- **默认题量**：`local.env.example` 默认指向正式 422 题 daily 采样（`template/evaluation/configs/multi_dataset_sampling.daily-422.yml`，覆盖 LongMemEval / LoCoMo / PersonaMem / BEAM / EverMemBench 五数据集）；本机快速冒烟验证可通过 `MINI8_SAMPLING_CONFIG=sampling.yml` 临时切为 8 题。
- **跨平台后端、8h Timebox 与调度**：支持每目标独立临时 3-in-1 容器（`MINI8_BACKEND_MODE=ephemeral-docker`，默认使用命名 Docker volume 并在退出时彻底回收）、本机 macOS（`colima` + `launchd`）与 Linux 例行机（`external` + `cron`），通过 `MINI8_BACKEND_MODE=ephemeral-docker|auto|colima|external` 自适应，全局互斥锁避免跨天任务撞车。支持套级时间盒 `DAILY_MAX_WALL_HOURS`、单目标预算 `DAILY_TARGET_MAX_WALL_HOURS`（或 `--target-max-hours`）、缓存命名空间 `MINI8_CACHE_MODEL_ID`、离线跳过 Embedding 探活 `MINI8_SKIP_EMBED_PROBE`、HTML 非金标上下文上限 `MINI8_HTML_MAX_CONTEXT_CHARS` 与可选通知 `DAILY_NOTIFY_WEBHOOK_URL`。

## 目录与核心模块

| 文件 | 职责 |
| --- | --- |
| `daily_suite.yml` | 声明式每日测试矩阵（所有测试对象与配置组、模型/深度/缓存策略，配合 `local.env.example` 默认 422 题 daily 采样） |
| `suite_config.py` | 配置解析与强校验（fail-closed） |
| `daily_runner.py` | 每日编排 CLI（`plan` / `preflight` / `update` / `run` / `report` / `summary` / `trend` / `diff` / `prune`），全局跨天互斥锁、共享冻结样本、隔离单对象失败、永久留存与自动回归告警 |
| `latency_stats.py` | 可比时延统计引擎（`P50/P90/P95/P99`、同步/异步写入 `Ack` vs `Ready/Effective` 双口径、历史长度分桶与防抖时延回归门禁） |
| `report_theme.py` | 四类每日 HTML 报告共享的零 CDN 统一视觉设计系统（Light/Dark 主题切换、毛玻璃顶栏面包屑、内联进度条、双向 Delta 条与堆叠比例条） |
| `daily_diff.py` | 严格配对交集 Diff 与回归门禁引擎（支持 8h 截断不完整运行隔离、根因迁移矩阵、Webhook 告警、输出 `daily-diff.{json,md,html}`，触发门禁可返回退出码 `4`） |
| `daily_trend_html.py` | 零 CDN 跨天趋势交互式 HTML/SVG 看板渲染器（准确率曲线、SUT commit 变更锚点、金标召回、根因分布与缓存命中率） |
| `daily_update.py` | 每日自动拉新引擎（`daily.sh update` 或 `DAILY_AUTO_UPDATE=true` 时在 `run` 前自动拉取最新 `mem_test_kit`、`agent-memory` `mem2.0` 及已启用竞品仓库并增量重装 venv，fail-closed） |
| `daily_prune.py` | 存储与后端自动清理引擎（默认 dry-run，基于 `MemoryStoreLifecycle.delete` 安全清理超期 Redis/ES/Milvus 集合与重型中间产物，永久保留精简报告） |
| `daily_report.py` | 固定 6 段单对象报告引擎（兼容 Agent Memory 与竞品，支持错题根因下钻与离线重建） |
| `failure_diagnosis.py` | 确定性标准证据匹配（含 provenance 合并链溯源）、金标召回率统计与 7 类错因自动归类引擎 |
| `daily_summary.py` | 当日多对象横向汇总对比报告引擎（消费各对象 `daily_eval_report.json`，输出 `daily-summary.{json,md,html}` 与差异题根因并排对照） |
| `response_transport.py` | 共享 SQLite LLM 响应缓存 + Embedding 逐条向量缓存 + `telemetry_scope` + 竞品 `CachedEmbeddingProxy` |
| `run.py` / `launch.py` / `deepseek_worker.py` / `daily_query.py` | 统一配置驱动的 Agent Memory 执行器与 worker（同时覆盖 `baseline` 与 `infer=false` 等配置组，支持 `MINI8_BACKEND_MODE`） |
| `competitors/memory_run.py` / `competitors/score.py` | 配置驱动的竞品执行与评分（接入共享 Embedding 缓存与分阶段耗时记录，非交互式密钥读取） |
| `daily.sh` | 每日执行薄封装脚本（自动补全 cron/launchd `PATH`，支持按日日志轮转） |
| `schedule_daily.sh` | 每日定时任务配置助手（支持 Linux/macOS `cron` 与 macOS `launchd`） |

## 快速使用

1. 准备本地环境配置（勿提交真实密钥）：

```bash
cp local-mini8/local.env.example local-mini8/local.env
# 在 local-mini8/local.env 中填入 MINI8_PROVIDER_KEY 及本地路径
```

2. 查看当日执行计划（不访问外部服务）：

```bash
bash local-mini8/daily.sh plan
# 如需本机 8 题快速冒烟查看计划：
MINI8_SAMPLING_CONFIG=sampling.yml bash local-mini8/daily.sh plan
```

3. 运行前只读健康检查（加 `--check-services` 可同时探测本地 Redis/ES/Milvus/Embedding 端口）：

```bash
bash local-mini8/daily.sh preflight
bash local-mini8/daily.sh preflight --check-services
```

4. 执行当日全套已启用配置组（或按对象/配置组筛选）：

```bash
# 运行 daily_suite.yml 中所有 enabled=true 的测试对象与配置组（默认 422 题 daily）
bash local-mini8/daily.sh run

# 仅运行指定测试对象或配置组
bash local-mini8/daily.sh run --subject agent_memory --config-group infer_false_keyword_top50
bash local-mini8/daily.sh run --target resurface__default_top50
```

5. 离线重建评测报告与跨天趋势（无需 API Key 或网络）：

```bash
# 重建单个测试对象的报告（同时兼容 local-mini8 与 master 原生 run_canonical_eval.py 产出的 jiuwen / resurface / mnemotree / starwing 运行目录）
bash local-mini8/daily.sh report --run-dir /path/to/reports/2026-11-30/agent_memory__baseline_top50

# 批量重建某一天所有测试对象的报告、当日索引、横向汇总对比报告及跨天趋势
bash local-mini8/daily.sh report --date-dir /path/to/reports/2026-11-30

# 单独离线生成/重建某天的多对象汇总对比报告（daily-summary.{json,md,html}）
bash local-mini8/daily.sh summary --date-dir /path/to/reports/2026-11-30

# 单独刷新所有保留报告的跨天趋势汇总
bash local-mini8/daily.sh trend

# 手动拉取最新 mem_test_kit、agent-memory (mem2.0) 及竞品仓库（加 --dry-run 只预览不改代码）
bash local-mini8/daily.sh update --dry-run
bash local-mini8/daily.sh update

# 预览超期（如超过 7 天）的后端索引与重型中间产物清理计划（默认 dry-run，只读不删）
bash local-mini8/daily.sh prune --keep-days 7

# 实际执行清理（安全删除超期 Redis/ES/Milvus 集合及 runtime/canonical-worker，永久保留 daily_eval_report.* / daily-summary.* / daily-trend.*）
bash local-mini8/daily.sh prune --keep-days 7 --apply
```

飞书日报使用控制台「环境 → 回归门禁与 Webhook 告警」里的开关。日评机部署[转发服务](../infra/mem2-feishu-report.service)后，在 Webhook URL 填 `http://127.0.0.1:18746/daily-report` 并保存。服务从 `/etc/mem2-feishu-report/notify.env` 读取报告根目录 `REPORTS_ROOT` 和群成员可访问的控制台基址 `CONSOLE_BASE_URL`，从权限为 `0600` 的 `/etc/mem2-feishu-report/webhook` 读取机器人地址（每行一个，修改后重启转发服务）。机器人可使用关键词“agent memory评测日报”或出口 IP 白名单。每次控制台定时批次生成汇总后，群消息显示 Agent Memory 提交号、任务状态、基线总正确率和该批次的 HTML 链接；回执和失败原因见 `journalctl -u mem2-feishu-report`。

6. 配置每日定时运行（支持本机 macOS `launchd` 与 Linux `cron`）：

```bash
# 仅预览 cron / launchd 配置（只读）
bash local-mini8/schedule_daily.sh show-cron
bash local-mini8/schedule_daily.sh show-launchd
bash local-mini8/schedule_daily.sh status

# Linux / macOS cron（默认每日 02:00，可用 DAILY_SCHEDULE_HOUR/MINUTE 覆盖）
bash local-mini8/schedule_daily.sh install-cron
bash local-mini8/schedule_daily.sh uninstall-cron

# macOS LaunchAgent
bash local-mini8/schedule_daily.sh install-launchd
bash local-mini8/schedule_daily.sh uninstall-launchd
```

7. 每任务独立 3-in-1 检索后端容器与 8h 软截止（Phase 44）：

```bash
# 本地构建双架构（amd64/arm64）Redis + Elasticsearch + Milvus 3-in-1 镜像
docker build -t agent-memory-daily-backends:v2 local-mini8/backend

# 启用每任务独立临时容器（跑完自动清理容器与临时卷、0 磁盘增长）、32 并发与 8h 软截止自动出报告
MINI8_BACKEND_MODE=ephemeral-docker MINI8_WORKERS=32 DAILY_MAX_WALL_HOURS=8 \
  bash local-mini8/daily.sh run

# 单次覆盖时限或保留原始后端数据卷（默认删卷，仅极端排障时加 --keep-backend-data）
bash local-mini8/daily.sh run --max-hours 8 --keep-backend-data
```

8. 回归门禁 Diff、跨天趋势看板与非 SUT 拉新容错（Phase 47）：

```bash
# 两次 Run 严格配对逐题根因 Diff（默认仅比较双方共同成功题，避免 8h 截断导致分母漂移；支持跨天回归或同晚默认 vs 新特性对比）
bash local-mini8/daily.sh diff \
  --base /path/to/reports/2026-12-01/agent_memory__baseline_top50 \
  --head /path/to/reports/2026-12-02/agent_memory__baseline_top50 \
  --out /path/to/diff-out \
  --max-score-drop-pct 2.0 --fail-on-regression

# 刷新所有历史报告的跨天趋势数据与交互式 SVG 看板（daily-trend.{json,md,html}）
bash local-mini8/daily.sh trend

# 自动拉新时允许非 SUT 仓库（kit/竞品）在本地干净且远端网络超时时降级告警并继续评测（SUT 与脏工作区仍 fail-closed）
bash local-mini8/daily.sh update --allow-stale-non-sut
```

### 通过 MCP 评测 Agent Memory

在插件流程画布顶部选择 **MCP 独立服务**，选好样本和实例后点击 **本机启动评测**。任务按历史分配的存储启动上游原生 Streamable HTTP 服务。客户端先执行协议握手和工具发现，再用 `memory_add` 写入、`memory_list` 清点、`memory_search` 检索。图上的模型、索引、执行引擎与命名插件配置由服务端装配。历史草稿默认使用 SDK。

执行机需安装当前上游的 MCP 可选依赖。从仓库根目录向独立运行目录安装，或用 `MINI8_MCP_DEPS` 指定已有目录。

```bash
uv pip install --python /Volumes/data1/agent-memory-daily-bench/env/venv/bin/python \
  --target work/mcp-deps 'mcp==1.27.2'
```

运行中的任务详情显示本机 MCP 地址和仅当前用户可读的连接文件。其他本机客户端可从文件取出 `endpoint`、`scope` 和 `bearer`，用 Bearer 认证接入该历史的服务。任务退出后关闭服务并删除连接文件。报告记录接入方式、实际发现的工具数和成功调用次数。模型缓存命中在报告第六节单列。
