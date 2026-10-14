# Mem2.0 LongMemEval SSH 夜跑包

## 当前正式框架（2026-09-02 混合版）

服务器 cron 使用 `./mem2-lme` 的 20-shard 旧夜跑底座，并冻结官方 Mem2.0
commit `88ebf7b6a5f7cdd28fbb0dd03cff4e15cd7a2a0f`。只从 GitCode
`weixin_55516555/test_longmemeval` commit
`844eef328f63784b571c590962318203d2e7c640` 移植六项：超长 turn 处理、关闭
Extraction fidelity、不保留原始来源、Answer temperature=0、Judge max
tokens=4096，以及 91.8 Answer prompt。纯 GitCode `./formal91p8` 保留作诊断和
回滚入口，不再是定时夜跑入口。

```bash
./mem2-lme start --shards 20 --label manual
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
0、Judge max tokens 为 4096；Answer/Judge thinking 开启，memory thinking 关闭。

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
./mem2-lme start --shards 20
./mem2-lme status
./mem2-lme metrics
./mem2-lme report
./mem2-lme stop
./mem2-lme storage status
```

`metrics` 一次输出 valid/500、Top10/20/50、六题型 Top50、检索端到端时延、API 重试/耗尽和最终门禁。

## 1. 固定评测协议

- LongMemEval-S-cleaned 500 题，完整 haystack 全会话构建，`dialogue_turn`，`chunk_size=1024`。
- 超过 4096 字符的 dialogue turn 按句切分并携带有界前文；不启用 Extraction
  fidelity，不持久化原始 `/messages`、`source_ref` 或 evidence。
- GLM-5.3-Flash：抽取与 dedup 使用 `EXTRACT_REASONING_EFFORT=low`；Answer/Judge 使用上游默认思考模式。当前上游路由不支持关闭思考。
- 抽取池 10 槽、Answer/Judge 池 10 槽，相互独立，无本地 TPM 桶。
- SiliconFlow `BAAI/bge-m3`，默认 10 并发。
- 两套标准 Milvus v2.4.13，默认 19539/19540；Elasticsearch 19200。
- RRF `vector2/keyword1/k20`，无 rerank，recall 200，输出 Top10/20/50。
- Answer/Judge 顺序 Top50 -> Top10 -> Top20；保持 RRF 顺序，不做召回后时间排序。
- Answer temperature=0、Answer max tokens=16384；Judge temperature=0、Judge
  max tokens=4096；Answer prompt 固定为 GitCode 91.8 哈希 `59f155...`。
- 每个样本默认最多 4 次完整尝试；首轮后对 failed/invalid/missing 自动定点补跑 2 轮。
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

`setup` 会询问：工作目录、缓存与 Docker 数据目录、分片数、时区、每日开始时间、早报时间、Mem2 仓库、GLM/Embedding endpoint、ES/Milvus 以及 API key。部署到上述目录时，默认工作目录为：

```text
/home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit/work/
```

密钥隐藏输入，保存在 `work/secrets/`，权限 600，不写入 manifest。`setup` 会创建独立 venv、安装依赖，最后运行：

```bash
./mem2-lme doctor
```

## 5. 手动启动与一键指标

```bash
./mem2-lme start --shards 20 --label manual
./mem2-lme status
./mem2-lme metrics
```

`start` 返回 `STARTED` 后可断开 SSH，内部使用 `nohup`。若上一轮为 `failed` 且运行指纹与当前配置一致，会返回 `RESUMED` 并复用原结果目录；否则创建新的结果目录。`status` 给紧凑进度，`metrics` 给主要结果和门禁。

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

## 6. 设置每日起跑时间

可直接在安装 cron 时指定时间和分片：

```bash
./mem2-lme schedule install --start 23:00 --report 07:00 --shards 20
./mem2-lme schedule show
```

时间格式为 `HH:MM`，时区来自 `config.env` 的 `TIMEZONE`。不传参数时，使用 `NIGHTLY_START_TIME`、`MORNING_REPORT_TIME`和 `DEFAULT_SHARDS`。

修改时间时直接重新执行 `schedule install`；它只替换本包带标记的 cron 区段，不删其他任务。

```bash
./mem2-lme schedule remove
```

早报写到 `work/nightly/morning-report.txt`，也可随时手动执行 `./mem2-lme report`。

## 7. 数据错误与自动恢复

三层恢复按顺序工作：

1. Chat/BGE 代理处理 429、5xx、超时、空输出等瞬时错误。
2. 单样本失败时换全新 Redis/ES/Milvus scope，默认完整尝试 4 次。
3. 所有分片结束后，finalizer 只定点补跑 failed/invalid/missing，默认 2 轮。

向量/全文降级 attempt 不会成为 canonical。检测器现在只认显式降级消息或 ERROR/CRITICAL 级后端失败，不再因 MemoryUnit 普通正文里出现 `failed` 就误判。每次 attempt 的判定记录在 `retrieval_health.json`。

可在 `config.env` 调整：

```bash
SAMPLE_ATTEMPTS=4
RECOVERY_ROUNDS=2
```

永久 API 失效、ES/Milvus 持续宕机、磁盘满或断电时，结果会明确标为 failed，不会伪造 500/500。

## 8. 常用排障

```bash
./mem2-lme status
./mem2-lme metrics
./mem2-lme doctor

RESULT=$(./mem2-lme paths | sed -n 's/^result=//p')
tail -n 100 "$RESULT/runtime/finalizer.log"
tail -n 100 "$RESULT/runtime/recovery.log"
tail -n 100 "$RESULT/runtime/extract_chat_proxy.log"
tail -n 100 "$RESULT/runtime/answer_judge_chat_proxy.log"
tail -n 100 "$RESULT/runtime/cloud_bge.log"

./mem2-lme stop
```

不要手动把失败 attempt 拷贝为 `result.json`；canonical 只能由严格校验通过后生成。

## 9. 文件位置

- 包根目录：`/home/agent-memory/benchmark/longmemeval/mem2-lme-ssh-nightly-kit/`
- 配置：`config.env`
- 密钥：`work/secrets/`
- 状态：`work/nightly/state.json`
- 代码部署：`work/deploy/`
- 完整结果：`work/results/`
- 结果目录命名：`YYYYMMDD_<label>_r1`，例如 `20260902_nightly_r1`；完整协议、模型与 commit 写入 manifest，不再堆进目录名。
- 早报：`work/nightly/morning-report.txt`

如果 `setup` 时修改了工作目录，以实际 `BASE` 为准。
