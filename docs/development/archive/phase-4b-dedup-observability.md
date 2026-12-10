# Phase 4b: Dedup 可观测性与可行性采样

状态：implemented

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 5.6、5.7、8 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 8、9 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 4、5、7 节。
- 前置 Phase：Phase 2 的 business attempt audit、Phase 3 的独立 Gateway audit、Phase 4 的
  extraction response cache、Phase 5 的 per-attempt artifact、Phase 7 的 scheduler worker 和
  project-local run health skill 已实现。

## 2. 目标与不变量

- 目标：修复新架构下 run health 和 business audit 的统计缺口，并为后续 dedup cache 可行性分析
  提供完整、限量、可重放的 request/response 诊断样本。
  在完成真实协议采样门禁后，用独立 cache profile 实现 dedup.batch/dedup.single response cache。
- 必须保持的不变量：
  - `api_audit.jsonl` 和 Gateway audit 是 append-only 运行证据，不是 RunStore 状态真源。
  - 普通 business audit 继续只保存 hash、长度、usage、状态和关联字段，不保存完整 prompt/response。
  - Gateway 不读取 prompt、不判断 stage、不提取 dedup 候选，也不保存 request/response body。
  - dedup 完整 I/O 只写入显式开启的 per-attempt diagnostic artifact，不进入 `run.log`、Git 或
    Gateway audit。
  - diagnostic capture 默认关闭，按 stage、case 数、单 case 字节数三重限制。
  - 超限 case 不截断保存；只能完整保存或明确跳过，避免生成不能重放的伪 fixture。
  - capture 不改变模型输入、retry、timeout、key 调度、cache key 或评分结果。
  - capture 配置和 logging 模块不进入 `method_fingerprint`。
  - `X-Mem2-Cache-Status` 必须大小写不敏感解析，business audit 不能再把 cache hit 记为 `bypass`。
  - run health 必须读取当前 per-attempt `api_audit.jsonl`，不读取已废弃的
    `runtime/unified_chat_audit.jsonl`，也不保留双读兼容层。
  - health 查询只读，不启动、停止、恢复、重配或发布 run。
- 非目标：
  - synthetic real-protocol case 只验证缓存 key、响应复原和失败闭合，不替代两个真实 run 的
    `>= 30%` 跨 run 收益门禁，也不替代 20-sample A/B。
  - 不缓存整个 dedup stage、Recall 结果、threshold 决策、最终 MemoryUnits 或 merge/answer/judge。
  - 不采集 answer、judge、extract、merge 的完整 prompt/response。
  - 不把完整 I/O capture 做成 Gateway 功能。
  - 不根据 prompt 文本推断 dedup、merge 或其他 stage。
  - 不修改已有正式 run 的 identity、结果、marker 或 RunStore 状态；stage mapping 变化只影响由新
    sealed release 创建的新 run，并按现有 method manifest 重新计算 fingerprint。

## 3. 当前事实

- `template/evaluation/scripts/scheduler_worker.py` 为每个 sample attempt 设置
  `LME_CLIENT_API_AUDIT_PATH=<attempt>/api_audit.jsonl`。
- `template/evaluation/model_access/llm_call.py` 每个 business HTTP attempt 写一行
  `model_call_attempt`，包含 stage、model 参数、correlation、input/output hash、usage 和耗时。
- `template/evaluation/model_access/common_call.py` 的 `HttpResponse.headers` 是普通 dict，当前调用方
  使用固定大小写读取 Gateway header；普通 dict 查找大小写敏感，可能把 `hit` 读成缺失值 `bypass`。
- `template/gateway/runtime.py` 已在 cache hit 时发送 `X-Mem2-Cache-Status: hit`，并在 Gateway
  audit 写 `proxy_cache_hit`。
- Gateway audit 的 correlation 是 hash，business audit 的 correlation 是原值；当前没有可直接用于
  两类 audit join 的 business-side correlation hash。
- `mem2-run-health/scripts/check_mem2_run.py` 仍读取
  `runtime/unified_chat_audit.jsonl`，该文件不属于当前新架构；同时只接受 numeric timestamp，
  不能正确处理 business audit 的 ISO-8601 timestamp。
- run health 读取 `/metrics` 时没有携带 Gateway local token，可能得到 401，从而把可用指标报告为
  unavailable。
- `dedup.single` 和 `dedup.batch` 已有显式 `LLMStage`；`LLMCall` 能看到最终 `LLMRequest` 和原始
  Gateway response，不需要读取或解析 prompt 来判断 stage。
- 历史 `api_audit.jsonl` 没有完整 dedup prompt/response。该事实不可从现有 hash 恢复，也不为本
  Phase 之前的 run 伪造 fixture。
- 新架构 smoke 已有真实 dedup business attempt 和 Gateway request 记录，调用、状态、耗时及关联字段
  可用于证明日志链路正常；但 `MODEL_IO_CAPTURE_ENABLED=false` 时不存在完整 fixture，不能据此
  计算规范化 shadow key 或直接放行 dedup cache。
- Phase 4b 基线完成时 response cache 只对 `extract-v1` 生效，dedup 为 bypass；后续 workstream
  增加显式 `dedup-single-v1` 和 `dedup-batch-v1` profile。
- 当前真实 feasibility 快照仍缺少 complete capture，因此真实跨 run 收益门禁尚未完成；实现和
  synthetic protocol validation 不得被报告为已经通过该门禁。

## 4. 设计与契约

### 4.1 Business audit 关联字段

每个 LLM business attempt 继续写 `event=model_call_attempt`，新增或明确以下字段：

```text
logical_request_id       # 同一 logical call 的所有 retry 相同，当前等于 correlation_id
business_attempt_id      # 每个本地 Gateway attempt 唯一
correlation_id           # 保持现有原值
correlation_sha256       # 与 Gateway audit.correlation_sha256 join
input_sha256             # 完整 canonical request 的现有 hash
system_context_sha256    # 全部 system messages 的 canonical hash
user_input_sha256        # 全部 non-system messages 的 canonical hash
request_semantics_sha256 # 除 messages 外的 payload hash
output_sha256            # assistant content hash
response_body_sha256     # 原始 Gateway response body hash
finish_reason
protocol_issue
```

Gateway response header 映射：

```text
cache_status
gateway_key_id
gateway_key_state
gateway_scheduler_reason
gateway_admission_wait_ms
gateway_upstream_elapsed_ms
```

- `input_sha256` 仍是 future cache hit 的唯一充分请求标识；component hash 只用于 prompt 版本、
  system/user 分层统计和 dedup feasibility 索引，不能单独作为 cache hit 条件。
- `logical_request_id` 由 `LLMCall.execute` 在 retry loop 前确定。
- `business_attempt_id` 在每个 attempt 发送本地 Gateway 前生成。
- Gateway header 只作为观测字段，不参与 retry 或 cache 判断。
- 不记录 Authorization、local token、上游 API key 或请求 header 全量。

### 4.2 Header 解析修复

`HttpResponse` 增加唯一的 header 读取入口：

```python
def header(self, name: str, default: str = "") -> str:
    ...
```

- 比较时统一小写，调用方不再使用固定大小写直接索引 headers。
- `LLMCall`、`EmbeddingCall` 和其他 business-side header 消费点统一使用该入口。
- 修复后 Gateway cache hit 必须在 business audit 写 `cache_status=hit`；可缓存 miss 写 `miss`；
  无 cache profile 写 `bypass`。
- 不修改 Gateway 已发送的 header 名称或值。

### 4.3 Dedup I/O capture

新增 business-side `ModelIOCapturePolicy`，由 `LLMCall` 在发送 attempt 前读取环境配置，并由 stage
过滤。capture 文件固定派生为：

```text
<attempt>/diagnostics/model_io_capture.jsonl
```

不提供任意路径配置，避免业务进程写出 run 目录和绕过 artifact 权限约束。

配置：

```text
MODEL_IO_CAPTURE_ENABLED=false
MODEL_IO_CAPTURE_STAGES=dedup.batch,dedup.single
MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE=32
MODEL_IO_CAPTURE_MAX_CASE_BYTES=262144
```

规则：

- `ENABLED=false` 时完全不创建 diagnostics 文件。
- `STAGES` 只接受已知 `LLMStage`，默认只包含 `dedup.batch,dedup.single`。
- capture 只考虑 HTTP 2xx、assistant content 非空且 `finish_reason` 不是 `length` 或
  `content_filter` 的 response。
- parse 协议失败但 HTTP 2xx 的 response 可以捕获，并写非空 `protocol_issue`；fixture builder
  默认只选 `protocol_issue=""` 的 case。
- 每个 attempt 的每个 stage 最多保存 `MAX_CASES_PER_STAGE` 个 eligible case。
- request canonical bytes 与 response body bytes 合计超过 `MAX_CASE_BYTES` 时整案跳过。
- 不截断 request 或 response。跳过原因写入对应 `api_audit.jsonl` 的 `io_capture_status`：
  `captured`、`not_selected`、`limit_reached` 或 `too_large`。
- 每个 case 顺序写入一行 JSONL；目录权限为 `0700`，文件权限为 `0600`。
- capture 失败不能改变模型响应、retry 或 sample 结果，只在 business audit 记录
  `io_capture_status=write_error`。

单个 capture row：

```json
{
  "schema_version": 1,
  "event": "model_io_capture",
  "captured_at": "<ISO-8601>",
  "capture_seq": 1,
  "run_id": "<run>",
  "sample": "<sample>",
  "sample_attempt": "<attempt>",
  "stage_execution_id": "<stage execution>",
  "session": "<session>",
  "seed_key": "<seed>",
  "logical_request_id": "<correlation>",
  "business_attempt_id": "<attempt id>",
  "correlation_sha256": "<hash>",
  "stage": "dedup.batch",
  "request": {
    "model": "<model>",
    "messages": [],
    "reasoning_effort": "low",
    "temperature": 0.0,
    "max_tokens": null
  },
  "request_sha256": "<hash>",
  "system_context_sha256": "<hash>",
  "user_input_sha256": "<hash>",
  "request_semantics_sha256": "<hash>",
  "http_status": 200,
  "response_body": "<raw UTF-8 response body>",
  "response_body_sha256": "<hash>",
  "assistant_content": "<parsed assistant content>",
  "output_sha256": "<hash>",
  "usage": {},
  "finish_reason": "stop",
  "protocol_issue": "",
  "gateway": {
    "cache_status": "bypass",
    "key_id": "<opaque id>",
    "key_state": "active",
    "scheduler_reason": "least_inflight_round_robin",
    "admission_wait_ms": 0.0,
    "upstream_elapsed_ms": 0.0
  },
  "elapsed_ms": 0.0
}
```

- `response_body` 是返回给业务层的原始 body，不重新生成 JSON。
- `assistant_content` 便于人工审阅，不作为唯一恢复来源。
- `gateway.key_id` 只能是 Gateway 已提供的 opaque id，不得是上游 key。
- capture 不包含 Authorization、请求 header、本地 token 或上游 key。
- capture 是 selected attempt 的诊断 artifact，不是 RunStore 状态，也不影响 resume 判定。

### 4.4 Dedup feasibility 数据

本 Phase 的 capture 只提供未来 dedup cache feasibility 所需输入，不启用 cache：

- 所有 dedup attempt 都写 `input_sha256` 与三个 component hash，用于统计 run 内和跨 run 的
  raw request 重复率。
- diagnostic capture 提供完整 request/response，用于：
  - 验证 canonical key 实现。
  - 构造 request/response replay fixture。
  - 比较 UUID 或稳定序号规范化前后的可复用率。
  - 检查同一 request 的 response 语义是否稳定。
- raw request hash 统计是未归一化下限；正式 cache hit 仍必须使用未来 dedup profile 的完整
  canonical key，不能直接使用 component hash。
- 后续 feasibility report 必须分开报告 `dedup.single`、`dedup.batch`、batch candidate 数和
  prompt version，并执行 Phase 4b 的 30% 收益门禁。

### 4.4.1 Feasibility analyzer

新增只读分析器 `evaluation.control.dedup_feasibility`，入口为
`python -m evaluation.scripts.dedup_cache_feasibility`。输入是一个 results root 或单个 run 目录，
输出显式 `--output` 指定的 JSON report。

分析分两层：

1. 全量 business audit：按 `stage + input_sha256` 统计 raw 唯一 key、run 内重复和跨 run 重复；
   该层覆盖所有 dedup 调用，但只代表未做结构 ID 规范化的下界。
2. 完整 diagnostic capture：仅接受 `protocol_issue=""` 的 dedup case，把 prompt 结构中的
   candidate/existing MemoryUnit ID 按首次出现顺序替换为稳定占位符，再对整个 canonical request
   计算 shadow key。占位符只用于 feasibility，不改变上游请求，也不启用 Gateway cache profile。

报告必须分别给出 raw、shadow normalized 和缺失证据，并固定以下结论：

- `proceed_to_shadow`：至少两个 run 有 eligible capture，shadow 跨 run 可节省请求比例
  `>= 0.30`，malformed/invalid capture 为零。
- `no_go`：已有足够 capture，但 shadow 比例低于门槛，或 capture/key 校验失败。
- `blocked_pending_capture`：raw audit 可统计，但没有足够的跨 run complete capture，不能证明
  shadow key 收益。

`proceed_to_shadow` 只允许进入 shadow key 开发，不等于允许启用 dedup cache。read-only、read-write
仍必须依次通过 shadow invalid-hit 和 20-sample A/B 门禁。

分析契约：

- run 按结果子目录排序；每个 run 内按 `stage + input_sha256` 统计 raw key。
- cross-run reuse 定义为某 run 的 raw/shadow key 已出现在更早 run；分母为全部 eligible attempts，
  避免把同一 run 内首次出现的请求算成跨 run 收益。
- capture 必须能按 `stage + business_attempt_id` 关联到成功 business audit，并逐项复算 request、组件、
  response body、assistant output hash；任一不一致即 invalid，不进入 shadow 统计。
- dedup prompt 只规范化 user message 行首的 candidate/existing MemoryUnit ID；content、similarity、模型
  和其它语义参数均保留。确定性占位符按 ID 首次出现顺序分配。
  batch 格式覆盖 `[id]:` 与 `e|id|score:`；single 格式覆盖 `[Memory ID: id]`，均以固定 SUT
  commit `88ebf7b6a5f7cd28fbb0dd03cff4e15cd7a2a0f` 的真实 prompt 构造为准。
- shadow invalid-hit 比较使用 response 内同一 ID 映射规范化后的 assistant content；batch 响应中的
  `candidate_id` 不因随机 MemoryUnit ID 变化而制造假冲突，decision/reason 等语义变化仍会冲突。
- candidate 数量分布和 prompt version 从 eligible capture 与 `system_context_sha256` 分别报告；raw
  audit 无法恢复 candidate 数量时显式写 unavailable，不从 `run.log` 反推。
- analyzer 不写 RunStore、不改 cache profile、不改变 fingerprint；报告由显式 `--output` 写入，通常放在
  `.assistant-artifacts/`，不进入正式 run artifact。

### 4.5 Run health 聚合

Gateway lifecycle event 只在 key 状态真实转换时追加，沿用请求已有的 opaque key id 和
correlation hash；不写 prompt、request body、upstream response body 或上游 key。事件名固定为
`upstream_key_rate_limited`、`upstream_key_quota_exceeded`、`upstream_key_auth_failure`。

`mem2-run-health` 通过可测试的 standard-library 聚合模块读取：

```text
<result>/samples/s*/attempt*/api_audit.jsonl
<result>/runtime/llm_gateway_audit.jsonl
<result>/runtime/embedding_gateway_audit.jsonl
<result>/runtime/run_store.sqlite3
```

指标定义：

- `business_attempts`：`model_call_attempt` row 数。
- `logical_llm_requests`：`logical_request_id` 或既有稳定 `correlation_id` 的 distinct 数。
- `proxy_requests`：Gateway `proxy_request`、`proxy_cache_hit` 和 `proxy_error` 数。
- `upstream_attempts`：Gateway `proxy_request` 数；cache hit 不计入。
- `cache_hit`/`miss`/`bypass`：business audit 的 `cache_status`。
- `parse_failures`：business `protocol_failure` event 数。
- `rate_limit_429`、`quota`、`auth`、`transient`：Gateway key lifecycle event 数。
- `BGE requests/429`：Embedding Gateway metrics；查询 token 从当前
- Gateway metrics 查询 token 只从 `runtime/gateway-manifest.json` 的
  `providers.<llm|embedding>.local_tokens` 读取，不打印 token。
- provider 配置文件只保存转发、key pool、限流和 cache 参数，不作为 local token 来源。
- window 按 collect time 向前计算；business ISO-8601 timestamp 和 Gateway Unix timestamp 统一
  转为 epoch 后过滤。
- 当前 active attempt 的 audit 仍实时读取；完成 attempt 不复制到新的统一日志文件。
- audit last write 超过 30 分钟且 worker 仍存在时报告 `active-workers-llm-audit-stale`。
- 已废弃的 `runtime/unified_chat_audit.jsonl` 路径从脚本、skill 文档和测试中删除，不保留 fallback。

### 4.6 身份、配置和热更新

- `MODEL_IO_CAPTURE_*` 属于 runtime diagnostic policy，不进入 `method_fingerprint`、LLM/BGE
  provider policy revision 或 prompt/module identity。
- `launch.sh` 将四个配置显式 export 给 scheduler worker，并写入 frozen `run.env`；resume 使用相同
  capture policy。
- 一个 run 内不热更新 capture policy。需要不同采样范围时启动新 attempt。
- 全局 business audit、Gateway audit、run store 和 capture path 继续使用各进程既有生命周期，
  不新增日志服务。
- logging 代码放在 `template/evaluation/model_access/` 和
  `template/evaluation/control/audit_observability.py`，不放入 Gateway。

### 4.7 安全、规模和恢复

- `api_audit.jsonl` 保持短行，不为 dedup feasibility 永久保存正文。
- 每个 attempt 最多 `2 stages * 32 cases * 256 KiB = 16 MiB` 的 capture 上界，不包含 JSON 转义
  的少量额外开销。
- capture 文件 append-only；进程崩溃时可丢弃最后一条不完整 JSONL，但不能回写并修改历史行。
- capture 不是 sample 成功所需 artifact；缺失或损坏不影响 finalize，但 run health 要报告
  diagnostic capture 不可用。
- run 目录、memory store、历史 audit 和 capture 不自动删除；人工清理前必须确认没有 active
  consumer。
- health 聚合只读；不修复 audit、不重写 RunStore、不迁移历史 run 日志。

### 4.8 Dedup response cache

业务 wiring 只通过显式 `LLMStage` 选择 profile，不从 prompt 文本推断 stage：

```text
dedup.single -> dedup-single-v1
dedup.batch  -> dedup-batch-v1
```

两个 profile 共用现有 SQLite response cache；不新增数据库、服务或配置开关。`cache_mode` 仍是唯一
读写模式控制，`bypass`、`read-only`、`read-write`、`read-write-required` 的语义不变。

缓存身份：

- 输入是完整 OpenAI-compatible request payload；模型名、system/user 全文、reasoning effort、
  temperature、max_tokens、response_format 和其他扩展参数的任一变化都改变 key。
- provider route 和 profile id 进入 canonical key。
- 只规范化 dedup 协议中的结构 MemoryUnit UUID，不规范化正文 UUID、content、similarity、tier、
  分隔符或任何其他语义文本。
- batch user prompt 只匹配固定 SUT commit 产生的行首 `[UUID]:` 和 `  e|UUID|score:`；single user
  prompt 只匹配行首 `[Memory ID: UUID]`。
- 每次请求按 UUID 首次出现顺序建立独立 placeholder 映射，命中后恢复为当前请求的 UUID。
- 请求没有至少一个合法结构 UUID 时 fail closed，返回 invalid cache request，不写缓存。

响应写入门禁：

- 仅 HTTP 2xx、`finish_reason` 不是 `length`/`content_filter`、assistant content 非空。
- `dedup.batch` content 必须是 JSON array；每项是 object，`decision` 属于
  `add|update|supersede|noop`，`candidate_id` 必须与当前 batch prompt 的 candidate ID 精确一致；
  existing ID、未知 ID、非法 UUID、大小写变体和重复项均拒绝。
- `dedup.single` content 必须是 JSON object，`decision` 属于同一枚举。
- 空输出、非法 JSON、未知 candidate id、截断和 content filter 不进入 cache writer。
- cache hit 只替换响应中的已映射结构 ID；decision、reason、usage 和其余 body 原样返回。

真实协议样本由固定 SUT commit
`88ebf7b6a5f7cd28fbb0dd03cff4e15cd7a2a0f` 的 `EvaluationEvolver` 生成，不手写替代 prompt：

- `dedup.batch` 覆盖 add、update、supersede、noop，并验证相同 content/similarity 在不同 UUID 下命中。
- `dedup.single` 覆盖 batch fallback 的 update。
- 变化 content、similarity、single 的 tier、system prompt、模型、reasoning、temperature 或 max_tokens
  必须 miss；batch 实际 prompt 不包含 tier，因此 tier 不作为 batch key 输入。
- 非法 JSON、未知 candidate id、截断、空输出和错误 HTTP 状态不得产生可命中的 cache row。

这些 synthetic case 证明业务 wiring、canonical key 和响应复原一致；正式启用前仍须用 real capture 完成
跨 run 收益统计和 20-sample A/B。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/model_access/model_io_capture.py` | stage 过滤、大小和数量预算、完整 JSONL I/O capture |
| 修改 | `template/evaluation/model_access/common_call.py` | 大小写不敏感 `HttpResponse.header()` 和 audit hash helper |
| 修改 | `template/evaluation/model_access/llm_call.py` | 关联字段、Gateway header 观测字段、cache status 修复和 capture 接入 |
| 修改 | `template/evaluation/model_access/embedding_call.py` | 统一 header 解析和 Gateway 观测字段 |
| 修改 | `template/gateway/llm_gateway.py` | key 状态转换时写 rate/quota/auth lifecycle event，不记录正文 |
| 修改 | `template/gateway/embedding_gateway.py` | BGE key 状态转换时写 rate/auth lifecycle event，不记录正文 |
| 修改 | `tests/integration/gateway/test_llm_gateway.py` | 验证 lifecycle event 与 key 状态转换一致 |
| 修改 | `tests/integration/gateway/test_embedding_gateway.py` | 验证 BGE lifecycle event 与 key 状态转换一致 |
| 新增 | `template/evaluation/control/audit_observability.py` | business/Gateway audit 的标准库只读聚合 |
| 新增 | `template/evaluation/control/dedup_feasibility.py` | raw audit、完整 capture 校验、shadow key 和 go/no-go 判定 |
| 新增 | `template/evaluation/scripts/dedup_cache_feasibility.py` | 薄 CLI，解析输入/输出并写 feasibility JSON report |
| 修改 | `mem2-run-health/scripts/check_mem2_run.py` | 使用新 audit 路径和聚合模块、ISO timestamp、metrics local token |
| 修改 | `mem2-run-health/SKILL.md` | 新指标定义、日志路径和 stale 判定 |
| 修改 | `template/runtime_tools/launch.sh` | export 并冻结 `MODEL_IO_CAPTURE_*`，写入 run.env |
| 修改 | `config.env.example` | capture 默认值和配置说明 |
| 修改 | `README.md` | dedup capture 与只读 feasibility analyzer 入口、判定语义 |
| 修改 | `template/evaluation/model_access/AGENTS.md` | capture 属于 business diagnostic，Gateway 不保存正文 |
| 修改 | `template/evaluation/control/AGENTS.md` | audit/feasibility 只读，不启用 cache 或改动 fingerprint |
| 修改 | `template/runtime_tools/AGENTS.md` | capture 配置冻结和 run.env 约束 |
| 新增 | `tests/unit/evaluation/model_access/test_model_io_capture.py` | stage、预算、完整性和权限 |
| 修改 | `tests/unit/evaluation/model_access/test_llm_call.py` | cache header、关联字段、capture status |
| 修改 | `tests/unit/evaluation/model_access/test_embedding_call.py` | cache header 和 Gateway metadata |
| 新增 | `tests/unit/evaluation/control/test_audit_observability.py` | 当前路径、attempt 聚合、时间窗口和错误分类 |
| 新增 | `tests/unit/evaluation/control/test_dedup_feasibility.py` | raw/shadow 统计、capture 校验、门槛和 blocked 语义 |
| 修改 | `tests/integration/evaluation/model_access/test_hidden_retry_disabled.py` | retry 共享 logical id、attempt 唯一 id |
| 修改 | `tests/integration/evaluation/control/test_launch_resume_contract.py` | capture 配置冻结、export 和 resume |
| 修改 | `template/gateway/cache_profiles.py` | 新增 dedup profile、协议校验和响应 ID 复原 |
| 修改 | `template/gateway/uuid_normalization.py` | 支持 profile 声明的多种结构 UUID marker，同时共享映射 |
| 修改 | `template/evaluation/model_access/llm_stage.py` | dedup stage 显式映射到对应 cache profile |
| 修改 | `tests/unit/gateway/test_cache_profile.py` | 真实 dedup request/response 格式、miss 条件和失败闭合 |
| 修改 | `tests/unit/gateway/test_uuid_normalization.py` | 多 marker 格式、正文 UUID 保持和响应恢复 |
| 修改 | `tests/unit/evaluation/model_access/test_stage_mapping.py` | dedup stage 到 profile 的显式映射 |
| 新增 | `tests/integration/evaluation/model_access/test_dedup_cache_contract.py` | 固定 SUT 生成真实 prompt，经业务 adapter 和 Gateway 验证 miss/hit |
| 修改 | `tests/integration/gateway/test_llm_response_cache.py` | dedup cache 命中跳过 upstream 和 UUID 复原 |

## 6. 实施步骤

1. 先为 header 大小写、audit 关联字段、capture disabled/dedup-only/数量上限/大小跳过写失败测试。
2. 为 audit observability 写临时目录测试：多 attempt、ISO/numeric timestamp、cache hit、
   protocol failure、429 和 malformed JSONL。
3. 实现 `HttpResponse.header()`，修复 LLM/embedding cache status 和 Gateway 观测字段。
4. 实现 `ModelIOCapturePolicy`，接入 `LLMCall` 的 2xx success path 和 attempt audit。
5. 实现 `audit_observability.py`，再用它替换 run health 的旧 `unified_chat_audit.jsonl` 路径。
6. 修改 run health 的 metrics 认证、timestamp、stale 判定和报告字段。
7. 修改 launch、config template、run.env 和文档，不改变 method fingerprint 输入。
8. 跑 model-access、observability、launch/resume 直接测试，再跑 Phase 收尾最小回归。
9. 在新 sealed smoke attempt 中验证至少一个 dedup case 被完整 capture，并验证关闭配置时
   diagnostics 文件不存在。
10. 先用临时 audit/capture fixture 为 raw 下界、cross-run 统计、hash/关联校验、ID 规范化和三态
    结论编写失败测试。
11. 实现只读 analyzer 和薄 CLI；不增加配置、热更新、RunStore 或 Gateway 依赖。
12. 将远端真实 smoke 的 audit 与 diagnostic 文件只读复制到临时目录，生成 feasibility report；
    缺少 capture 时必须输出 `blocked_pending_capture`。
13. 从固定 SUT commit 的 `EvaluationEvolver` 生成 batch/single prompt，并记录 add/update/
    supersede/noop 以及 fallback 真实结构。
14. 为 batch/single profile 写失败测试：不同 UUID 命中、语义参数 miss、非法协议和未知 ID 不写。
15. 实现 profile 声明的结构 UUID marker 规范化、dedup response contract 和当前请求 ID 恢复。
16. 将 `dedup.single`/`dedup.batch` 显式映射到 profile；answer、judge、merge 保持 bypass。
17. 通过真实 SUT prompt 到 `LLMAdapter`、Gateway、fake upstream 的最小集成路径验证 miss/hit。
18. 跑直接测试、Gateway 全量、model-access 全量、全量 unittest 和 shell/doc 检查，再记录结果。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| lowercase header 不应把 hit 写成 bypass | unit | `uv_test python -m unittest tests.unit.evaluation.model_access.test_llm_call -v` | 纯 header 到 audit row 映射 |
| retry 共享 logical id，attempt id 唯一 | integration | `uv_test python -m unittest tests.integration.evaluation.model_access.test_hidden_retry_disabled -v` | 需要真实 socket 边界确认每次 attempt |
| capture 只选显式 stage | unit | `uv_test python -m unittest tests.unit.evaluation.model_access.test_model_io_capture -v` | stage、预算和输出均为纯文件行为 |
| 超限 case 不产生截断 fixture | unit | 同上 | 直接断言 request/response 完整或文件无 row |
| capture 不含 credentials/header | unit | 同上 | 输入包含 fake Authorization，断言输出不含 secret |
| 多 attempt audit 和时间窗口统计正确 | unit | `uv_test python -m unittest tests.unit.evaluation.control.test_audit_observability -v` | 临时 audit tree 可覆盖目录发现和解析 |
| capture 配置冻结且 resume 一致 | integration | `uv_test python -m unittest tests.integration.evaluation.control.test_launch_resume_contract -v` | shell、run.env 和子进程环境边界 |
| raw 统计不把 run 内重复误报为跨 run 收益 | unit | `uv_test python -m unittest tests.unit.evaluation.control.test_dedup_feasibility -v` | 临时多 run audit 足以验证 key 和排序规则 |
| 完整 capture 必须与 audit 和响应 hash 一致 | unit | 同上 | invalid capture 直接进入 no-go，不能用错误 fixture 证明收益 |
| MemoryUnit ID 规范化后只消除结构性随机值 | unit | 同上 | 同一内容不同 ID 应同 shadow key，content/model 参数变化不得碰撞 |
| 缺 capture 不得误判为可行 | unit | 同上 | raw 0% 和 capture 缺失分别报告，结论固定为 blocked |
| dedup 结构 UUID 规范化只消除随机 ID | unit | `uv_test python -m unittest tests.unit.gateway.test_uuid_normalization -v` | 直接断言正文 UUID、content、score、tier 和 system 不变 |
| dedup profile 只缓存合法 decision | unit | `uv_test python -m unittest tests.unit.gateway.test_cache_profile -v` | full canonical key、响应 shape 和写入拒绝均为纯函数 |
| dedup stage 映射显式且互不混用 | unit | `uv_test python -m unittest tests.unit.evaluation.model_access.test_stage_mapping -v` | stage enum 到 profile header 的单一映射 |
| 真实 SUT prompt 命中不调用 upstream | integration | `uv_test python -m unittest tests.integration.evaluation.model_access.test_dedup_cache_contract -v` | 必须同时覆盖业务 prompt、HTTP header、SQLite 和 fake upstream 边界 |
| 所有 cache profile 共用完整 key 和原子写 | integration | `uv_test python -m unittest tests.integration.gateway.test_llm_response_cache -v` | 真实 loopback Gateway 证明 hit 不占 key/upstream |
| Markdown 路径和命令有效 | docs | `uv_test python -m unittest tests.test_latest_package_layout -v` | 防止 package/doc 入口漂移 |

Phase 收尾验证：

```bash
uv_test python -m unittest tests.unit.evaluation.model_access.test_llm_call -v
uv_test python -m unittest tests.unit.evaluation.model_access.test_stage_mapping -v
uv_test python -m unittest tests.unit.evaluation.model_access.test_model_io_capture -v
uv_test python -m unittest tests.unit.gateway.test_cache_profile -v
uv_test python -m unittest tests.unit.gateway.test_uuid_normalization -v
uv_test python -m unittest tests.integration.evaluation.model_access.test_dedup_cache_contract -v
uv_test python -m unittest tests.unit.evaluation.control.test_audit_observability -v
uv_test python -m unittest tests.unit.evaluation.control.test_dedup_feasibility -v
uv_test python -m unittest tests.integration.evaluation.control.test_launch_resume_contract -v
uv_test python -m unittest discover -s tests/unit/gateway -v
uv_test python -m unittest discover -s tests/integration/gateway -v
for f in template/runtime_tools/*.sh start_nightly.sh mem2-lme; do bash -n "$f" || exit 1; done
```

## 8. 验收与回滚

- 行为验收：
  - Gateway cache hit 在 business audit 中显示 `cache_status=hit`。
  - run health 能从当前 per-attempt audit 报告 business attempts、logical requests、proxy/upstream
    attempts、cache、429、quota、parse 和 BGE 指标。
  - run health 对 active/stale/unavailable 给出明确状态，不把缺失指标报告为 0。
  - capture enabled 时，`dedup.batch` 和 `dedup.single` 产生完整可重放 JSONL case。
  - capture disabled 时，不创建 diagnostics 文件。
  - feasibility analyzer 在缺少跨 run capture 时输出 `blocked_pending_capture`，不把 raw hash
    的 0% 复用率解释为 dedup cache no-go，也不把间接日志迹象解释为 go。
  - 固定 SUT 的真实 dedup prompt 在 UUID 变化、content 不变时命中，并恢复当前响应 candidate_id。
  - content、similarity、single 的 tier、system prompt、模型、reasoning、temperature、max_tokens 或
    route 变化 miss；batch tier 不在实际 prompt 中，不作为 key 输入。
  - 非法 decision、非法 JSON、未知 candidate id、空输出、截断和 non-2xx 不写 cache。
  - answer、judge、merge 继续 bypass；dedup hit 不申请 key、不占并发、不访问 upstream。
- 数据/状态验收：
  - capture request 的 `request_sha256` 与对应 `api_audit.jsonl.input_sha256` 一致。
  - capture response body hash、assistant content hash 和 usage 可从 row 独立复算。
  - `logical_request_id` 在 retry 间稳定，`business_attempt_id` 每次 attempt 唯一。
  - malformed 最后一行不能让 health 或 capture reader 静默误报成功数据。
  - method fingerprint、RunStore 状态、sample result 和 evaluation marker 不受 capture 配置影响。
- 性能验收：
  - capture 默认关闭时，单 attempt 额外磁盘写入为零。
  - capture 开启时，每 attempt 中 dedup diagnostic 文件不超过设计上界，不进入热路径的大对象缓存。
  - run health 在单 run 24 小时窗口内只读取必要文件，不加载完整 run.log 到内存。
- 回滚：
  - 新 release 前回退 logging commit 即可；不迁移、不删除历史 audit。
  - dedup cache 可先把对应 stage mapping 回退为 bypass 并发布新 sealed release；不删除 SQLite row。
  - 运行中不热改 capture 配置；如需关闭，停止该 run 后从未启用 capture 的新 attempt 启动。
  - 不删除已有 diagnostic capture；人工清理按 run 资产流程执行。

## 9. 风险与未决事项

- 风险：完整 prompt 可能包含用户数据。缓解：默认关闭、固定 run 内路径、0700/0600 权限、
  禁止进入 Git/普通日志、全量上限和人工保留策略。
- 风险：head-of-stage 采样可能不覆盖所有 batch size。缓解：可行性统计使用全量 audit hash，
  capture 只用于精确 fixture；后续如需统计抽样，另加确定性抽样规则。
- 风险：business 与 Gateway audit 可能存在进程崩溃导致的尾部缺失。缓解：health 明确报告
  malformed/窗口内缺失，不把单边 audit 当成成功证明。
- 风险：logging 代码被误纳入 method source。缓解：只修改 `model_access` audit/capture 文件和
  `evaluation/control` 只读聚合，不修改 `method_sources.txt` 或 payload 构造。
- 未决事项：无。

## 10. 实施结果

- 状态：implemented。
- 实际偏离：
  - 本轮新增在 Phase 4b 基线之后；analyzer 把 raw 统计限定为显式 dedup business attempt，并以
    complete capture 的规范化 full canonical request 计算 shadow key。
  - 同一 shadow key 出现不同 assistant output 时直接判 `no_go`，不进入 shadow 开发。
  - LLM 和 embedding 在每个本地 Gateway attempt 发送前生成一次
    `business_attempt_id`，成功与失败 audit 共用同一个 ID。
  - Key lifecycle event 和 rotation metric 只在 key 首次进入 `cooling`、`quota_exceeded`、
    `exhausted` 时记录；重复在飞失败不会伪造多次轮换。
  - `exhausted` 和 `draining` 是并发响应下的终态，后续 429 不会把 key 改回冷却或额度状态。
  - Capture row 在创建文件前完成 JSON 序列化；序列化失败按 `io_capture_status=write_error`
    处理，不改变业务响应。
- 测试结果：
  - Phase 4b 直达测试：37 tests passed。
  - 最终限定范围回归：Gateway unit 37、相关 Gateway/model-access integration 19、model-access unit 34、run-health/package 9 tests passed。
  - 实现检查点全量 unittest：232 tests passed，8 skipped（当前平台不支持的 Linux nightly launcher 测试）。
  - 最终全量复跑被工作区中并发出现的未完成 Phase 9 `run_store.py` SyntaxError 阻断；该文件不属于本 Phase 改动。限定范围回归全部通过。
  - `bash -n`、目标文件 `py_compile`、任务范围 `git diff --check`、Markdown 结构检查通过。
- 真实 feasibility 快照（2026-10-27）：
  - 输入为 `20261026_deploy-smoke3_r1`、`20261027_deploy-smoke4_r1`、
    `20261027_deploy-smoke5_r1` 的只读 audit 快照；共 8 个 audit 文件。
  - 1,785 次 dedup business attempt（`dedup.batch=1777`、`dedup.single=8`），全部
    `status=success` 且 HTTP 200，1,785 个 raw 唯一 key。其中 smoke5 的 132 条具备完整新关联
    字段且 `protocol_issue` 为空；较早的 1,653 条没有这些新增字段，不能补造或反推。
  - 当前 raw 跨 run 复用为 0；这不是 normalized shadow 复用率，不能据此否定 dedup cache。
  - 3 个 run 均无 `diagnostics/model_io_capture.jsonl`，complete capture 为 0；正式结论为
    `blocked_pending_capture`。
  - 快照复制时 smoke5 为 132 条 dedup business attempt；之后对远端当前 smoke5 做只读复核时为 152
    条，均能按 `correlation_sha256` join 到 152 条 Gateway `proxy_request`，且该 run 仍为 0 capture。
    日志关联正常，但 Gateway 不保存正文，不能替代 diagnostic capture。
- 报告：`.assistant-artifacts/dedup-cache-feasibility-report.json`（未跟踪的本地分析产物）。
- 遗留项：尚未部署新 sealed release，因此未执行远端 smoke 中的 capture 开启/关闭实测；
  未启动、停止或修改任何远端 run。下一步需用新 release 在两个可比较 run 中开启完整 capture，再重跑
  analyzer；即使得到 `proceed_to_shadow`，仍不得直接启用 dedup cache，必须继续 shadow 和 A/B 门禁。
