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
  - 本 Phase 不实现 dedup response cache，不增加 dedup cache profile，不缓存整个 dedup batch。
  - 不采集 answer、judge、extract、merge 的完整 prompt/response。
  - 不把完整 I/O capture 做成 Gateway 功能。
  - 不根据 prompt 文本推断 dedup、merge 或其他 stage。
  - 不在本 Phase 生成或修改正式测评结果、marker、RunStore 状态或 method identity。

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
- 当前 response cache 只对 `extract-v1` 生效，dedup 明确为 bypass。后续是否加入 dedup cache 仍需
  Phase 4b feasibility report 的 go/no-go。
- 历史 `api_audit.jsonl` 没有完整 dedup prompt/response。该事实不可从现有 hash 恢复，也不为本
  Phase 之前的 run 伪造 fixture。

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
  `runtime/embedding-gateway.json.local_tokens` 读取，不打印 token。
- `LLM metrics`：查询 token 从当前 `runtime/llm-gateway.json.local_tokens` 读取。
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
| 修改 | `mem2-run-health/scripts/check_mem2_run.py` | 使用新 audit 路径和聚合模块、ISO timestamp、metrics local token |
| 修改 | `mem2-run-health/SKILL.md` | 新指标定义、日志路径和 stale 判定 |
| 修改 | `template/runtime_tools/launch.sh` | export 并冻结 `MODEL_IO_CAPTURE_*`，写入 run.env |
| 修改 | `config.env.example` | capture 默认值和配置说明 |
| 修改 | `README.md` | dedup diagnostic capture 开关、输出位置、规模和清理方式 |
| 修改 | `template/evaluation/model_access/AGENTS.md` | capture 属于 business diagnostic，Gateway 不保存正文 |
| 修改 | `template/evaluation/control/AGENTS.md` | audit observability 只读、Report 不成为状态源 |
| 修改 | `template/runtime_tools/AGENTS.md` | capture 配置冻结和 run.env 约束 |
| 新增 | `tests/unit/evaluation/model_access/test_model_io_capture.py` | stage、预算、完整性和权限 |
| 修改 | `tests/unit/evaluation/model_access/test_llm_call.py` | cache header、关联字段、capture status |
| 修改 | `tests/unit/evaluation/model_access/test_embedding_call.py` | cache header 和 Gateway metadata |
| 新增 | `tests/unit/evaluation/control/test_audit_observability.py` | 当前路径、attempt 聚合、时间窗口和错误分类 |
| 修改 | `tests/integration/evaluation/model_access/test_hidden_retry_disabled.py` | retry 共享 logical id、attempt 唯一 id |
| 修改 | `tests/integration/evaluation/control/test_launch_resume_contract.py` | capture 配置冻结、export 和 resume |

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
| Markdown 路径和命令有效 | docs | `uv_test python -m unittest tests.test_latest_package_layout -v` | 防止 package/doc 入口漂移 |

Phase 收尾验证：

```bash
uv_test python -m unittest tests.unit.evaluation.model_access.test_llm_call -v
uv_test python -m unittest tests.unit.evaluation.model_access.test_model_io_capture -v
uv_test python -m unittest tests.unit.evaluation.control.test_audit_observability -v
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
  - LLM 和 embedding 在每个本地 Gateway attempt 发送前生成一次
    `business_attempt_id`，成功与失败 audit 共用同一个 ID。
  - Key lifecycle event 和 rotation metric 只在 key 首次进入 `cooling`、`quota_exceeded`、
    `exhausted` 时记录；重复在飞失败不会伪造多次轮换。
  - `exhausted` 和 `draining` 是并发响应下的终态，后续 429 不会把 key 改回冷却或额度状态。
  - Capture row 在创建文件前完成 JSON 序列化；序列化失败按 `io_capture_status=write_error`
    处理，不改变业务响应。
- 测试结果：
  - Phase 4b 直接测试：37 tests passed。
  - Gateway unit：30 tests passed；Gateway integration：25 tests passed。
  - 全量 unittest：206 tests passed，8 skipped（当前平台不支持的 Linux nightly launcher 测试）。
  - `tests.test_latest_package_layout`：7 tests passed。
  - `bash -n`、`py_compile`、`git diff --check` 通过。
- 遗留项：尚未部署新 sealed release，因此未执行远端 smoke 中的 capture 开启/关闭实测；
  未启动、停止或修改任何远端 run。该项需要在下一次发布后按第 6 节步骤 9 验证。
