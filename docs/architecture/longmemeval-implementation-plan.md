# LongMemEval 最终实施计划

状态：canonical implementation plan。
上游架构：`longmemeval-final-architecture.md`。
范围：Phase 0-7，从契约冻结到 Scheduler 演进。

本文只展开实施顺序、文件级改动、测试、上线、验收和回滚。任何与本文冲突的
A/B 历史方案都不作为开发依据。

## 1. 执行原则

1. 每个 Phase 都必须形成可运行、可验收的纵切能力。
2. 不在运行中的 sealed deployment 上直接改代码。
3. 不新增长期并行的两套执行路径。
4. 不保留旧 fingerprint、旧 marker、旧代理 retry 的兼容层。
5. 能用已有依赖解决的能力不新引入服务。
6. 先验证正确性，再验证性能。
7. 每个风险能力单独上线，失败可独立关闭或回滚。
8. 正式 formal 路径始终优先保持可用。

实施中允许的“开关”只有：

- `cache mode: read-only | read-write | read-write-required`。
- artifact profile：`none | formal | debug`。
- run mode：formal / retrieval-first / hybrid / replay。
- 部署指向：旧 sealed deployment 或新 deployment。

不允许用长期 feature flag 同时保留旧实现和新实现。

### 1.1 阶段开发门禁

每个 Phase 开始编码前，必须完成以下流程：

1. 从 `docs/development/phase-template.md` 创建 `docs/development/phase-N-<slug>.md`。
2. 写清目标、非目标、当前事实、接口、身份/fingerprint、配置、错误语义、状态事务、文件变更、迁移删除、回滚和最小充分测试。
3. 按 `docs/development/README.md` 的完备性门禁自检；未决事项不为空时保持 `draft`。
4. 状态改为 `ready` 后才开始实现和测试。
5. 完成后改为 `implemented`，记录实际偏离、测试证据和遗留项。

Phase 指南是当前 Phase 的执行层，不复制或覆盖本计划。发现目标冲突时以最终架构为准，先修正
canonical 文档和 Phase 指南，再继续代码。

## 2. 完成定义

整个计划完成时，必须满足：

```text
method_fingerprint
  != runtime_deployment_id
  != runtime_policy_revision
  != runtime_state_snapshot

one business attempt
  -> one proxy request
  -> cache hit or at most one upstream request

Stage complete
  -> artifact committed
  + RunStore event/state/artifact manifest committed
  + lease valid

first version cache
  -> extraction model response only

formal / probe / replay
  -> reports isolated
```

还必须满足：

- formal full-stack 500 题可运行。
- extraction cache 复跑 upstream 请求为 0。
- 旧 run 不迁移也不双读。
- LLM/BGE 双进程可独立 reload、drain、重启。
- resume 不重复已完成 Stage。
- 所有失败可按 run/sample/session/stage/attempt 定位。

## 3. 阶段总览

| Phase | 目标 | 运行影响 | 预计工程量 | 前置 |
| --- | --- | --- | --- | --- |
| 0 | 契约、schema、测试骨架 | 无 | 2-4 人日 | 无 |
| 1 | 四层身份与启动切换 | 新 run | 2-4 人日 | Phase 0 |
| 2 | 业务 Model Access Adapter | 暂停或新 attempt | 5-8 人日 | Phase 0、1 |
| 3 | 双进程 Gateway 与调度 | drain 后重启 | 6-10 人日 | Phase 0、1 |
| 4 | Extraction response cache v1 | 新 attempt | 6-10 人日 | Phase 2、3 |
| 4b | Dedup cache 可行性 | 无生产影响 | 2-3 人日 | Phase 4 |
| 5 | Stage checkpoint、RunStore、SUT memory store、Event | 新 run | 8-12 人日 | Phase 0-4 |
| 6 | Retrieval-first、Hybrid、QA Replay | 新 probe run | 6-10 人日 | Phase 5 |
| 7 | Scheduler 与 Campaign 并行 run | 受控并行 run | 7-14 人日 | Phase 5、6 |

粗略总计：44-76 人日，不含大规模远程运维和真实 500 题验证。

Phase 8-24 是在本计划主体完成后增长的增量开发指南；新测评系统从 Phase 25 开始的统一顺序、
依赖和状态见
[new-evaluation-system-implementation-roadmap.md](../development/new-evaluation-system-implementation-roadmap.md)。
本文件继续作为 Phase 0-7 的 canonical 架构实施计划，不重复维护后续 Phase 状态。

可并行关系：

- Phase 1 与 Phase 2 的 schema 设计可部分并行。
- Phase 2 和 Phase 3 在请求协议冻结后可并行实现，但必须联合验收。
- Phase 5 的 RunStore schema 可在 Phase 0 后开始，生产接入必须等 Phase 4 稳定。
- Phase 6 依赖 Phase 5 artifact，不应提前读取不稳定状态。

## 4. Phase 0：契约与设计冻结

### 4.1 目标

把跨模块协议先写成可测试代码，避免后续每个 Phase 重新定义身份、事件和请求语义。

### 4.2 新增文件

建议路径：

```text
template/evaluation/contracts/specs.py
template/evaluation/contracts/method_manifest.py
template/evaluation/contracts/runtime_identity.py
template/evaluation/contracts/events.py
template/evaluation/storage/artifact_store.py
template/evaluation/storage/run_store.py
```

职责：

| 文件 | 职责 |
| --- | --- |
| `specs.py` | ExperimentSpec、MethodManifest、RuntimeProfile、StageResult、typed errors |
| `method_manifest.py` | method source materialize、allowlist、canonical JSON、fingerprint |
| `runtime_identity.py` | release contract/hash、deployment id、policy revision、state snapshot |
| `events.py` | 业务和 gateway event schema、canonical serialization |
| `artifact_store.py` | 临时文件、fsync、atomic rename、hash |
| `run_store.py` | SQLite schema、transaction helpers、lease primitives |

### 4.3 新增测试

```text
tests/unit/evaluation/contracts/test_specs.py
tests/unit/evaluation/contracts/test_method_manifest.py
tests/integration/evaluation/contracts/test_runtime_identity.py
tests/unit/evaluation/contracts/test_event_schema.py
tests/unit/evaluation/storage/test_artifact_store.py
tests/integration/evaluation/storage/test_run_store.py
```

必须覆盖：

- canonical JSON 稳定。
- method manifest source 缺失时启动失败。
- key active/cooling 状态不影响 deployment id。
- artifact atomic rename 和 hash。
- event/state 同事务提交。
- SQLite reopen 后状态一致。
- 相同 clean commit 和 deployment contract 生成相同 release identity。
- clean working tree 检查失败、未知 commit 或 contract 无法验证时 formal start 拒绝。

### 4.4 契约内容

Method：

- dataset hash。
- protocol。
- prompt、model、reasoning、sampling、effective max tokens。
- `request_contract_version`。
- code allowlist。
- method fingerprint 规则。

Runtime：

- deployment id：代码、拓扑、route/listener、schema。
- release identity：clean working tree 的 Git commit SHA、tracked deployment contract hash、dirty=false。
- policy revision：并发、key pool、retry、timeout、cache reader/writer。
- state snapshot：key/inflight/queue 实时状态。

Gateway：

- request/response headers。
- local token 认证。
- cache profile allowlist。
- typed 503 pool/admission failure。

Event：

- run/sample/stage/attempt/correlation。
- business semantic fields。
- gateway operational fields。
- artifact ref/hash。

### 4.5 阻断验收

- 相同输入重复计算所有 hash 完全一致。
- payload 影响代码变化会改变 method fingerprint。
- 只改 retry/log 代码不改变 method fingerprint。
- key 状态变化不改变 deployment id。
- 同一 clean commit 和 contract 的重复部署生成相同 deployment id。
- `git status --porcelain` 非空或缺少 release contract 的 formal start 被拒绝。
- secret、host path、runtime policy 和 state 不进入 Git 身份或 deployment contract hash。
- 事件和 state 不能出现半提交。
- schema 校验失败阻止 run start。

### 4.6 上线与回滚

运行影响：无。

上线方式：只新增模块和测试，不接入正式执行。

回滚：删除或停止引用新模块，无需数据迁移。

## 5. Phase 1：身份与启动切换

### 5.1 目标

将当前单一 `RUN_FINGERPRINT` 替换为四层身份，建立新的启动、resume 和 doctor 判定。

### 5.2 修改文件

```text
template/evaluation/contracts/method_manifest.py
template/evaluation/contracts/runtime_identity.py
template/evaluation/control/release.py
start_nightly.sh
template/runtime_tools/launch.sh
infra.sh
```

如当前文件路径在部署时扁平化，先在部署脚本中保持同一逻辑边界，不用兼容旧文件名。

`template/runtime_tools/launch.sh` 只作为现有部署入口的薄包装；身份和
状态生成逻辑必须落在 `evaluation/contracts/` 与 `evaluation/control/`，不能继续写入
`runtime_tools`。Phase 5 删除这些旧入口。

### 5.3 实施步骤

1. 构建 release 前读取完整 Git commit SHA，要求 `git status --porcelain` 为空并生成 release contract hash。
2. 从 clean commit 构建不可变 release；工作区不干净、未知 commit 或 contract 校验失败时拒绝启动。
3. 在 fingerprint 计算前 materialize method source。
4. 仅 hash allowlist 文件，不再 hash `template/evaluation` 全目录。
5. 生成 `method_manifest.json`。
6. 计算 `method_fingerprint`。
7. 计算 `runtime_deployment_id`，纳入 Git commit 和 release contract hash。
8. 为 LLM/BGE 分别生成 provider policy revision。
9. 启动 doctor 比较 method/deployment/policy 和 release identity。
10. state/manifest 写入新字段和 release commit。
11. 旧 state 缺少新字段时判为不可续跑。
12. 删除旧 `run_fingerprint` 分支。

### 5.4 Resume 矩阵

| method | deployment | 动作 |
| --- | --- | --- |
| 相同 | 相同 | resume |
| 相同 | 不同 | 新 attempt 或 drain/restart |
| 不同 | 任意 | 新 run |

key 状态变化、并发变化和 retry 变化不得阻断开 resume。

### 5.5 测试

```text
tests/unit/evaluation/contracts/test_identity_fingerprint.py
tests/integration/evaluation/control/test_resume_decision.py
```

- endpoint、cache、attempt、concurrency 不变 method fingerprint。
- prompt、model、reasoning、dataset、payload code 改变 method fingerprint。
- key 状态不改变 deployment id。
- `git status --porcelain` 非空、未知 commit 或缺失 release contract 禁止 formal start。
- commit、tracked deployment contract 和 schema 相同时 deployment id 可复现。
- secret、runtime policy 和 runtime state 不改变 method/deployment identity。
- 旧 run 被拒绝 resume。
- 相同 method/deployment 可 resume。
- deployment 不同要求新 attempt。

### 5.6 阻断验收

- 启动日志可分别打印 method、deployment 和 policy。
- 无旧 `run_fingerprint` 双读。
- 无整目录 hash 进入方法身份。
- 修改 key 状态不改变 resume 结果。
- formal manifest 保存完整 Git commit SHA、release contract hash 和 dirty=false。
- 运行中 release 目录与 manifest 记录的 commit/contract 一致。
- runtime hot reload 不要求修改远程 Git 工作区。

### 5.7 上线与回滚

- 当前运行旧 run 不切换；可用旧 sealed deployment 完成。
- 新 run 从 Phase 1 后新 manifest 开始。
- 回滚通过重新部署上一版；不跨版本续跑。

风险：method allowlist 漏掉行为代码。缓解：golden payload snapshot 和保守文件归属。

## 6. Phase 2：业务 Model Access Adapter

### 6.1 目标

把 LLM/embedding 的 payload 构造、attempt、timeout、backoff、错误分类和语义审计统一到业务层。

### 6.2 新增文件

```text
template/evaluation/model_access/common_call.py
template/evaluation/model_access/llm_request.py
template/evaluation/model_access/llm_call.py
template/evaluation/model_access/llm_adapter.py
template/evaluation/model_access/llm_stage.py
template/evaluation/model_access/embedding_request.py
template/evaluation/model_access/embedding_call.py
template/evaluation/model_access/embedding_adapter.py
```

职责：

| 文件 | 进入 method fingerprint | 职责 |
| --- | --- | --- |
| `llm_request.py` | 是 | prompt/messages/model/reasoning/sampling/cache profile |
| `llm_call.py` | 否 | attempts/deadline/backoff/audit |
| `llm_adapter.py` | 按实际行为 | 官方 LLM 到 wrapper 的绑定 |
| `llm_stage.py` | 是 | stage 到 request contract/cache profile 映射 |
| `embedding_request.py` | 是 | input 顺序、batch、model/dimension |
| `embedding_call.py` | 否 | embedding attempts/校验/audit |
| `embedding_adapter.py` | 按实际行为 | 官方 Embedder 绑定 |
| `common_call.py` | 否 | 共享 deadline、错误类、backoff、correlation |

### 6.3 修改文件

```text
template/evaluation/metrics/llm_judge.py
template/evaluation/scripts/run_e2e_eval.py
template/evaluation/configs/longmemeval_0804.yml
template/evaluation/core/harness.py
```

目标：

- answer/judge 复用统一 LLM wrapper。
- extractor/dedup/merge 使用 evaluation-only target。
- SDK `max_retries=0`。
- construction operator retry 设为 1。
- dedup/merge 不增加内部网络 retry。
- BGE SDK retry=0。

### 6.4 Stage 映射

明确设置：

```text
extract
dedup.single
dedup.batch
merge
answer
judge
embedding
```

禁止根据 prompt 文本猜 stage。官方方法签名不匹配时启动失败。

### 6.5 默认策略

```text
CONSTRUCTION_LLM_MAX_ATTEMPTS=4
CONSTRUCTION_LLM_DEADLINE_SECONDS=1800
CONSTRUCTION_LLM_ATTEMPT_TIMEOUT_SECONDS=600
QA_LLM_MAX_ATTEMPTS=6
QA_LLM_DEADLINE_SECONDS=1800
QA_LLM_ATTEMPT_TIMEOUT_SECONDS=600
EMPTY_OUTPUT_MAX_ATTEMPTS=2
EMBEDDING_MAX_ATTEMPTS=4
EMBEDDING_DEADLINE_SECONDS=900
EMBEDDING_ATTEMPT_TIMEOUT_SECONDS=300
```

### 6.6 错误矩阵

- 429/rate：立即下一 attempt。
- 429/quota：下一 attempt；全池则 infra-deferred。
- 401/auth 403：下一 attempt；全池失败 terminal。
- 408/425/5xx/network：backoff + full jitter。
- empty output：最多 2 attempts。
- content policy：1 attempt，blocked。
- other 4xx：1 attempt。
- parse failure：不重发原请求。
- invalid embedding protocol：不重发原请求。

### 6.7 测试

```text
tests/unit/evaluation/model_access/test_llm_call.py
tests/unit/evaluation/model_access/test_embedding_call.py
tests/unit/evaluation/model_access/test_model_retry_matrix.py
tests/unit/evaluation/model_access/test_stage_mapping.py
tests/integration/evaluation/model_access/test_hidden_retry_disabled.py
```

- 一个 business attempt 只发一次本地 gateway 请求。
- SDK 不隐式重试。
- operator 不重复网络调用。
- 内容安全只发送一次。
- 429 不 sleep，立即新 attempt。
- parse failure 不重发。
- 日志包含 sample/session/stage/correlation。

### 6.8 阻断验收

- mock gateway 记录次数与 business attempts 一致。
- 内容安全 sample 不进入 retry。
- BGE 非法向量不重发。
- formal answer/judge 仍可完成。

### 6.9 上线与回滚

运行影响：业务进程代码切换，不能热替换。

上线：

1. 暂停当前 run 或等待新 run。
2. 部署新代码。
3. 小规模 sample 验证。
4. 通过后进入 Phase 3 联合验证。

回滚：切回旧部署并新 attempt，旧 artifact 保留。

## 7. Phase 3：双进程 Gateway 与调度

### 7.1 目标

将 Gateway 收缩为单次转发、多 key 调度、准入、key 生命周期和 response cache 载体；LLM/BGE 独立进程。

### 7.2 目标文件

建议最终命名：

```text
template/gateway/shared.py
template/gateway/config.py
template/gateway/runtime.py
template/gateway/llm_gateway.py
template/gateway/embedding_gateway.py
template/evaluation/scripts/evalctl.py
```

移除或替换旧入口：

```text
unified_chat_proxy.py
cloud_bge_proxy.py
proxy_runtime.py
token_bucket_chat_proxy.py
make_proxy_config.py
```

按“不保留兼容路径”原则，完成迁移后旧文件不继续保留 shim。

### 7.3 实施步骤

1. 抽出共享 key state、lease、rate limiter、drain primitives。
2. LLM gateway 和 embedding gateway 分别实现 listener。
3. 删除 prompt category、payload 修改和业务 retry。
4. 接收最终 payload、cache profile 和 deadline headers。
5. 实现 global/per-key/RPM/TPM admission。
6. 实现 least-inflight + round-robin。
7. 实现 429/quota/auth key state transition。
8. 实现 quota probe 和冷却恢复。
9. 实现独立 config watcher。
10. 实现 `evalctl gateway status/config/scale/drain`，config/scale 原子递增 revision 并等待生效。
11. 启动脚本分别启动两进程。
12. 删除旧 proxy retry 参数和 reasoning/token 注入。

### 7.4 请求契约

请求：

- local token。
- correlation id。
- cache profile。
- remaining timeout。

响应：

- cache status。
- key id/state。
- admission wait。
- upstream elapsed。
- scheduler reason。

规范见最终架构第 4.4 节。

### 7.5 测试

```text
tests/unit/gateway/test_llm_gateway.py
tests/unit/gateway/test_embedding_gateway.py
tests/unit/gateway/test_gateway_admission.py
tests/unit/gateway/test_key_lifecycle.py
tests/integration/gateway/test_gateway_isolation.py
tests/integration/gateway/test_evalctl_gateway.py
```

覆盖：

- 一个 proxy request 最多一次 upstream。
- cache miss 不自动重试。
- 429 后 key cooling，业务下一 attempt 换 key。
- 单 key inflight 不超过 cap。
- 降并发 drain 正确。
- quota probe 到点执行。
- 新 key 立即被选择。
- 删除 key drain 后移除。
- LLM/BGE 进程和 metrics 独立。
- BGE 503/504 不影响 LLM。
- 配置文件错误只影响对应 provider。

### 7.6 阻断验收

- 无 prompt 分类和 payload 注入。
- 无 gateway 内部 retry。
- `business_attempts == proxy_requests` 可通过事件验证。
- `cache_hit => upstream=0`。
- LLM/BGE 独立进程。
- BGE 不进入 quota recovery。
- 单 key inflight 峰值不超 10。

### 7.7 上线与回滚

上线前：

- 暂停 run 或等待当前 attempt 结束。
- drain 旧 proxy。
- 启动新双进程 gateway。
- 运行 health、metrics、mock 和真实 smoke。

回滚：

- drain 新 gateway。
- 切回旧 sealed deployment。
- 新 attempt 续跑或新 run。

## 8. Phase 4：Extraction Response Cache v1

### 8.1 目标

跨 run 复用合法 extraction model response，命中不占并发/key/RPM/upstream。

### 8.2 新增文件（历史 Phase 4 计划；已在 Phase 45 精简）

> 注：Phase 45 已将 LLM 响应缓存统一为唯一的 `exact-chat-v1` 并删除 `template/gateway/uuid_normalization.py` 与 `tests/unit/gateway/test_uuid_normalization.py`，详见 `docs/development/phase-45-exact-chat-cache-only.md`。以下保留 Phase 4 原始实施记录供追溯。

```text
template/gateway/response_cache.py
template/gateway/cache_profiles.py
template/gateway/uuid_normalization.py
template/gateway/cache_metrics.py
```

测试：

```text
tests/unit/gateway/test_cache_profile.py
tests/unit/gateway/test_uuid_normalization.py
tests/integration/gateway/test_llm_response_cache.py
tests/integration/gateway/test_cache_concurrency.py
tests/unit/gateway/test_cache_metrics.py
```

### 8.3 SQLite schema

固定：

```text
/home/agent-memory/cache/memory_eval/longmemeval/llm-response-v1/cache.sqlite3
```

核心表：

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

`cache_key` 是完整 canonical request 的 SHA-256，也是唯一命中入口。三个派生 hash 只用于
prompt 版本覆盖率、A/B 审计和运维查询，不得用于放宽命中。

配置：

- WAL。
- `synchronous=NORMAL`。
- `busy_timeout=5000`。
- reader 默认 2，范围 1-32。
- writer 固定 1。
- writer queue 2048。
- zlib level 3。
- key 32-byte SHA-256 BLOB。
- `WITHOUT ROWID`。
- `INSERT OR IGNORE`。

Phase 4 v1 中 `cache_mode`、`cache_path`、reader/writer、codec 和 timeout 都属于不可热更新部署契约；
变更必须 drain LLM Gateway 后重启或用新 run 启动新 deployment。最终目标中的在线 reader/writer 热调依赖
可安全关闭旧 connection pool 的 cache store 生命周期，不在本 Phase 静默接受配置后继续使用旧 pool。

### 8.4 实施步骤

1. 定义 `extract-v1` profile。
2. 严格识别结构性 UUID marker。
3. 同一请求 UUID 占位符复用。
4. canonical request key。
5. 从同一 canonical request 派生 system/user/request semantics hash。
6. 只用完整 canonical key 做 cache lookup，并将 lookup 放在 limiter/key 之前。
7. hit 时恢复当前 UUID。
8. 响应 validator。
9. writer queue 和 drop/error metrics。
10. 四种 cache mode：`bypass`、`read-only`、`read-write`、`read-write-required`。
11. `read-write-required` finalizer 校验完整性。
12. 启动参数、run.env、manifest 和 README。
13. 增加 300k benchmark 和 20-sample A/B runner。

### 8.5 响应合法条件

- HTTP 2xx。
- response object 合法。
- content 非空。
- `finish_reason` 不是 `length`/`content_filter`。
- extract content 是合法 JSON array/object。
- source id 都属于本批占位符。
- 未知 UUID、解析失败不写。

### 8.6 Cache 命中路径

```text
request
-> validate
-> normalize UUID
-> key
-> SQLite lookup
-> hit: restore UUID
-> return
   (no limiter, key, RPM, upstream)
```

### 8.7 Cache miss 路径

```text
request
-> admission
-> one upstream
-> response validation
-> best-effort writer enqueue
-> return
```

### 8.8 测试

单元：

- key 对 prompt/model/reasoning/sampling/token/route 敏感。
- system prompt 改变但 user 相同时 miss，旧 prompt row 仍保留。
- 派生 system/user/request hash 不能绕过完整 cache key 返回 hit。
- 原始 UUID/sample/run/attempt 不影响 key。
- UUID 恢复正确。
- 错误响应不写。
- hit 不更新 LRU/last-hit。

集成：

- cache hit 跳过 limiter/key/upstream。
- cache miss 最多一次 upstream。
- writer full 等待 5 秒后 drop，不影响当前结果。
- multiple writer first-wins。
- DB restart 后仍可读。
- prompt 版本覆盖查询不会改变 correctness lookup。
- 多个进程可同时对同一 DB 读，单个 writer 串行写。

A/B：

- baseline cache write。
- second run cache read。
- 20 个样本完整对比。
- 3 个 E2E 样本。

### 8.9 阻断验收

正确性：

- 20/20 样本完成。
- 第二轮 extraction upstream requests=0。
- candidates、MemoryUnits、dedup decisions、retrieval order、Answer/Judge inputs/score 100% 等价。
- `cache_read_error=0`、`cache_write_dropped=0`。
- `business_attempts == proxy_requests`。
- 修改 system prompt 后旧 cache 存在的新请求仍为 miss。
- 完整 key 之外的派生索引从未被当作命中结果。

性能：

- 300k DB <= 3 GiB。
- hot hit p95 <= 20 ms，p99 <= 50 ms。
- 100 并发 cache resolution p95 <= 100 ms，p99 <= 250 ms。
- extraction Stage p95 比 baseline 至少降低 50%。
- run wall time目标降低 20%，不得高于 baseline。

### 8.10 上线与回滚

上线：

1. 初始化 cache 目录，权限 0600/0700。
2. 用 read-write required 跑 baseline。
3. finalizer 检查 cache completeness。
4. 第二轮 read-only A/B。
5. 通过后正式 run 使用 read-write。

回滚：

- mode 切为 bypass/read-only。
- 不删除旧 DB；先确认无进程使用后再整目录处理。

## 9. Phase 4b：Dedup Cache 可行性

### 9.1 目标

在实现 dedup cache 前，用真实 artifact/日志验证跨 run 可复用率，避免无效开发。

### 9.2 产出

```text
dedup-cache-feasibility-report.json
```

统计：

- 总 dedup LLM 调用。
- unique key。
- run 内重复率。
- 跨 run 重复率。
- single/batch 分开。
- 按 sample/session/candidate 数量分桶。
- 预计节省请求和成本。

### 9.3 启用门槛

- 跨 run 可复用请求节省比例 >= 30%。
- cache 点查 p95 <= 20 ms。
- shadow invalid hit = 0。
- 20-sample A/B 下游 artifact 100% 一致。

不达标：停止 dedup cache，不进入代码开发。

### 9.4 若达标

顺序：

1. shadow key 计算。
2. read-only。
3. read-write。
4. 只缓存 LLM decision response。
5. 仍执行 recall、threshold、need_llm、parser、apply、merge、embedding、index。

不缓存整个 `_dedup_batch` 或最终 MemoryUnits。

## 10. Phase 5：Stage Checkpoint、RunStore、SUT Memory Store 与 Event

### 10.1 目标

用不可变 artifact 和 SQLite RunStore 替代 marker/日志状态，实现可靠 resume、lease 和 doctor。

同时把 SUT memory store 从 attempt 结束自动删除改为显式保留，建立三后端 manifest、只读
inventory 和安全的人工删除入口。

### 10.2 新增文件

```text
template/evaluation/storage/run_store.py
template/evaluation/storage/artifact_store.py
template/evaluation/control/stage_graph.py
template/evaluation/control/stage_executor.py
template/evaluation/control/doctor.py
template/evaluation/contracts/events.py
template/evaluation/contracts/memory_store.py
template/evaluation/sut/harness.py
template/evaluation/sut/memory_store_inventory.py
template/evaluation/sut/observer.py
template/evaluation/control/memory_store_lifecycle.py
```

修改：

```text
template/evaluation/scripts/run_e2e_eval.py
template/evaluation/scripts/evalctl.py
template/evaluation/configs/method_sources.txt
template/runtime_tools/launch.sh
start_nightly.sh
mem2-lme
```

删除：

```text
template/runtime_tools/drop_attempt_collections.py
```

### 10.3 RunStore schema

每 run：

```text
<result_dir>/runtime/run_store.sqlite3
```

表：

- `events` append-only。
- `tasks`。
- `stage_executions`。
- `artifacts`。
- lease/idempotency。

事实源：

- 正常读 state projection。
- doctor 用 event replay。
- artifact file + hash 是内容权威。
- 冲突 fail closed。

### 10.4 Stage commit

严格执行：

```text
lease
-> temp artifact
-> fsync
-> hash
-> rename
-> fsync dir
-> BEGIN IMMEDIATE
-> artifact metadata
-> stage_completed event
-> state completed
-> validate lease
-> COMMIT
```

### 10.5 SUT side-effect reconcile

记录：

- `memory_store_id`、run/sample/attempt、purpose 和 method fingerprint。
- sample scope id。
- Redis DB。
- Redis URL identity 和 scope key prefix；manifest 不保存密码。
- ES index names。
- Milvus collection names。
- expected unit ids/count/content hash。
- index manifest hash。

resume：

- 一致：继续。
- 只有 allocation event、无 sealed manifest：标记 `incomplete`，doctor 复核全部 locator。
- 不一致：从 artifact 重建 scope。
- 无法安全重建：新 sample attempt。
- 记录 `sut_state_reconcile_failed`。

### 10.6 Memory store retention 与 inventory

attempt 生命周期：

1. 创建第一个外部对象前，在 RunStore 写 `memory_store_allocated` event 和全部 locator。
2. 停止自动删除 ES/Milvus，删除 `drop_attempt_collections.py` 调用及其脚本。
3. 成功和已创建外部资源的失败 attempt 都生成并 sealed `memory_store_manifest.json`，覆盖
   Redis/ES/Milvus 全部 scope 和 identity；成功 store 保留，failed/blocked store 在 worker 终态
   后自动清理。
4. 复用现有 Redis 服务并启用 AOF；不得为每个 store 新建 Redis 进程。AOF 目录由 deployment
   contract 固定，不能被 attempt/run cleanup 自动删除。
5. `memory_store_inventory.py` 只读测量 key/document/entity count 和可用 bytes；失败记录原因。
6. `evalctl memory-stores list` 从 allocation events 和 sealed manifests 汇总，不创建 catalog
   状态库；无 sealed manifest 的资源显示 `incomplete`。
7. inventory 分开报告 Redis scope logical bytes、全局 AOF 文件占用、ES bytes 和 Milvus
   backend 可提供的 bytes/estimate。

### 10.7 人工删除

`evalctl memory-stores delete --id <memory_store_id>`：

1. 校验 manifest、store id 和所有 run 引用；任一 active run/in-flight attempt 引用则拒绝删除。
2. 删除前测量三后端并向 append-only deletion audit 写 intent。
3. Redis 按 scope prefix 分批删除；禁止 `FLUSHDB`。
4. 删除 manifest 指定的 ES indexes 和 Milvus collections。
5. 逐 backend 记录结果；partial failure 非零退出，可依据 audit 重试。
6. 重试新增 audit record；partial failure 不得标记 store 已删除。

### 10.8 Harness 改造

逐步移除：

- `_api._engine._retriever`。
- extractor monkey patch。
- 对私有 `storage.recall` 的长期依赖。

改为：

- SUT Adapter public interface。
- observer hook。
- 显式 artifact capture。

过渡期允许 Adapter 内部临时读取私有字段，但必须集中在一个文件并登记为技术债；
正式 Phase 5 完成前删除。

### 10.9 测试

```text
tests/unit/evaluation/storage/test_run_store_transactions.py
tests/unit/evaluation/storage/test_artifact_atomicity.py
tests/integration/evaluation/control/test_stage_lease.py
tests/integration/evaluation/control/test_event_replay.py
tests/integration/evaluation/control/test_resume_stages.py
tests/integration/evaluation/sut/test_sut_reconcile.py
tests/unit/evaluation/contracts/test_memory_store_manifest.py
tests/unit/evaluation/sut/test_memory_store_inventory.py
tests/integration/evaluation/control/test_memory_store_lifecycle.py
tests/integration/evaluation/sut/test_memory_store_redis_restart.py
```

覆盖：

- event/state 同事务。
- artifact 写完但 DB 未提交。
- DB 提交但 artifact 缺失。
- worker crash。
- lease stolen。
- event replay。
- resume 不重复 completed stage。
- side-effect scope 重建。
- 成功 attempt 完成后不调用 ES/Milvus delete。
- manifest 同时覆盖 Redis/ES/Milvus，inventory count/bytes 与 backend 测量一致。
- active run 的 store 拒绝删除；删除前 audit 存在。
- failed/blocked attempt 已创建的外部 store 有 manifest，并在 scheduler retry 前自动删除三后端。
- external side effect 前写 allocation event；中间崩溃产生 `incomplete` inventory 记录并可审计清理。
- store 被另一个 active run 只读复用时仍拒绝删除。
- 删除前 audit 存在，重试追加记录且不覆盖历史。
- Redis scope 删除不影响同 DB 的 sibling scope；AOF 重启后仍可 recall。
- 任一 backend 删除失败产生 partial failure 和非零退出。

### 10.10 阻断验收

- 不存在双 worker 登记同一 Stage。
- artifact hash 不对拒绝 resume/complete。
- event replay 能恢复 state projection。
- pause/resume 不重复 LLM 调用。
- 旧 marker 不影响新状态。
- formal run 可由 RunStore 重建报告。
- memory store 自动删除路径已删除，完整的 Redis/ES/Milvus store 在 attempt 后仍存在。
- inventory 可重建且不成为第二状态源。
- active store 不可删除，人工删除有完整审计和 partial failure 可见性。

### 10.11 上线与回滚

上线：

- 仅新 run 启用。
- 小规模 sample 验证后 formal。
- 旧 run 用旧部署完成。

回滚：

- 回旧 deployment 和新 attempt。
- 新 RunStore 不迁移回旧 marker。
- memory store 保留只对新 run 生效；旧 run 资源不回填 manifest。
- 回滚不恢复已自动清理的失败 attempt store；其他 retained store 由人工依据 inventory 和 audit 处理。

## 11. Phase 6：Retrieval-first、Hybrid 与 QA Replay

### 11.1 目标

在稳定 artifact 基础上，支持低成本的检索和 prompt 调优模式。

Phase 6 的第一交付门禁是 retrieval adapter parity：`EmbeddingAdapter` 必须实现固定 SUT 的官方
`Embedder` 契约，使 `SimpleQueryParser` 能通过 `embed_query()` 执行查询向量化。该兼容修复不改变
parser、retriever、top-k、ranking 或 Gateway 语义；通过后才能继续 retrieval-first、hybrid 和 replay。

### 11.2 新增/修改文件

```text
template/evaluation/model_access/embedding_adapter.py
template/evaluation/metrics/retrieval_source_metrics.py
template/evaluation/control/run_modes.py
template/evaluation/scripts/run_e2e_eval.py
template/evaluation/metrics/qa_metrics.py
```

功能：

- session-level recall。
- retrieval-gated QA。
- hybrid-oracle。
- partial baseline repair。
- QA replay。

### 11.3 Session 指标

输出：

- `any_answer_session_hit@k`
- `all_answer_sessions_hit@k`
- `first_answer_session_rank`
- `answer_session_mrr`
- `answer_session_unit_share@k`
- `top_k_session_concentration@k`
- 按题型、answer session 数、cutoff 分桶

### 11.4 QA mode

```text
full
retrieval-gated
off
```

- formal 只能 full。
- retrieval-gated 记录 `retrieval_blocked`，不生成正式 score。
- off 只输出 retrieval metrics。

### 11.5 Hybrid

流程：

1. answer session 用新 prompt。
2. 非 answer session 从 baseline cache。
3. 缺 baseline key 默认启动前失败。
4. 显式 partial repair 才补齐。
5. 补齐只能用 baseline 方法。
6. 报告标记 partial。

### 11.6 QA replay

- 验证 source artifact。
- 固定 context member/order/date/rank。
- 只跑 answer/judge。
- 记录 replay source。

### 11.7 测试

```text
tests/integration/evaluation/model_access/test_embedding_adapter_retrieval.py
tests/unit/evaluation/metrics/test_retrieval_source_metrics.py
tests/integration/evaluation/control/test_retrieval_gate.py
tests/integration/evaluation/control/test_hybrid_oracle.py
tests/integration/evaluation/control/test_qa_replay.py
```

- retrieval parser 可通过官方 `Embedder.embed_query()` 调用 evaluation adapter。
- session id 指标正确。
- 检索 gate 不影响 formal。
- hybrid 只重抽 answer session。
- partial repair 只用 baseline。
- replay context hash 一致。
- probe/replay 不混入 formal report。

### 11.8 回滚

关闭新 run mode，不影响 formal pipeline。

## 12. Phase 7：Scheduler 演进

### 12.1 目标

在前六个阶段稳定后，完成 shell 调度路径迁移，建立统一 job lease、背压、优先级和 drain。

同时建立 Campaign Controller，使 warm-cache baseline、feature 和 prompt variant run 可以在共享
Gateway/cache 的前提下受控并行。

### 12.2 新增/修改文件

```text
template/evaluation/control/scheduler.py
template/evaluation/control/campaign.py
template/evaluation/control/finalize.py
template/evaluation/scripts/evalctl.py
template/evaluation/scripts/scheduler_worker.py
template/evaluation/storage/run_store.py
template/evaluation/metrics/run_summary.py
template/evaluation/storage/canonical_artifacts.py
start_nightly.sh
mem2-lme
template/runtime_tools/launch.sh
template/runtime_tools/finalize.sh
config.env.example
README.md
docs/development/phase-7-scheduler-campaign.md
```

最终目标：shell 只负责进入环境，不维护 run 业务状态。

### 12.3 功能

- job lease。
- idempotency key。
- priority。
- bounded queue。
- tail sample 优先/延后。
- pause/drain/cancel/resume。
- sample 状态查询。
- worker crash recovery。
- Campaign active-run admission。
- Campaign 总 worker 上限和 per-run worker budget。
- run 间公平性、priority 和 pause/drain 隔离。
- 所有 run 共享同一 LLM/Embedding Gateway，不创建 per-run provider 额度。
- admission 前估算本 run 的 extraction cache 覆盖率；全 miss 的 prompt/model variant 不进入默认并行队列。
- extraction prompt 调优使用 hybrid-oracle 或显式 cold-cache 配额；Answer/Judge 调优优先 QA replay。
- 独立 run result、RunStore、report、marker 和 SUT scope。
- campaign 汇总仅引用各 run 原始结果和 provenance。

### 12.4 测试

```text
tests/integration/evaluation/control/test_scheduler_lease.py
tests/integration/evaluation/control/test_scheduler_backpressure.py
tests/integration/evaluation/control/test_scheduler_pause_drain.py
tests/integration/evaluation/control/test_scheduler_tail.py
tests/unit/evaluation/control/test_campaign_admission.py
tests/integration/evaluation/control/test_parallel_runs.py
tests/integration/evaluation/control/test_scheduler_worker_pool.py
tests/integration/evaluation/control/test_scheduler_finalize.py
```

- campaign 不超过 active run 上限、总 worker 上限和 per-run worker budget。
- 多个 run 只连接一个 LLM/Embedding Gateway endpoint。
- cache hit 不进入任何 run 的 provider budget。
- extraction key 全 miss 的 run 不会在未显式授权时进入 warm-cache 并行队列。
- 每个 run 的 RunStore、artifact、report 和 SUT scope 不混写。
- pause/drain 一个 run 不影响同 Campaign 的其他 run。
- cold cache 并发 miss 可计数；不要求第一版 singleflight。

- worker 崩溃可恢复。
- 32 worker 不增加 LLM/BGE 并发。
- pause 不丢在飞结果。
- cancel 不执行未开始 job。
- resume 不重复 complete sample。
- scheduler 的 resume、retry、pause/drain 和 finalize 行为由新契约回归覆盖；旧实现已删除，不做双路径对照。

### 12.5 上线与回滚

- 先用小规模 run。
- 对比 sample completion、tail latency、queue depth。
- 先用 warm extraction cache 跑两个小规模 comparison run。
- 对比 run wall time、cache hit、BGE/SUT 压力和 artifact IO。
- formal 验证通过后保留 sealed deployment 回滚点；Git 中不保留旧 scheduler 或 shell shard 入口。
- 回滚通过旧 sealed deployment，不保留运行时双 scheduler。

## 13. 跨阶段测试矩阵

| 能力 | 单元 | 集成 | 真实 run |
| --- | --- | --- | --- |
| method fingerprint | golden manifest | start/resume doctor | 修改运维参数复跑 |
| release identity | clean/dirty working tree、commit/contract hash | immutable deploy smoke | formal manifest 核对 |
| business attempt | mock gateway | 429/5xx/timeout | 小样本真实网关 |
| gateway isolation | process test | one upstream assert | LLM/BGE 联合 smoke |
| extraction cache | key/UUID | hit bypass resources | 20 sample A/B + 3 E2E |
| dedup cache | key/shadow | no invalid hit | 20 sample A/B |
| RunStore | transaction | crash/lease/replay | interrupted formal |
| observer | schema | hook failure | artifact-required sample |
| retrieval-first | metrics | gate/replay | 20 sample probe |
| scheduler | lease/backpressure | pause/drain | formal-like sample set |
| campaign multi-run | admission/worker budget | shared gateway/isolated state | 2 个 warm-cache comparison run |

## 14. 发布与运行操作

### 14.1 Git 交付模型

当前保留单仓库，`develop` 作为集成分支。代码、测试、schema、默认配置、部署脚本和文档全部通过 PR 进入仓库；不拆出独立配置仓库或运行数据仓库。

```text
feature branch
  -> PR
  -> develop
  -> release tag / fixed commit
  -> immutable releases/<git_sha>/
  -> preflight
  -> new run
```

规则：

1. 正式 run 只从 clean working tree 的固定 commit 构建 release；部署后不得在运行目录执行 `git pull`、checkout 或手工改源码。
2. 每个 release 使用独立不可变目录；`current` 只作为部署指针，运行中的 run 固定到原 release。
3. release manifest 记录 Git commit SHA、deployment contract hash、schema version 和构建时间。
4. API key、token、secret、SQLite、cache、artifact、日志和报告保存在持久化运行目录，不进入 Git。
5. key、并发、cooldown 等运行参数通过热更新写入 policy revision；需要成为默认值时再修改仓库模板并提交。
6. 回滚只能切换到上一 sealed release；不得跨部署版本恢复不兼容 run。

### 14.2 每阶段发布检查

每个 Phase 发布前：

1. 当前 run 是否允许继续。
2. 新代码是否只影响新 attempt。
3. 是否需要暂停或 drain。
4. 是否有 sealed deployment 可回滚。
5. 是否完成 schema migration-free 检查。
6. 是否清理旧临时文件。

### 14.3 发布顺序

发布顺序：

```text
tests
-> local integration
-> remote shadow
-> small sample run
-> formal run
```

不得直接跳到 formal。

## 15. 风险与缓解

| 风险 | 阶段 | 缓解 |
| --- | --- | --- |
| allowlist 漏 payload 代码 | 0-2 | golden payload、依赖检查、保守归属 |
| 远程直改或 dirty deployment | 0-1 | 构建前要求 `git status --porcelain` 为空、记录完整 commit、禁止修改 sealed release |
| adapter 注入点变化 | 2 | 启动签名校验，不匹配直接失败 |
| SDK 仍隐式 retry | 2-3 | `max_retries=0` + mock server 计数 |
| proxy internal retry 残留 | 3 | 单次 upstream 断言和代码审计 |
| cache key 过宽 | 4 | 完整 canonical payload、route、contract |
| UUID 替换过宽 | 4 | 严格 marker 和 profile validator |
| SQLite writer 热点 | 4 | 单 writer、短事务、drop metrics |
| artifact/DB 不一致 | 5 | atomic rename + fail closed |
| lease 双执行 | 5 | epsilon token/epoch 条件更新 |
| SUT 外部状态漂移 | 5 | scope reconcile，不能安全则新 attempt |
| retained memory store 增长或部分删除 | 5 | manifest、只读 inventory、active 保护和逐 backend deletion audit |
| Redis 重启丢失 KV | 5 | 复用现有 Redis + AOF，重启后 recall 回归 |
| probe 被当 formal | 6 | report mode 和 test guard |
| scheduler 重构引入回退 | 7 | 最后实施、formal A/B |

## 16. 每阶段完成检查

### Phase 0

- [ ] 所有 schema 可测试。
- [ ] canonical hash 稳定。
- [ ] mock gateway 可用。
- [ ] release contract 和 clean/dirty working tree 判定可测试。

### Phase 1

- [ ] 四层身份落地。
- [ ] 旧 run 不可 resume。
- [ ] 运维参数不改变 method fingerprint。
- [ ] formal manifest 记录 clean working tree 的 Git commit 和 release contract hash。
- [ ] sealed release 不允许运行中源码修改或 `git pull`。

### Phase 2

- [ ] SDK/operator hidden retry 关闭。
- [ ] business attempt 日志完整。
- [ ] 内容安全和解析失败终态正确。

### Phase 3

- [x] 双进程 gateway 独立。
- [x] 单 request 单 upstream。
- [x] key admission、lifecycle、drain 正确。

### Phase 4

- [ ] extraction cache 20 sample A/B 通过。
- [ ] 300k benchmark 通过。
- [ ] cache hit 不占资源。
- [ ] prompt 版本并存且完整 key 是唯一命中入口。

### Phase 4b

- [ ] 可行性报告生成。
- [ ] 是否进入 dedup cache 有明确 go/no-go。

### Phase 5

- [x] RunStore/artifact 事务通过。
- [x] crash/resume/lease 通过。
- [x] 旧 marker 不参与状态。
- [x] 成功 store 保留、failed/blocked store 自动清理，manifest/inventory/delete audit 通过。

### Phase 6

- [ ] retrieval-first、hybrid、replay 隔离。
- [ ] session 指标可用。
- [ ] partial repair 可控。

### Phase 7

- [x] scheduler crash recovery 和背压通过。
- [x] pause/drain/cancel/resume 通过。
- [ ] 32 worker 不改变模型并发。
- [ ] 多 run 不创建 per-run Gateway 或 provider 额度。
- [ ] warm-cache 并行 run 的 cache hit 不占 LLM upstream 容量。
- [x] extraction 全 miss 的 prompt/model variant 不绕过 cold-cache 配额。
- [x] run 间 RunStore、artifact、report、marker 和 SUT scope 隔离。
- [x] pause/drain 一个 run 不中断其他 run。

## 17. 最终发布验收

发布 1.1 前必须同时满足：

1. formal 500 题可完成。
2. extraction cache 完整基线第二轮 upstream=0。
3. `business_attempts == proxy_requests`。
4. cache hit 不占用任何模型资源。
5. method/runtime/policy/state 四层身份无混用。
6. RunStore/artifact/event 不一致时 fail closed。
7. 旧 run/marker/cache 无迁移和双读。
8. LLM/BGE 进程和限流完全独立。
9. content policy sample 只发送一次。
10. parse failure 精确归因到 sample/session。
11. probe/replay 与 formal 报告隔离。
12. 所有发布步骤可回滚到上一 sealed deployment。
13. 每个 formal run 都从 clean working tree 产生的 Git commit 和可验证的 release contract 启动，并能从 manifest 精确复现 deployment identity。
14. warm-cache Campaign 并行 run 共享 Gateway 总容量，且 run 状态和结果完全隔离。

完成这些条件后，本文与最终架构一起成为开发、评审和运维的唯一依据。
