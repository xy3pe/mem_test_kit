# Phase 29: LoCoMo / PersonaMem / BEAM Adapters

状态：implemented（2026-11-12）

## 1. 权威上下文

- 路线图：`docs/development/new-evaluation-system-implementation-roadmap.md` Phase 29。
- 实际数据快照：`docs/research/memory-task-family-taxonomy.md` 第 2 节。
- 多数据集契约：Phase 25 `contracts.benchmark`、Phase 26 Source Registry、Phase 28 protocols。
- 数据根目录：`/home/agent-memory/datasets/memory-eval-taxonomy/`。

## 2. 目标与不变量

目标：

- 为 LoCoMo Refined、PersonaMem-v2、BEAM 实现 `DatasetSource`。
- 每个 source 显式声明 family 和 `ContextProfile`。
- 所有 query 映射到一个 history、一个 family 和一个 protocol binding。
- 保留 evidence、gold、原始 subtype 和上下文档位 metadata。

不在本 Phase：

- 不下载新 asset。
- 不运行正式 benchmark。
- 不实现 coding domain。
- 不把不同上下文档位混成一个结果。

## 3. 统一 ContextProfile

各 source capability 至少声明：

| source | profile_id | source_variant |
| --- | --- | --- |
| LoCoMo Refined | `full` | `conversations.jsonl` |
| PersonaMem-v2 | `32k` | `chat_history_32k_link` |
| PersonaMem-v2 | `128k` | `chat_history_128k_link` |
| BEAM | `100k` | `100K` Parquet |
| BEAM | `500k` | `500K` Parquet |
| BEAM | `1m` | `1M` Parquet |
| BEAM | `10m` | `10M` Parquet |

profile id 使用 Phase 25 统一命名。`SourceSelectionRequest.context_profile_id` 必须显式传入；
未声明或不支持的 profile 直接失败。

## 4. 数据集工作流

### LoCoMo Refined

- 读取 `data/public/questions.jsonl` 和 `data/public/conversations.jsonl`。
- `history_id=sample_id`；每个 session/message 映射一个 `HistoryEvent`。
- category 1/2/3/4 映射到 canonical family。
- evidence `D1:3` 转为稳定 event id。
- `is_multi_modality` 保留 tag；无 asset capability 时由 preflight 排除或失败。
- 默认 protocol：single fact/multi fact → `open_qa.v1`；temporal → `temporal.v1`；inferential → `open_qa.v1`。

### PersonaMem-v2

- 读取 benchmark CSV 和 history JSON。
- `history_id=persona_id`；一个 persona 的 query 共享 history。
- `profile_policy=official_system_profile|dialogue_only` 必填。
- 映射 `who/updated/sensitive_info/pref_type` 和 precedence。
- 候选答案保留 correct/incorrect answers，默认 protocol 为 `personalized.v1` 或 `mcq4.v1`。
- forgo/sensitive/ownership 使用对应 guardrail protocol。

### BEAM

- 读取 Parquet rows；测试可使用注入 rows，不要求测试环境安装 pyarrow。
- `probing_questions` 支持 dict 或 Python-literal string，使用 `ast.literal_eval`，禁止 `json.loads`。
- `history_id` 由长度档和 conversation id 组成，例如 `beam:1m:42`。
- 十种 ability 映射到 Phase 25 canonical family。
- probe source chat ids 转为 evidence event ids；无法映射的 id 保留在 metadata diagnostic。
- 每个 profile 单独 materialize，不混合长度档。

## 5. 文件变更

| 操作 | 文件 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/benchmark/locomo_refined_source.py` | LoCoMo canonical source |
| 新增 | `template/evaluation/benchmark/personamem_source.py` | PersonaMem canonical source |
| 新增 | `template/evaluation/benchmark/beam_source.py` | BEAM canonical source |
| 修改 | `template/evaluation/benchmark/__init__.py` | 导出 source factories |
| 修改 | `template/evaluation/benchmark/AGENTS.md` | 三数据集约束 |
| 新增 | `tests/unit/evaluation/benchmark/test_locomo_refined_source.py` | category/evidence/profile |
| 新增 | `tests/unit/evaluation/benchmark/test_personamem_source.py` | precedence/profile_policy/profile |
| 新增 | `tests/unit/evaluation/benchmark/test_beam_source.py` | literal parser/length profile/evidence |

不修改现有旧 LoCoMo adapter；新 adapter 是 canonical source，旧 adapter 仅供迁移期 smoke，后续 Phase 31 删除。

## 6. 最小测试

- 三个 source 的 capability 都列出实际 profile，未知 profile 失败。
- LoCoMo 1,382 记录 fixture 的 category 映射和 evidence id 稳定。
- Persona 5,000 记录 fixture 的 family 分布为 `2920/1048/521/511`；测试可缩小样本但必须覆盖 precedence。
- Persona `dialogue_only` 不把 system profile 写入 events；`official_system_profile` 保留。
- BEAM `probing_questions` Python literal 可解析，十个 ability 全部有映射。
- BEAM 100k/500k/1m/10m profile 不互相混用。
- 三个 source 都可交给 Phase 26 registry 和 Phase 25 selection。

## 7. 验收与回滚

验收：

- 每 source 产出唯一 histories、唯一 queries 和可解析 protocols。
- query 的 `history_id`、family、profile 和 raw subtype 可审计。
- gold/evidence 不进入 history events。
- source hash/profile id 进入 bundle identity。

回滚：删除三个新 source 和测试；旧 adapter 保持可用。

## 8. 完成记录

已完成 LoCoMo Refined、PersonaMem-v2、BEAM canonical source adapters。

- 直接测试 3 个：LoCoMo evidence、Persona precedence/profile policy、BEAM literal/profile/evidence 全部通过。
- 三 source 都声明 capability context profiles；Persona 支持 `32k`/`128k`，BEAM 支持四档，LoCoMo 使用 `full`。
- BEAM 使用 `ast.literal_eval` 解析 probe，不使用 `json.loads`。
- 现有旧 LoCoMo adapter 暂保留给迁移期 smoke，计划在 Phase 31 删除。
