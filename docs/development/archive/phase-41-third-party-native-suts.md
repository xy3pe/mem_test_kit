# Phase 41: 三个原生记忆引擎接入与指标验收

状态：ready

## 目标

复用 A/B/C 的冻结 daily-v1：94 histories、390 queries、四个 source、相同 history 内容、
family、AML Task Protocol 和真实 Search(100)。接入 Resurface、Mnemotree、starwingMem，
完成原生 Add→真实完成→Search→Answer/Judge→报告的验证。用户最新授权先跑满足条件的
Resurface、Mnemotree 全量测评；starwingMem 的 sparse 方案由用户最后决定，暂缓。

第一条用户链接是榜单；其中 Resurface 对应先前指定的 lilysttail/Resurface，不把榜单本身
当作 SUT。固定源码：

| kind | repository | commit |
| --- | --- | --- |
| resurface | https://github.com/lilysttail/Resurface | 2e56bdbc9908b3798b08fde87f03a17ef9e4bc7a |
| mnemotree | https://github.com/kurcontko/mnemotree | 6571649e7006bc30c721f708ca3336fbd9a9f196 |
| starwing | https://github.com/seuclkzsd/starwingMem | 66e299e027d4b57c57ce60a784b14627e699d4b9 |

## 边界与实施文件

- `evaluation/sut/third_party.py`：每个引擎独立进程，显式固定源码校验，原生服务/引擎
  装配、请求/响应映射和精确来源映射。禁止拷贝或改写上游检索算法。
- `evaluation/storage/sut_journal.py`：持久 scope、receipt、原生 ID→event/session、
  operation、observation。Add 前记录 running；异常或进程中断不自动重复非幂等操作。
- `evaluation/sut/service_backend.py`：实现现有 MemorySUT 协议、store 级生命周期与
  seal completion barrier、durable usage/spans、失败与降级，不以固定 sleep 判完成。
  Phase 42 已将原单进程操作锁替换为 store 级互斥和 ContextVar operation 归属。
- `evaluation/model_access/sut_embedding.py`：复用现有 EmbeddingCall 业务 attempt 与审计；
  native provider seam 注入，不改候选、排序、packing；provider usage 缺失明确保留。
- `evaluation/scripts/serve_memory_sut.py`：薄服务 CLI，按 kind 装配并校验固定 commit，
  HTTP 可鉴权；真实源码/依赖保存在未跟踪 work，不 vendoring。
- `evaluation/contracts/sut.py`、`sut_config.py`、`configs/sut.*.yml`：补 starwing、实际
  semantic 配置 hash 校验和 native identity 验证，禁止仅相信客户端配置。
- `evaluation/contracts/native_suts.py`：固定原生 source 与语义 schema，供 identity 和 service 共用。
- `canonical_job_worker.py`：分页读满 observation watermark、按 operation 归因 turn
  usage、完成时间与延时；检索成本合入相同审计/报告链路，禁止把 span 当 LLM attempt。
- `tests/unit/evaluation/...` 与 `tests/integration/evaluation/sut/...`：覆盖下述不变量。
- `docs/development/third-party-sut-comparison.md`：可执行安装、服务、冻结 selection、
  smoke、指标、正式运行准备与故障说明；同步最近 AGENTS 与 method source allowlist。

## 原生方法与完成语义

- Resurface 使用原生 Core 与官方 HTTP 同样的 normalizer/render，保留 keyword+dense、邻居候选、原生
  向量归一化、失败降级和 search backfill；embedding gate 沿用 Dockerfile 的 64。
  provider seam 可配置 OpenAI embedding；默认
  对比配置 BGE-M3/1024 并明确披露模型变化。seal 查 missing vectors；缺失是 degraded，
  不伪装 completed dense。ID 为 request#position 或 anchor#nbrequest#position，按实际
  回执映射；不猜文本来源。
- Mnemotree 使用 EvidenceEngine 与 aml_options，保留 8K packing、merge、neighbors、
  原生 source_ids 和原子 ingest，provider 使用 BGE-M3/1024、官方部署 batch=10、
  max_concurrency=8、o200k_base 与原生 1200/200 字符切块；内部重试由 Model Access
  独占。原生 add await 完成后才计 completed；系统 role 通过公开 Message 保留。
- 用户补充要求统一模型：三者均使用 BGE-M3/1024；内部生成模型若调用统一 Qwen3.8-Flash，
  Answer/Judge 沿用 A/B/C 的 GLM-5.2 与原 Prompt；全部关闭思考。
- starwing 使用原生 textual MemoryStore/服务配置，保留 16K packing、session channel、
  time annotation、digest 和 window tag。必须保留原生 sparse 权重 0.5；当前 BGE 网关
  只有 dense，不满足能力要求，创建 store 必须明确拒绝，禁止以空 sparse 或关闭通道替代。
  之前 w_sparse=0 的 smoke 已被本要求取代，不能视作正式接入验收或完整对比结果。
  待用户决定兼容的向量服务后再恢复该引擎验收。原生缓存/归一化与索引逻辑保留。查询 msg_ids 映射到 canonical
  event/session，返回 content/排序不变。原生延迟建索引由 seal 等待 UserMem.rebuild 完成，
  其模型/CPU 时间计入构建；进程恢复从持久 Adds 恢复原生状态，不重新发 Add 计费。
- 每个 store 都有独立原生持久资源；明确删除只针对自身资源，保留成功 store。
- 传入 role/content/time 完全一致；不删空消息，原生拒绝/忽略需记录，不能修改题面规避。
- 模型：内部 LLM 如启用使用 Qwen3.8-Flash、thinking disabled；Answer/Judge 沿用
  A/B/C 的 GLM-5.2、thinking disabled 与各 source 原协议。无生成调用时明确 0 calls。

## 必须证明的不变量

1. 固定 commit、输入内容、Top100、selection/query/history 绑定可核验；模型配置进入
   semantic hash，endpoint/token/timeout 不污染 method identity。
2. 每次 Add 具有 durable receipt，同 request 不重复 native write；不同 payload 拒绝；
   中断结果 uncertain，恢复不可把它当已成功或自动重发。
3. seal 等实际同步或延迟任务结束；只在 observation 持久化后发布 completed/degraded。
4. 来源映射支持窗口、多来源、重复邻居；缺证据为 unavailable，不以文本相似推断。
5. 每次模型 attempt 的 usage、cache、失败、elapsed 独立；span 不重复计费；分页超过
   1000 条不能截断；watermark 未齐 fail closed。
6. 保存完整 native response、返回项顺序、短缺原因、Top100、provider usage、构建/检索
   wall 与原生阶段耗时，使用同一 tiktoken 0.12.0/cl100k_base 统计最终上下文。
7. 四数据集均执行 native smoke；模型用本地 mock 验证可重复协议，真实 BGE 与
   Answer/Judge provider smoke 单独验收与披露，不能把 mock 结果当真实评分。
8. 新配置与 CLI 可直接运行；真实原生服务集成覆盖重启、鉴权、失败、删除、使用量和
   canonical worker 的 QA/report，不以 FakeSUT 代替三个真实引擎验收。
9. Resurface/Mnemotree 在相同输入与确定性模型响应下，与固定源码的官方服务入口
   逐项比较返回 ID、内容、顺序、score，覆盖长消息、邻居、多会话、时间和原生预算。
   store receipt、监测、seal barrier 不得改变原生检索结果。question_only 是 A/B/C
   已冻结的统一输入合同，不注入选项；各项目收到该请求后的内部策略保持官方默认。
10. Add 报告从每个 history 的完整 `usage` 汇总；该字段包含失败 attempt 和 deferred
    build，用 turn 列表汇总会遗漏失败调用，且不得再次叠加 deferred usage。回归测试覆盖
    成功 history 的 deferred 成本与失败 history 的已观测/缺失 usage；已封存部署不原地修改。
    HTTP history worker 在首次 Add 前建立成本记录，首次 Add 抛错时也读取 durable
    observation 并记录失败墙钟时间，不能因尚无成功 turn 而丢失整次失败的成本。

## 本地全量运行

仅 Resurface/Mnemotree。先通过对照测试与真实四源 smoke，再从当前代码制作独立 clean
Git snapshot，使用固定 commit 的不可变部署；不提交、暂存或覆盖用户工作区原有改动。
每个引擎新建 94-history store、独立 RunStore 和 artifact，复用原四源 390-query selection、
GLM-5.2 Prompt 和共享 Gateway。先 Resurface、再 Mnemotree；两者都不需要 sparse。
正式入口保持 `run_canonical_eval.py` 和身份校验，不把 smoke 扩成未经封存的全量路径。

## 验证与回滚

按根 AGENTS 的 uv/Python 3.11 固定 SUT 环境运行定向 unittest；上游服务在独立 uv
环境按固定 commit/依赖安装，避免不同 numpy/tiktoken 版本互相覆盖。所有 live smoke
使用 work 下独立目录，禁止改写 A/B/C store/report。失败时保留 journal/audit 与现场；
关闭独立服务后删除仅该 smoke 自有 store，回滚源码无需迁移现有 A/B/C。

## 完成记录

Resurface/Mnemotree 接入与真实四源 smoke 已完成，官方入口与 adapter 的 ID、内容、排序、
score 对照通过。相关定向 unittest 最新 88 项通过；全量 650 项有 2 failures、4 errors、13 skipped，
失败集合仍为现有 competition API/aml_adapter、rerank fixture 与缺失 LongMemEval sample60。
新增 HTTP 错误脱敏回归，避免 422 暴露 provider 响应内容。
真实上游进程集成还覆盖 provider HTTP 400：Resurface 保留原生词法写入并发布 degraded，
缺向量与失败 attempt 可审计；Mnemotree 保留原子 ingest 失败且不自动重 Add。两者都不
把缺失 usage 补零，也不对不可重试的 400 增加业务 attempt。
补充非对象 JSON 响应覆盖：现有 HttpResponse 协议校验与 provider observation 已能保留
failed/missing 记录，不需要修改实现。上述新增测试均不改写运行中的 sealed deployment。
失败 Add 成本复核补充两个回归：首次 Add 失败仍创建成本记录并读取持久 observation；
报告使用完整 history usage，保留失败成本且不重复累加 deferred。修复前测试均能复现
遗漏，修复后 launcher、report、comparison、native service、HTTP contract 共 46 项通过。
相关报告修复通过新的不可变部署进入尚未启动的引擎；运行中部署保持封存。

原“所有公开操作串行”实现已由 [Phase 42](phase-42-native-sut-observation-concurrency.md)
替换：同一 store 继续互斥以保持写入和生命周期顺序，不同 store 可并行进入原生引擎；
operation 使用 ContextVar 传播到 asyncio task/provider thread，全部 observation 和最终 span
提交后才返回。该并发改造只影响新代码构建的新 release，不改写正在运行的部署。

已验证统一 BGE-M3/1024、GLM-5.2 thinking disabled、无 reasoning_effort、沿用 A/B/C
关闭 max_tokens 的有效配置和原 Prompt。32 Add/4-query 的两个真实 smoke 均成功，报告
hash、完成状态、provider usage、上下文 token、完整来源与延时均已核验。原生算法不增加
生成式组件，构建 LLM 为零调用；Resurface 独立 storage-only 延时仍 unavailable。

全量运行的授权范围为 Resurface → Mnemotree，使用新 sealed deployment、独立 stores、
RunStore/artifact，完整复用冻结 94 histories / 390 queries / 41738 Add events。当前阶段
只交付实际运行，不将未完成结果记作验收；完整分数以最终 canonical report 为准。

starwingMem 保留官方 sparse 权重，当前 dense-only 接口不可用，已显式阻断服务启动。
之前关闭 sparse 的 smoke 不满足最新要求；待用户决定 sparse 服务后完成其余验收。
因此本 Phase 维持 ready，不标记三引擎全部 implemented。
