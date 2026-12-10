# Phase 37: Source Prompt Parity

状态：implemented

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 4、5 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 4、5 节。
- 前置能力：Phase 28 Task Protocol Registry、Phase 29 dataset source adapters、
  Phase 35 dataset evaluation parity。
- Prompt 基准：JiuwenMemory `evaluation/locomo/prompts.py` 和
  `evaluation/longmemeval/metrics/mem0_longmemeval_prompt.py`。

## 2. 目标与不变量

- 目标：canonical LoCoMo 的 answer 和 judge prompt 与 JiuwenMemory 当前实现一致；
  canonical LongMemEval 复用仓库内已冻结的同一版本 answer 和 judge prompt。
- LoCoMo answer 使用 `reference_date`，保留 JiuwenMemory 的 scan、entity
  verification、temporal grounding、list/count inclusion 和 final-answer 规则。
- LoCoMo judge 使用统一 CORRECT/WRONG prompt，并保留多个 gold candidate 的
  any-match 聚合。
- LongMemEval answer/judge 不再使用 canonical 路径中的旧短模板。
- PersonaMem 和 BEAM 保持现有来源原生协议；JiuwenMemory 没有对应实现可对齐。
- answer prompt 不包含 gold、evidence 或 rubric；judge prompt 不包含 retrieved memories。
- prompt 文本属于 method identity。Prompt 或协议变化必须产生新 fingerprint。

非目标：

- 不修改 extract、retrieval、cutoff、Gateway、cache、retry 或采样。
- 不改变 PersonaMem/BEAM 的评分口径。
- 不启动或发布正式 run。

## 3. 当前事实

- canonical 入口：
  `evaluation/scripts/canonical_job_worker.py -> TaskProtocolRunner.execute()`。
- LoCoMo 当前 `dataset_protocols/locomo_refined.py` 只有简短 grounded answer 和
  refined judge，未对齐 JiuwenMemory。
- LongMemEval 当前 `dataset_protocols/longmemeval.py` 使用旧官方短模板；仓库
  `metrics/mem0_longmemeval_prompt.py` 已保存 JiuwenMemory 当前版本的完整 prompt。
- `control/identity.py` 对 dataset protocol 源码和 prompt version 计算 method hash。

## 4. 设计与契约

### 4.1 Prompt 接口

- LoCoMo 使用源模板全文，渲染 `memories`、`question` 和 `reference_date`。
  `reference_date` 来自 `QueryCase.question_time`，缺失时保持 JiuwenMemory 的 `2023`
  默认值。
- LoCoMo judge 发送 JiuwenMemory 的 system + user prompt；解析仍只依赖 JSON
  `label`，允许 prompt 要求的 `reasoning` 字段。
- LongMemEval 直接调用现有
  `evaluation.metrics.mem0_longmemeval_prompt.get_answer_generation_prompt()` 和
  `get_judge_prompt()`；contexts 保持 RRF 顺序且没有伪造时间。

### 4.2 身份与 fingerprint

- `locomo.refined-1.0.0.v1` 提升为 `locomo.refined-1.0.0.v2`。
- `longmemeval.cleaned-2025-09.v1` 提升为 `longmemeval.cleaned-2025-09.v2`。
- dataset prompt spec 从 `phase35-v1` 提升为 `phase37-v1`，
  并把 LongMemEval prompt 文件纳入协议 prompt digest。

### 4.3 配置和热更新

- 不新增配置。Prompt 是方法身份，不可热更新。

### 4.4 错误、重试和超时

- 不改变现有 answer/judge adapter 的一次本地 Gateway attempt 语义。
- Prompt 解析失败仍由现有业务错误路径处理。

### 4.5 状态、事务和恢复

- 不改变 Stage、artifact、RunStore 或 cache schema。
- 旧 fingerprint 下的 cache 和结果不参与新方法身份。

### 4.6 迁移和删除

- 直接替换 canonical 短模板，不保留 fallback 或双读。
- 更新 Phase 35 中已被本 Phase 取代的 prompt 描述。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/development/phase-37-source-prompt-parity.md` | 本 Phase 执行指南 |
| 修改 | `template/evaluation/model_access/dataset_protocols/locomo_refined.py` | 对齐 answer/judge prompt 和协议版本 |
| 修改 | `template/evaluation/model_access/dataset_protocols/longmemeval.py` | 改用完整 JiuwenMemory answer/judge prompt |
| 修改 | `template/evaluation/benchmark/locomo_refined_source.py` | 从首个 session 写入 LoCoMo reference date |
| 修改 | `template/evaluation/control/identity.py` | 提升 prompt version 并纳入 LongMemEval prompt digest |
| 修改 | `tests/unit/evaluation/model_access/test_locomo_refined_protocol.py` | 冻结 LoCoMo prompt 和 judge 行为 |
| 修改 | `tests/unit/evaluation/model_access/test_longmemeval_protocol.py` | 冻结 LongMemEval prompt 和 judge 行为 |
| 修改 | `tests/unit/evaluation/model_access/test_task_protocol_registry.py` | 更新协议版本 |
| 修改 | `docs/development/phase-35-dataset-evaluation-parity.md` | 标注 prompt 决策由本 Phase 取代 |
| 修改 | `README.md`、`template/evaluation/README.md` | 说明当前 prompt 口径 |

## 6. 实施步骤

1. 先补 prompt 内容和版本断言。
2. 替换 LoCoMo answer/judge 并验证 reference date、system/user judge 和 any-match。
3. 将 LongMemEval canonical 接到现有完整 prompt helper。
4. 更新 identity、文档并运行直接影响测试。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| LoCoMo answer/judge prompt 漂移 | unit | `tests.unit.evaluation.model_access.test_locomo_refined_protocol` | 直接检查完整 prompt hash 和关键渲染字段 |
| LoCoMo 多 gold any-match 退化 | unit | 同上 | 已有失败/成功混合 judge 输出 |
| LongMemEval 退回短模板 | unit | `tests.unit.evaluation.model_access.test_longmemeval_protocol` | 检查完整 prompt 关键规则与 judge 解析 |
| Protocol id 与 registry 不一致 | unit | `tests.unit.evaluation.model_access.test_task_protocol_registry` | 精确校验 source/profile 解析结果 |
| Prompt 未进入 method identity | unit | `tests.unit.evaluation.control.test_identity` | 已有 prompt source hash 变更测试 |

Phase 收尾验证：

```bash
uv_test python -m unittest \
  tests.unit.evaluation.model_access.test_locomo_refined_protocol \
  tests.unit.evaluation.model_access.test_longmemeval_protocol \
  tests.unit.evaluation.model_access.test_task_protocol_registry \
  tests.unit.evaluation.control.test_identity -v
```

## 8. 验收与回滚

- 行为验收：LoCoMo rendered prompt 包含 JiuwenMemory answer/judge 规则和 reference date；
  LongMemEval rendered prompt 包含完整 answer/judge 规则。
- 数据/状态验收：新协议 id 和 prompt digest 进入 method identity；旧 run 不被改写。
- 性能验收：不适用。
- 回滚：部署上一个 sealed release；不恢复旧 prompt 双读。

## 9. 风险与未决事项

- 风险：canonical retrieval 只提供 text contexts，没有逐条 human-readable timestamp。
  本 Phase 保持 RRF 顺序并用 `(unknown date)` 标记，不伪造时间。
- 未决事项：无。

## 10. 实施结果

- 状态：implemented
- 实际偏离：无。
- Prompt hash：
  - LoCoMo answer：`9048496e3dd29347f45d6b6fd426217be0b91e3a982eace822f06f203f0fdbfb`
  - LoCoMo judge system：`36c007917faf1ab84516cdca577fb523711a9b993706fbae8ae37806e6f9adcc`
  - LoCoMo judge user：`d248e056d993725e28fba8d16ca7081f0b59deae272ef294f3c6b00d48eac02b`
  - LongMemEval answer：`59f155c1c77e3000c6c75494232f669357f77a352d5ac5042decbacea230eebf`
  - LongMemEval judge：`c4dc2f6e34e92f9958b62222a0ed520b3ce80dede68bba164dc7961c27dae515`
- 测试结果：
  - 5 个定向测试模块：26 tests passed。
  - `tests/unit/evaluation/model_access`：81 tests passed。
- 遗留项：无。
