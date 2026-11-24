# Phase 33: Extraction Source-ID Normalization and Protocol Retry

状态：implemented（2026-11-18）

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.2 节（分层职责）、
  第 4.4 节（LLM 请求路径）、第 4.7 节（错误与重试）和第 5.1 节（method fingerprint）。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 6 节和
  `docs/development/phase-4-extraction-cache.md`。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3、4、7、8 节。
- 前置能力：Phase 2 的 `LLMAdapter`/`LLMCall` business attempt；Phase 4 的
  Gateway response cache；Phase 8 的 parse failure 审计；Phase 32 的 canonical extraction
  链路。

## 2. 目标与不变量

目标：让 extraction 请求在业务层把 `[ID: <uuid>]` 规范为稳定序号占位符，模型只回写短占位符；
收到响应后在同一业务请求内恢复为当前 run 的真实 UUID。该能力同时使相同 system prompt、用户
内容和模型参数在不同 run 之间形成稳定 cache key。

必须保持的不变量：

- 只在 `LLMStage.EXTRACT` 且配置开启时改写 user message 的 `[ID: <uuid>]` marker；system
  message、正文中的普通 UUID 和模型参数不改。
- 占位符按当前请求中首次出现的顺序分配，同一 UUID 复用同一占位符。
- 模型响应中的 `source_id`/`source_ids` 必须是当前映射中的占位符或原 UUID；未知 ID 是
  protocol failure，不能静默丢掉。
- 对 extraction 开启规范化时使用 `exact-chat-v1` cache profile，使 cache key 基于稳定占位符，
  不把随机 UUID 当作跨 run 输入。
- 其他 stage 的 cache profile、payload、timeout 和 retry 语义保持不变。
- Gateway 继续只做认证、准入、key 调度、单次转发和 cache lookup；不读取 prompt，不修改 payload。
- SUT 的 official extractor 和私有 observer hook 不修改；解析重试由 `model_access` business
  layer 负责。
- 真实响应返回给 SUT 前恢复为原 UUID；审计和 capture 只记录 hash/长度，不泄露完整 prompt。

非目标：

- 不修改 JiuwenMemory 源码、prompt 文本、模型名、reasoning 或 token 参数。
- 不实现 dedup cache、schema cache、answer/judge 协议变化或新的 RunStore 字段。
- 不启动、停止或发布任何 run；本 Phase 只交付代码和测试。
- 不将 placeholder 或 cache key 加入 method fingerprint；规范化开关属于影响输入的 method
  参数，代码/config hash 会进入既有 method identity。

## 3. 当前事实

当前调用链：

```text
EvalHarness.ingest
-> SUTAdapter.add
-> official ExtractorImpl
-> evaluation LLMAdapter(stage=extract)
-> LLMCall
-> local Gateway
-> upstream model
```

当前 `LLMAdapter` 直接把 SUT user message 中的长 UUID 发给模型，模型经常返回截断、伪造或
示例 UUID；official extractor 的 `source_id not in the batch` 会让整个 history 失败。当前
`LLMCall` 的 `protocol_issue()` 能识别非法 JSON，但 extraction response 的 source ID 不属于
当前 batch 时不会在业务层重试。

## 4. 设计与契约

### 4.1 接口

新增 `template/evaluation/model_access/source_id_normalization.py`：

```text
normalize_source_id_messages(messages) -> (messages, SourceIdNormalization)
SourceIdNormalization.restore(text) -> text
SourceIdNormalization.response_issue(text) -> str
```

只识别以下结构：

```text
[ID: 11111111-1111-4111-8111-111111111111]
```

输出占位符固定为：

```text
__MEM2_SOURCE_000001__
```

`LLMAdapter` 新增构造参数 `normalize_extract_source_ids: bool = False`。开启且 stage 为
`extract` 时：

1. 规范化 messages。
2. 将 `LLMCall` 的 cache profile 覆盖为 `exact-chat-v1`。
3. 传入 response validator，检查 `source_id`/`source_ids` 只能来自当前映射。
4. 校验成功后恢复真实 UUID 再交给 SUT。

`LLMCall` 新增可选的 `cache_profile`、`response_check` 和 `retry_protocol_issue` 参数。仅在
adapter 显式开启时，非法 JSON、JSON shape 错误和 source ID 错误使用现有 business
`CallPolicy.max_attempts`/backoff 重试；默认行为不变。

### 4.2 身份与 fingerprint

- `llm_normalize_extract_source_ids` 影响模型实际输入，方法身份由既有
  `template/evaluation/configs/longmemeval_0804.yml`、代码 hash 和运行配置共同覆盖。
- placeholder 映射是单请求运行时数据，不进入跨 run 方法论参数。
- cache profile 从 `extract-v1` 切换为 `exact-chat-v1` 仅影响 cache 命中路径，不改变模型、
  prompt、temperature、max-token 或 reasoning。

### 4.3 配置

在 `memory_api.globals` 增加：

```yaml
llm_normalize_extract_source_ids: "${EXTRACT_SOURCE_ID_NORMALIZATION:-true}"
```

`config.env.example` 增加：

```text
EXTRACT_SOURCE_ID_NORMALIZATION=true
```

该字段是 method/runtime 输入，启动时冻结；不允许热更新。非法 boolean fail closed。

### 4.4 错误与重试

- 模型返回非法 JSON：业务层按现有 `max_attempts` 和 backoff 重试。
- 模型返回未知 placeholder/UUID：业务层记录 `protocol_failure` 并重试。
- 重试耗尽：抛 `ModelCallError(FailureClass.PROTOCOL_INVALID)`，由现有 worker 将 history
  attempt 标记失败。
- Gateway 不增加重试，不改写 response；cache hit 仍由 Gateway 返回已保存的 placeholder
  响应，由 `LLMAdapter` 恢复当前 UUID。
- 任何 cache miss 只发一次 upstream；业务层的每次 protocol retry 都是新的合法 business attempt。

### 4.5 状态与恢复

- 不新增 RunStore 表或 marker。
- 失败 attempt 的 memory store 按现有 lifecycle 处理，不自动删除成功 attempt 的 store。
- 新 run 使用新 sealed deployment；已停止的旧 run 不热更新。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/model_access/source_id_normalization.py` | marker 识别、占位符映射、响应校验和恢复 |
| 修改 | `template/evaluation/model_access/llm_adapter.py` | 接入 normalization、exact-chat profile 和 response validator |
| 修改 | `template/evaluation/model_access/llm_call.py` | 可选 cache profile、协议校验和 protocol retry |
| 修改 | `template/evaluation/model_access/sut_integration.py` | 从 memory config 读取开关 |
| 修改 | `template/evaluation/configs/longmemeval_0804.yml` | 新字段及默认值 |
| 修改 | `config.env.example`、`README.md` | 运维配置说明 |
| 新增/修改 | `tests/unit/evaluation/model_access/test_source_id_normalization.py`、`test_llm_adapter.py`、`test_llm_call.py` | 最小充分回归 |

## 6. 实施步骤

1. 先写 normalization 单测：重复 UUID、system message 排除、响应恢复、未知 source ID。
2. 写 factory/transport 测试：请求中不出现原 UUID，响应返回原 UUID，cache profile 为
   `exact-chat-v1`。
3. 写 protocol retry 测试：第一次非法 JSON 或未知 source ID，第二次合法时必须重试；耗尽时
   抛 `PROTOCOL_INVALID`。
4. 接入 `LLMAdapter`、`LLMCall` 和 SUT config。
5. 运行定向测试，再运行 gateway 和 model_access 相关回归。

## 7. 最小充分测试

```bash
uv run --no-project --python 3.11 --with 'pyyaml==6.0.3' --with 'httpx==0.28.1' --with 'pytest>=8,<9' --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@${SUT_COMMIT}" python -m unittest \
  tests.unit.evaluation.model_access.test_source_id_normalization \
  tests.unit.evaluation.model_access.test_llm_adapter \
  tests.unit.evaluation.model_access.test_llm_call -v
```

Phase 收尾再运行：

```bash
uv run --no-project --python 3.11 --with 'pyyaml==6.0.3' --with 'httpx==0.28.1' --with 'pytest>=8,<9' --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@${SUT_COMMIT}" python -m unittest discover -s tests/unit/evaluation/model_access -v
uv run --no-project --python 3.11 --with 'pyyaml==6.0.3' --with 'httpx==0.28.1' --with 'pytest>=8,<9' --with "JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@${SUT_COMMIT}" python -m unittest discover -s tests/integration/gateway -v
```

## 8. 验收与回滚

- 行为验收：extraction 请求的 user message 只含占位符；模型响应返回后 SUT 看到真实当前 UUID；
  第二次相同规范化请求命中 cache。
- 状态验收：协议失败 attempt 有明确审计；耗尽后 history 失败，不产生伪造成功。
- 回滚：将 `EXTRACT_SOURCE_ID_NORMALIZATION=false` 并使用新 sealed deployment；不回写旧 cache
  或旧 run。

## 9. 风险与未决事项

- 风险：模型可能仍然生成非法 JSON；业务重试只能提高成功率，不能保证每个模型响应合法。
- 风险：切换 `extract-v1` 到 `exact-chat-v1` 会使旧 extraction cache 不可复用；这是新的
  method cache layout，需要新 run，不迁移旧 cache。
- 未决事项：无。

### 10.1 Recovery-only JSON response mode

真实正式 run 暴露出少量 adversarial/prompt-injection 文本会让 extraction 模型返回自然语言而非
JSON。受控重放验证 `response_format={"type":"json_object"}` 可使同一请求返回合法 JSON。

该能力通过 `EXTRACT_JSON_RESPONSE_MODE` 显式开启，默认 `false`；开启时只影响
`LLMStage.EXTRACT` 的请求 payload，不修改 system/user prompt、模型名、reasoning、token 限制或
Gateway。正式 run 中只应用于协议失败样本的 recovery，不重跑已完成样本；每次使用都必须记录
base method fingerprint、实际 recovery deployment hash、失败 sample 和 capture evidence。

## 10. 实施结果

- 状态：implemented
- 实际偏离：无。
- 测试结果：`test_source_id_normalization`、`test_llm_adapter`、`test_llm_call` 共 26 项通过；`tests/unit/evaluation/model_access` 共 62 项通过；`tests/unit/gateway` 共 63 项通过；`tests/integration/gateway` 共 41 项通过；新增 extraction cache 集成测试 1 项通过。
- 遗留项：需要在新的 sealed deployment 上跑真实 SUT smoke，确认真实 extractor 收到恢复后的 UUID 并能继续进入 dedup/index。
