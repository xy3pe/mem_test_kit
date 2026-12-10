# Phase 6: Retrieval Adapter Parity MVP

状态：implemented

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.2、3.3、4.1、4.9、5.1、5.11 和 12.1 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 11 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3、4、5、7 和 8 节。
- 前置 Phase：Phase 2 的 evaluation-only LLM/Embedding adapter、Phase 3 的 LLM/BGE Gateway、
  Phase 5 的 SUT adapter 和 formal sample pipeline 已完成。

## 2. 目标与不变量

目标：

- 先交付 Phase 6 的检索兼容 MVP，使新架构通过官方 `Embedder` 契约执行 query embedding，
  从而恢复旧评测系统已有的 `MemoryAPI.search -> SimpleQueryParser -> embed_query` 检索能力。
- MVP 的通过标准是 formal sample 的 `sample.retrieve` 至少具备旧系统相同的向量查询通道、
  批次请求语义、维度校验和业务错误处理。

必须保持的不变量：

- `EmbeddingAdapter` 是官方 `jiuwen_memory.common.embedder.base.Embedder` 的实现，不是只实现
  部分方法的鸭子类型对象。
- `embed_query(text)` 的行为与官方基类定义一致：`embed([text])[0]`。
- 写入内存时的批量 `embed(texts)` 和检索查询时的单条 `embed_query(text)` 使用同一个 model、
  dimension、Gateway、业务 retry policy 和 audit path。
- 一次 query embedding 只产生一次 business logical call；业务 attempt 的上限和错误矩阵不变。
- 不修改 JiuwenMemory 的 parser、retriever、ranking、filter、as-of、disclosure、top-k 或 trajectory。
- 不修改 prompt、LLM model、reasoning、cache key、数据集、评分协议或 Stage DAG。
- adapter 只为实际执行的 SUT 公共契约补齐接口，不增加私有 hook 或旧系统兼容 shim。

非目标：

- 本指南不实现 retrieval-first、retrieval-gated、hybrid-oracle、partial baseline repair 或 QA replay；
  这些仍属于 Phase 6 后续工作流，必须在独立开发指南完成后才能开工。
- 不改变 BGE Gateway 的 key 轮询、并发、RPM/TPM、错误分类或重试实现。
- 不新增缓存、配置字段、运行模式、报告 schema 或记忆库行为。
- 不通过捕获 `AttributeError`、动态生成方法或 fallback 到 `embed()` 来掩盖接口不完整。

## 3. 当前事实

当前调用链：

```text
SamplePipeline._retrieve
-> EvalHarness.run_query
-> SUTAdapter.search
-> JiuwenMemory MemoryAPI.search
-> PipelineRetriever
-> SimpleQueryParser.parse
-> Embedder.embed_query
-> EmbeddingAdapter.embed
-> EmbeddingCall
-> local Embedding Gateway
```

- 固定 SUT commit 的 `Embedder` 定义 abstract `embed()` 和 `dimension()`，并继承提供
  `embed_query(text) -> embed([text])[0]`。`Plugin` 还要求 `plugin_type()` 和 `health()`。
- 当前 `EmbeddingAdapter` 实现了 `plugin_type()`、`health()`、`dimension()` 和 `embed()`，
  但没有继承 `Embedder`，因此不含继承的 `embed_query()`。
- ingest 只调用 `embed()`，可以完成并产生 extraction response cache 写入；
  `sample.retrieve` 首次点击 `SimpleQueryParser` 时在 `embed_query()` 处失败。
- 已有测试只覆盖 `EmbeddingCall` 的请求、重试和向量协议，没有覆盖官方 parser 对 adapter 的
  完整 query 接口。
- 旧评测系统使用继承官方 `Embedder` 的实现，检索 parser 可直接调用 `embed_query()`。

与上游 `jiuwen_memory` 的边界：

- 使用公共 `Embedder`、`EmbedderProducer` 和 `SimpleQueryParser` 契约。
- 不访问 retriever、storage、embedder 私有字段。
- `EmbeddingAdapter` 继续由 `evaluation_embedding` producer 装配。

## 4. 设计与契约

### 4.1 接口和数据

`EmbeddingAdapter` 继承 `jiuwen_memory.common.embedder.base.Embedder`：

```python
class EmbeddingAdapter(Embedder):
    def plugin_type(self) -> PluginType:
        return PluginType.EMBEDDER

    def health(self) -> None:
        return None

    def dimension(self) -> int:
        return self._dimension

    def embed(self, texts: list[str]) -> list[list[float]]:
        ...
```

- 不重复实现 `embed_query()`；使用官方基类的稳定默认语义。
- `embed_query()` 经基类转成单元素 batch，继续使用现有 `max_batch_size`、
  `EmbeddingRequest`、`EmbeddingCall` 和审计逻辑。
- `SimpleQueryParser.parse()` 应得到非空 `vector`，并包含 `RecallChannel.VECTOR`。
- 查询文本只进入 embedding payload；adapter 不读取 prompt 或 stage。

### 4.2 身份与 fingerprint

- `embedding_adapter.py` 已由 `method_sources.txt` 纳入方法源码，因此本次代码 hash 变化会改变
  `method_fingerprint`。这是 sealed release 的正常行为，不为保持旧 fingerprint 增加例外。
- model、dimension、`send_dimensions` 和 `EmbeddingRequest` 语义不变。
- deployment id、Gateway 并发、key、timeout、audit 和 cache 状态不进入 method fingerprint。

### 4.3 配置和热更新

- 不新增配置字段。
- 继续使用 `embedder_model`、`embedder_dim`、`embedder_max_batch`、
  `embedder_send_dimensions` 和既有 embedding attempt policy。
- 本修改需要新 sealed deployment；不支持在已封存 release 内热替换 Python 文件。

### 4.4 错误、重试和超时

- query embedding 与批量 embedding 共用 `EmbeddingCall`：429 立即进入下一 attempt，
  transient 使用既有 backoff，401/403、非法维度和非有限向量保持既有语义。
- parser 不捕获 embedding 错误；失败沿 `sample.retrieve` Stage 记录并按现有业务错误处理。
- 适配器不新增 retry、timeout 或 fallback。

### 4.5 状态、事务和恢复

- 不修改 RunStore、Stage artifact、memory store manifest 或 cache。
- 修复后新的 failed attempt 仍按 Phase 5 规则保留 memory store。
- 已完成的 ingest Stage 只有在同一 run 且 fingerprint/deployment 匹配时才能 resume；不得把旧
  failed attempt 的 Stage 状态拼接到新侦察 run。

### 4.6 迁移和删除

- 直接把 `EmbeddingAdapter` 提升为官方 `Embedder` 实现，不保留 duck-typed 双路径。
- 删除“adapter 只实现部分接口”的隐含假设。
- 不修改旧 run；旧 run 继续使用其 sealed deployment。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 修改 | `template/evaluation/model_access/embedding_adapter.py` | 继承官方 `Embedder`，返回明确 `PluginType.EMBEDDER` |
| 修改 | `template/evaluation/model_access/AGENTS.md` | 固化 adapter 必须实现官方 SUT plugin contract |
| 新增 | `tests/integration/evaluation/model_access/test_embedding_adapter_retrieval.py` | 真实 `SimpleQueryParser` 调用 adapter 的 query 向量路径 |
| 修改 | `docs/architecture/longmemeval-implementation-plan.md` | 将 retrieval contract parity 列为 Phase 6 第一交付门禁 |
| 新增 | `docs/development/phase-6-retrieval-parity-mvp.md` | 本阶段执行、验证和结果记录 |

## 6. 实施步骤

1. 先增加失败集成测试：官方 `SimpleQueryParser` 注入 `EmbeddingAdapter`，断言 query 产生
   `RecallChannel.VECTOR`，且只发一次 embedding 请求。
2. 让 `EmbeddingAdapter` 继承官方 `Embedder`，删除局部接口假设。
3. 重跑集成测试，证明 `embed_query()` 可用且请求 payload 为单文本数组。
4. 更新 model-access AGENTS 和 Phase 6 实施计划。
5. 运行直接测试、全量 unittest、evaluation smoke、shell 语法和 Markdown 检查。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 官方 parser 可调用 query embedding | integration | `uv_test python -m unittest tests.integration.evaluation.model_access.test_embedding_adapter_retrieval -v` | 直接使用固定 SUT 的真实 parser 与 adapter，而非只测自定义 helper |
| `embed_query` 使用与 `embed` 相同请求/审计路径 | integration | 同上 | fake transport 可断言 payload、endpoint 和调用次数，不访问真实 provider |
| 现有 embedding retry/vector validation 不回归 | unit | `uv_test python -m unittest tests.unit.evaluation.model_access.test_embedding_call -v` | 保持原错误矩阵和协议校验 |
| formal retrieval 链路可装配 | regression | `uv_test python -m unittest discover -s tests -v` | 捕获 producer、parser、pipeline 和 artifact 的跨模块回归 |
| 原评测 smoke 不回归 | e2e-lite | `uv_test python -m pytest template/evaluation/smoke_test` | 独立 fixture 覆盖 write 到 recall 的最低端到端行为 |

Phase 收尾验证：

```bash
SUT_COMMIT=$(sed -n 's/^FORMAL_BASE_COMMIT=//p' config.env 2>/dev/null)
SUT_COMMIT=${SUT_COMMIT:-$(sed -n 's/^FORMAL_BASE_COMMIT=//p' config.env.example)}
uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' \
  --with 'httpx==0.28.1' \
  --with 'pytest>=8,<9' \
  --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@${SUT_COMMIT}" \
  python -m unittest discover -s tests -v
uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' \
  --with 'httpx==0.28.1' \
  --with 'pytest>=8,<9' \
  --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@${SUT_COMMIT}" \
  python -m pytest template/evaluation/smoke_test
for f in mem2-lme doctor.sh host_storage.sh infra.sh metrics.sh report.sh \
  schedule.sh setup.sh start_nightly.sh status.sh stop.sh \
  template/runtime_tools/*.sh; do bash -n "$f" || exit 1; done
```

## 8. 验收与回滚

行为验收：

- 官方 `SimpleQueryParser.parse()` 可对 `EmbeddingAdapter` 调用 `embed_query()`。
- 查询 embedding 返回预期维度和顺序，parser 输出包含向量通道。
- 一次 query embedding 只产生一次 `EmbeddingCall` business call。
- 原有写入 embedding、Gateway 调度、cache 和 retry 行为不变。

数据/状态验收：

- 不写新的 marker 或兼容配置。
- 新 release 的 method fingerprint 因 adapter hash 变化而更新，不沿用旧 fingerprint。
- 旧 run 与 retained memory store 不迁移、不自动删除。

性能验收：

- 不新增连接、重试或额外模型请求。

回滚：

- 停止新 release，切回上一个 sealed deployment，并从新 attempt 开始。
- 不回写或修补旧 attempt 的 Stage artifact。

## 9. 风险与未决事项

- 风险：固定 SUT 后续修改 `Embedder` 公共契约。缓解：继承基类且启动时由 Python ABC 和真实 parser
  集成测试立即暴露，不使用动态 fallback。
- 风险：单条 `embed_query` 与批量 `embed` 的请求 shape 不同。缓解：测试直接断言 payload 为
  `input: [query]`，并保留同一维度校验。
- 未决事项：无。

## 10. 实施结果

- 状态：implemented
- 实际偏离：无。`EmbeddingAdapter` 直接继承固定 SUT 的官方 `Embedder`，使用基类
  `embed_query()` 默认实现，没有增加本地 fallback。
- 测试结果：
  - `test_embedding_adapter_retrieval`：1 passed；官方 `SimpleQueryParser` 经
    `embed_query()` 发起一次 query embedding，并返回 `VECTOR` 通道。
  - model-access unit：21 passed。
  - SUT observer 与 sample pipeline resume：3 passed。
  - 全量 unittest：186 passed，8 个 macOS 上预期的 Linux-only 测试 skipped。
  - evaluation smoke：10 passed。
  - 运维 shell `bash -n`、`git diff --check` 和 Markdown 结构检查通过。
- 遗留项：retrieval-first、hybrid-oracle 和 QA replay 仍待后续 Phase 6 工作流；本次没有把这些
  能力标记为已完成。
