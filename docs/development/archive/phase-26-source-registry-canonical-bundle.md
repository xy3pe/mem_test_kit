# Phase 26: Source Registry 与 Canonical Benchmark Bundle

状态：implemented（2026-11-12）

## 1. 权威上下文

- 路线图：`docs/development/new-evaluation-system-implementation-roadmap.md` Phase 26。
- 架构：`docs/research/multi-dataset-memory-evaluation-architecture.md` 第 3、4、5 节。
- 工程边界：`docs/architecture/engineering-structure.md` 第 4、5、8 节。
- 前置：Phase 25 canonical contracts、mapping 和 query-first selection。

## 2. 目标与不变量

目标：

- 定义显式 `DatasetSource` 协议、`Capability`、`BenchmarkBundle` 和 `SourceRegistry`。
- 为 LongMemEval 建立 canonical Source Adapter，复用现有 parser。
- 保持现有 LongMemEval 正式 query/evidence/scope 语义不漂移。

不在本 Phase：

- 不实现 LoCoMo、PersonaMem、BEAM。
- 不修改 answer/judge prompt。
- 不切换现有 launcher 或 scheduler。

## 3. 接口与语义

新增 `evaluation.benchmark.source`：

```text
BenchmarkSourceError
Capability
BenchmarkBundle
DatasetSource
SourceRegistry
SOURCE_REGISTRY
```

`Capability`：

```text
domain
families
required_inputs
protocols
context_profiles
```

`context_profiles` 是 `profile_id -> ContextProfile`。`SourceSelectionRequest` 必须包含
`context_profile_id`，source 只允许 materialize capability 中声明的 profile；未知或大小写不一致的
profile 直接失败，不回退默认。

请求字段固定为：

```text
context_profile_id
family_query_quotas
selection_key
options
```

`options` 只允许 source 协议明确的语义参数，例如 Persona `profile_policy` 和 `response_contract`；
这些参数必须进入 method fingerprint，不能承载 runtime state、key 或并发。

`BenchmarkBundle`：

```text
source_id
source_version
mapping_version
histories
queries
```

`DatasetSource.materialize()` 只做 IO 解析和 canonical 归一化，不调用 SUT、模型、Gateway 或 RunStore。

LongMemEval adapter：

- `history_id=question_id`。
- 声明 `evidence_only`、`longmemeval_s`、`longmemeval_m` 三个 profile，`source_variant`
  与官方文件档位一一对应。
- 原 `MemorySeed` 转为 `HistoryEvent`，`event_id=seed.key`。
- 原 `QueryCase` 转为 canonical `QueryCase`。
- `raw_family=question_type`；`_abs` 通过 family map override 成 `abstention`。
- query evidence 使用原 logical keys，answer session 保留在 metadata/tags。
- `scope_org=longmemeval`。

## 4. 文件变更

| 操作 | 文件 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/benchmark/source.py` | capabilities、bundle、registry |
| 新增 | `template/evaluation/benchmark/longmemeval_source.py` | LongMemEval canonical source |
| 修改 | `template/evaluation/benchmark/__init__.py` | 导出 source API |
| 修改 | `template/evaluation/benchmark/AGENTS.md` | 新 source registry 约束 |
| 新增 | `tests/unit/evaluation/benchmark/test_source_registry.py` | registry 和能力查询 |
| 新增 | `tests/unit/evaluation/benchmark/test_longmemeval_source.py` | canonical 映射和 family 标定 |
| 新增 | `tests/unit/evaluation/benchmark/test_source_context_profiles.py` | profile 选择、未知档位失败 |

现有 `longmemeval_adapter.py` 保留为原始数据 parser；新 source 是它的 canonical adapter，不建立旧状态双读。

## 5. 最小测试

- registry 重复注册同一 source id 失败，未知 source 失败。
- materialize 结果 metadata 与 source id/version 一致。
- LongMemEval `_abs` query 映射为 `abstention`。
- `history_id`、`query_id`、`event_id` 稳定且唯一。
- 重复 materialize canonical hash 相同。
- capability 只声明实际支持的 family。
- context profile 必须可枚举、可哈希；请求未声明 profile 时失败。
- 同一 source 使用不同 context profile materialize 时 bundle identity 必须不同。

## 6. 验收与回滚

验收：

- LongMemEval fixture 能生成一个唯一 history 和一个 canonical query。
- query 的 history ref 有效，family 唯一。
- source adapter 不 import SUT、model_access、control 或 Gateway。
- canonical bundle 可交给 Phase 25 selection。

回滚：删除新增 source registry/adapter 和测试；原 LongMemEval parser 不变。

## 7. 完成记录

已完成 Source Registry、Capability/context profile、SourceSelectionRequest、LongMemEval canonical adapter
和嵌套 sampling config parser。

- 直接测试 6 个：registry、配置模板、LongMemEval profile/family/abstention 全部通过。
- `parse_sampling_config` 支持 `sampling.sources.<source>.context_profile_id`、family quotas 和 options。
- `parse_sampling_config` 支持 `sampling.selection_key`；配置值与运行时显式值不一致时 fail closed。
- LongMemEval 声明 `evidence_only`、`longmemeval_s`、`longmemeval_m` 三个 profile。
- 未修改现有 LongMemEval parser、run 或 deployment。
