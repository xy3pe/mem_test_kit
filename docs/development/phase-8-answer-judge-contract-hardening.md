# Phase 8: Answer/Judge 调用契约与失败语义硬化

状态：implemented（2026-10-27）

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.2 节（分层职责）、
  第 4.4 节（LLM 请求路径）、第 4.7 节（错误与重试）、第 5.1 节（method fingerprint）、
  第 8 节（可观测性）和第 12 节（架构验收）。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 6.2-6.8 节
  （business Model Access Adapter）、第 10.4 节（Stage commit）和第 12 节
  （Scheduler 对 worker/attempt 的边界）。
- 工程结构：`docs/architecture/engineering-structure.md` 第 4-8 节。
- 前置 Phase：Phase 2 的 `LLMAdapter`、Stage policy 和业务 attempt；Phase 5 的 Stage
  checkpoint；Phase 7 的 single-sample worker 装配与失败 attempt 记录。

本 Phase 只硬化现有 answer/judge 纵切，不重新定义最终架构。

## 2. 目标与不变量

目标：

- 让 answer/judge 从 `LLMJudge` 的双字符串 prompt 契约正确桥接到 `LLMAdapter.chat()` 的
 消息列表契约。
- 让非法 judge verdict 成为明确的 `parse_failure`，不再静默变成 WRONG。
- 让 `--llm-timeout` 真正覆盖 answer 和 judge 两个 Stage 的业务 attempt timeout。
- 用真实 `LLMAdapter` 加 fake transport 的契约测试锁住上述边界。

必须保持的不变量：

- `LLMAdapter.chat(messages, **options)` 的正式签名不变；不在 SUT 或 model-access adapter
  上增加双字符串重载。
- `LLMJudge` 的 `ChatFn` 保持 `(system_prompt, user_prompt) -> str`。
- 空 system prompt 只生成一个 `user` message；非空 system prompt 生成
  `system`、`user` 两个 message，顺序固定。
- answer 和 judge 使用各自独立的 `LLMAdapter(stage=...)`，不得共用一个 stage。
- `--llm-timeout` 同时设置 answer 和 judge 的 `attempt_timeout_seconds`；deadline、
  max-attempts、backoff、empty-output attempts 继续来自 method config。
- `ANSWER_JUDGE_REASONING_EFFORT`、temperature、max-token 语义不被本 Phase 改写。
- 合法 `WRONG`/`no` 仍为 0 分；合法 `CORRECT`/`yes` 仍为 1 分。
- 无法解析的 verdict 抛出 `ModelCallError(FailureClass.PARSE_FAILURE, ...)`，不返回分数，
  不重发原模型请求。
- formal Stage 中 parse failure 使对应 judge Stage 进入 `failed`；普通 Runner 立即向调用方
  抛错，不生成被污染的 QA 准确率。
- parse failure 只记录 prompt/output hash、长度、stage、correlation 和原因，不把完整
  prompt 或 verdict 写入审计行。

非目标：

- 不开发 dedup response cache，不修改 dedup prompt、batch 结构或 dedup max-token。
- 不把现有 dedup 日志改造成可回放 fixture。当前 sealed release 未启用完整 request/response
  capture；Phase 4b 已定义该能力，需通过独立部署启用后才能生成完整 fixture。
- 不启动、暂停、恢复、重配或部署任何 run。
- 不修改 prompt 文本、模型名、reasoning effort、temperature、token limit、数据集或评分规则。
- 不移除普通 Runner 的同步抛错行为来换取部分结果。

## 3. 当前事实

当前调用链：

```text
run_e2e_eval.py
-> LLMAdapter(stage=answer|judge).chat
-> LLMJudge(chat=..., judge_chat=...)
-> LLMJudge._answer_chat(system, user)
-> LLMJudge._judge_chat(system, user)
```

当前事实与缺陷：

- `template/evaluation/scripts/run_e2e_eval.py` 在 answer/judge 创建处直接把
  `LLMAdapter.chat` 传给 `LLMJudge`。前者接收 `list[object]`，后者传两个位置字符串，
  正式 smoke 已出现 `TypeError: LLMAdapter.chat() takes 2 positional arguments but 3 were given`。
- `template/evaluation/metrics/llm_judge.py` 的 `_parse_correct()` 和
  `_parse_longmemeval_correct()` 在无法识别 verdict 时返回 `None`；两条评分路径均使用
  `1.0 if parsed else 0.0`，把协议失败误算为确定错误。
- `run_e2e_eval.py` 已解析 `--llm-timeout` 并写入报告元数据，但创建 Stage policy 时没有
  `attempt_timeout_override`，实际仍使用 `QA_LLM_ATTEMPT_TIMEOUT_SECONDS`。
- `tests/integration/evaluation/control/test_sample_pipeline_resume.py` 只使用 fake judge，
  未覆盖真实 `LLMAdapter.chat` 与 `LLMJudge` 的桥接。
- 当前 smoke run 的 dedup 日志可统计调用和定位 single fallback，但没有完整 request/response，
  不能直接生成缓存回放 fixture；该问题不由本 Phase 修复。

状态真源：

- Stage 成功/失败由 RunStore `StageState` 与不可变 Stage artifact 决定。
- judge parse failure 发生时，本 Stage 没有可发布 artifact，失败诊断写入 Stage failure state。
- 模型调用审计仍由 `model_access` 的 append-only `api_audit.jsonl` 承载。
- 本 Phase 不读取或修改运行中 run 的 marker、scheduler job 或 memory store。

SUT 边界：

- 不修改 `jiuwen_memory`，不依赖私有 SUT LLM 方法。
- answer/judge 继续通过 evaluation-only `LLMAdapter` 调用本地 Gateway。

## 4. 设计与契约

### 4.1 Answer/Judge prompt 到 messages

在装配边界新增唯一桥接函数：

```text
def _prompt_pair_chat(adapter: LLMAdapter) -> ChatFn:
    def chat(system_prompt: str, user_prompt: str) -> str:
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})
        return adapter.chat(messages)
    return chat
```

约束：

- 不对 system/user 文本做 trim、拼接或模板翻译。
- 空字符串 system prompt 不生成空 system message。
- user prompt 始终存在，即使为空也交给 adapter 的正式校验处理。
- `LLMJudge`、prompt profile 和 canonical response 结构不变。

### 4.2 Stage 装配与 timeout

`run_e2e_eval.py` 在创建两个 adapter 时分别使用：

```text
resolve_stage_policy(
    LLMStage.ANSWER|JUDGE,
    get_config,
    attempt_timeout_override=args.llm_timeout,
)
```

`args.llm_timeout` 必须继续满足正数约束；非法值在创建 policy 时 fail closed。该 override
只替换 `qa_llm_attempt_timeout_seconds` 的尝试级超时，不改变：

- `qa_llm_deadline_seconds`
- `qa_llm_max_attempts`
- backoff
- `empty_output_max_attempts`
- Gateway 全局并发或 key pool

### 4.3 Judge verdict 与失败语义

增加一个统一的评分收口：

```text
parsed is True   -> score 1.0
parsed is False  -> score 0.0
parsed is None   -> protocol_failure + ModelCallError(PARSE_FAILURE)
```

parse failure 行为：

1. 使用当前 `ModelCallContext` 记录一条 `protocol_failure`。
2. `stage=judge`、`reason=unparseable_judge_verdict`、`failure_class=parse_failure`。
3. 记录 `input_sha256`、`output_sha256`、`output_chars`、`correlation_id` 和业务上下文。
4. 抛出 `ModelCallError(FailureClass.PARSE_FAILURE, ...)`；消息只包含输出长度和 hash，
   不包含原始 verdict。
5. 不调用 `_judge_chat` 重试；不返回 0 分；不追加 `LLMJudge.records`。
6. formal Stage executor 将 `judge@<cutoff>` 提交为 `failed`；普通 Runner 让异常直接传播。

`judge_parsed=false` 只有在模型明确给出 WRONG/no 时出现，表示有效错误答案，不是协议失败。

### 4.4 身份与 fingerprint

- `template/evaluation/configs/method_sources.txt` 已包含
  `evaluation/metrics/llm_judge.py` 和 `evaluation/scripts/run_e2e_eval.py`；代码修复会使
  method manifest 中的 code hash 变化，这是当前代码身份机制的预期结果。
- 不新增 method config 字段，不改变 prompt/model/reasoning/temperature/token semantics。
- `--llm-timeout` 是 runtime policy/运行证据，不加入 method manifest 的方法论字段。
- 本 Phase 不迁移旧 fingerprint，也不增加旧 manifest 双读兼容。

### 4.5 配置和热更新

- 不新增配置键。
- 继续使用现有 `--llm-timeout`，默认 120 秒；正式 launch 显式传入的值保持由 launch/worker
  决定。
- answer/judge policy 仍是启动时冻结的部署配置，不做在线热更新。
- 若本 Phase 修复后启动新 run，必须使用新 Git commit/code hash；不得在原 Stage 内热替换代码。

### 4.6 状态、审计和恢复

- parse failure 的 Stage failure 由 `StageExecutor._commit_failure` 记录，`StageState.status=failed`。
- 失败 Stage 没有 artifact，因此不会被视为已完成；下一次显式 sample attempt/replay 可按现有
  Stage/RunStore 规则重新执行。
- 同一 sample attempt 内不做自动 parse 重试。
- `api_audit.jsonl` 仍记录已经发生的 judge 上游成功调用；新增 `protocol_failure` 解释为何该
  调用不能作为有效评分。
- 不修改现有成功 Stage、sealed artifact 或 memory store。

### 4.7 迁移和删除

- 不新增兼容 shim。
- 当前直接把 `LLMAdapter.chat` 作为 `ChatFn` 的装配路径在本次改动中删除。
- 不删除普通 Runner 或 formal Stage 任一入口。
- dedup capture、dedup cache 和旧 run 迁移留给独立 Phase/部署，不进入本 Phase。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/development/phase-8-answer-judge-contract-hardening.md` | 本 Phase 的权威执行指南 |
| 新增 | `tests/unit/evaluation/metrics/test_llm_judge.py` | 合法/非法 verdict、审计和 no-retry 测试 |
| 新增 | `tests/unit/evaluation/scripts/test_run_e2e_eval_llm_binding.py` | 双 prompt 桥接、独立 Stage、timeout override 测试 |
| 修改 | `template/evaluation/scripts/run_e2e_eval.py` | 唯一 prompt-pair 桥接；answer/judge timeout override |
| 修改 | `template/evaluation/metrics/llm_judge.py` | parse failure 收口、安全协议审计和显式异常 |
| 修改 | `tests/integration/evaluation/control/test_sample_pipeline_resume.py` | 仅在需要证明 formal Stage parse failure 时扩充；否则不改 |

不为测试新增生产配置、fixture cache 或兼容入口。

## 6. 实施步骤

1. 新增失败回归测试：直接把真实 `LLMAdapter.chat` 传给 `LLMJudge` 时当前必须失败，证明现有
   契约缺口。
2. 新增 parse failure 测试：generic 和 LongMemEval 的无法解析 verdict 必须抛
   `PARSE_FAILURE`、只调用一次 judge、写一条协议审计，且不产生 0 分记录。
3. 新增 policy 测试：构造 `--llm-timeout=17`，断言 answer 与 judge 的
   `attempt_timeout_seconds` 都为 17，两个 adapter 的 stage 分别为 `answer`、`judge`，
   reasoning 配置保持不变。
4. 添加 `_prompt_pair_chat()` 并替换 `run_e2e_eval.py` 的直接 adapter 方法注入。
5. 将 `attempt_timeout_override=args.llm_timeout` 同时传入 answer/judge policy。
6. 在 `LLMJudge` 的两个评分路径使用统一 `parsed -> score | parse failure` 收口；记录最小安全
   审计字段后抛出 `ModelCallError`。
7. 跑目标测试；确认失败测试转绿后跑全量 unittest。
8. 将本文件状态改为 `implemented`，记录命令、通过数量、偏离和遗留项。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 双字符串 prompt 可调用真实 `LLMAdapter.chat` | integration/contract | `test_run_e2e_eval_llm_binding.py` | 使用真实 adapter + fake transport，直接锁住两套正式签名 |
| system/user role 顺序和空 system 省略 | unit | `test_run_e2e_eval_llm_binding.py` | 纯装配边界，不需要网络或 Stage |
| answer/judge Stage 不混用 | unit | `test_run_e2e_eval_llm_binding.py` | 断言两个 adapter constructor 的显式 stage |
| `--llm-timeout` 实际覆盖两 Stage | unit | `test_run_e2e_eval_llm_binding.py` | 直接检查传给 Stage policy 的 attempt timeout |
| 合法 CORRECT/WRONG 不回归 | unit | `test_llm_judge.py` | parser 和 scoring 是纯逻辑 |
| generic/LongMemEval 无法解析不得变成 0 分 | unit | `test_llm_judge.py` | 可在无模型条件下精确证明异常和 no-retry |
| parse failure 可审计且不泄露全文 | unit | `test_llm_judge.py` | 临时 audit file 可直接断言字段集合 |
| formal Stage 将异常记录为 failed | integration | `test_sample_pipeline_resume.py` | 仅当新增测试确有必要时覆盖 StageExecutor 交互 |

Phase 收尾验证：

```bash
uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' \
  --with 'httpx==0.28.1' \
  --with 'pytest>=8,<9' \
  --with 'JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@<FORMAL_BASE_COMMIT>' \
  python -m unittest tests.unit.evaluation.metrics.test_llm_judge -v

uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' \
  --with 'httpx==0.28.1' \
  --with 'pytest>=8,<9' \
  --with 'JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@<FORMAL_BASE_COMMIT>' \
  python -m unittest tests.unit.evaluation.scripts.test_run_e2e_eval_llm_binding -v

uv run --no-project --python 3.11 \
  --with 'pyyaml==6.0.3' \
  --with 'httpx==0.28.1' \
  --with 'pytest>=8,<9' \
  --with 'JiuwenMemory @ git+https://gitcode.com/openJiuwen/agent-memory.git@<FORMAL_BASE_COMMIT>' \
  python -m unittest discover -s tests -v
```

`<FORMAL_BASE_COMMIT>` 在实施时从 `config.env` 的 `FORMAL_BASE_COMMIT` 读取；不得写死旧值。

## 8. 验收与回滚

行为验收：

- answer 与 judge 均能通过真实 `LLMAdapter` 发出的 `system`/`user` messages 完成调用。
- answer Stage 的 `X-Mem2-Stage=answer`，judge Stage 的 `X-Mem2-Stage=judge`。
- CLI timeout 同时出现在两个业务 attempt 的 policy 和本地 Gateway timeout header 计算输入中。
- 合法 yes/no 和 CORRECT/WRONG 分数保持 1/0。
- 非法 verdict 抛 `parse_failure`，审计含 hash/length/correlation，日志不含完整 verdict。

数据/状态验收：

- judge parse failure 不产生成功 judge artifact。
- formal Stage 状态为 `failed`，不是 succeeded + 0 分。
- 不修改已有 artifact、RunStore completed Stage、cache 或 memory store。

性能验收：不适用；本 Phase 只改变正确性、超时生效和失败语义。

回滚：

- 回滚到上一 Git commit 并以新的 sealed deployment/新 run 启动，不热替换运行中进程。
- 已产生的 failed Stage 保留，不回写为成功；旧 run 继续使用其 sealed code identity。

## 9. 风险与未决事项

- 风险：`LLMJudge` 目前位于 metrics 包但承担两步模型调用。本 Phase 只修当前正式路径，不借此
  重写 metrics/model-access 分层；后续若迁出，必须另立 Phase。
- 风险：judge 返回语义上含糊但包含 yes/no 的文本可能被当前 parser 接受。本 Phase 不改变已冻结
  prompt profile 的 parser 规则，只处理完全无法解析的情况。
- 风险：dedup 日志仍不能生成完整缓存 fixture。Phase 4b capture 需在后续正式部署中验证，
  不属于本 Phase 的代码门禁。
- 未决事项：无。

未决事项不为空时状态必须保持 `draft`，不得开始编码。

## 10. 实施结果

完成编码后填写：

- 状态：implemented。
- 实际偏离：
  - 测试 fixture 为仓库源码布局显式加入 `template/bootstrap_bootstrap/core`；生产启动路径和部署布局未修改。
  - judge verdict 解析仍位于 `metrics/llm_judge.py`，因此 parse failure 在该调用收口处记录 `protocol_failure` 并抛错；没有把解析逻辑移入 Gateway 或新增兼容层。
  - 未新增 formal Stage parse failure 集成测试。`StageExecutor` 对 handler 异常的统一 failed 提交已有测试，本 Phase 的阻断测试直接证明 parse failure 不再返回 0 分且异常类型为 `parse_failure`。
- 测试结果：
  - 目标测试：6 项通过。覆盖 real `LLMAdapter` role/message 契约、answer/judge 独立 Stage、timeout override、reasoning effort、合法 WRONG=0、generic/LongMemEval 非法 verdict 抛错、单次调用和脱敏审计。
  - 全量回归：213 项通过，8 项非 Linux nightly launcher 测试跳过。
  - 测试环境锁定 `config.env.example` 的 `FORMAL_BASE_COMMIT=88ebf7b6a5f7cdd28fbb0dd03cff4e15cd7a2a0f`；当前工作区没有本地 `config.env`。
- 遗留项：
  - dedup 完整 request/response fixture 仍依赖 Phase 4b `MODEL_IO_CAPTURE_*` 在新 deployment 中启用和验证，本 Phase 未部署或启动 run。
  - 未执行远端 smoke、未同步远端、未启动新 run；这些动作需用户另行明确要求。
