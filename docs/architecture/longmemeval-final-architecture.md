# LongMemEval 最终目标架构

状态：canonical architecture，已冻结第一版目标架构。
版本：1.1。
适用范围：LongMemEval formal full-stack、feature comparison、retrieval-first、
hybrid-oracle、QA replay、warm-cache 并行 comparison 和失败恢复。

本文是后续开发唯一应引用的目标架构。历史方案：

以下材料位于开发机 `.assistant-artifacts/`，不纳入 Git，仅用于决策追溯：

- 方案 A：`.assistant-artifacts/longmemeval-architecture-design.md`
- 方案 B：`.assistant-artifacts/longmemeval-target-architecture.md`
- A/B 整合蓝图：`.assistant-artifacts/longmemeval-architecture-integration-plan.md`
- 架构及 open-question 回复：作为本文决策来源，不再作为并行目标架构

具体实施顺序、文件级改动、测试和验收见：

- `longmemeval-implementation-plan.md`

## 1. 目标与范围

### 1.1 架构目标

系统需要同时支持：

| 模式 | 目标 | 执行范围 | 结果性质 |
| --- | --- | --- | --- |
| formal full-stack | 生成正式 500 题结论 | build、retrieve、answer、judge、report | 正式分数 |
| feature comparison | 验证 JiuwenMemory 新记忆特性相对 baseline 的增益 | 固定其他方法变量，仅改变目标 feature | 正式对比 |
| retrieval-first | 低成本 prompt 调优和召回诊断 | build、retrieve、session metrics，可选 QA gate | 诊断信号 |
| hybrid-oracle | 只重抽 answer session，其余复用 baseline | 完整 haystack、完整检索、目标 session 新抽取 | 诊断信号 |
| qa-replay | 在固定 construction/retrieval 产物上重跑问答 | answer、judge | 标记 replay 来源的子链路结果 |
| resume | 失败恢复、Stage/job 续跑 | 缺失或失效 Stage | 原方法论的结果 |
| parallel comparison campaign | 并行验证 baseline、feature 和 prompt variant | 多 run 独立执行，共享 Gateway/cache | 分离的 run 结果和 campaign 汇总 |

核心目标：

1. 消除 LLM proxy、SDK、operator 和 run 层的隐藏重试叠乘。
2. 让一个 logical call 的 business attempts、proxy requests 和 upstream requests 可精确计数。
3. 跨 run 复用稳定的 extraction model response，减少约 12 万次重复抽取调用。
4. 用确定性 session 级检索指标加速 prompt 调优。
5. 将方法论身份、部署身份、运行策略和瞬时状态分离。
6. 通过 RunStore、artifact 和事件实现可恢复、可归因的运行。
7. 保持 formal 结果与 probe/replay 结果严格隔离。
8. 在 warm cache 上支持多个受控 run 并行执行，同时保持 run 状态、结果和资源额度隔离。

### 1.2 关键指标

| 指标 | 定义 | 目标 |
| --- | --- | --- |
| `run_wall_seconds` | run 正式执行墙钟时间 | 持续降低 |
| `sample_p50/p95_seconds` | 单 sample 耗时 | 降低尾延迟 |
| `logical_calls` | 业务逻辑需要的模型调用数 | 由协议决定 |
| `business_attempts` | 业务 wrapper 发起的 attempt 数 | 有界、可解释 |
| `upstream_requests` | gateway 实际发往 provider 的请求数 | 每个 attempt 最多 1 |
| `cache_hit_rate` | cache hit / 可缓存请求 | baseline 复跑接近 100% |
| `retry_amplification` | upstream requests / logical calls | 接近 1 |
| `content_policy_rate` | 内容安全终态样本比例 | 可观测且不重复调用 |
| `parse_failure_rate` | 响应协议失败比例 | 可归因到 session |
| `result_equivalence` | cache/replay 与原始产物差异 | 无未解释差异 |
| `sample_completion_rate` | 达到正式终态的样本数 | formal 目标 100% |

### 1.3 Non-goals

- 不拆成多个微服务。
- 不引入 Kafka、Postgres、Redis 集群、Kubernetes 等新基础设施。
- 不在第一版跨 run 复用 construction、dedup/index 或 retrieval artifact。
- 不做在线 LRU、TTL、自动迁移或静默缓存淘汰。
- 不双读旧 `run_fingerprint`，不迁移旧 run 状态。
- 不为旧代理 retry、prompt 分类和配置字段保留兼容层。
- 不把 retrieval-gated、hybrid 或 replay 分数冒充 formal full-stack 分数。
- 不重写 JiuwenMemory 内核，不修改官方仓库；适配位于 evaluation overlay。

## 2. 现状约束与问题诊断

本章吸收真实代码、远程 `mem2-lme` 部署和只读运行快照。远程实际部署 commit：

```text
88ebf7b6a5f7cd28fbb0dd03cff4e15cd7a2a0f
```

### 2.1 数据与吞吐事实

冻结 LongMemEval-S-cleaned：

- 500 题。
- 23,867 个 haystack session。
- 124,366 个 `dialogue_turn` 输入。
- 单 run 内按内容、session id、日期去重后，约 123,350 个唯一 extraction 输入。
- 单 run 内重复输入仅 1,016 个，占 0.82%。
- extraction cache 的主要收益来自后续 feature/prompt/恢复 run，不是单 run 内去重。

历史运行快照：

- 163 个 sample 目录、419 个 attempt 目录；112 个 sample 完成，19 个失败。
- 113 个成功 attempt 保存完整 artifact，其中捕获 47,877 次 extractor 调用。
- 内容安全 400 出现在 33 个 sample、98 个 attempt 中，共 534 次。
- LLM proxy audit 有 126,248 次 429 限流事件、22 次额度耗尽事件。
- 179,787 次最终成功请求中，119,357 次被归为 `other`，60,430 次归为 `dedup`；
  说明代理的 prompt category 无法可靠识别 extraction。
- 2026-10-20 后 4 key、全局 20 并发阶段，29.95 小时内 67,101 次业务请求、
  67,577 次上游尝试、446 次 429，key 数量和调度会直接影响吞吐。
- 历史 429 body 显示单 key `max_parallel_requests=10`，不是系统全局并发限制。
- 当前 proxy audit 的 elapsed 混合排队、调度和 retry，不能作为纯 upstream 耗时。

### 2.2 模块级问题诊断

| 问题 | 影响 | 涉及模块 | 证据 | 最终架构解决方式 |
| --- | --- | --- | --- | --- |
| 代理读取 prompt 分类请求 | category 统计不可靠，业务语义泄漏到代理 | `unified_chat_proxy.py` | extraction 大量被归为 `other` | 业务层显式 stage/cache profile |
| 代理修改 model/reasoning/max-token | 最终输入不透明，cache key 不可信 | `unified_chat_proxy.py` | 代理执行 payload 注入 | Model Access Adapter 构造最终 payload |
| 代理内部 retry | 一个业务请求变成多次上游请求 | `unified_chat_proxy.py` | 最多重试 12 次、1800 秒 | Gateway 单次转发 |
| SDK 隐式 retry | 上游请求数不可见 | `OpenAILLM`、`OpenAIEmbedder` | 未显式 `max_retries=0` | SDK retry 固定为 0 |
| operator 内部 retry | 与 proxy/SDK/run retry 叠乘 | extractor/abstractor/associator/classifier | 默认 retry 3 | operator 网络 retry 固定为 1 |
| sample retry/recovery 重复终态错误 | 内容安全和解析错误被无意义重跑 | run shard/attempt 逻辑 | 内容安全 sample 反复出现 | 业务 typed failure + 终态规则 |
| 业务日志缺统一字段 | 无法定位 sample/session/stage | proxy audit、extractor 日志 | 代理不知道 sample/session | 业务 attempt audit |
| proxy elapsed 混在一起 | 无法定位等待与真实上游耗时 | `unified_chat_proxy.py` | 包含 admission/key/retry | 拆分 business/admission/upstream |
| 单一 `RUN_FINGERPRINT` | 运维变化误触发新方法论 run | `start_nightly.sh` | commit、目录 hash、endpoint、attempt 混入 | 四层身份模型 |
| runner 直接访问 SUT 私有结构 | 内核升级导致 runner 脆弱 | `harness.py` | `_api._engine._retriever`、monkey patch | SUT Adapter + observer hook |
| BGE proxy 内部 backoff | embedding 重试不可控 | `cloud_bge_proxy.py` | `(0, 2, 10, 30, 60, 120)` 秒 | embedding business wrapper 统一重试 |
| 相同 extraction 输入重复调用 | 后续 run 浪费请求和成本 | 官方 extractor 链路 | 123,350 个唯一输入 | extraction response cache |

### 2.3 当前真实调用链与重试叠乘

实现后的正式调用链：

```text
start_nightly.sh
-> launch.sh
-> gateway.llm_gateway / gateway.embedding_gateway
-> evalctl scheduler init/enqueue
-> scheduler_worker.py
-> run_e2e_eval.py
-> evaluation.control.sample_pipeline
-> evaluation.model_access -> local Gateway -> upstream
-> evaluation.sut JiuwenMemory
-> evalctl scheduler finalize
```

历史问题中的 operator/SDK/proxy 三重 retry、shell shard recovery 和 affinity 内存队列均已从新正式路径删除；
旧 sealed deployment 仍按其冻结代码运行，不迁移到新状态源。

再叠加 sample attempts 和 recovery，一个逻辑调用可能变成：

```text
logical call
* operator retry
* SDK retry
* proxy retry
* sample attempt
* recovery round
```

最终链路必须是：

```text
Stage
-> business logical call
   -> business attempt 1
      -> one proxy request
      -> cache hit or one upstream request
   -> typed success/failure
   -> optional business attempt 2
```

### 2.4 当前部署约束

- LLM 单 key 最大并行请求数为 10。
- LLM key 有 RPM 和日配额限制。
- BGE 只有 token 级 RPM 2000、TPM 500000，无每日额度。
- BGE 401 是 token 过期，403 是模型权限问题，429 是 RPM/TPM 限流，
  503 是过载，504 是上游超时。
- LLM 与 BGE 并发、限流、key pool 必须分开。
- 远程通过 `ssh mem2-lme` 运维，升级必须可暂停、drain、新 attempt 和回滚。
- 当前 shell、pid 文件、marker 和日志共同承担状态，不能直接作为新架构状态源。

## 3. 总体架构与职责边界

### 3.1 架构结论

采用：

> 模块化单体评测控制面 + 双进程模型网关 + 文件 artifact + SQLite RunStore。

不采用一次性微服务化。

```text
┌───────────────────────────────────────────────────────────────────────┐
│ Control Plane                                                         │
│                                                                       │
│ CLI / evalctl                                                         │
│   -> Spec Compiler                                                    │
│      -> Method Registry                                               │
│      -> method_manifest / runtime_profile / experiment spec           │
│   -> Campaign Controller                                              │
│      -> active-run admission / per-run worker budget / fairness       │
│   -> Run Controller                                                   │
│      -> identity check / preflight / resume / finalize / doctor       │
│      -> RunStore SQLite                                               │
└───────────────────────────────┬───────────────────────────────────────┘
                                │ immutable run plan
┌───────────────────────────────▼───────────────────────────────────────┐
│ Data Plane                                                            │
│                                                                       │
│ Scheduler                                                             │
│   -> Sample Job -> Stage DAG -> Stage Executor                        │
│                                  ├─ Dataset Adapter                   │
│                                  ├─ SUT Adapter -> JiuwenMemory       │
│                                  ├─ Model Access Adapter              │
│                                  └─ Artifact Store                    │
└───────────────────────────────┬───────────────────────────────────────┘
                                │ final request + correlation
┌───────────────────────────────▼───────────────────────────────────────┐
│ Model Infrastructure                                                  │
│                                                                       │
│ LLM Gateway process               Embedding Gateway process           │
│   -> response cache                 -> token admission                │
│   -> global/per-key admission       -> RPM/TPM admission              │
│   -> key lifecycle                  -> single upstream forward         │
│   -> single upstream forward                                          │
│             │                                │                         │
│             └──────────────┬─────────────────┘                         │
│                            ▼                                           │
│                    Upstream providers                                  │
└───────────────────────────────────────────────────────────────────────┘

Cross-cutting: Event Store / Metrics / Reporter / Runtime config / Secret files
```

### 3.2 分层职责

| 层 | 负责 | 不负责 | 向上接口 | 主要状态 |
| --- | --- | --- | --- | --- |
| Method Registry | prompt、协议、模型语义参数、allowlist | 进程、key、retry | `resolve(method_id)` | method definition |
| Spec Compiler | 合并 experiment/method/runtime，生成 run plan | 执行 Stage | `compile(spec)` | manifest/provenance |
| Campaign Controller | 多 run admission、per-run worker budget、公平性和 campaign 汇总 | token/key 调度、sample 内业务逻辑 | `start/status/pause/drain` | campaign/run allocation |
| Run Controller | preflight、resume、pause、drain、finalize、doctor | sample 内业务逻辑 | `start/resume/stop/status` | run/sample 状态 |
| Scheduler | sample job 分配、lease、背压、优先级 | LLM 调度、评分 | `enqueue/claim/cancel/drain` | job/worker 状态 |
| Stage Executor | 执行 Stage DAG、checkpoint、错误映射 | provider key 调度 | `execute(sample_plan)` | stage execution |
| Dataset Adapter | 标准化 LongMemEval 输入 | 评分、检索 | `materialize()` | 不可变 dataset artifact |
| SUT Adapter | JiuwenMemory 公共接口和 observer hook | retry、评分、prompt 分类 | `write/list/inspect/recall/observe` | SUT scope state |
| Model Access Adapter | payload、attempt、timeout、backoff、语义日志 | key/RPM/TPM、上游缓存 | `call_llm/call_embedding` | business attempt |
| LLM Gateway | LLM 单次转发、key pool、准入、响应缓存 | prompt、业务 retry、内容安全解释 | OpenAI-compatible HTTP | key/cache/admission |
| Embedding Gateway | embedding 单次转发、token pool、RPM/TPM | embedding 业务解析、retry | embeddings HTTP | token/admission |
| Artifact Store | 不可变 Stage 产物和 hash | 业务判定 | `put/get/validate` | artifact manifest |
| RunStore | state projection、event table、lease | 大对象存储 | `transaction/query/replay` | run state/events |
| Reporter | 聚合指标和报告 | 执行写路径 | `report/status` | derived view |

依赖方向固定：

```text
Campaign Controller -> Run Controller -> Scheduler -> Stage Executor
Stage Executor -> SUT / Model Access / Artifact
Model Access -> Gateway -> Provider
Reporter -> RunStore / Event / Artifact
```

禁止：

- Gateway 读取 Method Registry 或 RunStore。
- Gateway 根据 prompt 猜 stage。
- Scheduler 直接调用 provider。
- SUT Adapter 发起业务 retry。
- Metric 自行构造模型请求。
- Reporter 通过 grep 日志判断 run 完成。

### 3.3 核心对象与不变量

多 SUT 比较沿用同一 canonical 输入、Task Protocol 与 Reporter，厂商差异局限在
`evaluation/sut`：JiuwenMemory、Resurface、Mnemotree、starwingMem 各自固定源码。
第三方通过 `mem-eval-sut-v1` HTTP 暴露 identity、create/add/seal/status/search/observations/delete。
服务 identity 必须匹配 MethodManifest 的 SUTSpec；原生配置、模型、输入映射进入方法身份，
endpoint、token、timeout 与并发独立。统一模型配置下 starwing 的 sparse 通道显式关闭。

原生 receipt、source ID 映射和 observation 由 `storage.sut_journal` 持久化；模型 attempt
由 `model_access` 记录，CPU/原生 span 不重复计费。输入关闭后 seal 等真实 eager/lazy
构建结束并发布 observation watermark；worker 分页读满后才接受完成。中断中的写入
明确 uncertain，不自动重 Add。原生短缺、降级与不可用指标显式披露，禁止补齐或伪造零值。

```text
Campaign
  -> Run
     -> SampleJob
        -> SampleAttempt
           -> StageExecution
              -> LogicalModelCall
                 -> BusinessAttempt
                    -> ProxyRequest
                       -> CacheHit | UpstreamRequest
```

必须始终满足：

```text
logical_calls >= business_attempts
business_attempts == proxy_requests
proxy_requests >= upstream_requests
cache_hit => upstream_requests == 0
```

一个 business attempt：

- 只调用一次本地 gateway。
- 不因 429、quota、auth、5xx 在 gateway 内自动换 key 重发。
- 由业务层决定是否创建下一 attempt。
- cache hit 也算一次 business attempt，但不产生 upstream 请求。

### 3.4 Gateway 拓扑与配置

第一版冻结为两个独立进程：

```text
eval-run
  ├─ llm-gateway
  │    ├─ LLM listener
  │    ├─ LLM key pool
  │    ├─ LLM global/per-key admission
  │    └─ LLM response cache
  └─ embedding-gateway
       ├─ embedding listener
       ├─ embedding token pool
       ├─ embedding RPM/TPM admission
       └─ single forwarding
```

共享：

- 代码仓库。
- 配置 schema 和 hot-reload watcher。
- event/metrics 字段。
- `evalctl` 运维入口。
- provenance schema。

独立：

- OS process、端口、thread pool。
- key/token pool。
- limiter。
- state/audit/log 文件。
- health、drain 和重启。
- 配置文件。

配置文件：

```text
runtime/llm-gateway.json
runtime/embedding-gateway.json
runtime/gateway-manifest.json
```

规则：

- 两个 provider 配置独立原子替换。
- watcher 只读取自己的文件。
- 一个配置错误不影响另一个 provider。
- policy manifest 是汇总视图，不是热更新事实源。
- 两个 provider 的更新允许 partial success，但必须返回各自结果。

控制命令：

```text
evalctl gateway status --manifest runtime/gateway-manifest.json
evalctl gateway config llm --manifest runtime/gateway-manifest.json --file runtime/llm-gateway.json
evalctl gateway config embedding --manifest runtime/gateway-manifest.json --file runtime/embedding-gateway.json
evalctl gateway scale llm --manifest runtime/gateway-manifest.json --max-upstream-concurrency 20
evalctl gateway scale embedding --manifest runtime/gateway-manifest.json --max-upstream-concurrency 128
evalctl gateway drain llm --manifest runtime/gateway-manifest.json
evalctl gateway drain embedding --manifest runtime/gateway-manifest.json
evalctl gateway drain all --manifest runtime/gateway-manifest.json
```

### 3.5 身份与代码归属

四层身份：

| 身份 | 表达内容 | 变化条件 | resume 影响 |
| --- | --- | --- | --- |
| `method_fingerprint` | 方法论、prompt、模型输入/输出语义 | 方法变化 | 必须新 run |
| `runtime_deployment_id` | 代码、拓扑、非热更新部署契约 | 部署变化 | 重启或新 attempt |
| `runtime_policy_revision` | 可热更新策略 | 每次合法热更新 | 不阻断 resume |
| `runtime_state_snapshot` | key/队列/inflight 瞬时状态 | 持续变化 | 不参与 resume |

进入 `method_fingerprint`：

- dataset adapter。
- prompt 模板和组装代码。
- LLM payload 构造代码。
- stage 到 request contract/cache profile 的映射。
- embedding 请求构造代码。
- SUT 方法 allowlist。
- 影响 write/recall 输入、时间、scope、metadata 的 adapter 代码。
- 其他会改变模型输入或响应解释边界的代码。

不进入 `method_fingerprint`：

- retry、deadline、backoff、错误分类。
- proxy 转发、调度和 key 生命周期。
- SQLite cache reader/writer。
- 日志、metrics、observer-only instrumentation。
- 不改变返回值的 artifact serializer。
- endpoint、并发、key、attempt、scheduler 和 run 状态。

`request_contract_version` 只描述协议 schema，不能替代代码 allowlist。必须执行：

```text
method source materialize
-> explicit allowlist
-> file/function hash
-> canonical method manifest
-> method_fingerprint
-> golden payload snapshot test
```

代码未拆分前，任何可能影响最终 payload 的文件保守地整体进入 method allowlist。

### 3.6 源码、发布与运行状态边界

第一版继续使用一个 Git 仓库作为全部评测代码、测试、部署脚本、配置 schema
和实施文档的唯一来源。当前不需要拆分代码仓库、配置仓库和运行数据仓库；
只有出现独立权限域或独立发布节奏时再拆分。

| 内容 | 进入 Git | 规则 |
| --- | --- | --- |
| 评测代码、Gateway、Scheduler、Runner | 是 | 只从已提交 commit 发布 |
| 测试、数据库迁移、锁文件 | 是 | 与应用代码同版本发布 |
| 部署脚本、进程拓扑、listener/route 契约 | 是 | 纳入 deployment contract hash |
| 配置 schema、默认值、脱敏模板 | 是 | 示例和 schema 可审计 |
| 架构、实施和运维文档 | 是 | 与对应代码改动同 PR 更新 |
| 实际 API key、token、secret | 否 | 只从 secret file 或 env 注入 |
| 活跃 runtime policy 和瞬时 state | 否 | 写入 runtime 文件、RunStore 和 audit |
| SQLite cache、RunStore 数据库 | 否 | 位于持久化运行目录 |
| run artifact、日志、报告、临时文件 | 否 | 位于 artifact/run 数据目录 |
| 大数据集正文 | 否 | Git 只保存来源、版本和 SHA256 |

发布规则：

1. `develop` 是集成分支；正式发布使用受保护分支上的完整 commit SHA 或 release tag。
2. formal run 只接受 clean working tree。`git status --porcelain` 非空、commit 不明确或
   部署 contract 无法验证时拒绝启动。
3. 每个版本部署到按 commit 标识的不可变目录，例如
   `releases/<git_sha>/`；运行中的 sealed deployment 不接受 `git pull`、checkout
   或手工改源码。
4. 新 run 固定到不可变 release；切换版本通过切换部署指针并启动新 attempt 完成。
5. key、并发、cooldown 等热更新写入 runtime policy；每次生效记录
   `runtime_policy_revision` 和 `runtime_state_snapshot`，不通过修改 Git 工作区完成。
6. 需要成为后续默认值的配置必须修改仓库中的模板或默认值并提交；不允许把远程
   dirty workspace 当作正式配置。
7. 每次 formal run 的 manifest 至少记录 Git commit SHA、release contract hash、
   dirty 状态、runtime deployment id 和实际 policy revisions。

## 4. 关键流程设计

### 4.1 Formal full-stack run

```text
触发条件：启动 formal run
参与组件：Spec Compiler、Run Controller、Scheduler、Stage Executor、Model Access、Gateway
输入：ExperimentSpec、MethodManifest、RuntimeProfile、Dataset
输出：RunStore、artifact、事件、报告
```

流程：

1. 校验 release identity、method、runtime 和 dataset schema。
2. materialize method source，计算 `method_fingerprint`。
3. 计算 `runtime_deployment_id`。
4. 判定新建、resume 或拒绝。
5. 启动或复用两个 gateway。
6. 执行环境 preflight。
7. 可选 sample 0 业务 preflight。
8. Scheduler 分发 sample。
9. Stage DAG 生成不可变 artifact 和 RunStore 记录。
10. Finalizer 校验 artifact、blocked/infra-deferred 和 manifest。
11. Reporter 生成正式报告。

### 4.2 Stage DAG

```text
RunPrepared
-> DatasetMaterialized
-> SampleScopePrepared
   -> SessionExtraction(session_id)
      -> CandidateParsed(session_id)
   -> CandidateAggregated
   -> MemoryBuilt
   -> DedupApplied
   -> EmbeddedIndexed
   -> RetrievalExecuted
      -> AnswerGenerated(cutoff)
         -> JudgeEvaluated(cutoff)
   -> SampleFinalized
-> RunFinalized
```

粒度：

| Stage | 粒度 |
| --- | --- |
| RunPrepared / DatasetMaterialized / RunFinalized | run |
| SampleScopePrepared / CandidateAggregated / MemoryBuilt / DedupApplied / EmbeddedIndexed / SampleFinalized | sample |
| SessionExtraction / CandidateParsed | session |
| RetrievalExecuted | query |
| AnswerGenerated / JudgeEvaluated | query + cutoff |

第一版跨 run 复用只允许 extraction model response。Stage checkpoint 只用于同一 run 恢复。

### 4.3 Preflight、Scheduler 与收尾

Preflight 使用正式 sealed run 的身份、Gateway、Stage pipeline 和 artifact schema；它不是独立 probe run。

默认流程：

1. Gateway、Redis、ES、Milvus 健康检查和 reasoning probe 完成。
2. 只向 RunStore scheduler enqueue sample 0，并以 1 个 worker claim。
3. sample 0 通过 retrieval health、attempt validation、canonical sample publish 后，task 保持 succeeded。
4. enqueue 全量 sample set；sample 0 的 job 因 idempotency 不重复。
5. scheduler worker pool 执行其余 sample，`evalctl scheduler finalize` 等待 terminal 后严格验收。

`--skip-preflight=true` 只跳过上面的独立 sample-0 预检。Gateway/后端健康检查和 reasoning probe 仍执行，全量调度仍包含 sample 0。
Preflight 产生的正式 artifact 只采纳一次；运行策略变化不会改写 method fingerprint，失败重试由 scheduler attempt 记录。

### 4.4 LLM 请求路径

业务请求头：

```text
Authorization: Bearer <local-token>
X-MemEval-Correlation-Id: <uuid>
X-MemEval-Cache-Profile: <allowlisted-profile-or-empty>
X-MemEval-Request-Timeout-Ms: <remaining-budget>
```

Gateway 响应头：

```text
X-MemEval-Cache-Status: hit|miss|bypass
X-MemEval-Key-Id: <opaque-id>
X-MemEval-Key-State: active|cooling|quota_exceeded|auth_exhausted
X-MemEval-Admission-Wait-Ms: <number>
X-MemEval-Upstream-Elapsed-Ms: <number>
X-MemEval-Scheduler-Reason: <machine-readable>
```

正常路径：

```text
business attempt
-> POST local LLM gateway
   -> validate headers
   -> cache lookup
      -> hit: return normalized cached response
      -> miss:
         -> global admission
         -> key selection
         -> one upstream request
         -> update key state
         -> best-effort cache write
         -> return upstream response
-> business response validation
-> success or next business attempt
```

### 4.5 Response cache hit / miss

Cache profile 由业务调用点显式提供（统一为 `exact-chat-v1`），不允许 prompt 推导；未知或历史
UUID profile 均 fail-closed 返回 HTTP 400 `unknown_cache_profile`。

hit：

1. 校验 profile（仅 `exact-chat-v1`）。
2. 构造完整 canonical request key（不做 UUID 改写或正文替换）。
3. SQLite point lookup。
4. 原样返回 cache response。
5. 不申请 limiter、不选 key、不占 RPM/TPM、不访问上游。

无论 cache row 是否带有 prompt/input 维度索引，命中判断都只能来自第 2 步的完整 canonical
request key。禁止先按 system prompt 或 user input 查到候选后直接返回缓存响应。

miss：

1. 正常 admission 和单次转发。
2. 校验响应是否允许写（拒绝写入或队列丢写时在审计行显式记录 `cache_write_rejected`）。
3. writer queue best-effort 写入。
4. 写失败或丢写不影响当前响应，但必须记录完整性状态。

允许写：

- 显式声明 `exact-chat-v1` 且响应满足 2xx、合法 JSON 对象、非空 `choices[].message.content`、非
  `length`/`content_filter` 的请求（涵盖 extract、dedup、merge、query_rewrite、answer、judge）。

不允许写：

- 错误（非 2xx）、空字符串、截断（`length`）、`content_filter`、非 JSON 响应体。
- `local-mini8` 传输层额外拒绝未通过阶段 `protocol_issue` 校验的响应。

### 4.6 Token 生命周期

```text
ACTIVE
  ├─ 429 rate limit -> COOLING -> ACTIVE（冷却到期）
  ├─ 429 quota marker -> COOLING -> ACTIVE（冷却到期）
  ├─ 401 / 403 -> COOLING -> ACTIVE（冷却到期）
  └─ 人工删除 -> DRAINING -> REMOVED
```

LLM：

- 任意 429（含 `budget_exceeded` / `budget has been exceeded`）：cooling，原样返回 429。
- 401/403：cooling，原样返回上游响应。
- 冷却到期后 key 自动回到 active；LLM 不存在永久 quota 或 auth 失效状态。
- 启动或热加载发现历史 `quota_exceeded`、`probing`、`exhausted`：迁回 active。
- 500/503/504/网络：不改 key 生命周期，由业务处理。
- 新 key 立即加入；删除 key 先 drain。

Embedding：

- 429 只表示 RPM/TPM 限流，不进入 quota recovery。
- 401 token 过期；403 当前 token/model 无权限。
- 404 路由/模型配置错误；503/504 服务过载或超时。
- 非法向量响应是协议失败，代理不重试。

### 4.7 错误与重试

| 错误 | 识别层 | 默认动作 | 重发原请求 |
| --- | --- | --- | --- |
| 429 rate limit | 业务 + gateway state | 立即下一 business attempt | 是，下一 attempt |
| 429 quota | 业务 + gateway state | 下一 attempt；全池则 infra-deferred | 是，下一 attempt |
| 401/auth 403 | 业务 + gateway state | 下一 attempt；全池失败 terminal | 是，下一 attempt |
| 408/425/5xx/network | 业务 | exponential backoff + full jitter | 是，下一 attempt |
| empty output | 业务 | 最多 2 attempts | 是 |
| content policy 400 | 业务 | 1 attempt，sample blocked | 否 |
| 其他 4xx | 业务 | 1 attempt，invalid/config failure | 否 |
| parse failure | Stage/业务 | 记录协议 fallback | 否 |
| invalid embedding protocol | 业务 | protocol failure | 否 |
| cache read error | gateway | bypass，继续 upstream | 原请求继续 |
| writer full | gateway cache | 最多等待 5 秒后 drop write | 当前响应继续 |

内容安全记录：

- sample、attempt、session、seed、input hash。
- 是否 answer session。
- 批量无法唯一归因时记录 candidate sessions。
- sample 标 `blocked_content_policy`，不进入 recovery。

### 4.8 Resume、Pause、Drain、Cancel

| `method_fingerprint` | deployment | 动作 |
| --- | --- | --- |
| 相同 | 相同 | 直接 resume |
| 相同 | 不同 | drain 后重启或新 sample attempt |
| 不同 | 任意 | 新方法论 run |

- Pause：停止派发新 job，在飞 Stage 完成。
- Drain：等待 gateway/worker inflight 归零。
- Cancel：取消未开始 job，在飞请求按策略完成或超时。
- Resume：从 RunStore state projection 和 artifact manifest 继续。
- doctor：event table replay 可修复 projection，但不能猜测 artifact 内容。

### 4.9 Retrieval-first、Hybrid 和 QA replay

retrieval-first：

- 执行 build、retrieve 和 session metrics。
- 可选 `retrieval-gated` 跳过无证据 session 的 Answer/Judge。
- 生成 `probe=true` 报告，不进入 formal 准确率。

hybrid-oracle：

- answer session 使用新 extraction method。
- 非 answer session 默认必须命中 baseline cache。
- 缺 baseline cache 时启动前失败。
- 显式 `allow_partial_baseline_reextract=true` 才允许补齐。
- 补齐只能使用 baseline prompt/model/reasoning/sampling。
- 报告记录 required/hit/missing/repaired/reextracted session 数。

qa-replay：

- 验证 source artifact 的 construction/retrieval hash。
- 固定 context membership、顺序、日期和 rank。
- 只执行 answer/judge。
- 记录 `replay_source_run` 和 `replay_source_stage_hash`。
- 不与 formal run 混成未标记结果。

### 4.10 并行 comparison run

warm cache 建立后，允许一个 Campaign 并行运行多个独立 run：

```text
Campaign
  -> baseline Run
  -> feature Run
  -> prompt variant Run
```

Campaign Controller 负责 active run admission、每 run worker 配额、总 worker 上限、公平性和
run 间 pause/drain 协调。它不管理 provider key，也不允许每个 run 获得独立的 LLM/BGE 总量。

所有 run 共享同一 LLM/Embedding Gateway 和 provider 总容量。Gateway 继续执行全局、per-key、RPM
和 TPM admission；cache hit 不进入这些预算。Campaign 的 worker 数量与 upstream 并发是两个独立
概念，增加 run 或 worker 不得放大模型总并发。

每个 run 必须使用独立 `run_id`、result/artifact 目录、RunStore、method/runtime/policy identity、
report、成功 marker 和 SUT scope。多个 run 可以共享 read-only dataset materialization 和同一个
response cache schema，但不得共享 stage state 或合并未标记结果。

cold cache 默认先由一个 seed run 预热。warm-cache comparison 才进入并行候选；并发 miss 导致的
重复 upstream 请求必须计数。第一版接受这一成本，不在没有真实数据前加入跨进程 singleflight。

并行准入必须依据本 run 的实际 cache 预期，而不是只看 cache 文件是否存在。新 feature 保持
extraction request 不变时可以采用 warm-cache 并行；修改 extraction prompt/model/reasoning 会使对应
key 全部 miss，应使用 hybrid-oracle、分阶段执行或显式 cold-cache 配额。只修改 Answer/Judge
prompt 时优先使用 QA replay 固定 construction/retrieval。

Campaign 汇总只能引用各 run 的原始结果和 provenance，不能替代单 run 报告，也不能把不同
method fingerprint 的结果标成同一个 formal run。

## 5. 数据、配置与指纹

### 5.1 `method_fingerprint`

包含：

- dataset hash、sample 集合、evaluation protocol。
- granularity、chunking、recall/cutoff、dedup、fuser、disclosure。
- prompt 内容和组装代码 hash。
- model、reasoning、temperature、有效 max tokens。
- `top_p`、`stop`、`seed`、`response_format`、工具选择等影响输出的 provider 参数。
- embedding model/dimension 和请求构造代码。
- `request_contract_version`。
- 显式方法 allowlist。

关闭 token limit 时使用 canonical sentinel `upstream_default`，未发送的旧数值不进入 fingerprint。

### 5.2 `runtime_deployment_id`

包含：

- schema version。
- Control Plane / LLM Gateway / Embedding Gateway / Model Access 代码版本。
- process topology。
- LLM/embedding route 和 listener identity。
- runtime config schema。
- cache schema。
- 由 clean working tree 得到的 Git commit SHA。
- tracked deployment contract hash，包括部署脚本、进程拓扑、listener/route 契约和 schema。

不包含：

- 未提交修改、untracked 文件或部署后才出现的源码改动。
- secret、实际 API key/token、数据目录绝对路径和主机私有环境变量。
- key 状态、数量或集合。
- 当前 inflight、queue、RPM/TPM 使用量。
- quota reset 时间。
- 日志大小或 cache 文件大小。

### 5.3 `runtime_policy_revision`

每个 provider 独立：

```text
llm_policy_revision
embedding_policy_revision
```

包含：

- 全局并发、per-key inflight、RPM/TPM。
- attempt、deadline、timeout、backoff。
- cooldown、quota probe。
- cache reader/writer 和 queue。
- key pool revision；key 集合只记录 HMAC/加盐摘要。

一个 run 可经历多个 policy revision，每个 attempt 记录当时 revision。

### 5.4 `runtime_state_snapshot`

只写审计和 metrics：

- key state、inflight、rate window。
- quota reset/probe result。
- queue depth、active requests。
- gateway health 和 drain 状态。

### 5.5 Manifest 示例

```yaml
schema_version: 1
method_id: longmemeval-s-cleaned-formal-v1

method_manifest:
  dataset:
    name: longmemeval_s_cleaned
    sha256: d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442
    sample_ids: all
  protocol:
    mode: full-stack
    granularity: dialogue_turn
    recall_top_k: 200
    answer_cutoffs: [50, 10, 20]
    context_mode: full_haystack
  memory:
    feature_set: infer_true_plus_target_feature
    chunk_size: 1024
  prompts:
    extract_sha256: "..."
    answer_sha256: "..."
    judge_sha256: "..."
  models:
    chat:
      model: "DeepSeek-V4.1-Flash-1017"
      extract_reasoning_effort: low
      answer_judge_reasoning_effort: low
      temperature: 0.0
      token_limit:
        enabled: false
        effective: upstream_default
    embedding:
      model: "..."
      dimension: 1024
  request_contract_version: 1
  code_allowlist:
    template/evaluation/benchmark/longmemeval_adapter.py: "sha256:..."
    template/evaluation/core/llm_request.py: "sha256:..."
    template/evaluation/core/llm_stage.py: "sha256:..."
    template/evaluation/metrics/mem0_longmemeval_prompt.py: "sha256:..."

runtime_profile:
  topology: split-process-v1
  scheduler:
    mode: runstore-jobs-v1
    max_workers: 32
    queue_limit: 2048
    lease_seconds: 43200
    max_sample_attempts: 4
  llm:
    global_concurrency: 20
    max_inflight_per_key: 10
    construction_attempts: 4
    qa_attempts: 6
  embedding:
    resource_concurrency: 128
    rpm_limit: 2000
    tpm_limit: 500000
```

### 5.6 配置层级

1. **Method Registry**
   - Git 管理，immutable。
   - prompt、模型语义、协议、allowlist。

2. **ExperimentSpec**
   - method、dataset、sample 子集、run mode、结果目录。
   - 启动时冻结。

3. **RuntimeProfile**
   - scheduler、gateway、concurrency、retry、cache、基础设施。
   - 只有声明字段可热更新。

4. **Secrets**
   - API key 单独文件，0600。
   - 不进入 Git、manifest 明文或普通日志。

### 5.7 Response cache

生产路径：

```text
/home/agent-memory/cache/memory_eval/longmemeval/llm-response-v1/cache.sqlite3
```

schema：

```sql
CREATE TABLE llm_responses (
  cache_key BLOB PRIMARY KEY,
  schema_version INTEGER NOT NULL,
  profile_id TEXT NOT NULL,
  system_context_sha256 BLOB NOT NULL,
  user_input_sha256 BLOB NOT NULL,
  request_semantics_sha256 BLOB NOT NULL,
  response_codec TEXT NOT NULL,
  response_blob BLOB NOT NULL,
  response_sha256 BLOB NOT NULL,
  raw_size INTEGER NOT NULL,
  source_count INTEGER NOT NULL,
  created_at INTEGER NOT NULL
) WITHOUT ROWID;

CREATE INDEX llm_responses_prompt_input
  ON llm_responses(profile_id, system_context_sha256, user_input_sha256);
```

cache key：

```text
sha256(canonical_json(
  cache_schema
  + profile_id ("exact-chat-v1")
  + provider_route_id
  + complete prompt/messages (verbatim, no UUID rewriting)
  + model/reasoning/temperature/effective token semantics
  + top_p/stop/seed/response_format/tools
))
```

question/sample/run/attempt id、token/key、并发、scheduler 和日志字段不进入 key。

`system_context_sha256`、`user_input_sha256` 和 `request_semantics_sha256` 是从同一个 canonical request
派生的观测维度，只支持 prompt 版本覆盖率和 A/B 审计。缓存命中必须先使用完整 `cache_key` 点查；
这些维度不能单独返回响应，也不能跳过完整 key。system prompt 改变但 user 相同时必须 miss，旧
prompt 的缓存记录继续保留，因此多个 prompt 版本天然并存于同一 cache schema。

消息透传规则（Phase 45 更新）：

- 新版 `mem2.0` 全链路使用确定性短 ID，不再包含随机 UUID；历史 UUID 占位符替换与恢复逻辑已彻底移除。
- Gateway 与客户端均不对 `messages` 做任何 UUID 替换或回放恢复，原文偶发 UUID 原样参与精确 key 计算与透传。

时间规则：

- dataset 的 observation date 在 materialization 时固定。
- 只有实际进入 prompt 的时间字段通过 prompt 内容影响 key。
- `t_ingest`、`t_valid` 等 Memory 生命周期时间不进入 key。

Cache mode：

| mode | 语义 |
| --- | --- |
| `read-only` | 只读，不写 |
| `read-write` | best-effort 写入 |
| `read-write-required` | baseline seed，finalizer 校验 cache completeness |

读取失败 fail-open 为 miss；写入失败不影响当前响应，但记 `cache_write_dropped/error`。

### 5.8 Stage checkpoint 与未来 Stage cache

第一版：

- 允许 same-run Stage checkpoint。
- 不允许跨 run construction/retrieval/dedup/index artifact cache。
- Cache hit 与 Stage checkpoint 在事件中必须区分。

未来 Stage cache key：

```text
sha256(canonical_json(
  schema_version
  + stage_contract_version
  + stage_name
  + canonical_stage_input_hash
  + dependency_artifact_hashes
  + method_semantic_slice
  + provider_semantic_slice
  + storage_semantic_slice
))
```

检索 Stage 还必须记录 backend behavior id、mapping/schema 和 embedding 语义。

### 5.9 RunStore、Artifact 与 Event

每个 run：

```text
<result_dir>/runtime/run_store.sqlite3
```

RunStore 包含：

- append-only `events` table。
- `tasks` / `stage_executions` state projection。
- artifact manifest。
- lease/idempotency 字段。

事实源：

- 正常运行：state projection 是调度读模型。
- doctor/repair：event table 是重建 projection 的事实源。
- Stage 内容：artifact file + hash 是唯一权威。
- 冲突：fail closed，不自动猜测。

Stage commit：

```text
1. 取得 lease_token/lease_epoch
2. 生成 stage_execution_id
3. 写 artifact 临时文件
4. flush + fsync
5. 计算 sha256
6. 原子 rename
7. fsync 目录
8. BEGIN IMMEDIATE
9. INSERT artifact metadata
10. INSERT stage_completed event
11. UPDATE stage_execution -> completed
12. 校验 lease
13. COMMIT
```

崩溃处理：

- artifact 已写、DB 未提交：orphan，不复用。
- DB 已提交、artifact 缺失/hash 错：corruption，拒绝 complete/resume。
- event 与 state 不一致：doctor replay。
- replay 仍冲突：`needs_repair`。

SUT 外部状态 Redis/ES/Milvus 不在 SQLite transaction 内。side-effect Stage 记录 scope、
collection/index name、unit ids、count、content hash 和 index manifest；resume 时校验，
无法安全重建则新 sample attempt。

### 5.10 SUT memory store retention 与 inventory

一个 sample attempt 的 memory store 是一组不可拆分的逻辑资源：

- Redis DB + scope key prefix：保存 MemoryUnit 正排，是召回后续物化的真源。
- ES L0/L1/L2 indexes：保存全文召回候选。
- Milvus L0/L1/L2 collections：保存向量召回候选。

Redis 是当前召回链路的必要组成，不另建第二套 Redis 服务；复用现有部署内 Redis，并把
数据目录改为持久化 AOF；AOF 目录必须由 deployment contract 固定，且不能被 attempt/run
cleanup 自动删除。只保留 ES/Milvus 会留下候选 ID，但无法完整物化 MemoryUnit，因此不能
宣称该记忆库可跨 run 复用。

attempt 一旦创建任一外部 memory store，无论 sample 成功还是失败，结束该 attempt 时都必须先尽力
sealed `memory_store_manifest.json` 并保留失败诊断。成功 attempt 的外部资源继续保留，供后续 run
只读复用；failed/blocked attempt 在 child process 退出、Stage lease 释放后自动删除该 attempt 私有的
Redis scope、ES indexes 和 Milvus collections。只有完全没有创建外部资源的 attempt 不生成 manifest。

manifest 至少记录：

- `memory_store_id`、run/sample/attempt、purpose、method fingerprint 和创建时间。
- Redis URL identity、DB、scope key prefix；不记录密码。
- ES endpoint identity、三个 index name。
- Milvus URI identity、三个 collection name。
- 预期与实际 object count、可测 storage bytes、measurement source 和最后观测时间。

在创建第一个外部对象前，必须在 RunStore 写入 `memory_store_allocated` event，包含
`memory_store_id` 和全部 locator；attempt 结束时再 sealed manifest。进程在中间崩溃时，doctor
把有 allocation event、无 sealed manifest 的资源标为 `incomplete`，inventory 必须列出并允许在
确认无 active consumer 后按同一删除审计流程清理。

sealed manifest 是完整 memory store 成员和归属的权威；allocation event 只覆盖尚未 sealed 的
in-progress 资源。全局 inventory 从 RunStore allocation events、sealed manifest 和 backend
只读测量派生，是可重建观测，不建立第二套持久状态源。backend 无法提供精确字节时必须标记
`unsupported` 或 `estimated`，不能填伪造值。Redis 的 per-store logical bytes 与全局 AOF 文件
占用分开报告。

memory store 可以由后续 run 只读复用；创建者身份不等于独占所有权。每个引用该 store 的 run
在 RunStore 中记录 store id、引用用途和 lease。inventory 与删除保护必须检查所有引用，而不是
只检查创建者。

failed/blocked cleanup 在 scheduler worker 判定 attempt 非成功后、创建 retry 前执行。它允许 creator
run 仍为 `pending/running/paused`，因为被清理的是已终止的 attempt 私有 store；任何其他 active
reference 或 `memory_store:<store_id>` lease 仍必须 fail closed。cleanup 先写 `delete_intent`，再按
backend 精确删除并写 `deleted|delete_failed`。cleanup 失败不得覆盖原始 attempt 失败。

人工删除通过 `evalctl memory-stores delete --id <id>` 显式执行：

- 拒绝删除任何 active run 或仍有 in-flight attempt 正在引用的 store，包括非创建者 consumer。
- 删除前读取并记录三后端 object count/bytes，向 append-only deletion audit 写入 intent。
- Redis 只删除该 scope 的 key prefix，禁止 `FLUSHDB`；ES/Milvus 只删除 manifest 指定对象。
- 每个 backend 独立记录成功、失败和耗时；部分失败返回非零并保留可重试审计，不静默忽略。
- 每次重试新增 audit record，不覆盖历史结果；部分失败不得发布 deleted 状态。
- delete audit 是事件记录；删除完成后 inventory 通过资源消失反映结果，不回写 sealed manifest。

`evalctl memory-stores list` 输出 store 总数、active/retained/deleted/missing、各后端 object count
与 bytes，以及不完整测量的原因。该查询允许按 run、sample、method、purpose 和时间过滤，禁止
宽泛条件直接触发删除。

### 5.11 SUT observer

```python
class EvaluationObserver(Protocol):
    def extraction_completed(
        self,
        context: ObservationContext,
        observation: ExtractionObservation,
    ) -> None: ...

    def retrieval_completed(
        self,
        context: ObservationContext,
        observation: RetrievalObservation,
    ) -> None: ...
```

规则：

- observer-only，默认关闭。
- 不修改输入、候选、MemoryUnit、检索结果、scope、filter 或时间。
- 不调用模型，不触发 retry。
- 不在 hook 内做网络请求。
- `formal` profile 观察率 100%；`debug` 可采样。
- artifact-required run 缺证据时 sample `artifact_incomplete`，run 不能 formal complete。
- observer 实现、serializer、日志 writer 不进入 method fingerprint。

## 6. 生命周期与失败处理

### 6.1 Run

```text
pending -> preflighting -> running -> draining -> completed
                         ├-> paused -> running
                         ├-> failed
                         └-> cancelled
```

### 6.2 Sample

```text
pending -> queued -> running -> succeeded
                         ├-> skipped
                         ├-> blocked_content_policy
                         ├-> infra_deferred
                         └-> failed
```

### 6.3 Worker

```text
idle -> assigned -> running -> idle
                    ├-> draining
                    └-> stopped
```

Worker 不持有 token。32 sample workers 不等于 32 LLM 并发。

### 6.4 Business attempt

```text
created -> admitted -> cache_hit -> succeeded
                    └-> sent -> upstream_completed -> succeeded
                                      ├-> retry_scheduled -> created
                                      ├-> blocked
                                      └-> failed
created -> admission_timeout -> retry_scheduled | infra_deferred
created -> client_timeout -> retry_scheduled | failed
```

### 6.5 热更新

立即生效：

- 提高并发。
- 新增 token/key。
- 调整 per-key cap、RPM/TPM。
- 调整 cache reader、writer queue。
- 调整 cooldown/probe 间隔。

优雅生效：

- 降并发：停止新 admission，等在飞降到新上限。
- 删除 token：先 draining。
- 部署新 gateway：先 drain，再切 revision。

禁止热更新：

- method prompt/model/reasoning/temperature/token semantics。
- dataset/protocol/sample 集合。
- cache schema/codec/path。

Phase 4 v1 的交付门禁先要求 cache mode/path/reader/writer/codec/timeout 变更走 drain 后重启；
上述 reader/writer 和 queue 的在线热调仍是最终目标，待可安全关闭旧 connection pool 的 cache store 生命周期实现后
再启用，不能在当前版本中静默接受配置后继续使用旧 pool。

## 7. 性能与成本模型

### 7.1 LLM

```text
effective_llm_concurrency = min(
  configured_global_concurrency,
  sum(active_key_inflight_capacity),
  RPM_window_capacity
)

upstream_rps ≈ min(
  effective_llm_concurrency / average_upstream_seconds,
  sum(active_key_rpm) / 60
)

effective_rps = cache_hit_rps + upstream_rps
```

初始值：

```text
global_concurrency = 20
max_inflight_per_key = 10
active_key_count = 4
```

key 选择：

- 只选 ACTIVE。
- inflight < cap。
- RPM 未超限。
- least-inflight。
- 平局轮询。
- cache hit 不参与。

### 7.2 Embedding

```text
embedding_rps ≈ min(
  resource_concurrency / average_embedding_seconds,
  sum(token_rpm) / 60,
  sum(token_tpm) / average_tokens_per_request / 60
)
```

初始值：

```text
resource_concurrency <= 128
per-token RPM = 2000
per-token TPM = 500000
daily quota = none
```

### 7.3 缓存收益

```text
无 extraction cache:
  extraction upstream ≈ 123,350 / run

完整 extraction cache:
  extraction upstream ≈ 0
  saved calls ≈ 123,350 / 同方法 run
```

dedup 第二阶段需先离线统计真实跨 run 可复用率，建议收益门槛不低于 30%。

### 7.4 Answer/Judge 与重试

formal 每 sample 三个 cutoff：

```text
3 answer + 3 judge = 6 calls / sample
500 samples ≈ 3,000 calls
```

目标重试模型：

```text
logical call -> bounded business attempts
             -> cache hit or at most one upstream per attempt
```

### 7.5 瓶颈与资源

主要瓶颈：

1. cache miss extraction 和长 reasoning。
2. per-key inflight 与 429。
3. dedup/merge 顺序调用。
4. retrieval 与 ES/Milvus。
5. Answer/Judge cutoff 乘法。
6. SQLite 大对象反序列化。
7. tail sample、内容安全和解析失败。

容量：

- 300k cache 预计 SQLite 稳态 1.8-2.5 GiB，硬上限 <= 3 GiB。
- 默认 2 reader + 1 writer，connection 不随业务并发增长。
- writer queue 2048；满时最多等待 5 秒，然后 drop write。
- LLM 20 in-flight，BGE 128 工程上限，二者独立。
- 多 run 默认只降低 LLM upstream 需求；SQLite reader、BGE、SUT backend 和 artifact IO 仍需联合
  基准，不能按 run 数量线性扩大 worker。
- artifact/event 必须流式写，不无限缓存。

## 8. 可观测性

### 8.1 ID 链路

```text
campaign_id  # parallel comparison only
  -> run_id
  -> shard_id
  -> worker_id
  -> sample_id
  -> sample_attempt_id
  -> stage_execution_id
  -> business_request_id
  -> business_attempt_id
  -> correlation_id
  -> proxy_request_id
  -> cache_key_hash | upstream_request_id
```

业务事件：

- correlation id。
- run/sample/attempt/session/seed/stage。
- attempt index、deadline、remaining attempts。
- payload hash、reasoning、temperature、max-token 语义。
- HTTP status、error class、retryable、retry action、backoff。
- cache status、usage、empty output、parse result。
- blocked/infra-deferred/final status。

Gateway 事件：

- correlation hash。
- cache profile/status/key hash。
- admission wait、upstream elapsed。
- key id hash、state、inflight、RPM/TPM。
- scheduler reason、upstream status。

### 8.2 必须可查询

- run 和 sample 进度。
- sample 为什么失败或慢。
- 哪个 session/stage 耗时最长。
- logical 到 upstream 的真实放大倍数。
- 429/quota/auth/5xx/timeout/empty/parse/content-policy 次数。
- cache hit/miss/write/drop/error 和节省调用。
- 按 cache profile 和 system prompt hash 分组的覆盖率和命中率。
- key pool、inflight、queue、RPM/TPM。
- probe/replay 来源。
- artifact 与 RunStore 一致性。
- memory store 总数、各状态数量、三后端 object count/storage bytes 和不完整测量原因。
- memory store 人工删除 intent、逐 backend 结果和审计 id。
- Campaign per-run worker、queue wait、cache hit 和 provider 影响。

### 8.3 日志安全

- 不记录明文 API key。
- 普通日志不保存完整 prompt/response。
- key 用 opaque id 或 hash。
- UUID 日志使用短 hash。
- 完整 normalized response 只存在 cache store。
- 解析失败可保存脱敏短片段或专用 artifact。

## 9. 迁移原则

完整实施计划见 `longmemeval-implementation-plan.md`。

原则：

1. 每阶段可运行、可验收、可回滚。
2. 先身份和契约，再业务 wrapper，再 gateway，再 cache，再 checkpoint，再 probe，最后 scheduler。
3. 不修改运行中的 sealed deployment；需要时暂停或 drain 后新 attempt。
4. 旧 run 只读历史，不进入新 RunStore。
5. 旧 marker 不转换，旧 cache 不回填。
6. 每次只新增一种风险能力，失败可独立关闭。
7. 正式路径和 probe/replay 路径始终隔离。

## 10. 关键取舍

| 决策 | 选择 | 原因 | 放弃方案 |
| --- | --- | --- | --- |
| 服务拆分 | 模块化单体 + 双 gateway 进程 | 降低分布式复杂度，保留故障隔离 | 每个 Stage 微服务 |
| SUT 观测 | 薄 Adapter，observer-only | 不依赖私有实现，不改变业务结果 | harness monkey patch |
| Method 管理 | 文件型 Registry | 版本化、可审计、无额外服务 | env/YAML/源码混合 |
| Retry | 业务层独占 | attempt 可计数，stage 策略可区分 | proxy transparent retry |
| Cache | 代理响应 cache + 业务 Stage artifact | 两类资产语义不同 | 万能缓存 |
| Cache key | 完整 canonical key 命中，派生 hash 只做索引 | 正确命中和版本审计兼得 | 两级 key 分步放宽命中 |
| SQLite | 单机 response cache 和 RunStore | 点查/事务足够，依赖少 | 引入分布式数据库 |
| Gateway | LLM/BGE 双进程、独立资源 | 错误隔离，限流语义不同 | 单进程共享 pool |
| Scheduler | 最后重构 | 先消除重复调用和隐藏重试 | 一次性大重写 |
| 多 run | Campaign Controller + 共享 Gateway | 提高 warm-cache 利用率 | 每 run 独立 provider 额度 |
| 多模式 | 共享 Stage 合约，不同 DAG | 复用观测和存储 | 每种模式独立脚本 |
| SUT memory store | attempt manifest + 只读 inventory + 人工删除 | Redis 是召回真源，资源需可审计复用 | attempt 结束自动删库或只保留索引 |
| LRU/TTL | 不做 | cache 是复现资产 | 在线淘汰 |

## 11. 风险

| 风险 | 影响 | 缓解 |
| --- | --- | --- |
| adapter 注入点未覆盖 | 仍有隐藏 retry 或日志丢失 | 启动签名校验、mock server、单 attempt 断言 |
| method allowlist 漏代码 | 错误复用和错误 resume | 依赖图检查、golden payload、保守文件归属 |
| cache key 过宽 | 错误命中 | 完整 canonical payload、route、UUID、contract |
| UUID marker 误替换 | 下游 source id 错误 | profile validator、严格 marker、回放测试 |
| RunStore/artifact 不一致 | 无法安全 resume | fail closed、doctor、lease |
| SQLite writer 热点 | miss 高峰写积压 | 单 writer、短事务、drop write 可观测 |
| 多 run 资源争抢 | warm cache 命中快但 BGE/SUT/IO 过载 | Campaign admission、per-run worker、公平调度 |
| retained success store 无限增长 | 磁盘、对象数和启动成本持续上升 | 成功 store 默认保留但全局 inventory、按 store 删除、删除前容量记录 |
| Redis 重启丢失 KV | ES/Milvus 仍有候选 ID，召回无法物化 | 复用现有 Redis 并启用 AOF，恢复测试验收完整 recall |
| memory store 部分删除 | 残留跨后端孤儿资源 | 不可变 deletion audit、逐 backend 状态、非零退出可重试 |
| 派生 cache index 被误用 | prompt 版本间错误命中 | 完整 cache key 强制校验、反例测试 |
| probe 分数误用 | 错误业务判断 | `probe/replay` 标签与 formal 隔离 |
| 新旧状态并存 | 双事实源 | 按 Phase 删除旧状态路径 |
| 双进程配置漂移 | 一侧更新失败 | 独立 revision、partial success 显式回报 |

## 12. 架构验收

### 12.1 边界

- [ ] Gateway 不读取 prompt、不修改模型参数、不执行业务 retry。
- [ ] 一个 business attempt 只对应一次 proxy request。
- [ ] 一次 proxy request 最多对应一次 upstream request。
- [ ] cache hit 不占并发、key、RPM/TPM 或 upstream。
- [ ] SDK retry=0，construction operator retry=1。
- [x] SUT observer 不改变业务结果。

### 12.2 身份

- [ ] key 状态变化不改变 runtime deployment id。
- [ ] 并发、retry、timeout、cache、key 变化不改变 method fingerprint。
- [ ] prompt、model、reasoning、dataset、payload 构造代码变化改变 method fingerprint。
- [ ] 同一 method + deployment 可直接 resume。
- [ ] method 不同必须新 run。

### 12.3 恢复

- [x] artifact 与 RunStore 冲突时拒绝 complete/resume。
- [x] lease 过期不会产生双登记。
- [x] event replay 可修复 state projection。
- [ ] pause/drain/cancel 不丢在飞结果。
- [x] 旧 marker 不参与新状态判断。

### 12.4 缓存

- [ ] 20-sample A/B 100% 正确性等价。
- [ ] 第二轮 extraction upstream requests=0。
- [ ] 300k 热 key p95 <= 20 ms、p99 <= 50 ms。
- [ ] DB 稳态 <= 3 GiB。
- [ ] `cache_write_dropped` 可观测。
- [ ] system prompt 改变但 user 相同时 miss，旧 prompt 缓存仍可审计。
- [ ] system/user/request 维度 hash 不能绕过完整 key 返回响应。
- [ ] dedup cache 未通过可行性报告前不启用。

### 12.5 运行模式

- [ ] hybrid 缺 baseline cache 默认启动前失败。
- [ ] partial repair 只用 baseline method。
- [ ] retrieval-gated 不进入 formal accuracy。
- [ ] QA replay context hash 一致。
- [ ] formal/probe/replay 报告隔离。

### 12.6 性能与运维

- [ ] LLM/BGE 进程、limiter、key pool、health 独立。
- [ ] BGE 故障不使 LLM p95 变化超过 10%。
- [ ] 32 sample worker 不增加模型 upstream 并发。
- [ ] per-key inflight 不超限。
- [ ] cache reader 默认 2，不随业务并发创建 100 connection。
- [ ] writer 固定 1，queue 满时最多等待 5 秒。
- [ ] 多个 warm-cache run 共享 Gateway 总并发，run 数不放大 LLM/BGE 上限。
- [ ] 每个并行 run 的 RunStore、artifact、报告和 SUT scope 独立。
- [x] 成功 attempt 完成后保留 Redis/ES/Milvus memory store。
- [ ] Redis AOF 重启后，sealed manifest 指定的 memory store 仍可完整 recall。
- [x] memory store list 可报告总数、各后端 object count/bytes 和测量失败原因。
- [x] active store 拒绝人工删除，删除审计和部分失败可查询。
- [x] 被其他 active run 复用的 store 拒绝人工删除。
- [x] 失败/blocked attempt 已创建的外部 store 先封存 manifest，再自动清理且保留删除审计。
- [x] external side effect 前已写 allocation event；崩溃留下的 incomplete store 可被发现和安全清理。
- [x] 删除一个 Redis scope 不影响同 DB 的其他 memory store。
- [ ] pause/drain 一个 run 不影响同 Campaign 的其他 run。

## 13. 最终不可违反规则

```text
method_fingerprint
  = 方法论 + 影响请求/响应语义的代码

runtime_deployment_id
  = 代码 + 拓扑 + 非热更新部署契约

runtime_policy_revision
  = 可热更新的运行策略

runtime_state_snapshot
  = key / queue / inflight 瞬时状态

formal deployment
  = clean Git commit + tracked deployment contract

one business attempt
  = one proxy request
  = cache hit 或最多一次 upstream request

Stage complete
  = artifact file committed
  + artifact manifest / event / state committed
  + lease valid

normal operation
  = state projection

doctor repair
  = event replay

Stage content
  = artifact + hash

conflict
  = fail closed

first version cross-run cache
  = extraction model response only

response cache lookup
  = complete canonical cache_key only

prompt/version metrics
  = derived hashes and secondary index, never a partial-hit key

parallel runs
  = isolated run state + shared Gateway/cache + campaign admission

old run / marker / cache
  = no migration / no dual read / no backfill

hybrid missing baseline
  = fail before start by default

dedup cache
  = feasibility evidence before implementation
```

后续开发只以本文和第 9 章引用的实施计划为目标口径。
