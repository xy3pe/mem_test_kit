# Mem2.0 LongMemEval SSH 夜跑包

开发前先读 [AGENTS.md](AGENTS.md) 和 [工程结构与 Agent 开发约定](docs/architecture/engineering-structure.md)。
目标架构、实施顺序和模块边界只以 `docs/architecture/` 下的 canonical 文档为准。
架构 Phase 编码前还必须按 [Phase 开发流程](docs/development/README.md) 完成当前阶段开发指南。

## 当前正式框架（2026-10-26 双 Gateway）

当前使用 `./mem2-lme` 启动 RunStore persistent scheduler（默认 32 个 sample worker 槽位），并冻结官方 Mem2.0
commit `88ebf7b6a5f7cdd28fbb0dd03cff4e15cd7a2a0f`。只从 GitCode
`weixin_55516555/test_longmemeval` commit
`844eef328f63784b571c590962318203d2e7c640` 移植六项：超长 turn 处理、关闭
Extraction fidelity、不保留原始来源、Answer temperature=0、Judge max
tokens=4096，以及 91.8 Answer prompt。纯 GitCode `./formal91p8` 保留作诊断和
回滚入口，不再是定时夜跑入口。

```bash
./mem2-lme start --workers 32 --label manual --skip-preflight true
./mem2-lme status
./mem2-lme metrics
./mem2-lme report
./mem2-lme schedule show
```

正式协议为 LongMemEval-S-cleaned 全量 haystack、dialogue-turn 写入（包括不含答案的会话）、超过 4096 字符时按句切分并
携带有界前文、`extraction_fidelity_mode=false`、`retain_source=false`、Recall
Top200、weighted RRF `vector=2/keyword=1/k=20`、rerank 关闭。沿用旧夜跑只执行
Top50/10/20 三档 Answer/Judge。Answer prompt SHA256 为
`59f155c1c77e3000c6c75494232f669357f77a352d5ac5042decbacea230eebf`，Judge
prompt SHA256 为
`c4dc2f6e34e92f9958b62222a0ed520b3ce80dede68bba164dc7961c27dae515`；
Answer temperature 为 0、Answer max tokens 沿用 16384；Judge temperature 为
0、Judge max tokens 为 4096；Answer/Judge thinking 开启且
Answer/Judge thinking 由 `ANSWER_JUDGE_THINKING_ENABLED` 显式控制；关闭时 reasoning 必须为空。

本框架使用官方 LongMemEval-S-cleaned 500 题文件，冻结 SHA256
`d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442`。启动器会在
clone 前校验 `FROZEN_S_CLEANED_DATA`，拒绝任何哈希不一致或不完整的文件，并将其显式复制进全新 deploy。

完整正式结果必须满足 500 个唯一严格有效样本、Top10/20/50 均完成判分、无
failed/invalid/missing，并生成 `EXPERIMENT_COMPLETE` 与
`LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE`。任何中途比例和 smoke 结果都不得作为正式分数。

这是一个不压缩、直接拷贝到 SSH 服务器的部署目录。目标位置为：

```text
/home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit/
```

首次配置后，日常只需记住一个入口：

```bash
./mem2-lme start --workers 32
./mem2-lme status
./mem2-lme metrics
./mem2-lme report
./mem2-lme stop
./mem2-lme storage status
```

`metrics` 一次输出 valid/500、Top10/20/50、六题型 Top50、检索端到端时延、API 重试/耗尽和最终门禁。

最近的 run 健康与审计统计使用项目本地只读 skill：

```bash
python3 mem2-run-health/scripts/check_mem2_run.py
```

隔离配置使用 `--config` 显式指定远端配置，避免读取默认 `work/nightly/state.json`：

```bash
python3 mem2-run-health/scripts/check_mem2_run.py \
  --config /home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit/work/sample60-rewrite-r2/config/baseline.env
```

它直接聚合当前 run 的 per-attempt `api_audit.jsonl`、LLM/BGE Gateway audit 和 RunStore；
不再读取已废弃的 `runtime/unified_chat_audit.jsonl`。

## 1. 固定评测协议

- LongMemEval-S-cleaned 500 题，完整 haystack 全会话构建，`dialogue_turn`，`chunk_size=1024`。
- 超过 4096 字符的 dialogue turn 按句切分并携带有界前文；不启用 Extraction
  fidelity，不持久化原始 `/messages`、`source_ref` 或 evidence。
- `CHAT_MODEL` 用于抽取与 dedup，`ANSWER_JUDGE_MODEL` 独立用于 Answer/Judge；两种角色的 reasoning effort 和 Answer/Judge thinking 开关分别配置。`ANSWER_JUDGE_THINKING_ENABLED=true` 沿用 provider 默认，`false` 显式发送 disabled thinking 且 reasoning effort 必须为空。
- Chat key 池按轮询选择；429 限流后冷却并切换 key，额度耗尽等待重置点探测，
  认证失败才永久排除；无本地 LLM TPM 桶。
- `CHAT_TOKEN_LIMIT_ENABLED=false`：业务层不发送 `max_tokens` /
  `max_completion_tokens`，使用上游默认预算。设为 `true` 时由业务层显式发送
  对应阶段预算；Gateway 不读取或改写 payload。该开关不控制累计请求预算。
- Extraction response cache：只有业务显式发送 `X-Mem2-Cache-Profile: extract-v1` 的抽取请求
  可读写；完整 canonical request 未命中才进入准入和上游请求。cache hit 不占用 key、并发、
  RPM/TPM，也不产生 upstream request。
- Dedup 完整 I/O 诊断默认关闭。显式开启后只采集 `dedup.batch`、`dedup.single` 的完整
  canonical request/response，持久化到每个 attempt 的
  `diagnostics/model_io_capture.jsonl`；不进入 Gateway audit、普通日志或 method fingerprint。
- LLM Gateway 统一处理 extract、dedup、merge、answer 和 judge 的本地请求，
  共用一个 token 池、全局 20 并发、单 key 10 个在飞和单 key RPM 60 准入，与 32 个
  worker 槽位分别控制。429 限流冷却后自动恢复，额度耗尽等待重置点探测，认证失败
  才永久排除。
- Embedding Gateway 按 RPM 2000 / TPM 500000 做速率准入，默认全局并发 128。
  每 token 独立计算速率预算，无日额度恢复流程。
- SiliconFlow `BAAI/bge-m3`，与 LLM 独立计算并发。
- 两套标准 Milvus v2.4.13，默认 19539/19540；Elasticsearch 19200。
- RRF `vector2/keyword1/k20`，无 rerank，recall 200，输出 Top10/20/50。
- Answer/Judge 顺序 Top50 -> Top10 -> Top20；保持 RRF 顺序，不做召回后时间排序。
- Answer temperature=0、Answer max tokens=16384；Judge temperature=0、Judge
  max tokens=4096；Answer prompt 固定为 GitCode 91.8 哈希 `59f155...`。
- 每个样本由 RunStore scheduler 保存独立 attempt job；默认最多 `SCHEDULER_MAX_ATTEMPTS=4` 次，失败后在同一个 SQLite 事务中生成下一 attempt。
- 每题保存抽取去重前候选、实际落库 MemoryUnit、召回证据、Answer/Judge 调用审计及 SHA256；最后生成 500 题 canonical artifact manifest。

正式配置通过 `FORMAL_BASE_COMMIT` 冻结官方 Mem2.0 commit，并在全新
deploy/result 目录运行；`jiuwen_memory/` 本体仍强制零差异。六项 91.8 行为全部位于
评测 overlay、runner 和参数中，不写回官方仓库。删除 `FORMAL_BASE_COMMIT` 才会恢复
每次拉取 `mem2.0` 分支最新 commit 的旧行为。

### 时延定义

主指标是 `memory_retrieval_e2e_wall_ms`：从评测程序调用 Mem2 公开 `MemoryAPI.search/recall` 之前开始，到该调用返回为止。它包含 query 处理、embedding、多路召回、融合、MemoryUnit 物化/披露；不包含评测器之后的时间字段 `inspect`、上下文拼装、Answer 和 Judge。

`storage_recall_wall_ms` 另行保留，只是 `PipelineRetriever -> storage.recall` 内部诊断指标，不当作用户端到端时延。

## 2. 服务器准备

推荐 Linux x86_64、8 核+、32 GB 内存、100 GB 可用磁盘。模型和 embedding 走远程 API，本机不需 GPU。

必须有 Bash 4+、Git、curl、`ss`、Python 3.11+、`python3-venv`、`redis-server`、cron，以及 Elasticsearch 8.x 和两套 Milvus v2.4.13。

Ubuntu/Debian 常用准备命令：

```bash
sudo apt-get update
sudo apt-get install -y git curl iproute2 python3 python3-venv redis-server cron
sudo systemctl enable --now cron
```

如果没有 ES/Milvus，可使用包内 Docker Compose：

```bash
sudo sysctl -w vm.max_map_count=262144
./mem2-lme infra up
./mem2-lme infra status
```

内置栈只监听 `127.0.0.1`：ES 19200、Milvus 19539/19540。

### 准备评测数据

LongMemEval-S-cleaned 数据从官方 Hugging Face 数据集下载，并冻结到：

```text
work/formal91p8/data/longmemeval_s_cleaned.json
```

启动前必须确认 SHA256 为
`d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442`。

### 把 Docker 与缓存放到 `/home`

首次部署后以 root 身份执行一次：

```bash
./mem2-lme storage status
./mem2-lme storage migrate
```

`migrate` 会短暂停止 Docker/containerd，把 Docker 元数据、镜像、快照和
root 用户缓存分别迁到：

```text
/home/agent-memory/storage/docker/
/home/agent-memory/storage/containerd/
/home/agent-memory/cache/
```

迁移后会检查 Docker/containerd 实际根目录和迁移前正在运行的容器，验证通过
才删除根盘旧数据。`setup` 和每日夜跑还会把 pip、uv、XDG、Hugging Face 缓存
固定到 `CACHE_ROOT`，避免后续重新占满根盘。

## 3. 不压缩传到目标目录

在本地包的父目录执行：

```bash
ssh USER@SERVER 'mkdir -p /home/agent-memory/benchmark/longmemeval'
scp -r mem2-lme-ssh-nightly-kit USER@SERVER:/home/agent-memory/benchmark/longmemeval/
ssh USER@SERVER
cd /home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit
chmod +x mem2-lme *.sh template/runtime_tools/*.sh template/runtime_tools/*.py
```

有跳板机时，给 `ssh`/`scp` 加 `-J JUMP_USER@JUMP_HOST`即可。

## 4. 首次配置

```bash
cd /home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit
./mem2-lme setup
```

`setup` 会询问：工作目录、缓存与 Docker 数据目录、scheduler 默认 worker 数、时区、每日开始时间、早报时间、Mem2 仓库、GLM/Embedding endpoint、ES/Milvus 以及 API key。部署到上述目录时，默认工作目录为：

```text
/home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit/work/
```

密钥隐藏输入，保存在 `work/secrets/`，权限 600，不写入 manifest。`setup` 会创建独立 venv、安装依赖，最后运行：

```bash
./mem2-lme doctor
```

## 5. 手动启动与一键指标

```bash
./mem2-lme start --workers 32 --label manual
./mem2-lme status
./mem2-lme metrics
```

启动时可跳过样本 0 预检，直接进入全量 sample 调度：

```bash
./mem2-lme start --workers 32 --label manual --skip-preflight true
```

### RunStore Scheduler 与并发热更新

在服务器部署目录执行以下命令。新 run 的初始值来自 `config.env`：

```bash
cd /home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit
```

确认 `config.env` 中的运维配置为：

```bash
SCHEDULER_MAX_WORKERS=32
SCHEDULER_QUEUE_LIMIT=2048
SCHEDULER_LEASE_SECONDS=43200
SCHEDULER_MAX_ATTEMPTS=4
SCHEDULER_PRIORITY=100
CAMPAIGN_MAX_ACTIVE_RUNS=4
CAMPAIGN_TOTAL_WORKERS=32
CHAT_CONCURRENCY=20
ANSWER_JUDGE_MODEL=DeepSeek-V4.1-Flash-1017
EXTRACT_SOURCE_ID_NORMALIZATION=true
ANSWER_JUDGE_THINKING_ENABLED=true
CHAT_MAX_INFLIGHT_PER_KEY=10
CHAT_RPM_LIMIT=60
BGE_CONCURRENCY=128
BGE_RPM_LIMIT=2000
BGE_TPM_LIMIT=500000
BGE_RATE_LIMIT_SCOPE=per_token
BGE_RATE_LIMIT_COOLDOWN_SECONDS=30
QA_CHAT_PORT=18939
LLM_CACHE_MODE=read-write
LLM_CACHE_PATH=/home/agent-memory/cache/memory_eval/longmemeval/llm-response-v1/cache.sqlite3
LLM_CACHE_READER_CONNECTIONS=2
LLM_CACHE_WRITER_QUEUE_SIZE=2048
LLM_CACHE_ZLIB_LEVEL=3
LLM_CACHE_BUSY_TIMEOUT_MS=5000
LLM_CACHE_WRITE_WAIT_SECONDS=5
MODEL_IO_CAPTURE_ENABLED=false
MODEL_IO_CAPTURE_STAGES=dedup.batch,dedup.single
MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE=32
MODEL_IO_CAPTURE_MAX_CASE_BYTES=262144
```

```bash
./mem2-lme start --workers 24 --label manual --skip-preflight true
./mem2-lme status
```

启动器固定使用 RunStore persistent scheduler。`--workers` 是 sample 进程槽位（1..32），与
LLM/BGE Gateway 并发是两个独立预算；worker 不绑定 API key。`--skip-preflight true` 只跳过
独立 sample 0 E2E 预检，保留健康检查、reasoning probe 和全量正式调度，正式结果仍包含 sample 0。

scheduler 在 run 未终态时支持热调 worker budget；降低 budget 只阻止新 claim，不杀在飞样本：

```bash
source ./config.env
STATE="$BASE/nightly/state.json"
read -r DEPLOY RESULT RUN_ID < <(
  "$PYTHON_BIN" - "$STATE" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
print(state["deploy"], state["result"], state["run_id"], sep="\t")
PY
)
export PYTHONPATH="$DEPLOY"
RUN_STORE="$RESULT/runtime/run_store.sqlite3"

"$PYTHON_BIN" -m evaluation.scripts.evalctl scheduler status \
  --run-store "$RUN_STORE" --run-id "$RUN_ID"
"$PYTHON_BIN" -m evaluation.scripts.evalctl scheduler configure \
  --run-store "$RUN_STORE" --run-id "$RUN_ID" --max-workers 20 \
  --queue-limit 2048 --priority 100 --max-attempts 4
```

`pause`、`drain`、`cancel`、`resume` 同样通过 `evalctl scheduler` 操作。`pause` 阻止新 claim 但允许
在飞作业完成；`drain` 等待在飞清零；`cancel` 取消 queued jobs；`resume` 只恢复 paused/draining run。
已有 running run 时不要重复 start。

Campaign Controller 只分配多个 run 的 worker budget，不启动 per-run Gateway：

```bash
"$PYTHON_BIN" -m evaluation.scripts.evalctl campaign plan \
  --runs-file runs.json --max-active-runs 4 --total-workers 32
"$PYTHON_BIN" -m evaluation.scripts.evalctl campaign apply \
  --plan-file plan.json --run-store "$RUN_ID=$RUN_STORE"
```

`runs.json` 必须显式提供每个 run 的 `cache_ready`、`cache_hit_estimate`、Gateway URL 和 requested
worker；未知 cache 覆盖率默认拒绝，cold-cache run 必须显式授权。所有 admitted run 必须共享同一组
LLM/Embedding Gateway。总 worker 数小于候选 run 数时，只接纳能获得至少一个 worker 的 run。

### LLM response cache 与 A/B 复跑

缓存 DB 是长期复现资产，不启用在线 LRU、TTL 或自动迁移。四种模式：

- `bypass`：不读不写。
- `read-only`：只读；miss 仍正常请求上游。
- `read-write`：命中读取，合法 miss 响应 best-effort 写入。
- `read-write-required`：用于 baseline seed；finalizer 要求 writer queue 清空且
  read/write/drop/error 对账完整，否则标记实验失败。

推荐流程是先用 `read-write-required` 启动 baseline run，确认最终门禁通过；再保持模型、prompt、推理参数、数据集和
上游 route 不变，将 `config.env` 改为 `LLM_CACHE_MODE=read-only` 并启动新的 comparison run。
warm cache 下 extraction upstream 应为 0。模型、prompt、reasoning、sampling、route 或实际进入 prompt 的
observation date 任一变化都会按设计 miss，旧版本缓存仍保留。

同一 SQLite cache 也保存 `dedup-single-v1` 和 `dedup-batch-v1`。业务层通过显式 stage 选择
profile，Gateway 不读取 prompt 猜测业务类型。key 包含完整 canonical request，只有 dedup 协议中
的 candidate/existing MemoryUnit UUID 会按首次出现顺序替换为请求内占位符；content、similarity、tier、system prompt、模型、reasoning、temperature、max_tokens、route 和其它请求参数均保留。
命中后返回当前请求 ID，batch 的 `candidate_id` 也会恢复。

dedup 响应只有在 HTTP 2xx、非截断、decision 合法且 batch `candidate_id` 与当前 prompt 精确一致时才写入。空输出、非法 JSON、existing/未知 ID、大小写变体和 content filter 不缓存；answer、judge、merge 仍为 bypass。真实跨 run 收益和 20-sample A/B 门禁仍需用 complete capture 验证，synthetic protocol 测试不能替代该结论。

`LLM_CACHE_MODE`、path、reader/writer 数、codec 和 timeout 属于当前 Gateway 进程的不可变部署参数。
已有 run 不能热改；需要 drain LLM Gateway 后以其 sealed runtime config 重启，或由新 run 使用新配置。
`LLM_CACHE_MODE` 和 reader 数进入 runtime policy revision，但不进入 `method_fingerprint`。
清理缓存前必须先停止所有使用该 DB 的 Gateway；正常完成 run 不会自动删除缓存目录。

运行中的 LLM 与 embedding 配置分别位于当前 result 下的
`runtime/llm-gateway.json` 和 `runtime/embedding-gateway.json`，
统一入口是同一目录下的 `runtime/gateway-manifest.json`。修改 `config.env`
不会热更新当前 run；使用 `evalctl gateway` 读取 manifest 并等待 revision 生效：

`gateway-manifest.json` 同时是 run health 查询 `/metrics` 的 local token 权威来源。provider config 不含 local token；健康检查只读取 manifest，不打印 token。

```bash
source ./config.env
STATE="$BASE/nightly/state.json"
read -r DEPLOY RESULT < <(
  "$PYTHON_BIN" - "$STATE" <<'PY'
import json
import sys
from pathlib import Path
state = json.loads(Path(sys.argv[1]).read_text())
print(state["deploy"], state["result"], sep="\t")
PY
)
export PYTHONPATH="$DEPLOY"
MANIFEST="$RESULT/runtime/gateway-manifest.json"

"$PYTHON_BIN" -m evaluation.scripts.evalctl gateway status \
  --manifest "$MANIFEST" --provider all
"$PYTHON_BIN" -m evaluation.scripts.evalctl gateway scale llm \
  --manifest "$MANIFEST" --max-upstream-concurrency 20 --wait-seconds 10
"$PYTHON_BIN" -m evaluation.scripts.evalctl gateway scale embedding \
  --manifest "$MANIFEST" --max-upstream-concurrency 128 --wait-seconds 10
```

`scale` 只改指定 provider 的 `max_upstream_concurrency`，自动递增 revision，
原子发布并等待 Gateway 应用。升并发立即放行；降并发保留已接受的请求，直到在飞
数量自然降到新上限。LLM 与 BGE 分别限流，不改变 worker 数量。

增删 token、调整 per-key inflight、RPM/TPM 或 cooldown 时，先准备完整候选 JSON
并递增 revision，再发布：

```bash
"$PYTHON_BIN" -m evaluation.scripts.evalctl gateway config llm \
  --manifest "$MANIFEST" --file /path/to/llm-gateway.candidate.json --wait-seconds 10
"$PYTHON_BIN" -m evaluation.scripts.evalctl gateway config embedding \
  --manifest "$MANIFEST" --file /path/to/embedding-gateway.candidate.json --wait-seconds 10
```

`status` 返回 health、revision、key pool 状态、并发/队列、限流窗口及轮换统计。
需要停止接收新请求时执行 `evalctl gateway drain llm|embedding|all`。
配置文件包含 API key，权限必须为 `0600`。token/key、per-key inflight、RPM/TPM 和 cooldown
通过 `evalctl gateway` 热发布；cache 部署参数按下一段处理。

cache mode/path/reader/writer、SQLite codec 或其他 cache 部署参数不能在同一进程热改；
必须 drain 后重启或启动新 run。

热改并发、key 和 rate policy 会改变对应 `runtime_policy_revision`，但不改变
`method_fingerprint` 或 `runtime_deployment_id`；同 run resume 保留当前 result
下的 Gateway 配置。新 run 重新从 `config.env` 初始化，需要持久生效时也要更新其中
对应值。`config.env` 中的 scheduler worker 并发与 LLM Gateway 全局并发是两个独立预算。

cache mode/reader 数会改变 LLM runtime policy revision，同样不改变 method fingerprint。
path、writer queue 和 codec 是 sealed deployment/runtime contract 的一部分；变更后需要新 Gateway 进程，
不能依赖配置 watcher 热加载。

`start` 返回 `STARTED` 后可断开 SSH，内部使用 `nohup`。启动前 kit Git 工作区必须完全干净；启动器先把固定 SUT commit 与 evaluation/runtime overlay 放到临时 deployment，生成并验证身份后才发布正式 deploy。

当前身份分为四层：

- `method_fingerprint`：数据集、sample 集合、评测协议、prompt、模型、reasoning effort 和有效 token 限制等会影响结果语义的输入。
- Answer/Judge 模型、reasoning effort 和 thinking 开关都是方法语义，改变任一项都创建新 run。
- `runtime_deployment_id`：kit commit、SUT commit、release contract、listener 和非热更新部署 schema。
- `llm_policy_revision` / `embedding_policy_revision`：并发、rate limit、timeout、retry 和 opaque key-pool revision。
- `runtime_state_snapshot`：key、queue 和 inflight 的瞬时审计快照，不参与 resume 判定。

行为矩阵：

- method 与 deployment 都相同：返回 `RESUMED`，继续使用 sealed deploy、原结果目录和冻结的 `run.env`。
- method 相同、deployment 不同：在同一个 `run_id` 下创建下一 attempt。
- method 不同：创建新 run 和新结果目录。
- 旧 state 缺少 Phase 1 身份字段：不猜测匹配，直接创建新 run。

启动日志会分别打印 kit commit、SUT commit、method fingerprint、runtime deployment id 和两个 policy revision。`resume` 只重新校验 identity，不覆盖 `run.env`、`runtime/identity.json`、`runtime/manifest.txt` 或 `runtime/code_hashes.txt`。修改推理强度、token 限制开关、模型、数据集或评测方法代码会创建新 run；scheduler worker budget、queue/lease/priority、`--skip-preflight`、代理并发、key 内容/状态和 BGE 速率参数属于运维参数，不进入 method/deployment 身份。`status` 给紧凑进度，`metrics` 给主要结果和门禁。

推理强度还会冻结到 `run.env`，并在 manifest 中分别记录
`answer_reasoning_effort`、`judge_reasoning_effort`、`answer_thinking` 和 `judge_thinking`。
`CHAT_MODEL` 仍服务 SUT extraction/query rewrite；`ANSWER_JUDGE_MODEL` 独立服务 Answer/Judge。

最终成功必须同时满足：

- 500 个唯一严格有效样本；
- failed/invalid/missing 都为空；
- 500 题均有正数 `memory_retrieval_e2e_wall_ms` 和 `storage_recall_wall_ms`；
- `EXPERIMENT_COMPLETE` 和 `LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE` 存在；
- `EXPERIMENT_FAILED` 不存在。

查路径：

```bash
./mem2-lme paths
```

## 6. RunStore、断点恢复与 Memory Store 保留

新 formal run 的恢复事实源是 RunStore，不是 `COMPLETE`/`FAILED` 文件：

```text
<result>/runtime/run_store.sqlite3   # runs/tasks/stage projection/events/leases
<result>/artifacts/                # Stage artifact 和 sealed memory-store manifest
```

正常调度读取 state projection；artifact file + SHA-256 是 Stage 内容真源；event replay 只用于
`doctor --repair-projection`。artifact 缺失、hash 不符、input hash 变化或 stale lease 都会 fail
closed，不会静默重跑已完成 Stage。`COMPLETE`、`FAILED` 和 canonical attempt 文件只是验收后的导出
投影，不能反向生成 RunStore 状态。

在部署目录执行只读状态和校验：

```bash
source ./config.env
STATE="$BASE/nightly/state.json"
read -r DEPLOY RESULT RUN_ID < <(
  "$PYTHON_BIN" - "$STATE" <<'PY'
import json
import sys
from pathlib import Path
state = json.loads(Path(sys.argv[1]).read_text())
print(state["deploy"], state["result"], state["run_id"], sep="\t")
PY
)
export PYTHONPATH="$DEPLOY"
RUN_STORE="$RESULT/runtime/run_store.sqlite3"
ARTIFACT_ROOT="$RESULT/artifacts"
EVALCTL=("$PYTHON_BIN" -m evaluation.scripts.evalctl)

"${EVALCTL[@]}" run status --run-store "$RUN_STORE" --run-id "$RUN_ID"
"${EVALCTL[@]}" doctor --run-store "$RUN_STORE" \
  --artifact-root "$ARTIFACT_ROOT" --run-id "$RUN_ID"
```

`doctor` 默认只诊断。只在 projection 缺失或与 terminal events 不一致时，明确确认后加
`--repair-projection`；该操作不修改 artifact。

sample 导出、验收和 full-run 完成校验使用：

```bash
"${EVALCTL[@]}" run export-sample --run-store "$RUN_STORE" \
  --artifact-root "$ARTIFACT_ROOT" --run-id "$RUN_ID" \
  --sample-id <SAMPLE_ID> --output-dir <EXPORT_DIR>

"${EVALCTL[@]}" run accept-sample --run-store "$RUN_STORE" \
  --artifact-root "$ARTIFACT_ROOT" --run-id "$RUN_ID" \
  --sample-id <SAMPLE_ID> --sample-attempt <ATTEMPT> --output-dir <EXPORT_DIR>

"${EVALCTL[@]}" run verify --run-store "$RUN_STORE" \
  --artifact-root "$ARTIFACT_ROOT" --run-id "$RUN_ID" \
  --expected-samples <500_SAMPLE_IDS_FILE>
```

`export-sample` 返回 12 表示 Stage 已完成但等待 finalizer 验收；返回 10 表示未完成，返回 11
表示 content-policy blocked。`accept-sample` 才把已验证结果导出为 canonical marker/result；
不要手工写这些文件。

### Memory Store 保留与人工删除

每次 sample attempt 在首个外部副作用前写入 `memory_store.allocated` event，随后发布
`memory_store_manifest.json`。成功和失败 attempt 的 Redis/ES/Milvus 资源都不再自动删除；
allocation 后中途崩溃且尚未 sealed 的 store 会在 inventory 中显示为 `incomplete`。

```bash
# 从 MEMORY_STORE_ROOTS 读取所有结果目录，实测三后端和 Redis AOF 占用
"${EVALCTL[@]}" memory-stores list

# 只删除一个 store；先在 list 输出中确认 memory_store_id 和状态
"${EVALCTL[@]}" memory-stores delete --id <MEMORY_STORE_ID>
```

`list` 输出 total/status 分布、每个 backend 的 object count/bytes、测量失败原因、active 状态，以及
独立的 Redis AOF 全目录占用。Redis scope logical bytes 与 AOF 文件大小不是同一口径。

删除会 fail closed：检查发现到的所有 RunStore 中是否有 active consumer、active lease，或 owner
run 仍为 pending/running/paused。删除前写 append-only `delete_intent` 和三后端实测，之后逐 backend
写成功/失败和耗时；partial failure 非零退出，可按同一命令重试。Redis 只按 manifest scope prefix
分批删除，禁止 `FLUSHDB`；ES/Milvus 只删除 manifest 指定的三个 indexes/collections。执行删除的 shell
必须能访问目标后端；认证凭据从部署环境读取，不从 manifest 恢复。

Redis AOF 是跨 run 复用 retained store 的必要条件。`config.env` 固定：

```bash
REDIS_DATA_DIR=$CACHE_ROOT/memory-store/redis-aof
REDIS_APPENDONLY=yes
```

启动器要求 `REDIS_APPENDONLY=yes`，并以 `--appendonly yes --appendfsync everysec` 启动共享 Redis。
AOF 目录位于 run/attempt cleanup 路径之外；删除单个 memory store 不会整体清理 AOF。

### 60 题 query rewrite baseline/treatment

`template/evaluation/benchmark/data/longmemeval_s_cleaned_sample60.json` 是非弃答题分层抽取的 60 题固定
样本，六个题型各 10 题，SHA256 为
`6d4061caf6783131c762d2567cdbf735c51e165a67935a643925b594582aa9e6`；对应索引清单为
`template/runtime_tools/samples_sample60.txt`。数据集 JSON 被 Git 忽略，正式启动前必须从受控位置复制并
校验，不得把 sample60 索引误用于完整 500 题文件。

baseline 配置至少固定：

```bash
FROZEN_S_CLEANED_DATA=<path>/longmemeval_s_cleaned_sample60.json
EXPECTED_S_CLEANED_SHA256=6d4061caf6783131c762d2567cdbf735c51e165a67935a643925b594582aa9e6
SAMPLES_FILE=<repo>/template/runtime_tools/samples_sample60.txt
```

先在最新 SUT config 副本上确认 query rewrite 关闭，提交配置后启动 baseline：

```bash
./mem2-lme start --workers 20 --label rw-baseline --skip-preflight true
./mem2-lme status
```

必须等 baseline 状态为 `complete`。60 个 store 由 sealed manifest 保留，不会随 sample 完成自动删除。
启动 treatment 前先记下 baseline 路径和 run id：

```bash
source ./config.env
BASELINE_RESULT=$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["result"])' "$BASE/nightly/state.json")
BASELINE_RUN_ID=$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["run_id"])' "$BASE/nightly/state.json")
```

然后只修改 query rewrite 开关，保持同一 SUT commit、同一 sample60、同一模型/prompt/reasoning/token
和其余 memory 配置，提交后启动 treatment：

```bash
./mem2-lme start --workers 20 --label rw-on --skip-preflight true \
  --samples-file template/runtime_tools/samples_sample60.txt \
  --memory-store-reuse-result "$BASELINE_RESULT" \
  --memory-store-reuse-run-id "$BASELINE_RUN_ID"
```

treatment 的 ingest 不调用 SUT，不创建新 Redis/ES/Milvus scope；它恢复 baseline 的 sample `key2ids`、Scope
和 locator，并用独立 RunStore 记录自己的 retrieve/answer/judge。resolver 要求 source run 为 terminal
`completed|failed`、逐个被选 sample 已成功、store 已 seal、SUT commit 一致，并在每次进入 retrieval 前实测三后端。

若 baseline 只因部分样本失败而整体为 `failed`，可以继续利用其中成功的样本，但必须先按 sample 事实生成
一份只包含 succeeded sample 的清单，并同时传入 `--samples-file`。resolver 接受 terminal
`completed|failed` source run，但仍逐样本要求恰好一个 succeeded task、唯一 `sample.ingest`、非
`empty|missing` 的 sealed manifest，并在 retrieval 前实测三后端；`incomplete` manifest 只有在 live
测量全部成功且非空时才可使用。failed/blocked sample 不得进入清单。该模式不会把 source
run 改成 `completed`，报告中的 reuse 证据会记录 `source_run_status=failed`。

resolver 从正式 MemoryUnit snapshot 的 `segments[].content` 提取正文并校验 manifest content hash。对历史版本已生成的“所有 unit 都是 segmented snapshot，但 manifest hash 精确等于空字符串数组”artifact，允许一次精确兼容并在 reuse evidence 记录 `content_hash_compatibility=legacy-segmented-empty-hash`；其他 hash 不匹配仍拒绝复用。新 store seal 已使用同一正文规则，不再产生这类空 hash。

Redis 连接始终以 manifest 的 `database` 为权威并只生成一个 `/N` path；即使历史 `url_identity` 已包含数据库 path，也不会重复追加成 `/N/N`。

复用分支先应用 source store 的 Redis/ES/Milvus locator，再按当前进程环境重新装载 memory config，然后创建
SUT。这样 query rewrite 等配置沿用 treatment，而 Redis database、ES indexes、Milvus collections 与 Scope 均指向
source store；不得复用 worker 启动时已解析好的新 run config。

query rewrite 通过 `QUERY_REWRITE_ENABLED` 控制最新 SUT 的 `rewrite_enabled`。`gpt-4o-mini` 不实现
`reasoning_effort`。需要关闭 Answer/Judge thinking 时配置：

```bash
ANSWER_JUDGE_MODEL=glm-5.2
ANSWER_JUDGE_THINKING_ENABLED=false
ANSWER_JUDGE_REASONING_EFFORT=
```

启动器会向 QA Gateway 发送 `thinking={"type":"disabled"}`，并在 sample 调度前探测 QA 模型，
要求返回非空正文且 reasoning token 为 0。模型、thinking 开关和空 reasoning 都会进入方法指纹。
先用 rewrite off 启动一轮，再只切换 `QUERY_REWRITE_ENABLED=true` 启动第二轮；两轮都传入同一
`--memory-store-reuse-result`、source run id 和 52 项成功样本清单。
`query_rewrite` 使用独立业务 stage 和
`query_rewrite_llm_*` 超时/attempt 参数，但不进入 Gateway response cache；SUT 将业务调用异常后的失败
交给调用方处理。

## 7. 设置每日起跑时间

可直接在安装 cron 时指定时间和 scheduler worker 数：

```bash
./mem2-lme schedule install --start 23:00 --report 07:00 --workers 32
./mem2-lme schedule show
```

时间格式为 `HH:MM`，时区来自 `config.env` 的 `TIMEZONE`。不传参数时，使用 `NIGHTLY_START_TIME`、`MORNING_REPORT_TIME` 和 `SCHEDULER_MAX_WORKERS`。

修改时间时直接重新执行 `schedule install`；它只替换本包带标记的 cron 区段，不删其他任务。

```bash
./mem2-lme schedule remove
```

早报写到 `work/nightly/morning-report.txt`，也可随时手动执行 `./mem2-lme report`。

## 8. 数据错误与自动恢复

恢复与重试边界如下：

1. 业务层 model access 处理 429、5xx、超时、空输出等瞬时错误；Gateway 每次只转发一次。
2. 单样本 attempt 失败后，scheduler 在同一事务中生成下一 attempt；默认最多 4 次，每次使用全新的 Redis/ES/Milvus scope。
3. 不存在 shell recovery round。finalizer 等到 scheduler terminal，按每个 sample 的最新 attempt 判定成功，不接受被后续 attempt 取代的历史失败，也不放过最新 failed/blocked/cancelled。
4. worker 或宿主中断后，未完成 job 保持 queued/running；expired lease 可由 recover/claim 重新领取，已完成 sample 不会重跑。整个 worker 进程退出时，停止本 run 后再 start 会按 sealed identity 断点恢复。

向量/全文降级 attempt 不会成为 canonical。检测器现在只认显式降级消息或 ERROR/CRITICAL 级后端失败，不再因 MemoryUnit 普通正文里出现 `failed` 就误判。每次 attempt 的判定记录在 `retrieval_health.json`。

可在 `config.env` 调整：

```bash
SCHEDULER_MAX_ATTEMPTS=4
SCHEDULER_LEASE_SECONDS=43200
```

永久 API 失效、ES/Milvus 持续宕机、磁盘满或断电时，结果会明确标为 failed，不会伪造 500/500。

## 9. 常用排障

```bash
./mem2-lme status
./mem2-lme metrics
./mem2-lme doctor

RESULT=$(./mem2-lme paths | sed -n 's/^result=//p')
tail -n 100 "$RESULT/runtime/finalizer.log"
tail -n 100 "$RESULT/runtime/scheduler_worker.log"
tail -n 100 "$RESULT/runtime/llm_gateway.log"
tail -n 100 "$RESULT/runtime/embedding_gateway.log"
cat "$RESULT/runtime/scheduler_status.json"

./mem2-lme stop
```

不要手动把失败 attempt 拷贝为 `result.json`；canonical 只能由严格校验通过后生成。

## 10. 文件位置

- 包根目录：`/home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit/`
- 配置：`config.env`
- 密钥：`work/secrets/`
- 状态：`work/nightly/state.json`
- 代码部署：`work/deploy/`
- 完整结果：`work/results/`
- LLM response cache：`/home/agent-memory/cache/memory_eval/longmemeval/llm-response-v1/cache.sqlite3`
- 结果目录命名：`YYYYMMDD_<label>_r1`，例如 `20260902_nightly_r1`；完整协议、模型与 commit 写入 manifest，不再堆进目录名。
- RunStore：`<result>/runtime/run_store.sqlite3`
- Stage artifacts 和 memory-store manifests：`<result>/artifacts/`
- Redis AOF：`$CACHE_ROOT/memory-store/redis-aof/`（默认值，不随 run 删除）
- 早报：`work/nightly/morning-report.txt`

如果 `setup` 时修改了工作目录，以实际 `BASE` 为准。

## 11. 双 Gateway 与 Token 生命周期

当前使用两个独立进程：

- `gateway.llm_gateway`：接收 extract、dedup、merge、answer 和 judge 的本地请求。
  `mem2-extract` 与 `mem2-qa` 只用于本地认证；上游 API key 由同一 key pool 调度，
  不与 worker 或业务阶段绑定。
- `gateway.embedding_gateway`：接收 `mem2-local` 的 embedding 请求，独立维护 key pool、并发和
  RPM/TPM 窗口。
- `gateway.response_cache`：LLM 进程内对 `extract-v1`、`dedup-single-v1`、`dedup-batch-v1`
  生效；SQLite WAL、默认 2 个只读连接和单 writer 串行写入。

每个 result 下保存：

```text
runtime/gateway-manifest.json
runtime/llm-gateway.json
runtime/embedding-gateway.json
runtime/llm_gateway_state.json
runtime/embedding_gateway_state.json
```

Provider 配置包含 key、全局/单 key 并发、RPM/TPM、冷却和 LLM 额度重置参数；
manifest 只保存配置路径、listener、PID/log 路径和本地 token。配置文件权限为 `0600`。
每 5 秒热加载一次，revision 必须严格递增；失败保留上一份有效配置并增加 failure metric。

LLM key 状态机：

- `active`：正常参与 least-inflight + round-robin 调度。
- `cooling`：普通 429 限流，当前请求切到其他 key，冷却后自动恢复。
- `quota_exceeded`：429 且响应体包含 `budget_exceeded` 或
  `budget has been exceeded`，等待下一个重置点探测，失败后每小时重试。
- `probing`：额度恢复探测中。
- `exhausted`：401/403 认证或权限失败，需人工重新配置。
- `draining`：配置删除后停止接新请求，等在所有飞请求结束后移除。

Embedding 不做每日额度恢复；429 只做限流冷却，401 表示 token 过期，403 表示当前
token 无模型权限。两个 Gateway 都只做一次透明 upstream 转发；业务层独占 retry、timeout
和错误分类。

`GET /metrics` 输出 key pool 状态、每 key inflight、全局并发/队列、滚动 RPM/TPM、
限流/额度/认证轮换、quota probe、配置 revision、热加载失败和 cache 计数。响应头
`X-Mem2-Cache-Status` 为 `hit`、`miss` 或 `bypass`。cache metrics 还给出 pending writer queue、read/write/drop/error
和 eligible/inserted/existing 对账；`read-write-required` 的 `cache.complete=false` 会阻止 finalizer 写出成功 marker。

### Dedup 诊断采样

诊断采样是业务层 runtime policy，只用于后续 dedup cache 可行性分析和 fixture 构造：

```bash
MODEL_IO_CAPTURE_ENABLED=true
MODEL_IO_CAPTURE_STAGES=dedup.batch,dedup.single
MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE=32
MODEL_IO_CAPTURE_MAX_CASE_BYTES=262144
```

输出固定为 `<result>/samples/s*/attempt*/diagnostics/model_io_capture.jsonl`，目录权限 `0700`、
文件权限 `0600`。每个 stage 达到 case 上限，或单个 request canonical bytes 与 response body
合计超过字节上限时整案跳过；不会截断。采样关闭时不会创建 diagnostics 目录或文件。
配置在 run 启动时冻结到 `run.env`，resume 沿用同一策略；改变策略需要新建 attempt。

对已有 audit/capture 做只读可行性分析时，显式指定 results root 或单个 run，并显式指定报告路径：

```bash
PYTHONPATH="$DEPLOY" "$PYTHON_BIN" -m evaluation.scripts.dedup_cache_feasibility \
  /path/to/results-or-run --output /path/to/dedup-cache-feasibility-report.json
```

分析器只接受成功、HTTP 2xx、无协议错误的 dedup capture，并复算 request、组件、response 和
assistant output hash。没有至少两个 run 的完整 capture 时固定输出
`blocked_pending_capture`；`proceed_to_shadow` 只允许进入下一阶段 shadow key 验证，不启用 cache。
