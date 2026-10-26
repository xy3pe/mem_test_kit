# Phase 4: Extraction Response Cache v1

状态：implemented（2026-10-26）

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 5.6、5.7、5.8、7、8 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 8 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3、4、5、7、8 节。
- 前置 Phase：Phase 0 的 canonical serialization、Phase 1 的四层身份、Phase 2 的业务 attempt、
  Phase 3 的双进程 Gateway 和 key 调度均已实现。

## 2. 目标与不变量

- 目标：在 LLM Gateway 为 `extract-v1` profile 增加持久化 response cache，使相同抽取请求可跨 run
  复用，并让 cache hit 跳过本地准入、key 选择、RPM/TPM 和 upstream。
- 必须保持的不变量：
  - cache key 只由完整 canonical request 生成；派生 system/user/semantics hash 只用于审计。
  - 原始 UUID 被 profile 结构性 marker 规范化；sample/run/attempt/question id 不进入 cache key。
  - 只有 business 显式发送 `X-Mem2-Cache-Profile: extract-v1` 的请求可读写 extraction cache。
  - cache hit 不调用 admission、key pool、rate limiter 或 upstream。
  - cache miss 最多产生一次 upstream request；Gateway 不重试。
  - 只有合法、完整、可恢复 source id 的 2xx response 可写入。
  - 写入并发由单 writer 串行化；多 writer 竞争同一 key 时 first-wins。
  - cache 不做在线 LRU、TTL、自动迁移或自动删除。
  - cache mode、reader 数和路径属于 runtime/deployment policy，不进入 `method_fingerprint`。
  - `read-write-required` 在 writer queue 未清空、read/write 失败或 eligible miss 未持久化时不得
    被 finalizer 视为完整。
- 非目标：
  - 不缓存 dedup、merge、answer、judge 或 embedding response。
  - 不实现 Phase 4b dedup cache，不缓存整个 Stage artifact。
  - 不实现 Campaign 多 run 并行、Stage DAG 迁移或新的 RunStore checkpoint。
  - 不读取 prompt 判断 stage，不修改 upstream payload，不在 Gateway 内重试。

## 3. 实现前事实（编码基线）

- `template/evaluation/model_access/llm_stage.py` 显式定义 `LLMStage.EXTRACT` 等 stage。
- `template/evaluation/model_access/llm_call.py` 发送 stage、correlation 和 remaining-timeout，
  实现前不发送 cache profile。
- `template/gateway/runtime.py::GatewayRuntime.forward` 实现前先做 admission 和 key 选择，再发
  upstream；实现前所有响应固定 `X-Mem2-Cache-Status: bypass`。
- `template/gateway/config.py` 实现前严格校验 LLM/embedding 独立配置，但没有 cache 字段。
- 正式 SUT 的 extraction user message 由 `observation_date` 和若干
  `[ID: <unit_uuid>]\n<content>` 块构成；response candidate 的 `source_id` 引用这些 UUID。
  system prompt 中可能有 UUID 示例，不能被规范化。
- `observation_date` 实际进入 prompt，因此进入 cache key；`t_ingest`、`t_valid` 不进入 prompt，
  因此不进入 key。
- `template/evaluation/configs/deployment_contract.json` 实现前把 cache schema 标记为 disabled。
- `template/runtime_tools/finalize.sh` 实现前不检查 cache completeness。

## 4. 设计与契约

### 4.1 Profile、UUID 和 response

固定 profile：

```text
profile_id = extract-v1
normalization_roles = user
marker = [ID: <hyphenated-uuid>]
placeholder = [ID: __MEM2_SOURCE_000001__]
```

- 按 user message 中出现顺序为 distinct UUID 分配稳定占位符。
- 同一请求内重复 UUID 使用同一占位符。
- 不替换 system message、正文中未套 `[ID: ...]` 的 UUID 或固定长度猜测出的字符串。
- request 的规范化结果只用于 cache identity；upstream 永远收到原始 body bytes。
- cache 写入前把 response 中已确认合法的 source UUID 替换为占位符。
- cache hit 时用当前 request 的 UUID 恢复占位符，并把命中的 body 返回给业务层。
- 一个 extracted candidate 的 `source_id` 若不存在于当前 request UUID 集合，response 不可缓存。

Cache key 的 canonical object：

```text
{
  cache_schema: 1,
  profile_id: "extract-v1",
  provider_route: <normalized upstream URL>,
  request: <完整 JSON payload，UUID marker 已规范化>
}
```

完整 request 自动包含：

- 完整 messages/system prompt/user message。
- model、reasoning_effort、temperature 和 effective max token 语义。
- top_p、stop、seed、response_format、tools、stream 及所有其他影响请求的 JSON 字段。

明确排除：

- 原始 UUID、sample/run/attempt/question id。
- API key、local token、并发、scheduler、timeout、日志和 correlation id。

`cache_key` 是 canonical object SHA-256 的 32-byte BLOB。派生观测 hash：

- `system_context_sha256`：全部 system messages 的 canonical hash。
- `user_input_sha256`：全部非 system messages 的 canonical hash。
- `request_semantics_sha256`：除 messages 外的完整 request hash。

这些 hash 建立索引但不得作为返回 cache row 的充分条件。

Response 合法条件：

- HTTP 2xx。
- body 是合法 JSON object，`choices` 非空且 shape 合法。
- assistant content 非空。
- `finish_reason` 不是 `length` 或 `content_filter`。
- content 是合法 JSON object/array。
- 所有声明的 `source_id` 都属于当前 request UUID 集合。
- response 压缩、hash、长度和 source count 均可复算一致。

### 4.2 SQLite 和 writer

固定生产路径：

```text
/home/agent-memory/cache/memory_eval/longmemeval/llm-response-v1/cache.sqlite3
```

核心 schema：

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

- WAL、`synchronous=NORMAL`、`busy_timeout=5000`。
- reader pool 默认 2，允许 1..32；每个 reader 独立连接并只读。
- writer 固定 1，queue 默认 2048，zlib level 3。
- writer 小批量执行 `INSERT OR IGNORE`；同一 key 并发写入 first-wins。
- enqueue 最多等待 `cache_write_wait_seconds`，默认 5 秒；超时 drop 并增加 metrics。
- close 停止接收新写入并 drain queue；正常运行和 finalizer 不得截断 pending 写入。
- 读取失败 fail-open 为 miss；hash/size/codec 损坏同样 fail-open，但必须记录 read error。
- 写入失败不影响当前 upstream response，但必须记录 write error；required mode 由 finalizer
  fail closed。

### 4.3 Cache modes 和状态

```text
bypass             不读不写
read-only          读 hit；miss 只转发
read-write         hit/read；合法 miss response best-effort 写入
read-write-required hit/read；合法 miss response 必须完整持久化
```

- 空 cache profile 始终 bypass。
- 非法 profile 返回 typed 400；profile 已识别但 mode 为 bypass 时不解析缓存 key。
- cache hit 返回 `X-Mem2-Cache-Status: hit`，key/state 字段为空或 `cache`，scheduler reason 为
  `cache_hit`。
- enabled miss 返回 `X-Mem2-Cache-Status: miss`；不适用请求返回 `bypass`。
- `/metrics` 暴露 lookup、hit、miss、read error、write eligible/inserted/existing/drop/error、
  pending queue 和 `cache.complete`。
- `cache.complete` 在 pending=0、read/write/drop=0 且
  `write_eligible == write_inserted + write_existing` 时为 true；其他 mode 只报告状态，不作为
  运行门禁。

### 4.4 配置和热更新

LLM config 新增严格必填字段：

```json
{
  "cache_mode": "read-write",
  "cache_path": "/home/agent-memory/cache/memory_eval/longmemeval/llm-response-v1/cache.sqlite3",
  "cache_reader_connections": 2,
  "cache_writer_queue_size": 2048,
  "cache_zlib_level": 3,
  "cache_busy_timeout_ms": 5000,
  "cache_write_wait_seconds": 5
}
```

环境变量：

```text
LLM_CACHE_MODE
LLM_CACHE_PATH
LLM_CACHE_READER_CONNECTIONS
LLM_CACHE_WRITER_QUEUE_SIZE
LLM_CACHE_ZLIB_LEVEL
LLM_CACHE_BUSY_TIMEOUT_MS
LLM_CACHE_WRITE_WAIT_SECONDS
```

- 模板默认 `read-write`；baseline seed 显式使用 `read-write-required`。
- cache 字段在 v1 中不可热更新；watcher 接受 revision 时若 cache 配置变化则拒绝，保留旧配置。
- 调整 cache mode、reader 或路径需要 drain、重启 LLM Gateway；`--skip-preflight` 和现有
  concurrency scale 不受影响。
- `LLMCall` 对 `extract` 固定发送 `X-Mem2-Cache-Profile: extract-v1`，其他 stage 发送空值。
- `LLM_CACHE_MODE` 和 `LLM_CACHE_READER_CONNECTIONS` 进入 LLM runtime policy revision；
  cache schema/path/reader/writer参数属于 deployment/runtime contract，不进入 method fingerprint。

### 4.5 错误、重试和超时

- local auth、body、profile 或 timeout 错误由 Gateway 返回 typed 400/401。
- cache lookup 异常不阻断业务：按 miss 继续 admission 和 upstream。
- cache hit 不消耗请求 timeout 之外的 upstream budget；仍执行正常本地认证和 header 校验。
- write queue 满或 SQLite 写失败不改变当前 response；required mode 通过 metrics/finalizer
  标记 run 不完整。
- Gateway 既不因 cache 错误也不因 upstream 错误重试。业务 attempt/retry 语义不变。
- 最终 metrics 查询失败或 `read-write-required` 的 `cache.complete=false` 时 finalizer 必须
  `EXPERIMENT_FAILED`。

### 4.6 迁移和删除

- 新 release 直接使用严格新 LLM config；不为旧 cache-disabled JSON 提供默认兼容读取。
- 新 run 的 `runtime/llm-gateway.json` 包含 cache 字段；resume 使用已 seal 的同配置。
- 不删除旧缓存目录，也不自动迁移旧 SQLite。
- 本 Phase 不保留旧 bypass-only response path、旧 cache config shim 或第二条 cache 实现。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/gateway/cache_profiles.py` | profile、canonical key、派生 hash、response validator/normalizer |
| 新增 | `template/gateway/uuid_normalization.py` | 结构性 marker 识别、占位符分配与恢复 |
| 新增 | `template/gateway/cache_metrics.py` | thread-safe cache counters 和 completeness |
| 新增 | `template/gateway/response_cache.py` | reader pool、单 writer、SQLite/WAL、压缩、查询和 drain |
| 修改 | `template/gateway/config.py` | 严格 cache 字段、初始化、校验和 immutable reload guard |
| 修改 | `template/gateway/runtime.py` | lookup-before-admission、hit/miss、write、metrics、headers |
| 修改 | `template/gateway/AGENTS.md` | Phase 4 cache 边界和测试 |
| 修改 | `template/evaluation/model_access/llm_stage.py` | stage 到显式 cache profile 映射 |
| 修改 | `template/evaluation/model_access/llm_call.py` | 始终发送 cache profile header |
| 修改 | `template/evaluation/contracts/specs.py` | reader 连接约束改为 1..32 |
| 修改 | `template/evaluation/control/identity.py` | cache mode/reader 进入 runtime policy |
| 修改 | `template/evaluation/configs/deployment_contract.json` | 正式 cache schema/runtime config fields |
| 修改 | `config.env.example`、`setup.sh` | cache 默认值和生产路径 |
| 修改 | `template/runtime_tools/launch.sh` | Gateway init 参数、run.env 和 manifest runtime 字段 |
| 修改 | `template/runtime_tools/finalize.sh` | required mode 等待 drain 并校验 cache.complete |
| 修改 | `README.md`、`template/AGENTS.md` | 运维入口、A/B/回滚和模块状态 |
| 新增 | `tests/unit/gateway/test_cache_profile.py` | key 敏感性、hash 不可绕过、UUID 恢复 |
| 新增 | `tests/unit/gateway/test_uuid_normalization.py` | marker 边界、重复 UUID、system 排除 |
| 新增 | `tests/unit/gateway/test_cache_metrics.py` | 计数、pending 和 completeness |
| 新增 | `tests/integration/gateway/test_llm_response_cache.py` | hit 跳过 key/upstream、miss 单次转发、restart |
| 新增 | `tests/integration/gateway/test_cache_concurrency.py` | 多 reader、单 writer、first-wins、drain |
| 修改 | `tests/unit/gateway/test_config.py` | cache 字段、初始化、不可热更新 |
| 修改 | `tests/integration/gateway/test_llm_gateway.py` | cache headers 和 bypass 回归 |
| 修改 | `tests/unit/evaluation/model_access/test_llm_call.py` | extract profile、其他 stage 空 profile |
| 修改 | `tests/unit/evaluation/control/test_identity.py` | cache 参数只改变 runtime policy |

## 6. 实施步骤

1. 先写 UUID/profile/key/validator 失败测试，确认 system 示例 UUID、未知 source 和任一输出参数
   变化均可被测试捕获。
2. 实现 `uuid_normalization.py`、`cache_profiles.py` 和 `cache_metrics.py`。
3. 先写 SQLite restart、并发 first-wins、reader/writer drain 测试，再实现 `response_cache.py`。
4. 扩展严格 LLM config 和 immutable reload guard，更新 unit config 测试。
5. 在 `GatewayRuntime.forward` 插入 lookup-before-admission，并接 hit/miss/write、headers、audit
   和 metrics；扩展 fake upstream 集成测试。
6. 在 `llm_stage.py`/`llm_call.py` 接显式 `extract-v1` header，并补 model-access header 测试。
7. 更新 deployment identity、runtime policy、config template、launch、finalizer、README 和 AGENTS。
8. 运行直接测试、Gateway/evaluation 回归、全量 unittest、shell syntax、Markdown 和 diff 检查。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| UUID marker 只规范化结构位置，system 示例不替换 | unit | `uv_test python -m unittest discover -s tests/unit/gateway -p 'test_uuid_normalization.py' -v` | 纯字符串和映射可穷举 |
| model/prompt/reasoning/sampling/extra 改变 key；派生 hash 不能替代完整 key | unit | `uv_test python -m unittest discover -s tests/unit/gateway -p 'test_cache_profile.py' -v` | key 是纯 canonical 函数 |
| cache hit 跳过 key/limiter/upstream | integration | `uv_test python -m unittest discover -s tests/integration/gateway -p 'test_llm_response_cache.py' -v` | fake upstream 和 pool 可直接观察副作用 |
| miss 最多一个 upstream，response 原样回传 | integration | 同上 | HTTP 边界可记录请求数/bytes |
| writer queue drain、并发 first-wins、restart 后仍可读 | integration | `uv_test python -m unittest discover -s tests/integration/gateway -p 'test_cache_concurrency.py' -v` | SQLite/线程/重开是真实持久化边界 |
| required completeness 能发现 drop/error/pending | unit | `uv_test python -m unittest discover -s tests/unit/gateway -p 'test_cache_metrics.py' -v` | 状态转换可确定性验证 |
| 非 extract stage 不带 cache profile | unit | `uv_test python -m unittest discover -s tests/unit/evaluation/model_access -v` | transport 可精确断言 headers |
| cache 运维参数不改变 method fingerprint | integration | `uv_test python -m unittest discover -s tests/integration/evaluation -v` | identity 构建器验证字段归属 |
| LLM config 缺字段、越界和热改 cache 静默失败 | unit | `uv_test python -m unittest discover -s tests/unit/gateway -p 'test_config.py' -v` | schema/reload 是纯配置边界 |

Phase 收尾验证：

```bash
uv_test python -m unittest discover -s tests/unit/gateway -v
uv_test python -m unittest discover -s tests/integration/gateway -v
uv_test python -m unittest discover -s tests/unit/evaluation/model_access -v
uv_test python -m unittest discover -s tests/integration/evaluation -v
uv_test python -m unittest discover -s tests -v
for f in mem2-lme doctor.sh host_storage.sh infra.sh metrics.sh report.sh \
  schedule.sh setup.sh start_nightly.sh status.sh stop.sh \
  template/runtime_tools/*.sh; do bash -n "$f" || exit 1; done
```

## 8. 验收与回滚

- 行为验收：相同 canonical extraction request 第二次命中；更换 UUID 标签仍命中；更换 system
  prompt、model、reasoning、temperature、token 语义或任一 extra 参数均 miss。
- 数据/状态验收：hit 不增加 upstream；SQLite restart 后可读；required mode 的 pending 清零且
  read/write/drop、eligible/inserted/existing 对账一致。
- 性能验收：本 Phase 先保证正确性，不在单元/集成测试中承诺 300k p95；300k 容量、100 并发和
  20-sample A/B 由部署环境验收。
- 回滚：drain LLM Gateway，切换 mode 为 `bypass` 或旧 sealed deployment 后重启；保留 cache DB，
  不自动删除或迁移。新 attempt 由业务层继续。

## 9. 风险与未决事项

- 风险：cache 写入吞吐低于 extraction 产生速度，导致 queue 堆积。缓解：单 writer 批量 insert、
  WAL、queue 2048 和 metrics；required baseline 会因 pending/失败被 finalizer 拦住。
- 风险：source id 只做 JSON 字段校验仍可能误判其他业务 UUID。缓解：profile 只允许从当前 request
  已声明 marker 映射，未知 id 不写 cache。
- 风险：上游 URL 变化会造成保守 miss。缓解：这是有意的 correctness-first 策略，不通过运行时
  url 别名放宽。
- 风险：同一 key 的并发 cold miss 可能重复 upstream。缓解：已写入后 first-wins；单飞合并不在本
  Phase 扩大，Correctness 与跨 run 复用不依赖单飞。
- 未决事项：无。

## 10. 实施结果

- 已实现 `extract-v1` profile、结构性 UUID 规范化/恢复、完整 canonical request key、派生审计 hash、
  2xx extract response validator、SQLite WAL cache、1..32 reader、单 writer、queue drain 和 cache metrics。
- Gateway lookup 位于 admission/key/rate limit/upstream 之前；hit 不占模型资源。miss 仍最多一次 upstream，写入失败
  不改变当前响应，`read-write-required` 由 finalizer 校验完整性。
- 业务层只为 `LLMStage.EXTRACT` 发 `X-Mem2-Cache-Profile: extract-v1`，其他 stage 显式 bypass。
- 配置、deployment contract、launch/run.env、setup/config.env template、finalizer、README 和 Gateway AGENTS 已接线。
  cache mode/reader 进入 LLM runtime policy revision；cache 运行参数不进入 method fingerprint。

验证证据：

- Gateway unit：28 passed。
- Gateway integration：25 passed。
- Evaluation unit：39 passed。
- Evaluation integration：14 passed。
- 全量 `uv_test python -m unittest discover -s tests -v`：136 passed，9 个 macOS 上预期的 Linux-only
  nightly launcher tests skipped。
- `uv_test python -m pytest template/evaluation/smoke_test`：10 passed。
- 全部 shell `bash -n`、Markdown fence/heading/trailing-whitespace 检查和 `git diff --check` 通过。

偏离与遗留：

- Phase 4 v1 为安全实现选择：cache mode/path/reader/writer/codec/timeout 在同一 Gateway 进程内不可变，
  变更必须 drain 后重启；更细粒度的在线 cache reader/writer 热调保留为目标架构后续优化，不在本 Phase
  引入随时可关闭的 cache store 生命周期。
- 未在真实部署环境执行 300k 容量基准、100 并发 hit benchmark 或 20-sample baseline/comparison A-B；这些需要
  用户明确授权启动新 run，不能用本地集成测试替代。
- 未部署远端、未启动/停止/暂停任何现有 run。
