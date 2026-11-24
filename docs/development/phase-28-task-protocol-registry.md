# Phase 28: Task Protocol Registry

状态：implemented（2026-11-12）

## 1. 权威上下文

- 路线图：`docs/development/new-evaluation-system-implementation-roadmap.md` Phase 28。
- 架构：`docs/research/multi-dataset-memory-evaluation-architecture.md` 第 4、7 节。
- 题型：`docs/research/memory-task-family-taxonomy.md` 第 4、7、8 节。
- Model Access 边界：`template/evaluation/model_access/AGENTS.md`。

## 2. 目标与不变量

目标：

- 定义 answer/judge/evaluate 的 Task Protocol 契约。
- 用显式 registry 注册协议，不允许 adapter 或 runner 内置数据集分支。
- 支持 source default、domain default 和显式 family binding。
- 协议解析和 fallback 必须可审计。

不在本 Phase：

- 不实现真实模型 prompt 调优。
- 不执行 SUT search。
- 不把 response contract 当成 canonical family。
- 不新增跨协议万能 judge。

## 3. 接口与语义

新增 `evaluation.contracts.task_protocol`：

```text
AnswerRequest
AnswerResult
JudgeRequest
JudgeResult
TaskProtocol
TaskProtocolRegistryError
TaskBinding
```

新增 `evaluation.model_access.task_protocols`：

```text
TaskProtocolRegistry
TaskProtocolResolver
DEFAULT_TASK_PROTOCOLS
```

`TaskProtocol` 纯接口：

```text
protocol_id
answer_contract
judge_contract
build_answer_request(query, contexts)
parse_answer(raw)
build_judge_request(query, answer, contexts)
parse_judge(raw)
evaluate(results)
```

约束：

- `build_answer_request` 不能读取 gold answer/evidence。
- `build_judge_request` 可以读取 gold，但只能交给 judge。
- protocol id 统一为 `<name>.v1`。
- resolver 顺序：显式 family binding > source default > domain default > global default。
- 无匹配时抛错；fallback 必须返回并记录 reason。
- `open_qa`、`mcq4`、`abstention`、`temporal`、`clarification`、`personalized`、`sensitive`、`forget`、`instruction`、`summary` 至少有不同的协议 identity 和 response contract。

## 4. 文件变更

| 操作 | 文件 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/contracts/task_protocol.py` | 纯协议 request/result 和接口 |
| 新增 | `template/evaluation/model_access/task_protocols.py` | registry、resolver、默认协议装配 |
| 修改 | `template/evaluation/contracts/__init__.py` | 导出协议契约 |
| 修改 | `template/evaluation/model_access/__init__.py` | 导出 registry |
| 修改 | `template/evaluation/contracts/AGENTS.md` | 协议 schema 边界 |
| 修改 | `template/evaluation/model_access/AGENTS.md` | registry 与模型访问关系 |
| 新增 | `tests/unit/evaluation/contracts/test_task_protocol.py` | gold 隔离与 result schema |
| 新增 | `tests/unit/evaluation/model_access/test_task_protocol_registry.py` | 注册、解析、fallback |

## 5. 最小测试

- registry 重复 protocol id 失败，未知 protocol 失败。
- family binding 优先于 source/domain/global default。
- 无匹配时抛错，不静默使用任意协议。
- answer request 不出现 gold answer。
- mcq4、abstention、summary 的 response contract 不同。
- fallback 生成确定性 binding。

## 6. 验收与回滚

验收：

- 任一 canonical family 都能解析到显式协议或明确失败。
- 协议对象无 SUT、RunStore 或 Gateway import。
- 协议 ID、版本和 fallback 能进入 run metadata。
- Persona 的 forget/sensitive 不会落到普通 preference judge。

回滚：删除新增协议模块和测试；现有 `LLMJudge` 不变。

## 7. 完成记录

已完成 TaskProtocol 纯契约、registry、resolver 和默认协议集。

- 直接测试 6 个：answer gold isolation、score validation、duplicate registry、source/global precedence 全部通过。
- 13 个 canonical family 都有默认 protocol；answer input 不暴露 gold。
- protocol ID 统一使用 `.v1`，response contract 与 family 分离。
