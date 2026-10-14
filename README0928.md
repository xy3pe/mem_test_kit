# Mem2.0 LongMemEval-S-cleaned 夜跑使用说明（2026-09-28）

本文面向后续接手测试的人，说明如何在当前 SSH 服务器上启动、查看和停止 Mem2.0 的 LongMemEval-S-cleaned 全量测试，以及不同配置应该在哪里修改。

> 夜跑包根目录：`/home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit`
>
> 本文只描述当前目录和脚本的实际行为。不要把 API Key 写进本文、命令历史或结果目录。

## 1. 最短启动流程

登录服务器后执行：

```bash
cd /home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit

# 先确认定时任务和基础服务，避免与自动夜跑撞车
./mem2-lme schedule show
./mem2-lme infra status
./mem2-lme doctor

# label 在同一天必须唯一，例如 manual_01
./mem2-lme start --shards 20 --label manual_01

# 启动后可断开 SSH；任务由 nohup 在后台继续运行
./mem2-lme status
./mem2-lme metrics
```

当前服务器已经安装每日夜跑：Asia/Shanghai 时区 23:00 启动、07:00 生成报告。手动启动前必须先执行 `./mem2-lme schedule show`，确认不会与定时任务同时运行。

代码仓库现在是私有 GitCode 仓库 `flyman986250/mem2-lme-nightly-kit`。远端服务器通过 SSH agent 转发读取仓库，不把本机私钥或 GitCode API token 复制到服务器：

```bash
# 本地：首次或新终端执行
ssh-add ~/.ssh/id_ed25519_gitcode

# 本地：带 agent 转发登录远端
ssh -A mem2-lme
cd /home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit
git fetch origin
git checkout main
git pull --ff-only origin main
```

远端 `.gitignore` 会忽略 `config.env`、`work/`、`formal91p8` 和备份文件，因此拉取代码不会覆盖密钥、历史结果、数据集或运行时数据。修改代码时在本地 `develop` 工作，验证后合并/快进到 `main` 并推送，再由远端执行上面的 `pull`。

建议首次接手时按以下顺序检查：

1. `./mem2-lme status`：确认没有正在运行的测试。
2. `./mem2-lme infra status`：确认 Elasticsearch、两套 Milvus、MinIO、etcd 容器正常。
3. `./mem2-lme doctor`：检查依赖、密钥文件权限、Git、ES、Milvus 和端口。
4. 核对 `config.env` 中的模型名、Key 文件、并发和数据集路径。
5. 使用新的 `label` 启动。

`start` 默认会创建全新的 deploy 和 result 目录。若 `state.json` 上一次状态为 `failed`，且当前夜跑 kit commit、被测引擎 commit、模型、Embedding、存储端点、并发、重试和输出上限等运行配置完全一致，则会复用旧 deploy/result，跳过已完成样本并继续未完成部分。只要配置或被测引擎 commit 有变化，就会创建新 run；同一天已有目录也不会覆盖，而是使用新的 `_r2`、`_r3` 后缀。`running` 状态仍会拒绝启动，避免撞车。

续跑不是从某个模型请求内部恢复，而是复用原 run 的结果目录、运行 manifest 和 attempt 文件：已存在 `COMPLETE` 的样本会跳过，失败或未完成样本会追加新的 attempt。修改模型、被测引擎 commit、数据集、分片数或其他运行参数后，必须开始新的 run。

## 2. 当前目录是如何组织的

```text
mem2-lme-ssh-nightly-kit/
├── mem2-lme                 # 日常统一入口
├── config.env               # 当前生效的运行配置，权限应为 600
├── config.env.example       # 配置示例，不会被运行脚本自动读取
├── start_nightly.sh         # 创建新 deploy/result 并启动运行时
├── doctor.sh                # 启动前检查
├── status.sh                # 简要进度
├── metrics.sh               # 指标和最终门禁
├── report.sh                # 生成/打印报告
├── stop.sh                  # 只停止 state.json 记录的当前任务
├── schedule.sh              # 管理本夜跑包的 cron 区段
├── infra/                   # ES + 双 Milvus 的 Docker Compose 定义
├── template/
│   ├── evaluation/          # 会复制进每次新 deploy 的评测 overlay
│   └── runtime_tools/       # 启动、分片、重试、汇总、代理等运行脚本
└── work/
    ├── secrets/             # Chat、Embedding、GitCode 密钥；不得公开
    ├── nightly/             # state.json、cron 日志、早报
    ├── deploy/              # 每次运行的代码快照和运行工具快照
    ├── results/             # 每次运行的结果、审计、日志和样本 artifacts
    ├── infra-data/          # 内置 ES/Milvus/MinIO/etcd 的持久数据
    ├── formal91p8/          # 冻结数据和历史诊断入口，不是日常启动入口
    └── results-gitcode/     # 结果发布仓库工作区
```

截至 2026-09-28 的只读盘点：整个夜跑包约 13 GB，其中 `work/results` 约 9.2 GB、`work/deploy` 约 1.1 GB、`work/infra-data` 约 814 MB、`work/formal91p8` 约 445 MB、`work/results-gitcode` 约 209 MB。大小会随测试变化；这些目录用途不同，不要按体积直接删除。

当前主要历史结果目录为：

```text
work/results/20260914_nightly_r1
work/results/20260918_scleanedfull_r1
work/results/20260925_nightly_r1
work/results/20260926_nightly_r1
work/results/20260927_nightly_r1
```

## 3. 配置在哪里修改

配置分为三层。修改前先判断参数属于哪一层。

### 3.1 日常运行配置：`config.env`

路径：

```text
/home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit/config.env
```

它是 `./mem2-lme start` 实际读取的配置。常用字段如下：

| 目的 | 字段 | 说明 |
|---|---|---|
| 工作目录 | `BASE` | deploy、results、nightly、secrets 的根目录 |
| 默认题目分片数 | `DEFAULT_SHARDS` | `start --shards N` 可临时覆盖；允许 1–32 |
| 时区和定时 | `TIMEZONE`、`NIGHTLY_START_TIME`、`MORNING_REPORT_TIME` | 修改时间后还要重新执行 `schedule install` |
| 源码版本 | `REPO_URL`、`REPO_BRANCH`、`FORMAL_BASE_COMMIT` | 当前通过 commit 固定代码版本 |
| S-cleaned 数据 | `FROZEN_S_CLEANED_DATA`、`EXPECTED_S_CLEANED_SHA256` | 启动器会校验哈希并复制到新 deploy |
| Chat 模型 | `CHAT_UPSTREAM_URL`、`CHAT_MODEL`、`CHAT_KEY_FILE` | 抽取、去重、Answer、Judge 共用模型名和 Key 池；当前示例为 `GLM-5.3-Flash` |
| 抽取思考强度 | `EXTRACT_REASONING_EFFORT` | 当前为 `low`；上游 GLM 路由不支持关闭思考，这一参数也会进入续跑指纹 |
| Embedding | `EMBED_UPSTREAM_URL`、`EMBED_MODEL`、`EMBED_DIMENSION`、`EMBED_KEY_FILE` | 当前为远程 embedding 服务 |
| 存储后端 | `ES_URL`、`MILVUS_LOW`、`MILVUS_HIGH` | 一套 ES、两套 Milvus |
| Chat 并发 | `CHAT_CONCURRENCY` | 抽取代理和 Answer/Judge 代理分别采用该上限，不是两者合计值 |
| Embedding 并发 | `BGE_CONCURRENCY` | embedding 代理的上游并发上限 |
| 样本恢复 | `SAMPLE_ATTEMPTS`、`RECOVERY_ROUNDS` | 单题尝试次数和最终定点恢复轮数 |
| 输出长度 | `ANSWER_MAX_TOKENS`、`JUDGE_MAX_TOKENS` | Answer/Judge 的输出上限 |
| 自动发布 | `AUTO_PUBLISH_RESULTS` 及 `RESULTS_*` | 只有严格完成的结果才能发布 |

当前 `config.env` 的关键非密钥值是：

```text
DEFAULT_SHARDS=20
CHAT_MODEL=GLM-5.3-Flash
CHAT_CONCURRENCY=10
BGE_CONCURRENCY=10
SAMPLE_ATTEMPTS=4
RECOVERY_ROUNDS=2
ANSWER_MAX_TOKENS=16384
JUDGE_MAX_TOKENS=4096
```

截至本次交接，`GLM-5.3-Flash` 的 3 个 Chat API key 均已直接调用上游验证成功，返回 HTTP 200；key 内容不会写入代码、文档或命令输出。

当前夜跑已切换到 `GLM-5.3-Flash`。当前上游路由不支持关闭思考，抽取/去重改为 `low` 思考，Answer/Judge 使用上游默认思考模式。三把 key 在这两种模式下均已验证 HTTP 200、有输出且有 reasoning token。历史 deploy 会保留自己的模型快照，新运行读取根目录配置，不会自动继承历史 deploy。

不要在已配置好的服务器上随意再次执行 `./mem2-lme setup`。`setup` 是首次初始化入口，会重新询问配置并写入 `config.env` 和密钥文件。

### 3.2 密钥配置：`work/secrets/`

`config.env` 只保存密钥文件路径，实际密钥位于：

```text
work/secrets/chat_api_keys.txt   # Chat Key，每行一个
work/secrets/embed_api_key.txt   # Embedding Key
```

密钥文件必须非空且权限为 600：

```bash
chmod 600 work/secrets/chat_api_keys.txt work/secrets/embed_api_key.txt
```

只检查数量和权限，不显示密钥内容：

```bash
awk 'NF{n++} END{print "chat keys:", n+0}' work/secrets/chat_api_keys.txt
stat -c '%a %n' work/secrets/chat_api_keys.txt work/secrets/embed_api_key.txt
```

### 3.3 固定评测协议：`template/`

下面这些参数不在 `config.env`，而是在模板代码中定义。修改模板只影响之后创建的新 deploy；已经启动的任务使用 `work/deploy/<本次目录>/` 内的快照，不会被根目录模板动态改变。

| 参数 | 修改位置 | 当前模板值 |
|---|---|---|
| 数据集和单题命令 | `template/runtime_tools/run_shard.sh` | `longmemeval_s_cleaned.json` |
| 对话粒度 | `template/runtime_tools/run_shard.sh` | `dialogue_turn` |
| 单 turn 长度 | `template/runtime_tools/run_shard.sh` | `4096` 字符 |
| Recall TopK | `template/runtime_tools/run_shard.sh` | `200` |
| Answer/Judge cutoff | `template/runtime_tools/run_shard.sh` | `50,10,20` |
| Answer temperature | `template/runtime_tools/run_shard.sh` | `0.0` |
| 单题评测进程并发 | `template/runtime_tools/run_shard.sh` | `--concurrency 1` |
| 抽取思考强度 | `config.env`、`template/runtime_tools/launch.sh` | 抽取代理带 `--reasoning-effort "$EXTRACT_REASONING_EFFORT"`，当前为 `low` |
| Answer/Judge 思考 | `template/runtime_tools/launch.sh` | QA 代理按开启思考的协议运行 |
| 代理超时与瞬时重试 | `template/runtime_tools/launch.sh` | 超时 1800 秒，最多 12 次瞬时重试 |
| chunk、存储、融合和召回 | `template/evaluation/configs/longmemeval_0804.yml` | chunk 1024、IP、RRF 2:1/k20、rerank 关闭、recall_max 200 |
| 题目列表 | `template/runtime_tools/samples_full.txt` | 全量样本编号 |

特别注意：`--recall-top-k 200` 表示先召回最多 200 条记忆，不等于已经对 cutoff 200 完成 Answer/Judge。当前模板的 `--answer-cutoffs 50,10,20` 只会统计 Top50、Top10、Top20。若后续要正式统计 Top100/Top200，需要在新运行启动前修改 `template/runtime_tools/run_shard.sh` 中的 `--answer-cutoffs`，例如加入 `100,200`，并同步检查汇总脚本是否输出这些档位。

如果修改了数据集文件，还必须同步更新 `config.env` 的 `EXPECTED_S_CLEANED_SHA256`；否则启动器会因哈希不一致而拒绝运行。

## 4. 启动时实际发生什么

```text
mem2-lme start
  → start_nightly.sh：校验配置、数据集、commit 和新目录
  → 创建全新 work/deploy 与 work/results
  → launch.sh：启动 Redis、Embedding、Extract、Answer/Judge 代理
  → reasoning_mode_probe.py：验证抽取/问答思考模式
  → 先完整预检 sample 0
  → 预检通过后再启动 N 个分片并行跑全量样本
```

每个分片内的题目按顺序执行。`--shards` 决定同时活跃的题目 worker 数量；`CHAT_CONCURRENCY` 决定两个 Chat 代理各自允许的上游 LLM 请求并发。二者不是同一个概念，增加分片不保证 LLM 并发同比增加。

启动命令会冻结以下内容：

- 官方源码 commit；
- S-cleaned 数据及 SHA256；
- `template/evaluation`；
- `template/runtime_tools`；
- 本次运行 manifest 和代码哈希。

因此，运行开始后不要直接修改该次 deploy；否则结果与启动时记录的协议可能不一致。

## 5. 运行管理

### 查看状态和路径

```bash
./mem2-lme status
./mem2-lme metrics
./mem2-lme report
./mem2-lme paths
```

- `status`：状态、有效题数、失败数、Top10/20/50、检索时延、活跃 worker。
- `metrics`：更完整的正确率、题型、时延、API 重试和最终门禁。
- `report`：写入并打印当前早报。
- `paths`：打印 `state.json` 当前记录的 deploy/result 路径。

### 查看日志

```bash
RESULT=$(./mem2-lme paths | sed -n 's/^result=//p')

tail -n 100 "$RESULT/runtime/preflight_sample0.log"
tail -n 100 "$RESULT/runtime/finalizer.log"
tail -n 100 "$RESULT/runtime/recovery.log"
tail -n 100 "$RESULT/runtime/extract_chat_proxy.log"
tail -n 100 "$RESULT/runtime/answer_judge_chat_proxy.log"
tail -n 100 "$RESULT/runtime/cloud_bge.log"
```

结果目录中最重要的内容：

```text
runtime/manifest.txt                     # 本次协议快照
runtime/stage_summary.json               # 汇总指标
runtime/*audit*.jsonl                    # LLM/Embedding 请求审计
shards/shardN/samples/sNNN/result.json   # canonical 单题结果
shards/shardN/samples/sNNN/attempt*/     # 每次尝试的日志、召回与 artifacts
EXPERIMENT_COMPLETE                      # 严格完成标志
EXPERIMENT_FAILED                        # 失败标志
```

只有 `EXPERIMENT_COMPLETE` 和 `LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE` 同时存在、`EXPERIMENT_FAILED` 不存在，并且汇总中 failed/invalid/missing 均为空时，才应把结果视为正式完成。

### 停止任务

```bash
./mem2-lme stop
```

该命令只停止 `work/nightly/state.json` 记录的任务，并把状态标记为 `user_stopped`。停止前后都应再次执行 `./mem2-lme status`。不要使用模糊进程名批量结束其他项目。

## 6. 每日自动运行

查看当前 cron：

```bash
./mem2-lme schedule show
```

安装或更新本夜跑包的 cron 区段：

```bash
./mem2-lme schedule install --start 23:00 --report 07:00 --shards 20
```

移除本夜跑包的 cron 区段：

```bash
./mem2-lme schedule remove
```

修改 `config.env` 中的 `NIGHTLY_START_TIME`、`MORNING_REPORT_TIME` 或 `DEFAULT_SHARDS` 不会自动改写已有 crontab；必须重新执行 `schedule install` 才会生效。

相关文件：

```text
work/nightly/state.json
work/nightly/cron-start.log
work/nightly/cron-report.log
work/nightly/morning-report.txt
```

## 7. 常见启动问题

### `previous nightly state is still running`

先执行：

```bash
./mem2-lme status
./mem2-lme paths
```

不要直接改 `state.json`。确认任务确实需要终止时使用 `./mem2-lme stop`。

### `fresh deploy/result path already exists`

同一天已经使用过相同 label，且上一轮并非可恢复的 `failed`。检查旧结果后，使用新的 label，例如：

```bash
./mem2-lme start --shards 20 --label manual_02
```

### `port already in use`

可能已有本夜跑代理或其他服务占用 16483、18937、18938、18939。先查当前任务和监听进程，不要直接杀掉未知服务。

### 数据集 hash mismatch

核对：

```bash
source ./config.env
sha256sum "$FROZEN_S_CLEANED_DATA"
printf '%s\n' "$EXPECTED_S_CLEANED_SHA256"
```

只有确认数据集版本确实需要更换后，才同时更新文件和期望哈希。

### 模型不可用、401/403/404

检查 `config.env` 的 `CHAT_UPSTREAM_URL`、`CHAT_MODEL`、`CHAT_KEY_FILE`，并确认 Key 文件权限为 600。`doctor` 检查密钥文件存在性和权限，但不会证明指定模型对每个 Key 都可调用；启动阶段的 reasoning-mode probe 才会实际验证模型行为。

### 429 或重试过多

优先降低 `CHAT_CONCURRENCY`，或减少 `--shards`，不要通过无限提高重试次数掩盖持续限流。变更只对新启动的代理生效。

### 磁盘空间不足

```bash
df -h / /home
du -sh work/* 2>/dev/null | sort -h
```

`work/results` 包含分析抽取质量、召回证据、Answer/Judge 和错误题所需的重要 artifacts；`work/infra-data` 可能同时服务 ES/Milvus。未确认归属和保留需求前，不要删除结果、deploy、Docker 数据或其他项目目录。

## 8. 修改配置后的最小检查

修改配置后、正式启动前，至少执行：

```bash
cd /home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit
./mem2-lme schedule show
./mem2-lme infra status
./mem2-lme doctor

grep -E '^(DEFAULT_SHARDS|CHAT_MODEL|CHAT_CONCURRENCY|BGE_CONCURRENCY|SAMPLE_ATTEMPTS|RECOVERY_ROUNDS|ANSWER_MAX_TOKENS|JUDGE_MAX_TOKENS)=' config.env
grep -nE -- '--recall-top-k|--answer-cutoffs|--dialogue-turn-max-chars' template/runtime_tools/run_shard.sh
```

确认无误后，再用新的 label 启动。启动后先观察 sample 0 预检日志；预检通过并出现正式分片 worker 后，才说明全量阶段已经开始。
