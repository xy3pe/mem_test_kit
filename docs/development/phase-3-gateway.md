# Phase 3: 双进程 Gateway 与调度

状态：implemented

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.2、3.3、3.4、4.4、4.6、4.7、7、8 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 7 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3、4、5、7、8 节。
- 前置 Phase：Phase 0 的 canonical identity 契约、Phase 1 的四层身份与 sealed startup、Phase 2 的
  business-owned attempt/retry/timeout/审计已完成。

## 2. 目标与不变量

- 目标：建立 `template/gateway/`，把 LLM 与 embedding 拆分到独立进程，完成全局和 per-key
  准入、key 生命周期、透明单次转发、热配置、drain 和 `evalctl` 运维入口。
- 必须保持的不变量：
  - 一个本地 Gateway request 最多产生一个 upstream request。
  - Gateway 不重试、不读取 prompt、不判断 stage、不修改 request payload。
  - 上游 `401`、`403`、`429`、`5xx` 响应状态和 body 原样返回；业务层决定下一 attempt。
  - 普通 `429` 使 key 进入 cooling；带 quota marker 的 `429` 使 LLM key 进入 quota recovery；
    embedding `429` 只进入 cooling。
  - LLM `401/403` 和 embedding `401/403` 使 key exhausted；`5xx` 和网络错误不改变 key 生命周期。
  - LLM global concurrency、per-key inflight cap 和 per-key RPM 同时生效。
  - Embedding global concurrency、per-key RPM 和 per-key TPM 同时生效。
  - key 选择只使用 active key，按 least-inflight 优先、平局 round-robin。
  - 删除 key 先进入 draining，等在飞归零后移除；新增 key 立即可选。
  - LLM 与 embedding 的配置、key pool、limiter、health、drain、metrics、state 和日志完全独立。
  - Phase 3 不实现 response cache；所有请求响应 `X-Mem2-Cache-Status: bypass`。
  - 并发、key、cooldown、quota probe 和 rate window 不进入 `method_fingerprint`。

- 非目标：
  - 不实现 Phase 4 的 cache lookup/write、UUID 规范化、cache profile 映射或 SQLite cache。
  - 不实现 Campaign Controller、Stage DAG、RunStore checkpoint 或 scheduler 重写。
  - 不改变 `jiuwen_memory` 内核、prompt、模型参数或业务 retry 策略。

## 3. 当前事实

- `template/runtime_tools/unified_chat_proxy.py` 单进程处理所有 LLM stage，读取 prompt 分类、
  修改 model/reasoning/max tokens，并在代理内重试。
- `template/runtime_tools/cloud_bge_proxy.py` 在代理内重试并构造固定 backoff。
- `template/runtime_tools/proxy_runtime.py` 混合两 provider 的 config、key pool、limiter 和 state。
- `template/runtime_tools/make_proxy_config.py` 生成一个同时包含 LLM/BGE key 的配置文件。
- `template/evaluation/model_access` 已保证一个 business attempt 只发一次本地请求，但尚未发送
  remaining-timeout header。
- `launch.sh` 启动旧 LLM/BGE 代理；sealed deployment 继续使用各自冻结版本。

## 4. 设计与契约

### 4.1 进程和 HTTP 路由

新增两个独立入口：

```text
python -m gateway.llm_gateway
python -m gateway.embedding_gateway
```

公共路由：

```text
GET  /health
GET  /metrics
POST /metrics/reset
POST /admin/drain
POST /v1/chat/completions   # llm only
POST /v1/embeddings         # embedding only
```

- `/health` 不要求本地 token，只返回 readiness、provider 和 policy revision。
- `/metrics`、`/metrics/reset`、`/admin/drain` 要求本地 token。
- 业务路由使用固定本地 token：
  - LLM 接受 `mem2-extract` 和 `mem2-qa`。
  - embedding 接受 `mem2-local`。
- Gateway 使用收到的原始 request body 转发；不解析、不重排、不补字段。
- embedding 只为 RPM/TPM admission 解析 `input` 计算估算 token，不改写 forwarding body。
- 上游响应 body 原样返回；复制上游 content type，过滤 hop-by-hop headers。
- 所有响应增加：
  - `X-Mem2-Cache-Status: bypass`
  - `X-Mem2-Key-Id`
  - `X-Mem2-Key-State`
  - `X-Mem2-Admission-Wait-Ms`
  - `X-Mem2-Upstream-Elapsed-Ms`
  - `X-Mem2-Scheduler-Reason`

### 4.2 请求头

LLM 和 embedding 业务请求接受：

```text
Authorization: Bearer <local-token>
X-Mem2-Correlation-Id: <opaque-id>
X-Mem2-Cache-Profile: <opaque-profile-or-empty>
X-Mem2-Request-Timeout-Ms: <remaining-budget>
```

- correlation id、cache profile 只记录 hash，不进入转发 headers。
- timeout header 非法时返回 typed 400；缺失时使用 listener 的 `--default-timeout-seconds`。
- LLM/embedding business client 后续发送 remaining timeout；测试内的 reasoning probe 可继续使用默认值。

### 4.3 配置

每个 provider 使用独立 JSON：

```text
runtime/llm-gateway.json
runtime/embedding-gateway.json
runtime/gateway-manifest.json
```

LLM 配置：

```json
{
  "schema_version": 1,
  "revision": 1,
  "api_keys": ["..."],
  "max_upstream_concurrency": 20,
  "max_inflight_per_key": 10,
  "rpm_limit": 60,
  "rate_limit_cooldown_seconds": 60,
  "quota_reset_time": "00:00",
  "quota_reset_timezone": "Asia/Shanghai",
  "quota_fallback_probe_interval_seconds": 3600
}
```

Embedding 配置：

```json
{
  "schema_version": 1,
  "revision": 1,
  "api_keys": ["..."],
  "max_upstream_concurrency": 128,
  "max_inflight_per_key": 128,
  "rpm_limit": 2000,
  "tpm_limit": 500000,
  "rate_limit_scope": "per_token",
  "rate_limit_cooldown_seconds": 30
}
```

- `runtime/gateway-manifest.json` 只保存 provider config path、status/drain URL、PID/log path 和本地
  token，权限 `0600`。
- `gateway.config init` 从 key file 生成两份 provider 配置和 manifest；未知字段、重复 key、
- `evalctl gateway config` 校验候选文件后原子发布并等待 revision 生效。
- `evalctl gateway scale` 原子递增 revision 并热更新指定 provider 的
  `max_upstream_concurrency`，供运行中调整全局并发使用。
  非递增 revision、非正 limit 一律失败。
- watcher 每 5 秒只读取自己的 provider 文件；非法配置保留上一 revision 并增加 failure metric。
- revision 必须严格递增。
- key 增删、global limit、per-key cap、RPM/TPM 和 cooldown 可热更新。
- listener、upstream URL、local token 和 profile 语义不可热更新。
- 降并发保留在飞请求，自然降到新上限后恢复准入。

### 4.4 Key 生命周期和调度

状态：

```text
active | cooling | quota_exceeded | probing | exhausted | draining
```

LLM transition：

```text
429 without quota marker -> cooling
429 with budget_exceeded / budget has been exceeded -> quota_exceeded
401 / 403 -> exhausted
other status / transport error -> unchanged
```

Embedding transition：

```text
429 -> cooling
401 / 403 -> exhausted
other status / transport error -> unchanged
```

- LLM quota 到期时使用 opaque probe payload 发一次上游请求。
- probe 成功恢复 active；auth failure 转 exhausted；其他失败按 fallback interval 再探测。
- probing 与业务请求都经过同一 global/per-key/rate admission。
- LLM 选择条件：active、inflight 小于 per-key cap、RPM 窗口可用。
- embedding 选择条件：active、inflight 小于 per-key cap、RPM/TPM 窗口可用。
- 所有等待受 request timeout 约束；超时返回 typed 503 `admission_timeout`。
- 没有可用 key 且不存在可恢复 key 时返回 typed 503 `pool_unavailable`。

### 4.5 错误和重试

- Gateway 自己产生的错误使用统一 JSON：

```json
{"error": {"type": "<type>", "code": "<code>", "message": "<message>"}}
```

- 本地 token 错误：`401 invalid_local_token`。
- body/header/协议错误：`400 invalid_request`。
- 排队/key/rate wait 超时：`503 admission_timeout`。
- 无可用 key：`503 pool_unavailable`。
- upstream network/timeout：`502 upstream_transport_error` 或 `504 upstream_timeout`。
- drain 中：`503 gateway_draining`。
- 上游 HTTP 响应不转换、不重试。

### 4.6 状态、日志和恢复

- key 状态保存到 provider-specific state JSON，权限 `0600`，重启后按 opaque key id 和 generation
  恢复 cooling/quota 状态。
- audit JSONL 只记录 correlation/profile hash、key opaque id、state、status、admission wait、
  upstream elapsed、scheduler reason 和 usage token 数。
- 不记录 key、完整 prompt、完整 response 或 local token。
- metrics 至少包含 request/upstream 数、status、error、rotation、admission wait、upstream elapsed、
  key pool、global concurrency、per-key cap 和 rate window。

### 4.7 身份与 fingerprint

- 不改变 `method_fingerprint`。
- `runtime_deployment_id` 纳入 Gateway listener、route、进程拓扑、config schema 和 cache schema。
- `llm_policy_revision` / `embedding_policy_revision` 纳入 provider policy；新增
  `max_inflight_per_key` 和 LLM RPM。
- 运行中 key、inflight、queue、probe 时间和冷却截止时间只属于 state/metrics。
- `gateway/` 不进入 method source allowlist。

### 4.8 迁移和删除

- 新 launcher 直接启动 `gateway.llm_gateway` 和 `gateway.embedding_gateway`。
- 同一变更删除：
  - `template/runtime_tools/unified_chat_proxy.py`
  - `template/runtime_tools/cloud_bge_proxy.py`
  - `template/runtime_tools/proxy_runtime.py`
  - `template/runtime_tools/make_proxy_config.py`
  - `tests/test_proxy_runtime.py`
  - `tests/test_unified_chat_proxy.py`
- 不保留 import shim、兼容配置、双读或旧代理入口。
- `start_nightly.sh` 把 `template/gateway/` 复制到 deployment 根目录 `gateway/`。
- 已 sealed 的旧 deployment 不修改；新 run 使用新 topology。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/gateway/AGENTS.md` | Gateway 边界、禁项和测试入口 |
| 新增 | `template/gateway/__init__.py` | 包入口 |
| 新增 | `template/gateway/shared.py` | HTTP headers、typed errors、atomic JSON、safe response helpers |
| 新增 | `template/gateway/config.py` | provider config schema、watcher、init CLI、manifest |
| 新增 | `template/gateway/runtime.py` | key pool、lease、admission、rolling rate、state、drain、metrics |
| 新增 | `template/gateway/llm_gateway.py` | LLM listener、quota probe、LLM transition |
| 新增 | `template/gateway/embedding_gateway.py` | embedding listener、RPM/TPM estimation、embedding transition |
| 新增 | `template/evaluation/scripts/evalctl.py` | `gateway status/config/scale/drain` 薄 CLI |
| 修改 | `template/evaluation/model_access/llm_call.py` | 发送 remaining-timeout header |
| 修改 | `template/evaluation/model_access/embedding_call.py` | 发送 remaining-timeout header |
| 修改 | `template/evaluation/contracts/specs.py` | ProviderPolicy 纳入 per-key inflight cap |
| 修改 | `template/evaluation/control/identity.py` | runtime policy 读取 LLM per-key cap/RPM；distribution 纳入 gateway |
| 修改 | `template/evaluation/configs/deployment_contract.json` | 双 Gateway 进程和独立 config schema |
| 修改 | `template/runtime_tools/launch.sh` | 启动新双进程、生成独立配置、更新 PID/health/日志 |
| 修改 | `template/runtime_tools/finalize.sh` | 读取新 metrics/停止新 PID |
| 修改 | `template/runtime_tools/reasoning_mode_probe.py` | 增加 timeout header 和 correlation id |
| 修改 | `template/runtime_tools/package_completed_run.py` | 纳入新 metrics 文件名 |
| 修改 | `start_nightly.sh` | staging 复制 gateway 并校验 |
| 修改 | `setup.sh`、`config.env.example` | 新 LLM RPM/per-key cap/cooldown 默认值 |
| 修改 | `doctor.sh`、`metrics.sh` | 新进程健康/metrics 入口 |
| 修改 | `README.md`、`template/AGENTS.md`、`template/runtime_tools/AGENTS.md` | 新启动、配置、热更新和排障说明 |
| 删除 | `template/runtime_tools/unified_chat_proxy.py` | 被 `gateway.llm_gateway` 替代 |
| 删除 | `template/runtime_tools/cloud_bge_proxy.py` | 被 `gateway.embedding_gateway` 替代 |
| 删除 | `template/runtime_tools/proxy_runtime.py` | 被 `gateway.runtime/config` 替代 |
| 删除 | `template/runtime_tools/make_proxy_config.py` | 被 `gateway.config init` 替代 |
| 删除 | `template/runtime_tools/token_bucket_chat_proxy.py` | 旧 chat 代理，不允许保留第二条生产路径 |
| 新增 | `tests/unit/gateway/test_runtime.py` | key pool、least-inflight、rate、drain |
| 新增 | `tests/unit/gateway/test_config.py` | provider schema、独立 reload、初始化 |
| 新增 | `tests/integration/gateway/test_llm_gateway.py` | 单 upstream、透明 payload、LLM transition、headers |
| 新增 | `tests/integration/gateway/test_embedding_gateway.py` | 单 upstream、RPM/TPM、embedding transition |
| 新增 | `tests/integration/gateway/test_evalctl_gateway.py` | status/config/scale/drain |

## 6. 实施步骤

1. 先写 config/runtime 的失败测试：独立 schema、key cap、rate window、least-inflight、drain 和 quota due。
2. 实现 `shared.py`、`config.py`、`runtime.py`，跑 unit 测试。
3. 实现 LLM/embedding listener 和 mock upstream 集成测试，确认 payload 字节、错误 body 和单次
   upstream。
4. 实现 `evalctl gateway status/config/scale/drain` 和集成测试。
5. 修改 model_access timeout header，确保一个 business attempt 仍是一个 local request。
6. 更新 launcher、finalize、doctor、metrics、setup、身份 contract 和文档。
7. 删除旧代理、旧配置和旧测试；全仓搜索确认无旧入口引用。
8. 运行 Gateway 定向测试、model_access/identity 回归、全量 unittest、shell syntax 和 Markdown 检查。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| least-inflight、per-key cap、冷却恢复和 drain 正确 | unit | `uv_test python -m unittest discover -s tests/unit/gateway -p 'test_runtime.py' -v` | 调度是纯进程内状态，可精确控制并发和时钟 |
| 两份配置独立 reload，非法 revision 不覆盖有效配置 | unit | 同上 `test_config.py` | watcher 是独立文件状态机 |
| 一个本地请求最多一个 upstream，payload 不改写 | integration | `uv_test python -m unittest discover -s tests/integration/gateway -p 'test_llm_gateway.py' -v` | fake upstream 可直接记录请求数和原始 body |
| 429/quota/auth 状态转换和响应透传 | integration | 同上 LLM/embedding tests | 需要真实 HTTP handler、state 和 fake upstream 联合验证 |
| embedding RPM/TPM 与 LLM key pool 隔离 | integration | `test_embedding_gateway.py` | 两个进程状态不能相互影响 |
| config/status/drain 行为和 revision wait | integration | `test_evalctl_gateway.py` | CLI 与 HTTP 协议边界 |
| business attempt 发送 remaining timeout | unit | `uv_test python -m unittest discover -s tests/unit/evaluation/model_access -v` | transport 可断言 headers 且不访问网络 |
| 运维参数不改变 method fingerprint | integration | `uv_test python -m unittest discover -s tests/integration/evaluation/contracts -v` | 身份构建器验证 canonical 排除规则 |

Phase 收尾验证：

```bash
uv_test python -m unittest discover -s tests/unit/gateway -v
uv_test python -m unittest discover -s tests/integration/gateway -v
uv_test python -m unittest discover -s tests/unit/evaluation/model_access -v
uv_test python -m unittest discover -s tests/integration/evaluation -v
uv_test python -m unittest discover -s tests -v
bash -n mem2-lme doctor.sh host_storage.sh infra.sh metrics.sh report.sh schedule.sh setup.sh start_nightly.sh status.sh stop.sh template/runtime_tools/*.sh
```

## 8. 验收与回滚

- 行为验收：两个 Gateway 独立启动、健康检查通过；LLM 与 embedding 各自只有一个 listener 和一个
  provider state。
- 协议验收：一个 business attempt 对应一个 local request，一个 local request 对应零或一个 upstream；
  当前 Phase 无 cache，业务请求全部为一个 upstream。
- 生命周期验收：429/quota/auth 状态转换、冷却恢复、quota probe、key 增删 drain 和全局 limit 热更新
  均可观测。
- 身份验收：方法输入不变；deployment/policy 因 topology、schema 和 per-key cap 变化生成新身份。
- 性能验收：LLM 默认 global 20、per-key 10、per-key RPM 60；embedding global 128、per-key
  RPM 2000、TPM 500000。Phase 3 只验收准入正确，不承诺吞吐提升比例。
- 回滚：drain 新 Gateway 后继续使用上一 sealed deployment 的旧双代理；不在同一 deployment 内
  双启两套代理。旧 run 不迁移。

## 9. 风险与未决事项

- 风险：provider quota probe 必须是真实上游请求，会产生一个不计入业务的运营调用。缓解：payload
  独立于业务请求、不记录正文、按 key 串行探测并计入 probe metrics。
- 风险：timeout header 默认缺失时可能高估等待上限。缓解：business adapter 固定发送；直接 probe
  CLIs 使用 listener 默认值。
- 风险：本地 rolling RPM/TPM 是保守近似，不保证与 provider 窗口边界完全一致。缓解：provider
  429 仍会冷却 key 并由业务下一 attempt 处理。
- 未决事项：无。

## 10. 实施结果

完成编码后填写：

- 状态：implemented
- 实际偏离：
  - 实际 manifest 固定为 `runtime/gateway-manifest.json`，相关 canonical 文档已同步。
  - Phase 3 保持 response cache 禁用，所有业务和本地响应均标记 `X-Mem2-Cache-Status: bypass`。
  - embedding 增加 `BGE_RATE_LIMIT_COOLDOWN_SECONDS`，并纳入 embedding provider policy revision；它不改变 method 或 deployment identity。
  - 旧 `token_bucket_chat_proxy.py` 与两份旧代理测试一并删除，不留第二生产路径或兼容 shim。
  - `evalctl gateway status/config/scale/drain` 均要求显式 manifest；scale 通过严格递增 revision 热更新全局并发。
  - 默认 upstream HTTP client 不设连接池上限，listener backlog 为 256，避免 128 embedding 准入被传输层默认 100 连接或 5 位 backlog 隐性压低。
- 测试结果：
  - Gateway unit：12 个通过。
  - Gateway integration：14 个通过。
  - model access unit：20 个通过。
  - evaluation integration：14 个通过。
  - 全量 `uv_test python -m unittest discover -s tests -v`：107 个通过，9 个 Linux-only launcher 测试按预期跳过。
  - Gateway 与 `evalctl` Python 编译检查、全部 shell `bash -n`、Markdown 尾随空白检查和 `git diff --check` 通过。
  - 身份回归证明 embedding cooldown 只改变 embedding policy revision，不改变 method fingerprint 或 deployment contract。
  - 生产路径与运维脚本搜索确认不再引用已删除的旧代理、旧配置生成器和旧测试。
- 遗留项：
  - 尚未在 Linux 远端部署或启动新 Gateway，也未触碰当前 run；Linux-only nightly launcher 测试留到发布前环境验证。
