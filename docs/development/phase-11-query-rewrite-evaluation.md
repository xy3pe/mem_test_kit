# Phase 11: Query Rewrite 特性测评接线

状态：implemented（2026-10-27）

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3 节职责边界、第 10 节身份决策。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` Phase 2、3、6、7 的既有能力。
- 工程结构：`docs/architecture/engineering-structure.md` 的 evaluation configs/model access/control 边界。
- 前置能力：Phase 9 retained memory store 只读复用；Phase 10 可选 reasoning provider。
- 上游 SUT：`openJiuwen/agent-memory` `mem2.0@e685df61`，其中 `63f11a57` 合并 context-aware query rewrite。

## 2. 目标与不变量

目标：在 LongMemEval formal 路径中通过环境开关启用最新 SUT 的 query rewrite，并把该开关、
prompt、模型和 stage 契约纳入方法身份，支持同一 sample60 baseline store 上的 rewrite off/on 对比。

必须保持：

- `QUERY_REWRITE_ENABLED` 只控制 `memory_api.query_parser.default.params.rewrite_enabled`。
- rewrite LLM 使用明确的 `query_rewrite` stage，不与 extract/dedup/answer/judge 混淆。
- `query_rewrite` 请求不占用 Gateway response cache profile；SUT 直接采用模型返回的普通文本。
- model、reasoning、prompt 和 query rewrite 开关进入 method fingerprint；SUT commit 进入 deployment identity。
- key、并发、worker、timeout、retry、cache reader 和端口不进入 method fingerprint。
- baseline 先完整运行并保留 60 个 sealed stores；treatment 只读复用同一 SUT commit 的 stores。
- 不提供旧配置默认或双读兼容层。

非目标：

- 不生成或注入 `query_context`；本测评比较 LongMemEval 当前 query 本身的 rewrite 效果。
- 不改变 answer/judge prompt、数据集、cutoff、embedding 或 extraction 方法参数。
- 不为 query rewrite 新建缓存协议，不修改 Gateway 转发逻辑。
- 不自动等待 baseline 完成后串行启动 treatment；两次启动分别执行。

## 3. 当前事实

调用链：

```text
start_nightly.sh
-> launch.sh
-> run_e2e_eval.py / SamplePipeline
-> EvalHarness.run_query
-> SUTAdapter.search
-> MemoryAPI.search
-> SimpleQueryParser
-> evaluation_llm(query_rewrite)
-> LLM Gateway
```

`longmemeval_0804.yml` 将 query parser LLM 显式指向 `query_rewrite` stage，并由
`QUERY_REWRITE_ENABLED` 控制 SUT 的 `rewrite_enabled`。方法 manifest 包含 SUT
`simple_query_parser.py` 的 source hash、rewrite 开关、模型、reasoning 和 stage profile。

状态真源：baseline/treatment 分别使用独立 RunStore、artifact 和 report；跨 run 的 store 复用
由 Phase 9 的 sealed manifest 与 active reference 管理。

## 4. 设计与契约

### 4.1 接口和数据

新增 `LLMStage.QUERY_REWRITE = "query_rewrite"`。其请求 policy 使用：

```text
query_rewrite_llm_max_attempts=1
query_rewrite_llm_deadline_seconds=60
query_rewrite_llm_attempt_timeout_seconds=30
query_rewrite_llm_backoff_seconds=[0]
```

SUT parser 按 strict JSON 契约解析模型返回的 `rewritten` 字段；无效 JSON、空输出或超长输出会回退到 sanitized raw query，并记录 fallback 原因。业务 attempt
协议检查拒绝；调用异常或超时由 retrieve Stage 按现有失败/恢复规则处理。
业务 audit 记录 `stage=query_rewrite`、sample/query/correlation、输入和输出 hash。

### 4.2 身份与 fingerprint

`QUERY_REWRITE_ENABLED` 必填且只接受 `true|false`，进入
`ProtocolSpec.parameters.query_rewrite_enabled`。方法 manifest 同时包含：

- `query_rewrite` ChatModelSpec，使用 `CHAT_MODEL`、extract reasoning 和 temperature 0；
- `jiuwen-query-rewrite` PromptSpec，digest 来自 SUT `simple_query_parser.py`；
- `stage_request_profiles.query_rewrite=query-rewrite-v1`。

端口、并发、retry/timeout、cache reader、source run/store 不进入 method fingerprint。

### 4.3 配置和热更新

`config.env` 新增 `QUERY_REWRITE_ENABLED=false`；该字段影响方法语义，不可热更新。切换该字段
必须创建新 run。`longmemeval_0804.yml` 固定 query parser LLM 引用和开关模板。

### 4.4 错误、重试和超时

业务层独占一次 query rewrite 调用，最多一次 Gateway request；Gateway 最多一次 upstream request。
超时和上游错误由业务层结束该 attempt，随后 retrieve Stage 失败；Gateway 内不重试。

### 4.5 状态、事务和恢复

query rewrite 是 retrieve Stage 内行为，不新增独立 artifact 或 checkpoint。completed retrieve
Stage 恢复时不重新调用 LLM；failed retrieve 按现有 Stage 规则重试。baseline/treatment 的 RunStore
和 artifact 隔离。

### 4.6 迁移和删除

不保留 `echo` query parser 的无条件配置；配置始终使用显式 rewrite LLM 实例，`rewrite_enabled`
决定是否调用。不新增 feature flag 或旧字段兼容读取。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/development/phase-11-query-rewrite-evaluation.md` | 本阶段契约和验收 |
| 修改 | `template/evaluation/model_access/llm_stage.py` | query rewrite stage、policy、无 cache profile |
| 修改 | `template/evaluation/configs/longmemeval_0804.yml` | query parser rewrite 开关和 LLM 接线 |
| 修改 | `template/evaluation/control/identity.py` | 开关、模型、prompt 和 stage profile 进入 fingerprint |
| 修改 | `config.env.example` | 脱敏配置字段和默认值 |
| 修改 | `README.md` | sample60 baseline/treatment 操作说明 |
| 修改 | `tests/unit/evaluation/model_access/test_stage_mapping.py` | stage policy、无 cache、失败边界 |
| 修改 | `tests/unit/evaluation/control/test_identity.py` | 开关改变 fingerprint、模型/stage 进入 manifest |

## 6. 实施步骤

1. 增加 stage policy 单元测试并确认当前实现失败。
2. 实现 `LLMStage.QUERY_REWRITE` 和 policy 解析。
3. 更新 evaluation YAML、配置模板和方法 manifest。
4. 增加 fingerprint 与配置接线测试。
5. 跑直接测试、全量回归、compileall 和 shell 语法。
6. 提交单一 commit，推送后远端 fast-forward、更新 query rewrite 配置并启动 baseline。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| stage/policy 错误 | unit | `tests/unit/evaluation/model_access/test_stage_mapping.py` | 纯映射，无需网络 |
| query rewrite 不缓存 | unit | 同上 | header profile 是纯函数 |
| rewrite off/on 指纹不同 | unit | `tests/unit/evaluation/control/test_identity.py` | canonical manifest 是身份真源 |
| 配置可装载且模型正确 | integration | `tests/test_latest_package_layout.py` 或 config 相关测试 | 跨 YAML、环境和控制面装配 |
| 全局回归 | full | `uv ... python -m unittest discover -s tests -v` | 证明未破坏 gateway/cache/resume |

## 8. 验收与回滚

- 行为验收：baseline audit 无 `stage=query_rewrite` 调用；treatment 有该 stage 的请求，并完成检索。
- 身份验收：除 `QUERY_REWRITE_ENABLED` 外配置相同，method fingerprint 不同。
- 数据验收：treatment 不新增 ingest store，只登记 baseline store 的 `readonly-reuse` reference。
- 性能验收：从业务 audit 记录 rewrite 调用数、成功/失败和 retrieve 延迟，不设本阶段阈值。
- 回滚：停止新 run，恢复上一 sealed release；不迁移 RunStore 或 store manifest。

## 9. 风险与未决事项

- 风险：最新 SUT 与 Phase 6 adapter 私有边界不兼容。缓解：sample0 preflight 必须通过后才进入分片。
- 风险：`gpt-4o-mini` 不支持 reasoning 参数。缓解：Phase 10 的空值路径已在真实 provider 验证。
- 未决事项：无。

## 10. 实施结果

- 最新 SUT 将装配入口从私有 `memory_api_impl.build_kernel` 迁移到公开 `jiuwen_memory.api.assemble`；
  evaluation adapter 同步使用公开入口，并跟进 `StoreManagerProducer` 与新 evolver 构造契约。
- `query_rewrite` 使用 SUT strict JSON 协议、单次业务 attempt、独立 stage profile，且不进入 response cache。
- `QUERY_REWRITE_ENABLED` 的 YAML 环境变量值是字符串，控制面在构造 SUT `Config` 前严格规范化为 bool。
- 针对性测试 35 项通过；全量 unittest `248 passed, 9 skipped`；compileall、shell syntax 和
  `git diff --check` 通过。
- 尚未执行远端 sample0 preflight 和 baseline；由部署阶段完成。
