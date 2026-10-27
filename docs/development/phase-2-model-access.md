# Phase 2: 业务 Model Access Adapter

状态：implemented

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.2、3.3、4.1、4.4、4.6 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 6 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 4、5、7 节。
- 前置 Phase：Phase 0 的 canonical contracts、Phase 1 的四层身份和 sealed startup 已完成。

## 2. 目标与不变量

- 目标：把 LLM/embedding 的最终 payload、logical attempt、deadline、backoff、错误分类、协议校验和业务审计统一到
  `evaluation/model_access`。
- 必须保持的不变量：
  - 一个 business attempt 只调用一次本地 Gateway。
  - 官方 SDK 和 construction operator 不产生隐藏网络重试。
  - stage 由显式调用点提供，不从 prompt 文本推断。
  - `dedup`、`merge`、`answer`、`judge` 和 `embedding` 使用独立 profile。
  - 429 rate/quota 和 auth failure 立即进入下一 business attempt。
  - transient/network 使用 full-jitter backoff；empty output 最多 2 attempts。
  - parse failure 和非法 embedding protocol 不重发同一输入。
  - 内容安全 400 只发一次，sample 不再进入剩余 sample attempts 或 recovery。
  - audit 只保存 hash、长度、usage 和关联字段，不保存 prompt、响应正文或 key。

- 非目标：不实现双进程 Gateway、response cache、RunStore Stage DAG、Campaign Controller 或 hot reload。

## 3. 当前事实

- `run_e2e_eval.py -> LLMJudge -> openai_chat -> OpenAI SDK` 直接调用本地 chat Gateway；SDK 自带隐式 retry，
  answer/judge 的审计逻辑只在 `llm_judge.py`。
- 官方 `ExtractorImpl._call_llm_with_retry()` 默认循环 3 次；abstractor、associator、classifier 和 layer
  annotator 也各自重试。
- 官方 `OpenAILLM` 和 `OpenAIEmbedder` 默认 `max_retries` 来自 SUT 配置，当前为 0。
- `OrchestratingEvolver` 共用同一个 LLM 处理 dedup 和 merge，无法在代理层可靠区分两个 stage。
- 当前 `api_audit.jsonl` 由 answer/judge 客户端写入；validation 假定恰好 6 行成功记录，不能表达失败 attempt。
- sample 内容安全失败当前会走普通失败和 recovery，没有终止传播。

## 4. 设计与契约

### 4.1 接口和数据

新增纯 Python call core：

```text
ModelCallContext
CallPolicy
FailureClass
LLMRequest / LLMResult
EmbeddingRequest / EmbeddingResult
LLMCall / EmbeddingCall
LLMAdapter / EmbeddingAdapter
```

`ModelCallContext` 包含 run、sample attempt、sample、query、stage 执行 id、session、候选 sessions、seed key、
answer-session 标志和 correlation id。adapter 给每次 logical call 分配 correlation id。

stage 固定为：

```text
extract
dedup.single
dedup.batch
merge
answer
judge
embedding
```

`LLMRequest.canonical_payload()` 只包含最终模型输入：model、messages、reasoning effort、temperature、
effective max tokens 和额外参数。HTTP Authorization、超时、backoff 和本地 endpoint 不进入 payload hash。

### 4.2 身份与 fingerprint

- method fingerprint 新纳入 `model_access/llm_request.py`、`llm_adapter.py`、`llm_stage.py`、
  `embedding_request.py`、`embedding_adapter.py`、`evolver_adapter.py`、`sut_integration.py` 和更新后的配置。
- `common_call.py`、`llm_call.py`、`embedding_call.py` 只拥有 retry/timeout/audit，不进入 method fingerprint。
- 配置中新增的 attempt 数、deadline、per-attempt timeout 属于 runtime policy，不改变 method identity。

### 4.3 配置和热更新

LongMemEval profile 使用具名 LLM：

```text
default / extract / abstract / associate / classify / dedup / merge
```

所有 construction operator 的 `*_max_attempts` 固定为 1；网络重试由 model_access 负责。embedder target 改为
evaluation-only adapter。attempt 参数来自 globals：

```text
construction_llm_max_attempts=4
construction_llm_deadline_seconds=1800
construction_llm_attempt_timeout_seconds=600
qa_llm_max_attempts=6
qa_llm_deadline_seconds=1800
qa_llm_attempt_timeout_seconds=600
empty_output_max_attempts=2
embedding_max_attempts=4
embedding_deadline_seconds=900
embedding_attempt_timeout_seconds=300
```

配置缺失、stage 未知或参数非法时启动失败。adapter 本身不热更新；本 Phase 不提供热改入口。

### 4.4 错误、重试和超时

| failure class | 条件 | 行为 |
| --- | --- | --- |
| `rate_limited` | 429 且无 quota marker | 立即下一 attempt |
| `quota_exceeded` | 429 且 body 命中 `budget_exceeded` / `budget has been exceeded` | 立即下一 attempt |
| `auth_failed` | 401/403 | 立即下一 attempt |
| `transient_upstream` | 408/425/5xx/network | full-jitter backoff |
| `empty_output` | 2xx 无 content/tool_calls | 最多 2 attempts |
| `content_policy_rejected` | 400 + `DashscopeException` + 固定内容安全 marker，或 `finish_reason=content_filter` | 不重试，sample blocked |
| `invalid_request` | 其他 4xx | 不重试 |
| `length_truncated` | `finish_reason=length` | 不重试 |
| `protocol_invalid` | embedding cardinality/dimension/nonfinite | 不重试 |
| `parse_failure` | 2xx 响应不符合 stage 协议 | 不重发原请求，只记录审计 |

非 2xx 响应即使 body 不是 JSON，也先按 HTTP 状态和原始 body 分类。5xx 仍进入 transient backoff；只有 2xx 的非 JSON 才归为协议错误。

### 4.5 状态、事务和恢复

- `api_audit.jsonl` 保留所有 business attempts、成功响应和 parse failure。
- `content_policy_incidents.jsonl` 记录 sample、候选 session、stage、input hash 和 marker hash。
- `run_shard.sh` 识别内容安全专用退出码，写 `BLOCKED_CONTENT_POLICY` 并停止该 sample 的本地 attempts。
- `summarize.py` 把 blocked samples 单独列出；`finalize.sh` 不把 blocked samples 放入 recovery。
- 本 Phase 不建立新的 RunStore 状态投影。

### 4.6 迁移和删除

- 删除 `metrics/llm_judge.py` 的 `openai_chat`、OpenAI SDK 依赖和旧审计实现。
- `metrics/__init__.py`、`run_e2e_eval.py` 改用 model_access adapter。
- 删除 answer/judge 独立 audit 代码，统一由 adapter 写 attempt audit。
- 不保留旧 LLM/embedder target fallback。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/model_access/AGENTS.md` | 模块边界、stage 和 secret 规则 |
| 新增 | `template/evaluation/model_access/common_call.py` | 错误类、context、deadline、backoff、audit/incident |
| 新增 | `template/evaluation/model_access/llm_stage.py` | stage 枚举、策略和协议校验 |
| 新增 | `template/evaluation/model_access/llm_request.py` | canonical LLM payload |
| 新增 | `template/evaluation/model_access/llm_call.py` | 单次 HTTP transport 和 business retry |
| 新增 | `template/evaluation/model_access/llm_adapter.py` | SUT/QA 共用的 LLM facade |
| 新增 | `template/evaluation/model_access/embedding_request.py` | canonical embedding payload |
| 新增 | `template/evaluation/model_access/embedding_call.py` | embedding attempt 和协议校验 |
| 新增 | `template/evaluation/model_access/embedding_adapter.py` | SUT Embedder facade |
| 新增 | `template/evaluation/model_access/evolver_adapter.py` | 分离 dedup/merge stage |
| 新增 | `template/evaluation/model_access/sut_integration.py` | 注册 evaluation-only targets |
| 修改 | `template/evaluation/configs/longmemeval_0804.yml` | 具名 stage LLM、adapter target、单次 operator retry |
| 修改 | `template/evaluation/configs/method_sources.txt` | 纳入影响 payload 的 model-access source |
| 修改 | `template/evaluation/core/harness.py` | 安装 targets 并绑定 sample/session context |
| 修改 | `template/evaluation/metrics/llm_judge.py` | 使用带 context 的 chat adapter |
| 修改 | `template/evaluation/metrics/__init__.py` | 删除 `openai_chat` 导出 |
| 修改 | `template/evaluation/scripts/run_e2e_eval.py` | answer/judge 使用 adapter，内容安全退出码 |
| 修改 | `template/evaluation/benchmark/longmemeval_adapter.py` | 透传 answer session ids |
| 修改 | `template/runtime_tools/run_shard.sh` | incident path 和 blocked 终止 |
| 修改 | `template/runtime_tools/summarize.py` | blocked sample 汇总 |
| 修改 | `template/runtime_tools/finalize.sh` | blocked 不进入 recovery |
| 修改 | `template/runtime_tools/validate_sample.py` | 校验 6 个成功 logical calls，允许失败 attempts |
| 修改 | `template/runtime_tools/finalize_attempt.py` | attempt/success 分类统计 |
| 新增 | `tests/unit/evaluation/model_access/test_stage_mapping.py` | stage、policy 和协议 |
| 新增 | `tests/unit/evaluation/model_access/test_llm_call.py` | LLM 错误矩阵与次数 |
| 新增 | `tests/unit/evaluation/model_access/test_embedding_call.py` | BGE 错误与向量校验 |
| 新增 | `tests/integration/evaluation/model_access/test_hidden_retry_disabled.py` | adapter 一次 attempt 对应一次 HTTP |
| 新增 | `tests/integration/evaluation/model_access/test_evolver_stage_routing.py` | batch dedup 失败后的单条 fallback 路由 |

## 6. 实施步骤

1. 先写 stage、request、retry matrix 和 embedding protocol 的失败测试。
2. 实现 call core、LLM/embedding adapter 和 evaluation-only targets。
3. 改 LongMemEval config，明确 stage 列表并关闭 SDK/operator 内部 retry。
4. 改 answer/judge 和 SUT 装配。
5. 接入 context、audit、parse failure 和内容安全 blocked。
6. 改 summary/validation/recovery，不把 blocked sample 当普通失败重跑。
7. 跑直接测试、既有 unit/integration 和全量 unittest。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 429 立即换 attempt，5xx 才 backoff | unit | `python3 -m unittest tests.unit.evaluation.model_access.test_llm_call -v` | fake transport 可精确计数和观察 sleep |
| quota marker 与普通 429 分流 | unit | 同上 | 分类是纯响应判断 |
| content policy/empty/invalid 不产生额外请求 | unit | 同上 | 可直接断言 transport 调用次数 |
| BGE 非法向量不重发 | unit | `python3 -m unittest tests.unit.evaluation.model_access.test_embedding_call -v` | 响应协议错误不需要真实网络 |
| stage 不能从 prompt 推断且未知 stage fail closed | unit | `python3 -m unittest tests.unit.evaluation.model_access.test_stage_mapping -v` | stage 与策略是显式纯数据 |
| hidden retry 为 0，一个 business attempt 一个本地请求 | integration | `python3 -m unittest tests.integration.evaluation.model_access.test_hidden_retry_disabled -v` | fake HTTP server 验证真实 adapter 边界 |
| batch dedup 失败后只使用 `dedup.single` | integration | `python3 -m unittest tests.integration.evaluation.model_access.test_evolver_stage_routing -v` | 真实 SUT fallback 路径与显式 stage 路由必须同时验证 |
| 非 JSON 5xx 仍按 transient 重试 | unit | LLM 和 embedding call 测试中的 `non_json_*_is_retried` | 响应协议错误不能覆盖 HTTP 错误语义 |

Phase 收尾验证：

```bash
python3 -m unittest discover -s tests/unit/evaluation -v
python3 -m unittest discover -s tests/integration/evaluation -v
python3 -m unittest discover -s tests -v
for f in doctor.sh start_nightly.sh template/runtime_tools/*.sh; do bash -n "$f" || exit 1; done
```

## 8. 验收与回滚

- 行为验收：answer/judge 仍可完成；construction、dedup、merge、embedding 均通过显式 stage 审计。
- 数据/状态验收：api audit 能区分所有 attempts 和 6 个成功 logical calls；parse failure 有独立记录。
- 性能验收：不适用；但 429 不 sleep，transient 才 backoff。
- 回滚：部署前一版 kit 并新建 attempt；旧 run 和 artifact 不迁移。

## 9. 风险与未决事项

- 风险：本地 Gateway 在 Phase 3 前仍会做 upstream retry，因此 business attempt 与 upstream request 尚未一一对应。
  缓解：本 Phase 先消除 SDK/operator 隐藏重试，Phase 3 删除 Gateway 内部 retry。
- 风险：官方 evolver 把 dedup 与 merge 共用单个 LLM。缓解：使用 evaluation-only evolver 子类注入两个显式 adapter。
- 未决事项：无。

## 10. 实施结果

Phase 2 已完成。

- LLM/embedding adapter、business retry、deadline、协议校验、业务审计和内容安全 blocked 传播已接入。
- LongMemEval 的 `extract`、`dedup.single`、`dedup.batch`、`merge`、`answer`、`judge`、`embedding` 均有显式 stage。
- dedup batch 失败后的逐条 fallback 固定走 `dedup.single`，不会复用 batch stage。
- BGE 配置不发送 `dimensions`，但 adapter 仍校验响应维度。
- 非 JSON 5xx 先按 HTTP transient 错误处理；2xx 非 JSON 才归为协议错误。

本地验证：

- `python -m unittest discover -s tests -v`：99 tests OK，9 个 Linux-only launcher tests skipped。
- `doctor.sh`、`start_nightly.sh` 和 `template/runtime_tools/*.sh` 全部通过 `bash -n`。
- `git diff --check` 通过。

固定 SUT 与真实 Gateway 验证：

- 使用官方 SUT `88ebf7b6a5f7cdd28fbb0dd03cff4e15cd7a2a0f` 源码树验证：`StorageProducer.resolve`、`_resolve_message_store`、`OrchestratingEvolver` 和 `EvaluationEvolver` 接口可用。
- 通过现有远端 BGE Gateway 实际调用 `send_dimensions=false`，得到 1 个 1024 维向量。
- 通过现有远端 QA Gateway 实际调用一次高推理 LLM；请求含 `reasoning_effort=high`、不含 `max_tokens`，一次 attempt 成功返回。
- 验证期间未启动、暂停或续跑任何测评 run；两次 Gateway 冒烟请求会作为无 sample 的历史代理请求留在现有 run 的 audit 中，不影响 sample 执行、结果或状态。
