# Phase 23: MemOS LoCoMo 部署与测评

状态：implemented

## 1. 目标与不变量

- 固定 MemOS commit `d326a6419467c2205041b58533b0ebfdf4f38173`，使用默认
  `tree_text + Neo4j Community + Qdrant` 构建与检索链路；不调 chunk、dedup、
  rerank、temperature、max_tokens 或 memory type。
- 评测入口以服务器
  `/home/agent-memory/benchmark/locomo/agent-memory/locomo/test_locomo_gateway_v1.py`
  为准。该入口保留 `test_locomo_v5.py` 的 conversation/session/turn 切分、
  `[user]`/`[assistant]` 文本、answer/judge prompt、category 1-4、日期、多 cutoff、
  runner 生命周期和结果结构，只增加本地 LLM/Embedding Gateway。MemOS 适配只替换
  基线模块的 `assemble(config=config)`。
- Gateway 并发、限流、冷却和 cache 策略从服务器参考产物
  `20261029_subset0-baseline_r1/runtime/{llm,embedding}-gateway.json` 读取；上游地址使用
  2026-10-29 run 的直接配置备份所使用的 `http://113.46.219.251:8080/v1` 与
  SiliconFlow；参考 policy JSON 本身不含 URL。
  LoCoMo 使用独立 cache
  路径，不复用 LongMemEval cache。
- 正式全量固定 `MAX_TURNS=0`、`MAX_SESSIONS=0`、`MAX_QA=0`、
  `CUTOFFS=10,20,50,100,200`、`RECALL_TOP_K=200`、
  且 `MEMOS_FULL_HISTORY_REQUIRED=1`；冒烟仍使用 `MAX_TURNS=5`。
  并显式关闭 thinking 和 reasoning。
- MemOS 构建与检索固定 `GLM-5.2`，LoCoMo answer/judge 固定 `GLM-5.2`；所有 LLM
  组件共用同一个 URL 和 4-key 池。上游模型 ID 大小写敏感，必须保留 `GLM-5.2`。
  embedding 统一 `BAAI/bge-m3`。
- MemOS 构建、query rewrite、answer 和 judge 使用显式 `exact-chat-v1` cache profile；
  embedding 不走 LLM response cache。profile 和完整 canonical request 都由业务请求显式提供，
  Gateway 不读取 prompt、不推断 stage，也不改写请求语义。
- LoCoMo LLM 不复用原单 key，改用 `20261029_subset0-baseline_r1` 100-sample run
  对应的 LongMemEval 4-key 池；preflight 要求至少 4 个唯一 key 且文件权限为 `0600`。
- Docker 不新增自定义接口。记忆业务只调用 `POST /product/add`、`POST /product/search`；
  默认异步构建还使用 MemOS 已有的 `GET /product/scheduler/status` 与
  `POST /product/scheduler/wait` 完成写入屏障。
- 最多 20 并发；`CONCURRENCY>20` fail closed。
- MemOS API 只绑定 `127.0.0.1`；Neo4j、Qdrant、Redis 不暴露宿主机端口。
- scheduler Redis 使用项目内唯一 alias `memos-scheduler-redis`。MemOS 同时连接共享
  Gateway 网络，通用 `redis` alias 会解析到共享 AML Redis，preflight 必须 fail closed。
- LLM 与 Embedding 只通过现有 Gateway；MemOS 不持有上游 provider key。
- 不常驻 evaluation 容器。smoke、正式 run 和 answer/judge 产物目录隔离。

## 2. 当前事实

- 远端 clone clean：`/home/agent-memory/benchmark/locomo/MemOS`。
- LoCoMo 项目：`/home/agent-memory/benchmark/locomo/agent-memory`。
- Gateway 网络：`aml-commercial-v1_default`；容器内可解析
  `llm-proxy:8000` 与 `embedding-proxy:8000`，宿主机不能解析别名。
- 服务器参考 LLM Gateway：上游 `http://113.46.219.251:8080/v1`，
  全局并发 40、单 key 并发 10、RPM 60、冷却 60 秒、cache `read-write`。
- 服务器参考 Embedding Gateway：上游 `https://api.siliconflow.cn/v1/embeddings`，
  全局并发 128、单 key 并发 128、RPM 2000、TPM 500000、冷却 30 秒。
- 两份参考 Gateway JSON 只有 policy、cache 和 key，不含 upstream URL。服务器
  `template/runtime_tools/launch.sh` 从配置变量补全 `/chat/completions` 和 `/embeddings`；
  2026-10-29 run 的 `config.env.pre-subset0-20261029T205340` 备份记录 LLM 上游为
  `http://113.46.219.251:8080/v1`，同时记录 SiliconFlow Embedding。render 默认值与模板
  使用该口径，同时允许部署时显式覆盖，不把当前容器进程状态当作历史基线。
- 主机 8 vCPU、62.42 GiB RAM、无 swap；2026-11-06 20:52 最终预检快照 available
  16.81 GiB，`/home` 剩余 30.53 GiB。现有 AML 容器仍常驻，load average
  `0.82/0.80/0.87`。
- 新栈 Compose 上限：MemOS 3 GiB、Neo4j 4 GiB、Qdrant 1 GiB、Redis 512 MiB、
  LLM Gateway 512 MiB，合计 9 GiB；CPU 上限合计 5 核。
- `tree_text` 由 REST 默认 cube 写死；Qdrant 是 Neo4j Community 的向量后端，
  不能删除。`MOS_TEXT_MEM_TYPE` 不参与该 REST 路径，Compose 不设置。
- 按 Compose 上限计算，新栈全量占用后仍有约 7.8 GiB available；当前服务器可以
  进入 build/smoke 阶段。启动门槛 host available >= 12.5 GiB；运行中保持
  available >= 4 GiB；启动前磁盘剩余 >= 20 GiB。当前磁盘使用率 84%，且无 swap，
  因此 build/smoke 后必须重新看水位，不能把上限估算当作压测结论。
- LoCoMo 数据集只有 10 个 conversation，服务器外层 `CONCURRENCY=20` 时实际最多
  同时运行 10 个 conversation；20 并发压测仍需单独用 search 请求构造，验证 API、
  Neo4j 和 Qdrant 的尾延迟与 CPU。
- 同一快照中 Docker images 占 12.19 GiB、local volumes 占 59.49 GiB、build cache 为 0；
  MemOS 镜像和 named volumes 尚未创建，实际增量必须在 build/start 后补测。
- 四个基础镜像均未缓存；镜像源中的压缩层合计约 0.45 GiB，MemOS clone 为 111 MiB，
  requirements 共 127 行。实际解压镜像和构建缓存仍须首次 build 后度量；直接访问 Docker Hub
  超时，但 daemon 配置的华为云 mirror 可达，拉取和构建尚未执行。

## 3. 设计与契约

- `MemOSLoCoMoBridge` 实现服务器 `MemoryAPI` 的 `add/search/inspect` 子集。
- `Scope.user=conv_<id>` 映射为
  `locomo_exp_user_<id>_<SCOPE_TAG>`；一个 conversation 使用一个 MemOS user。
- add 使用真实 `session_id` 字段，保留服务器正文、role、`chat_time`、tags 和完整
  `system_metadata`；metadata 通过 `/product/add` 的 `info` 字段透传。
- search 使用 `mode=fast`、`include_preference=true`、`pref_top_k=6`；
  `top_k` 来自服务器 `RECALL_TOP_K=200`。
- 首次 search 前确认 status history 非空、任务数不少于成功 add 调用数、
  全部 terminal，且没有 failed/cancelled。
- inspect 返回 `id/content/temporal.t_message`，时间从 search source 的
  `chat_time` 解析。该调用由 bridge 内存缓存直接满足，不访问 Docker 接口，
  因此 MemOS 不需要额外实现 inspect HTTP endpoint。
- 除 LLM/embedding 外不覆盖 MemOS 构建、chunk、dedup、rerank 或 memory type
  默认值。Docker 文档默认的 `cosine_local` reranker 与
  `ENABLE_PREFERENCE_MEMORY=false` 保持不变。
- answer/judge 直接使用服务器 `test_locomo_gateway_v1.py` 的 `run_with_gateways`、
  `LoCoMoQAFacade`、原 `OpenAILLM` 替换时机、prompt 和 retry；MemOS wrapper 不复制、
  不重写 answer/judge，也不自行 patch `OpenAILLM.chat`。
- `memos_locomo_server.py` 加载服务器 `test_locomo_gateway_v1.py`，仅替换其
  `base.assemble` 后调用服务器 `main()`；Gateway 启停、answer/judge 和产物收尾均由
  服务器 runner 负责。
- 真实 `runtime.env` 权限 `0600`，位于远端部署目录，不进入 Git。
- preflight 固定校验六个服务器文件 SHA-256：Gateway 入口、v5 基线、Gateway YAML、
  runner、Gateway runtime 和 prompts；任一变化都 fail closed，不静默跟随服务器漂移。
- Compose 显式固定 10 个 MemOS LLM 角色和 embedding 模型；MemOS LLM 角色全部是
  `GLM-5.2`，embedding 是 `BAAI/bge-m3`。
- LoCoMo answer/judge 使用同一个 `GLM-5.2` 和 Gateway，embedding 是 `BAAI/bge-m3`。
- Chat/playground model list、MemReader backup、embedding backup 和 Qwen 入口显式关闭，
  避免隐藏模型列表或备用模型绕过固定的 `GLM-5.2` / `BAAI/bge-m3`。
- 运行中不热更新；模型、镜像、资源或方法变更必须重建 deployment。
- 不修改现有 MemOS clone、agent-memory 结果或 AML Gateway runtime。
- MemOS 的 OpenAI SDK 在 SDK 参数中发送
  `extra_body={"extra_body":{"thinking":{"type":"disabled"}}}`，SDK 序列化后的最终 HTTP
  body 必须精确为 `extra_body={"thinking":{"type":"disabled"}}`。构建期校验同时拒绝
  `thinking`、`reasoning_effort`、`enable_thinking` 泄漏到顶层。
- MemOS 构建请求携带 `X-Mem2-Stage=memory_build`，Embedding 请求携带
  `X-Mem2-Stage=memory_build.embedding`；evaluation 的 query rewrite、answer、judge 分别携带
  `X-Mem2-Stage=query_rewrite`、`answer`、`judge`。这些 header 只用于业务审计聚合，
  Gateway 不从 payload 推导 stage。
- 回滚只执行 `docker compose -p memos-locomo-d326 down`，不删除 volumes。
- Redis 服务在项目内网暴露 `memos-scheduler-redis`，Compose 渲染后的
  `MEMSCHEDULER_REDIS_HOST` 必须精确等于该 alias；不接受通用 `redis` 主机名。

## 4. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/development/phase-23-memos-locomo-sut.md` | 本 Phase 契约与验收 |
| 新增 | `infra/memos/AGENTS.md` | MemOS 基础设施边界 |
| 新增 | `infra/memos/compose.yml` | memos/neo4j/qdrant/redis、网络和资源限制 |
| 新增 | `infra/memos/runtime.env.example` | 脱敏运行时变量模板 |
| 新增 | `infra/memos/render_runtime_env.py` | 从 Gateway manifest 和策略 JSON 生成 runtime env |
| 新增 | `infra/memos/memosctl.py` | render/preflight/simulate/up/build/start/status/smoke/run/stop |
| 新增 | `infra/memos/memos_simulation.py` | 真实服务器 runner + fake MemOS/LLM 的离线纵切仿真 |
| 新增 | `infra/memos/README.md` | 远端构建、smoke、完整测评和保留卷的回滚命令 |
| 新增 | `template/evaluation/sut/memos_api.py` | add/search/status/wait 最小 HTTP adapter |
| 新增 | `template/evaluation/sut/memos_locomo.py` | 服务器 `MemoryAPI` 子集 bridge |
| 新增 | `template/evaluation/scripts/memos_locomo_server.py` | 加载服务器 Gateway 入口并只替换 assemble |
| 新增 | `tests/unit/evaluation/sut/test_memos_api.py` | payload、status、wait 失败语义 |
| 新增 | `tests/unit/evaluation/sut/test_memos_locomo.py` | bridge 的 scope/add/search/inspect |
| 新增 | `tests/unit/evaluation/scripts/test_memos_locomo_server.py` | 服务器 Gateway 入口装配和并发上限 |
| 新增 | `tests/unit/infra/test_memos_runtime.py` | Compose、env 渲染和 launcher 安全 |

## 5. 实施步骤

1. 从参考 Gateway JSON render runtime env；preflight 检查固定 commit、服务器
   Gateway 入口、网络别名、端口、内存、磁盘、key file 和 Compose 配置。
2. 从 clean clone 构建固定 tag 的 MemOS API image；用户确认后启动栈。
3. 运行服务器 Gateway 入口的 conversation 0/session 1/5 turns/1 QA 单 cutoff smoke。
4. 做 20 并发 search 压测并记录内存、CPU、p95；不满足水位则停止。
5. 运行服务器 Gateway 入口全量 LoCoMo；bridge 在每个 user 首次 search 前完成屏障。
6. 保留结果、run metadata、Gateway audit 和资源记录。

## 6. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 |
| --- | --- | --- |
| add/search payload 与 MemOS client 一致 | unit | `test_memos_api.py` |
| 空 status 不得被误判为完成 | unit | `test_memos_api.py` |
| failed/cancelled/任务数不足阻止 search | unit | `test_memos_api.py` |
| bridge scope、role、timestamp 和只等待一次 | unit | `test_memos_locomo.py` |
| add→status→search→inspect 通过真实本地 HTTP | integration | `test_memos_locomo_http.py` |
| 服务器 Gateway 入口只替换 base.assemble | unit | `test_memos_locomo_server.py` |
| 并发硬上限 20、LoCoMo `GLM-5.2`、thinking disabled | unit | `test_memos_locomo_server.py` |
| MemOS SDK payload 最终 HTTP body 精确关闭 GLM-5.2 thinking | build-time integration | `force_glm52_no_thinking.py --verify` |
| `exact-chat-v1` 重复请求 miss 后只命中 cache、不产生第二次 upstream 请求 | integration | `test_llm_response_cache.py` |
| build/embedding/query rewrite/answer/judge stage 与 usage 聚合成业务视图 | integration | `test_llm_gateway.py`、`test_locomo_gateway_runner.py` |
| Gateway 策略从参考 JSON 渲染且不输出 provider key | unit | `test_memos_runtime.py` |
| Compose 渲染后的 10 个 MemOS LLM 角色和 embedding 模型不漂移 | unit | `test_memos_runtime.py` |
| 六个服务器 LoCoMo 文件 hash 任一处漂移都 fail closed | unit | `test_memos_runtime.py`、`test_memos_locomo_server.py` |
| 服务器 YAML 展开后仍是 `GLM-5.2`/`BAAI/bge-m3` | unit | `test_memos_locomo_server.py` |
| LoCoMo LLM key 池少于 4 个、重复或权限不是 `0600` 时 fail closed | unit | `test_memos_runtime.py` |
| 真实 ConversationProcessor + prompt 跑通 fake add/search/completion | offline simulation | `memosctl.py simulate` |
| 端口、资源、日志、volume、env 权限 | unit | `test_memos_runtime.py` |

Phase 收尾验证：

```bash
uv_test python -m unittest discover -s tests/unit/evaluation/sut -v
uv_test python -m unittest discover -s tests/unit/evaluation/scripts -v
uv_test python -m unittest discover -s tests/unit/infra -v
uv_test python -m unittest tests.integration.evaluation.sut.test_memos_locomo_http -v
uv_test python -m unittest tests.e2e.locomo.test_locomo_gateway_chain -v
uv_test python -m unittest discover -s tests -v
```

## 7. 验收与回滚

- 行为验收：smoke 完成服务器 Gateway 入口、MemOS add/wait/search，且 Gateway audit 有
  LLM 与 embedding 请求；全量 run 使用服务器原有 answer/judge 和结果结构。
- 数据/状态验收：独立 named volumes；正式结果与 smoke 分离；搜索前 status history
  非空且任务数不少于 add 次数。
- 性能验收：20 并发 search 时 host available memory >= 4 GiB；无 OOM；
  记录 p50/p95、CPU 和磁盘增长。
- 指标验收：`memos_evaluation_summary.json` 逐项包含 `top_10`、`top_20`、`top_50`、
  `top_100`、`top_200` accuracy，以及 memory build、memory QA（answer + judge）和 query rewrite
  的 logical/upstream tokens、cache hits、cache-saved tokens、p50/p95/max latency；
  `business_audit` 保留同口径的逐阶段证据。
- 回滚：`docker compose -p memos-locomo-d326 down`，不删除 volumes。

## 8. 风险与未决事项

- 无 swap，现有服务占用高；必须依赖 preflight 和运行前内存水位门禁。
- 磁盘可能比内存更早耗尽；结果、Qdrant 和 Neo4j 增长必须观测。
- 完整 LoCoMo 是长时真实模型调用；中断后不能把部分结果当作正式分数。
- 用户确认后才执行首次 build/start/smoke；代码准备不自动启动。

## 9. 实施结果

- 已完成固定 commit 的 MemOS add/search/scheduler 适配、服务器 LoCoMo Gateway 入口装配、四服务 Compose、资源预检和脱敏 runtime env 渲染。
- 已增加 `memosctl.py up --confirm` 作为 preflight → build → start → status 的一键入口。
- 预检已校验 Compose 渲染后的全部 10 个 MemOS LLM 角色和 `MOS_EMBEDDER_MODEL`；服务器 YAML 展开后的有效模型也单独校验。
- 预检已固定校验服务器 Gateway 入口、v5 基线、Gateway YAML、runner、Gateway runtime 和 prompts 六个文件的 SHA-256，运行元数据记录这些 hash。
- 服务器 venv 执行 wrapper `--preflight` 通过：六个 hash、固定模型、cutoff/并发参数和
  Gateway 上游均与预期一致；该检查未启动 Gateway 或 Docker。
- 已增加离线仿真入口：加载服务器真实 `test_locomo_gateway_v1.py` 和 `ConversationProcessor`，只把 MemOS HTTP 与 Answer/Judge LLM 替换为 fake，不启动 Docker、不调用真实模型。
- 远端 `offline-20261106-r7` 仿真通过：conversation 0、1 session、5 turns、
  1 QA、cutoff 10；完成 5 次 add、1 次 status/wait 屏障、1 次 search、1 次本地
  inspect，Answer/Judge 使用服务器原 prompt，生成服务器原
  `test_result_v5.json`/`test_response`/`test_recall` 产物，`top_10.overall=1.0`。
  证据位于
  `/home/agent-memory/benchmark/locomo/memos-runs/d326a641-r2/simulations/offline-20261106-r7/memos_simulation.json`。
- 目标回归已通过：MemOS SUT 12 项、基础设施 19 项、MemOS 服务器入口 8 项、
  MemOS HTTP 集成 1 项、LoCoMo Gateway E2E 1 项。
- `docker compose ... config --quiet` 与 `git diff --check` 通过。
- 未启动容器、未构建镜像、未请求真实 LLM 或 Embedding；远端 smoke、20 并发 search 压测和全量 LoCoMo 仍需用户确认后执行。
- Gateway 镜像固定以 UID/GID `10001:10001` 运行；renderer 在 root 下把
  gateway runtime 与 cache 目录属主交给该 UID，并保持目录 `0700`、配置文件 `0600`。
  不以 root 运行 Gateway，也不放宽 provider key 文件权限。
