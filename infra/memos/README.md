# MemOS LoCoMo Deployment

本目录负责 MemOS 服务拓扑和运维入口。LoCoMo 构建、检索、Answer、Judge、prompt、cutoff
与结果结构以服务器 Gateway 入口为准：

```text
/home/agent-memory/benchmark/locomo/agent-memory/locomo/test_locomo_gateway_v1.py
```

该入口复用 `test_locomo_v5.py` 的 runner、Answer/Judge、prompt、output 文件和汇总逻辑。
`template/evaluation/scripts/memos_locomo_server.py` 只替换基线模块的
`assemble(config=config)`，把 `add/search` 转到 MemOS 产品 API；服务器的 `inspect`
由 bridge 从 search 结果缓存直接返回时间，不新增 Docker endpoint。默认异步构建使用
MemOS 已有的 scheduler status/wait 做完成屏障。服务器脚本的
`OpenAILLM` 替换、Gateway 启停、generate/judge prompt、output 文件和汇总逻辑不复制、不重写。

## 拓扑与资源

常驻服务共有五项：

| 服务 | 作用 | Compose 上限 |
| --- | --- | --- |
| `memos` | 默认 `tree_text` 构建和检索 API | 3 GiB / 2 CPU |
| `neo4j` | MemOS 图存储 Community | 4 GiB / 1.5 CPU |
| `qdrant` | Neo4j Community 的外置向量存储 | 1 GiB / 1 CPU |
| `redis` | scheduler queue、状态和 AOF | 512 MiB / 0.5 CPU |
| `llm-gateway` | key pool、准入、单次转发和 response cache | 512 MiB / 0.5 CPU |

合计内存上限为 9 GiB、CPU 上限为 5 核。生产前要求 `/proc/meminfo` 的 `MemAvailable` 至少
12.5 GiB、结果盘至少 20 GiB，并在运行中保持至少 4 GiB available。20 并发正式测评前
必须先做 search 压测；8 vCPU 同时承载现有 AML 服务时，CPU 可能先成为瓶颈。
2026-11-06 20:52 的最终预检快照为 available 16.81 GiB、`/home` 剩余 30.53 GiB，
预检通过；
该结论只说明可以进入构建和 smoke，不替代真实运行水位。LoCoMo 只有 10 个
conversation，外层 `CONCURRENCY=20` 实际最多并发 10 个 conversation。

同一快照中 Docker images 占 12.19 GiB、local volumes 占 59.49 GiB、build cache 为 0。
MemOS 镜像和 named volumes 尚未创建，实际增量必须在 build/start 后补测；当前 30.53 GiB
可用磁盘只证明高于 20 GiB 门禁，不能替代构建后的容量审计。

四个基础镜像当前均未缓存。经服务器 Docker registry mirror 读取的压缩层合计约 0.45 GiB：
Neo4j 5.26.6 约 0.31 GiB、Qdrant v1.15.3 约 0.08 GiB、Redis 7.4-alpine 约
0.02 GiB、Python 3.11-slim 约 0.04 GiB。MemOS clone 为 111 MiB，镜像包含 127 行
requirements（含 pandas/scipy/transformers 等），实际解压镜像和构建缓存仍需首次 build 后
实测。直接访问 Docker Hub 超时，但 daemon 已配置且可达镜像源；实际拉取/构建尚未执行。

MemOS 固定 commit：

```text
d326a6419467c2205041b58533b0ebfdf4f38173
```

REST API 的默认 cube 固定走 `tree_text + Neo4j Community + Qdrant`；Qdrant 是
Neo4j Community 的向量后端，不是可选服务。`MOS_TEXT_MEM_TYPE` 不参与该 REST 路径，
因此 Compose 不设置。

远端 clean clone 默认为 `/home/agent-memory/benchmark/locomo/MemOS`。LLM 和 embedding
只经过现有 Gateway；MemOS API 只绑定 `127.0.0.1`。

scheduler Redis 必须通过项目专用 alias `memos-scheduler-redis` 访问。MemOS 同时加入
共享 Gateway 网络，不能使用通用主机名 `redis`，否则会与共享 AML Redis 的 alias
发生歧义。preflight 会同时校验 `MEMSCHEDULER_REDIS_HOST` 和 Redis 容器的网络 alias。

Gateway policy JSON 不记录 upstream URL。render 默认值取 2026-10-29 服务器 run 的直接配置
备份 `config.env.pre-subset0-20261029T205340`：LLM 为
`http://113.46.219.251:8080/v1`，embedding 为 `https://api.siliconflow.cn/v1`。

LoCoMo LLM 使用上述 100-sample baseline 对应的 LongMemEval 4-key 池
`work/secrets/chat_api_keys_current_manual3.txt`，不复用 LoCoMo 原单 key；embedding
使用服务器现有 `.config/memory_eval/locomo/embedding.keys`。后者已实测返回
`BAAI/bge-m3` 1024 维向量；LongMemEval `work/secrets/embed_api_key.txt` 当前返回
HTTP 402，不再作为该部署默认值。MemOS 内部模型的完整名是 `GLM-5.2`，
LoCoMo Answer/Judge 的完整名也是 `GLM-5.2`。上游模型 ID 大小写敏感，不能写成
`glm-5.2`；所有 LLM 组件共用同一个 URL、4-key 池和 Gateway。

## 渲染配置

`render` 从 Gateway manifest 读取本地 token，从服务器两个 Gateway runtime JSON 读取
并发、限流、冷却和 cache 策略，并生成权限 `0600` 的 runtime env。输出文件已存在时拒绝
覆盖。provider key 不会写入 runtime env。

```bash
cd /home/agent-memory/benchmark/locomo/memory_eval-release
python3 infra/memos/memosctl.py render \
  --manifest /home/agent-memory/services/aml-commercial-v1/gateway-runtime/gateway-manifest.json \
  --llm-gateway-config /home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit/work/results/20261029_subset0-baseline_r1/runtime/llm-gateway.json \
  --embedding-gateway-config /home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit/work/results/20261029_subset0-baseline_r1/runtime/embedding-gateway.json \
  --output /home/agent-memory/benchmark/locomo/memos-deploy/d326a641/runtime.env \
  --source-dir /home/agent-memory/benchmark/locomo/MemOS \
  --results-dir /home/agent-memory/benchmark/locomo/memos-runs/d326a641
```

`runtime.env.example` 只保留字段形状，不包含真实 token、provider key 或 Neo4j 密码。

## 预检、构建和启动

preflight 只读检查 fixed commit、clean worktree、`0600` env/key 文件、服务器 Gateway
入口与基线脚本、数据文件、Gateway 网络别名、端口、内存、CPU、磁盘和 Compose 配置：

```bash
python3 infra/memos/memosctl.py preflight \
  --env-file /home/agent-memory/benchmark/locomo/memos-deploy/d326a641/runtime.env
```

预检还会解析 `docker compose config --format json`，要求渲染后的 `MOS_CHAT_MODEL`、
`MEMRADER_MODEL`、`MEMREADER_GENERAL_MODEL`、`MEMSCHEDULER_MODEL`、
`PREFERENCE_EXTRACTOR_MODEL`、`FEEDBACK_MODEL`、`SUGGESTION_MODEL`、
`DOCUMENT_PARSER_MODEL`、`IMAGE_PARSER_MODEL`、`QWEN_MODEL` 全部是 `GLM-5.2`，
`MOS_EMBEDDER_MODEL` 是 `BAAI/bge-m3`。服务器 YAML 在展开环境变量后也会再次校验
该组 LLM/embedding 模型，防止 `.env` 或默认值漂移。

LoCoMo Gateway 另外固定 `LOCOMO_LLM_MODEL=GLM-5.2` 和
`LOCOMO_EMBED_MODEL=BAAI/bge-m3`。preflight 要求 `LOCOMO_LLM_KEY_FILE` 至少有 4 个
唯一 key，且 runtime env、LLM key、embedding key 均为权限 `0600` 的普通文件。

Chat model list、playground model list、MemReader backup 和 embedding backup 均显式关闭；
`QWEN_API_KEY` 为空，避免从隐藏列表或备用模型引入第二个 LLM。

preflight 同时固定校验服务器六个文件的 SHA-256：`test_locomo_gateway_v1.py`、
`test_locomo_v5.py`、`config.locomo_gateway.yml`、`runner.py`、`gateway_runtime.py` 和
`prompts.py`。任一文件变化都会失败，避免 answer/judge、切分或结果格式在不知情时漂移；
run 元数据会记录实际 hash。

## 离线仿真

`simulate` 不启动 Docker、不读取 provider key、不调用真实模型。它启动本机 fake MemOS
HTTP 服务，加载服务器真实 `test_locomo_gateway_v1.py`/`test_locomo_v5.py` 的
`ConversationProcessor` 和 `prompts.py`，用 fake LLM 跑 conversation 0 的 1 个 session、
5 turns、1 QA、cutoff 10，并验证 add → scheduler status/wait → search → inspect、Answer/Judge
prompt 以及 `test_result_v5.json`/`test_response`/`test_recall` 产物。取证写入
`MEMOS_RESULTS_DIR/simulations/<run-tag>/memos_simulation.json`。

```bash
python3 infra/memos/memosctl.py simulate \
  --env-file /home/agent-memory/benchmark/locomo/memos-deploy/d326a641/runtime.env
```

`simulate` 只写结果目录，属于离线诊断，不需要 `--confirm`；它不是正式分数，也不能替代
真实 Gateway 冷启动、MemOS 写入和检索验证。

以下会改动远端状态，必须显式确认：

```bash
python3 infra/memos/memosctl.py build --confirm \
  --env-file /home/agent-memory/benchmark/locomo/memos-deploy/d326a641/runtime.env

python3 infra/memos/memosctl.py start --confirm \
  --env-file /home/agent-memory/benchmark/locomo/memos-deploy/d326a641/runtime.env

python3 infra/memos/memosctl.py status \
  --env-file /home/agent-memory/benchmark/locomo/memos-deploy/d326a641/runtime.env
```

首次启动使用一个确认完成 preflight → build → start → status：

```bash
python3 infra/memos/memosctl.py up --confirm \
  --env-file /home/agent-memory/benchmark/locomo/memos-deploy/d326a641/runtime.env
```

## Smoke 与正式测评

Smoke 调用服务器 `test_locomo_gateway_v1.py`，仅通过服务器公开环境变量把范围缩为
conversation 0、session 1、5 turns、1 QA、单个 cutoff 10；Answer/Judge 仍由服务器
`run_with_gateways` 和原 prompt/retry 处理。

```bash
python3 infra/memos/memosctl.py smoke --confirm \
  --env-file /home/agent-memory/benchmark/locomo/memos-deploy/d326a641/runtime.env
```

20 并发 search 压测达到内存和延迟水位后，运行正式测试：

```bash
python3 infra/memos/memosctl.py run --confirm --concurrency 20 \
  --env-file /home/agent-memory/benchmark/locomo/memos-deploy/d326a641/runtime.env
```

固定口径：

```text
MAX_TURNS=0
MAX_SESSIONS=0
MAX_QA=0
CUTOFFS=10,20,50,100,200
RECALL_TOP_K=200
LOCOMO_LLM_GLOBAL_CONCURRENCY=40
LOCOMO_LLM_MAX_INFLIGHT_PER_KEY=10
LOCOMO_LLM_RPM_LIMIT=60
LOCOMO_EMBED_GLOBAL_CONCURRENCY=128
LOCOMO_EMBED_MAX_INFLIGHT_PER_KEY=128
EXTRACT_THINKING_ENABLED=false
ANSWER_JUDGE_THINKING_ENABLED=false
```

Smoke 继续使用 `MAX_TURNS=5`；正式 `run` 固定 `MAX_TURNS=0`，并携带
`MEMOS_FULL_HISTORY_REQUIRED=1`。任一 session、turn、QA 裁剪或 `CONV_IDS` 子集都会在
启动前失败。运行结束时还会把期望消息数、实际 add 提交数和写入错误写入
`memos_run_meta.json.history_coverage`，数量不一致时正式 run 返回非零。

GLM-5.2 的最终 HTTP body 使用字面量
`extra_body={"thinking":{"type":"disabled"}}`。MemOS 的 OpenAI SDK 参数为该字段再包一层：
`extra_body={"extra_body":{"thinking":{"type":"disabled"}}}`。构建期校验会拒绝 SDK
请求未保留该 envelope 的镜像。

Answer/Judge 每个 cutoff 的 `chat` 调用都有独立的内容过滤生命周期。真实
`finish_reason=content_filter` 仍使当前调用失败，但不会通过线程级 ContextVar 污染同一
conversation 后续题；地址、模型、retry、prompt 和判分口径均不变。

SiliconFlow 的 `BAAI/bge-m3` 不接受 OpenAI `dimensions` 参数。镜像构建期会移除
MemOS universal embedder 的该参数；Qdrant 和 Neo4j 的向量维度仍固定为 1024。

MemOS 在关闭 rerank 时曾把召回分数覆盖为 `0.0`，导致默认 `relativity=0.45` 过滤掉全部
候选。镜像构建期会验证 `rerank=false` 和 `noop` reranker 都保留向量召回写入的
`metadata.relativity`；不改变默认 top-k、阈值、记忆构建或 embedding。
运行目录分别位于 `MEMOS_RESULTS_DIR/smoke/` 和 `MEMOS_RESULTS_DIR/full/`。每个目录包含
服务器原有的 `test_result_v5.json`、`test_metrics_v5.json`、response/recall/error
产物、`run_meta.json`、`gateway_run_summary.json` 和 `memos_run_meta.json`。

## 停止与保留

停止容器但保留 named volumes：

```bash
python3 infra/memos/memosctl.py stop --confirm \
  --env-file /home/agent-memory/benchmark/locomo/memos-deploy/d326a641/runtime.env
```

该动作只执行 `docker compose down`。不得使用 `down -v`；删除 named volumes 必须由用户
明确要求，并先确认没有 active consumer。
Gateway 镜像以 UID/GID `10001:10001` 运行。renderer 在 root 下生成配置时会把
`gateway-runtime/` 和 LLM cache 目录交给该 UID，同时保持目录 `0700`、密钥文件 `0600`；
因此不需要把含 provider key 的文件改成全局可读，也不以 root 运行 Gateway。
