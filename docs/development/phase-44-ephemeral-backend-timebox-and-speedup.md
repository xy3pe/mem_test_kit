# Phase 44: 每任务独立 3-in-1 检索后端容器、固定时间优雅截止与评测提速

状态：implemented

## 1. 权威上下文

- 最终架构：[docs/architecture/longmemeval-final-architecture.md](../architecture/longmemeval-final-architecture.md)（共享响应缓存、SUT 存储隔离与留存清理不变量）。
- 实施计划：[docs/architecture/longmemeval-implementation-plan.md](../architecture/longmemeval-implementation-plan.md)（后端生命周期、清理与恢复边界）。
- 工程结构：[docs/architecture/engineering-structure.md](../architecture/engineering-structure.md)（模块归属与薄入口边界）。

## 2. 目标与不变量

- **目标**：
  1. **Step 1（评测提速与共享缓存加固）**：明确单机 LLM/Embedding 缓存沿用 **SQLite（WAL + zlib）**；修复 `extract-v1` 在新版 `mem2.0` 确定性短 ID 下静默丢弃非空响应写入的 Bug；将高频控频锁表 `provider_admission` 拆出至独立小库 `provider-admission.sqlite3` 消除高并发锁争抢；放开 `MINI8_LLM_RPM` 与超时透传并将默认推荐并发提升至 **`workers: 32`**。
  2. **Step 2（进程组隔离 + 固定时间软截止自动出报告）**：通过 `start_new_session=True` 独立进程组消除中断/超时后的子进程与 worker 孤儿残留；支持默认 **8 小时** 软截止（`--max-hours` / `DAILY_MAX_WALL_HOURS`），调度器提前 5 分钟停止领取新 job、宽限期内落盘已完成题目，超硬时限按进程组干净终止并照常生成带 `time_boxed` 标记的完整报告、汇总与趋势表。
  3. **Step 3（极简每任务 3-in-1 临时后端容器）**：升级现有 [local-mini8/backend/](../../local-mini8/backend/Dockerfile) 3-in-1 镜像（Redis 7.4 + Elasticsearch 8.15.3 + Milvus v2.4.13 嵌入式 etcd/local storage）支持 `amd64`/`arm64` 双架构；每次 `agent_memory` 任务自动起一个绑定随机 loopback 端口与独立临时数据卷的专属容器，跑完并产出报告后直接 `docker rm -fv` **连容器带临时卷一并清理（0 磁盘增长、0 常驻内存残留）**；日常排障直接复用已自动落盘的 `persisted_memory_units.json`、`retrieval_audit.json` 与 `daily_eval_report.html`（7 天内保留、报告三件套永久保留），仅在显式传 `--keep-backend-data` 时 flush 保留原始数据卷供极端排障。
- **必须保持的不变量**：
  - **缓存跨任务共享、检索后端按任务物理隔离**：LLM 与 Embedding SQLite 缓存继续共享 `<DAILY_BENCH_ROOT>/cache/`（仅完整 canonical request key 命中，绝不串脏缓存）；每次 `agent_memory` 任务使用全新独立 3-in-1 容器，从 0 shard / 0 key 起步，任务内继续由 `canon_<run_hash>_<history_hash>` 逻辑隔离。
  - **绝不伪造未跑完题目结果**：8h 软截止收尾只如实汇报已完成题数与指标，未运行题目明确标为 `time_boxed` 跳过。
  - **零孤儿进程、零孤儿容器**：`run.py` / `launch.py` / `deepseek_worker.py` 在同一进程组内按 `killpg` 级联退出；3-in-1 容器由 Context Manager `finally` + 启动前标签扫描兜底回收。
  - **报告与定位产物稳定可读**：每次 `daily.sh run` 默认生成带日期与时间戳的独立报告目录 `reports/<YYYY-MM-DD_HH-MM-SS>/`（同日多次运行各有独立不冲突的访问链接，同时兼容历史 `YYYY-MM-DD/` 目录进趋势与清理）；`daily_eval_report.{html,md,json}` 永久保留（`0644` 供 nginx 与未来网页端直接点击）；`persisted_memory_units.json` / `retrieval_audit.json` / 审计日志保留 7 天后由现有 `daily.sh prune` 清理。
- **非目标**：
  - 不自建独立的 Redis/ES/Milvus 逻辑快照导出器（canonical `history_build` 已自动落盘 `persisted_memory_units.json`、`pre_dedup_candidates.json` 与 `retrieval_audit.json`）。
  - 不引入 `tar.zst` 冷卷压缩、磁盘配额淘汰状态机或 `pin`/`mount` 重型运维命令（因为临时卷默认随容器销毁，0 新增磁盘负担；极端底层复现可凭借永久共享的 LLM + Embedding 缓存 0 API 费用秒级重放单条 history）。
  - 本 Phase 不实现 Web 控制台前端，也不为竞品（`Resurface` / `mnemotree`）启动 3-in-1 容器。

## 3. 当前事实与实测根因

1. **LLM `extract-v1` 缓存漏存与写锁争抢**：
   - [template/gateway/cache_profiles.py](../../template/gateway/cache_profiles.py) 中 `EXTRACT_V1` 的 `minimum_source_count=0`，新版 `mem2.0` 的 `extract` prompt 改为确定性短 ID（无 UUID）后，`prepare_cache_request` 未回退 `exact-chat-v1`，导致 `validate_and_normalize_response` 对非空响应抛出 `response_source_id_unknown` 并被 [local-mini8/response_transport.py](../../local-mini8/response_transport.py) 静默丢弃（首轮 37,815 次 `extract` 仅写入 712 条空 `[]`）。
   - `provider_admission` 高频写锁表与 `llm_responses` 共用同一 SQLite 文件，32 并发下存在无谓写锁竞争。
2. **吞吐与配置硬编码**：
   - 52 万条真实审计日志显示 `workers=16` 下 8 Key 360 RPM 仅利用 54%（193.5 RPM，429 仅 0.26%）；[local-mini8/daily_suite.yml](../../local-mini8/daily_suite.yml) 中 `llm.rpm: 45` 写死覆盖了 `MINI8_LLM_RPM`。
3. **进程树孤儿泄漏**：
   - 实测停止 `daily_runner.py` 与 `run.py` 时，子进程 `launch.py` 及其 16 个 `deepseek_worker.py` 未按进程组级联终止，会持续孤儿运行。
4. **共享常驻后端资源累积**：
   - 线上共享常驻后端已累积 718/1000 ES shards、3.06 GB Redis（320 万 key）、366 个 Milvus collection；宿主机已本地缓存 `redis:7.4-alpine`、`elasticsearch:8.15.3`、`milvusdb/milvus:v2.4.13`，可直接本地构建双架构 3-in-1 镜像。

## 4. 设计与契约

### 4.1 端到端执行流

```mermaid
flowchart TB
    Start["1. 启动前清理残留标签容器\n起任务专属 3-in-1 容器 mem2-run-<slug>-<hex>\n(随机 loopback 端口 + 独立临时卷)"] --> Run["2. 独立进程组执行评测 (start_new_session=True)\nworkers=32 | 共享 SQLite 缓存(含 extract 修复 + 独立 admission 库)\n传入 --deadline-epoch (默认 8h)"]
    Run -->|"正常完成 或 距截止 5 分钟"| Drain["3. 调度器停止 claim 新 job\n宽限期内落盘已完成题目；超硬时限 killpg 整组收尾"]
    Drain --> Report["4. 自动生成完整报告与汇总\ndaily_eval_report.{html,md,json}\ndaily-summary.html + daily-trend.md (含 time_boxed 标记)"]
    Report --> Remove["5. 立即回收容器与临时卷\ndocker rm -fv + 删临时目录 (0 内存与磁盘残留)\n(仅 --keep-backend-data 时先 flush 并保留目录)"]
```

### 4.2 Step 1：共享缓存加固与 32 并发提速

1. **修复 `extract-v1` 缓存漏存**（[local-mini8/response_transport.py](../../local-mini8/response_transport.py)）：
   - 当 `profile == "extract-v1"` 且 `prepare_cache_request` 返回 `identity.source_count == 0` 时，自动降级使用 `prepare_cache_request("exact-chat-v1", body, canonical_model_id=namespace)`；含 UUID 标记的旧版 prompt（`source_count >= 1`）行为不变。
   - 写入校验被拒时在 `cache-events.jsonl` 记录 `cache_write_rejected` 与具体 `reason`，避免静默丢弃。
2. **拆分高频控频库**（[local-mini8/response_transport.py](../../local-mini8/response_transport.py)）：
   - 将 `provider_admission` 迁移至 `<MINI8_CACHE_DIR>/provider-admission.sqlite3`，与 `llm-responses.sqlite3` 彻底物理隔离。
3. **并发与 RPM 透传**（[local-mini8/daily_suite.yml](../../local-mini8/daily_suite.yml)、[local-mini8/suite_config.py](../../local-mini8/suite_config.py)、[local-mini8/local.env.example](../../local-mini8/local.env.example)）：
   - `suite_config.py` 中 `_require_positive_float` 支持环境变量展开后的数字字符串；
   - `daily_suite.yml` 中 `llm.rpm` 改为 `"${MINI8_LLM_RPM:-45}"`；
   - `local.env.example` 推荐并记录 `MINI8_WORKERS=32`、`DAILY_MAX_WALL_HOURS=8`、`MINI8_BACKEND_MODE` 等配置。

### 4.3 Step 2：进程组隔离 + 固定时间软截止自动出报告

1. **配置与 CLI**：
   - `DAILY_MAX_WALL_HOURS`（默认 `8`，设为 `0` 表示不限时）；
   - `DAILY_TIMEBOX_GRACE_SECONDS`（默认 `300`，提前 5 分钟进入 `draining`）；
   - CLI 参数：`daily.sh run --max-hours <float>`（单次覆盖）。
2. **进程组与调度器软截止**：
   - `daily_runner.py` 以 `start_new_session=True` 启动 `run.py`，`run.py` 继承同进程组（或管理子进程组）并在收到 `SIGTERM`/`SIGINT` 时用 `os.killpg` 级联清理整棵子进程树（`launch.py` + 全部 `deepseek_worker.py`），确保 0 孤儿残留。
   - `daily_runner.py` 计算 `hard_deadline = start + max_wall_seconds` 与 `soft_deadline = max(start, hard_deadline - grace_seconds)`，通过 `--deadline-epoch <soft_deadline>` 透传到 `run.py` → `launch.py` → `CanonicalLauncher` → [template/evaluation/control/history_query_scheduler.py](../../template/evaluation/control/history_query_scheduler.py)。
   - `HistoryQueryScheduler` 新增可选参数 `stop_at_epoch: float | None = None`（或 `should_stop: Callable[[], bool]`）：每次 worker claim 新 job 前检查，超过 `soft_deadline` 即停止领取任何新 `history_build` 与 `query_eval`，在途短任务自然落盘退出；若达到 `hard_deadline` 进程仍未退出，`daily_runner.py` 发送 `SIGTERM` 给整个进程组（宽限 15s 后 `SIGKILL`），随即照常生成该 target 报告与汇总。
3. **报告展示与退出码**：
   - 每次 target 结束（无论自然完成还是 `time_boxed`）写入/更新 `run-status.json` 记录 `completion_reason`（`completed` / `time_boxed` / `failed`）与 `time_limit_seconds`；
   - `daily_report.py` 在报告头与 JSON 中清晰标注 `time_boxed` 状态与真实完成题数（不伪造未跑题）；
   - 套件中剩余未开始的 target 记为 `skipped_time_boxed`；
   - `daily_runner.py` 退出码：`0` = 全部完成；`3` = `time_boxed` 优雅部分完成且报告已生成；`1` = 真实失败。

### 4.4 Step 3：双架构每任务 3-in-1 临时后端容器

1. **双架构镜像改造**（[local-mini8/backend/Dockerfile](../../local-mini8/backend/Dockerfile)、[local-mini8/backend/entrypoint.sh](../../local-mini8/backend/entrypoint.sh)）：
   - `Dockerfile` 改用 `ARG` 参数化基础镜像标签（默认 `redis:7.4-alpine`、`docker.elastic.co/elasticsearch/elasticsearch:8.15.3`、`milvusdb/milvus:v2.4.13`），原生支持 `linux/amd64` 与 `linux/arm64` 构建；
   - `entrypoint.sh` 自动查找 `ld-musl-*.so.1`，支持 `ES_JAVA_OPTS`（默认 `-Xms1g -Xmx1g -XX:ActiveProcessorCount=4`）与 `ES_MAX_SHARDS_PER_NODE`（默认 `2000`），新增 `bench-services flush`（`redis-cli SAVE` + `ES POST /_flush`）供 `--keep-backend-data` 使用。
2. **极简单容器托管模块**（`local-mini8/backend_container.py`，~150 行）：
   - `MINI8_BACKEND_MODE` 新增 `ephemeral-docker`（默认镜像 `MINI8_BACKEND_IMAGE=agent-memory-daily-backends:v2`；保留 `external` 与 `colima`）。
   - 仅对 `subject_type == "agent_memory"` 的 target 启动专属容器：
     - 启动前扫描并清理 `label=mem2.role=ephemeral-backend` 且 `owner_pid` 已退出的僵尸容器；
     - 创建临时挂载目录 `<run_dir>/.backend-tmp/{redis,elasticsearch,milvus}`（若显式传 `--keep-backend-data` 则挂载 `<run_dir>/backend-data/`）；
     - `docker run -d --name mem2-run-<slug>-<hex> --stop-timeout 60 --shm-size 512m --ulimit nofile=65536:65536 --cpus 4 --memory 6g --label mem2.role=ephemeral-backend --label mem2.owner_pid=<pid> --mount type=bind,source=<data_dir>,target=/bench-data -p 127.0.0.1:0:6379 -p 127.0.0.1:0:9200 -p 127.0.0.1:0:19530 <image>`；
     - 轮询容器健康状态（最长 120s），读取 `docker port` 动态分配端口并注入该 target 的 `REDIS_PORT`、`ES_URL`、`ES_HOSTS`、`MILVUS_LOW`、`MILVUS_HIGH`；
     - Context Manager `finally` 无论正常完成、8h 超时还是异常失败：
       - 若 `--keep-backend-data` 为真：先 `docker exec <cid> /usr/local/bin/bench-services flush` + `docker stop -t 60` + `docker rm -f`，保留 `<run_dir>/backend-data/`（7 天后随 `daily.sh prune` 清理）；
       - 默认情况（`keep_backend_data=False`）：直接 `docker rm -fv <cid>` 并 `shutil.rmtree(<run_dir>/.backend-tmp)`，**0 磁盘增长、0 内存残留**！

### 4.5 身份与 fingerprint

- `ephemeral-docker` 容器、动态端口、`workers=32`、`max_wall_seconds` 均属于 deployment / runtime policy，**不影响** `method_fingerprint`。
- 修复 `extract-v1` 缓存回退与拆分 `provider-admission.sqlite3` 不改变上游请求内容，对方法论零影响。

### 4.6 迁移和删除

- 在例行机器本地构建 `agent-memory-daily-backends:v2` 并跑通 3 题真机验证后，更新 `local.env`：`MINI8_WORKERS=32`、`MINI8_BACKEND_MODE=ephemeral-docker`、`DAILY_MAX_WALL_HOURS=8`。
- 宿主机旧的 `canonical-infra-*` 容器保持原样不动，每日套件彻底脱离共享常驻后端。
- `daily_prune.py` 在清理过期目录时顺带清理可能因 `--keep-backend-data` 留下的 `<run_dir>/backend-data/`，永久保留报告三件套。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 修改 | `local-mini8/response_transport.py` | 修复 `extract-v1` 在 `source_count == 0` 时回退 `exact-chat-v1`；拆分 `provider-admission.sqlite3`；新增 `cache_write_rejected` 审计字段 |
| 修改 | `local-mini8/daily_suite.yml` | 透传 `MINI8_LLM_RPM` 与超时环境变量 |
| 修改 | `local-mini8/suite_config.py` | `_require_positive_float` 支持数字字符串 |
| 修改 | `local-mini8/local.env.example` | 补充 `MINI8_WORKERS=32`、`DAILY_MAX_WALL_HOURS=8`、`MINI8_BACKEND_IMAGE` 等脱敏模板字段 |
| 修改 | `local-mini8/backend/Dockerfile` | 支持 `amd64`/`arm64` 双架构与 `ARG` 镜像参数化构建 |
| 修改 | `local-mini8/backend/entrypoint.sh` | 自动适配 `ld-musl-*.so.1`、`ES_JAVA_OPTS`、`ES_MAX_SHARDS_PER_NODE` 与 `flush` 子命令 |
| 新增 | `local-mini8/backend_container.py` | 极简每任务 3-in-1 容器托管（动态端口、健康检查、孤儿清理、默认删容器+临时卷、可选 `--keep-backend-data`） |
| 修改 | `template/evaluation/control/history_query_scheduler.py` | 新增可选 `should_stop` 回调支持 `draining` 停止派发新 job |
| 修改 | `template/evaluation/control/canonical_launcher.py` | 将 `should_stop` 回调透传给 `HistoryQueryScheduler` |
| 修改 | `local-mini8/launch.py` | 接收 `--deadline-epoch` 构造 `should_stop` 传给 `CanonicalLauncher` |
| 修改 | `local-mini8/run.py` | 接收 `--deadline-epoch` 透传给 `launch.py`，并按进程组级联终止子进程树防孤儿 |
| 修改 | `local-mini8/daily_runner.py` | 接入 `ephemeral-docker` 容器、`--max-hours` / `DAILY_MAX_WALL_HOURS` 软截止、`--keep-backend-data`、独立进程组与退出码 `3` |
| 修改 | `local-mini8/daily_report.py` | 报告头与 JSON 清晰标注 `completion_reason`（`completed` / `time_boxed`）与时限 |
| 修改 | `local-mini8/daily_prune.py` | 过期清理时一并清理可选保留的 `backend-data/`，永久保护报告三件套 |
| 修改 | `local-mini8/README.md` | 更新 32 并发、8h 软截止与 `ephemeral-docker` 使用文档 |
| 新增 | `tests/unit/local_mini8/test_extract_cache_fallback.py` | 验证无 UUID 非空 `extract` 正常写入并二次命中、含 UUID 行为不变、`provider-admission.sqlite3` 独立隔离 |
| 新增 | `tests/unit/local_mini8/test_backend_container.py` | 验证动态端口解析、异常必删容器与临时目录、`--keep-backend-data` 触发 flush 保留、孤儿清理 |
| 新增 | `tests/integration/local_mini8/test_timebox_graceful_report.py` | 验证软截止停止派发新题、独立进程组无孤儿残留、自动产出 `time_boxed` 报告与退出码 `3` |

## 6. 实施步骤

1. **Step 1**：写 `test_extract_cache_fallback.py` → 修 `response_transport.py`、`suite_config.py`、`daily_suite.yml`、`local.env.example` → 跑通单元测试。
2. **Step 2**：改 `history_query_scheduler.py`、`canonical_launcher.py`、`launch.py`、`run.py`、`daily_runner.py`、`daily_report.py` 实现进程组清理与 8h 软截止自动出报告 → 写并跑通 `test_timebox_graceful_report.py`。
3. **Step 3**：改 `local-mini8/backend/{Dockerfile,entrypoint.sh}`、实现 `backend_container.py` 并接入 `daily_runner.py` 与 `daily_prune.py` → 写并跑通 `test_backend_container.py`。
4. **全量回归与真机验收**：跑通本地 `tests/unit/local_mini8`、`tests/integration/local_mini8`、`tests/unit/gateway` 与 shell 语法检查；推送后在 `113.47.11.30` 本地构建 `agent-memory-daily-backends:v2` 镜像并跑 3 题真机全链路验证（独立容器 → 报告生成 → 容器与临时卷自动清理为空 → 8h 软截止短时验证）。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 新版非空 `extract` 静默漏写缓存 | unit | `tests/unit/local_mini8/test_extract_cache_fallback.py` | 真实 `ResponseCacheStore` + `LocalTransport` 验证写入与二次命中 |
| 32 并发下控频锁与缓存写队列争锁 | unit | `tests/unit/local_mini8/test_extract_cache_fallback.py` | 验证 `provider-admission.sqlite3` 与 `llm-responses.sqlite3` 物理隔离 |
| 8h 软截止丢题、留孤儿进程或不出报告 | integration | `tests/integration/local_mini8/test_timebox_graceful_report.py` | 真实进程组 + 调度器软截止验证无孤儿且产出 `time_boxed` 报告 |
| 异常退出导致 3-in-1 容器或临时卷泄漏 | unit | `tests/unit/local_mini8/test_backend_container.py` | mock docker CLI 验证异常路径仍 `rm -fv` 并删临时目录 |
| Linux `x86_64` 镜像启动与回收兼容性 | e2e（线上验证） | 本地 `docker build` + 3 题真机冒烟 | 真实容器验证健康检查、跑题、出报告与 0 容器/0 卷残留 |

Phase 收尾验证：

```bash
uv_test python -m unittest discover -s tests/unit/local_mini8 -v
uv_test python -m unittest discover -s tests/integration/local_mini8 -v
uv_test python -m unittest discover -s tests/unit/gateway -v
for f in local-mini8/*.sh local-mini8/backend/*.sh; do bash -n "$f" || exit 1; done
```

## 8. 验收与回滚

- **行为验收**：
  - 同题集第二次运行 `extract` LLM 缓存命中率由 `0%` 升至 `> 90%`；
  - `workers=32` 无 SQLite 锁错误；
  - 超时或中断时无残留 `launch.py` / `deepseek_worker.py` 孤儿进程，且自动产出带 `time_boxed` 标记的 `daily_eval_report.html` 与 `daily-summary.html`；
  - 每次 `agent_memory` 任务使用全新独立 3-in-1 容器执行，结束后 `docker ps -a` 无残留容器、无临时卷残留，报告与 `persisted_memory_units.json` 完整可读。
- **回滚**：将 `MINI8_BACKEND_MODE` 切回 `external`、`DAILY_MAX_WALL_HOURS=0` 即可即时回退。

## 9. 风险与未决事项

- **风险**：
  - `workers=32` 在 8 核主机上需在首轮全量观测 CPU load 与 429 率，偏高可通过 `MINI8_WORKERS` 秒级回调。
  - 3-in-1 容器冷启动需 ~25～45s，本地快速调试可切 `MINI8_BACKEND_MODE=external`。
- **未决事项**：无。

## 10. 实施结果

- 状态：implemented
- 实际偏离：
  - 新增时间戳报告目录支持：`daily.sh run` 默认生成 `reports/<YYYY-MM-DD_HH-MM-SS>/`（同日多次运行各有独立链接，同时 `daily_runner.py` / `daily_summary.py` / `daily_prune.py` 兼容历史 `YYYY-MM-DD/` 目录）。
- 测试结果：
  - `tests/unit/local_mini8`: 29/29 OK
  - `tests/integration/local_mini8`: 26/26 OK
  - `local-mini8/test_response_transport.py`: 3/3 OK
  - `tests/unit/gateway`: 64/64 OK
  - `tests/unit/evaluation/control`: 81/81 OK
  - Shell 语法校验（`bash -n` 含 `local-mini8/backend/entrypoint.sh`）：全部通过
- 遗留项：无。
