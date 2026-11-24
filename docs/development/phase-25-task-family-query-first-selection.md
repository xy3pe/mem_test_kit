# Phase 25: Task Family Map 与 Query-first Selection

状态：implemented（2026-11-12；2026-11-17 加入上下文内题型均衡）

## 1. 权威上下文

- 项目约束：`AGENTS.md`。
- 路线图：`docs/development/new-evaluation-system-implementation-roadmap.md` Phase 25。
- 架构：`docs/research/multi-dataset-memory-evaluation-architecture.md` 第 4、6 节。
- 题型映射：`docs/research/memory-task-family-taxonomy.md` 第 4-6、9 节。
- 工程边界：`docs/architecture/engineering-structure.md` 第 4、5、8 节。

## 2. 目标与不变量

目标：

- 定义 canonical `HistoryCase`、`HistoryEvent`、`QueryCase`、`SelectedBenchmarkBundle`。
- 定义 13 个 canonical family 的版本化、确定性映射。
- 实现 family query quota 驱动的 query-first 均衡选择。
- 每条 query 只有一个 canonical family 和一个 history。
- 采样完成后按 `history_id` 去重。

不在本 Phase：

- 不读 LoCoMo/PersonaMem/BEAM 文件。
- 不接 scheduler、SUT、模型或 Gateway。
- 不实现 Task Protocol。

## 3. 接口与语义

新增 `evaluation.contracts.benchmark`：

```text
TaskFamily
ContextProfile
HistoryEvent
HistoryCase
QueryCase
SelectedBenchmarkBundle
SelectionDiagnostics
```

`ContextProfile` 统一上下文档位契约：

```text
profile_id      # lower-case，只允许 a-z0-9_-
source_variant  # 数据集原生 variant/path/config 键
token_budget    # 可选正整数；unknown 时为 None
description
```

命名约定：evidence-only 使用 `evidence_only`，单一原生完整历史使用 `full`，精确 token 档位使用小写
`32k|100k|128k|500k|1m|10m`，无法无损映射为 token 数的官方档位使用 `<dataset>_<variant>`，
例如 `longmemeval_s`、`longmemeval_m`。context profile 属于方法输入，profile id、source variant
和有效 token budget 必须进入 bundle identity 和 method fingerprint。

采样配置按 source 嵌套：

```yaml
sampling:
  sources:
    personamem:
      context_profile_id: 32k
      family_query_quotas:
        preference_personalization: 120
        sensitive_protection: 40
```

新增 `evaluation.benchmark.task_family`：

```text
MappingRule
TaskFamilyMap
DEFAULT_TASK_FAMILY_MAP
```

新增 `evaluation.benchmark.selection`：

```text
select_query_first(histories, queries, family_query_quotas, selection_key)
```

算法：

当前算法版本为 `query-first-balanced-v2`：

1. 校验 quota 为正整数，query 唯一 family/history。
2. family 按 candidate history 数升序；并列时按 quota 降序、family 名排序。
3. 当前 family 内优先已选 history，再按 eligible query 数、其他未完成 family 覆盖数、剩余 query 总数和确定性 SHA256 顺序选择 history。
4. 先选出能够覆盖 quota 的最小 history 集合，保留跨 family 的 history 复用。
5. 集合确定后在集合内按轮转方式均分 family quota；history 容量不足时才出现不等分配。
6. 每个 history 内按确定性 SHA256 顺序选择具体 query。
7. 全部完成后只保留被 query 引用的 history，按 `history_id` 去重。
8. 算法版本进入 selection identity；从 `query-first-v1` 升级时必须产生新的 selection fingerprint。

容量不足抛 `SelectionCapacityError`，不静默缩小 quota。

## 4. 文件变更

| 操作 | 文件 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/contracts/benchmark.py` | canonical history/query/bundle schema |
| 修改 | `template/evaluation/contracts/__init__.py` | 导出新 contracts |
| 新增 | `template/evaluation/benchmark/task_family.py` | 唯一 family 映射和 mapping hash |
| 新增 | `template/evaluation/benchmark/selection.py` | query-first quota 均衡选择 |
| 修改 | `template/evaluation/benchmark/__init__.py` | 导出 mapping/selection API |
| 修改 | `template/evaluation/contracts/AGENTS.md` | 新 schema 边界 |
| 修改 | `template/evaluation/benchmark/AGENTS.md` | 新模块职责 |
| 新增 | `template/evaluation/configs/multi_dataset_sampling.example.yml` | source/profile/quota 配置模板 |
| 修改 | `template/evaluation/configs/AGENTS.md` | 上下文 profile 配置约束 |
| 新增 | `tests/unit/evaluation/contracts/test_benchmark_contracts.py` | schema 和唯一性 |
| 新增 | `tests/unit/evaluation/benchmark/test_task_family.py` | 映射、precedence、hash |
| 新增 | `tests/unit/evaluation/benchmark/test_query_first_selection.py` | quota、复用、确定性、容量失败 |
| 新增 | `tests/unit/evaluation/contracts/test_context_profiles.py` | profile 命名、token budget 和指纹 |

无旧实现删除；本 Phase 只新增新架构基础路径。

## 5. 最小测试

- canonical `history_id`/`query_id` 唯一，query 引用不存在的 history 时失败。
- Persona precedence：sensitive > forget > ownership > preference。
- LongMemEval `_abs` override 为 `abstention`。
- BEAM event ordering 映射为 `temporal_reasoning`。
- 两个 family 的 query 尽量从同一 history 采样，最终 history 去重。
- 同输入重复采样 digest 相同。
- quota 大于可用 query 时抛错。
- profile id 大小写或非法字符被拒绝；同 source variant/token budget 产生稳定 hash。

只运行三个新增单测文件和直接相关 contracts 测试，不运行全量 E2E。

## 6. 验收与回滚

验收：

- 每条测试 query 只有一个 family。
- same-text 不同 `query_id` 不被错误去重。
- selected bundle 中 history 唯一，所有 query 引用有效。
- mapping/sampling version 和 digest 可序列化。

回滚：删除新增模块和测试；不涉及运行状态或数据迁移。

## 7. 完成记录

已完成 canonical benchmark/ContextProfile 契约、版本化 TaskFamilyMap 和 query-first selection。

- 直接测试 10 个：context profile、benchmark contract、task family、selection 全部通过。
- query-first 选择支持 family quota、history 亲和性、最小上下文集合内均分、确定性平局和 capacity fail closed。
- `selection_fingerprint` 把 context profile、mapping、sampling algorithm 和 selected bundle 绑定到方法指纹。
- 偏离：规则按声明顺序执行 precedence；内部可匹配多条规则，但最终只产出一个 canonical family。
- 遗留：旧 `core.types` 路径仍服务现有 LongMemEval 运行，后续 Phase 31 统一切换后再删除。
