# Phase 13: Answer/Judge Model and Thinking Control

状态：implemented（2026-10-28）

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3、10 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` Phase 1、2。
- 工程结构：`docs/architecture/engineering-structure.md` 的 `evaluation.control`、
  `evaluation.model_access` 和 `runtime_tools` 边界。
- 前置能力：Phase 8 answer/judge contract、Phase 10 optional reasoning provider、
  Phase 11 query rewrite、Phase 12 partial source memory-store reuse。

## 2. 目标与非目标

目标：让 Answer/Judge 使用独立于 SUT extraction/query rewrite 的模型，并显式控制 provider
thinking：

- `ANSWER_JUDGE_MODEL` 同时配置 answer 和 judge，二者仍共用同一个 QA Gateway。
- `ANSWER_JUDGE_THINKING_ENABLED=false` 时，answer 和 judge 的 chat-completions payload
  对 Qwen 发送 `"enable_thinking": false`，对 GLM-5.2 发送字面量
  `"extra_body": {"thinking": {"type": "disabled"}}`，对其他模型发送
  `"thinking": {"type": "disabled"}`。
- `ANSWER_JUDGE_THINKING_ENABLED=true` 时不发送 `thinking`，沿用 provider 默认行为。
- 模型和 thinking 选择都属于方法语义，必须进入 `method_fingerprint`。
- 当前实验可将 Answer/Judge 设为 `GLM-5.2` 并关闭 thinking，同时保持
  `CHAT_MODEL`、extraction 和 query rewrite 不变。

非目标：

- 不改变 answer/judge prompt、cutoff、temperature、token limit 或 judge parser。
- 不修改 Gateway 转发、key pool、并发、retry、cache 或获取 key 的方式。
- 不为 Answer/Judge 新建独立 Gateway。
- 不将 provider endpoint、key、并发或其他 runtime policy 放入方法指纹。
- 不启动、停止或修改任何远端 run；部署和测评启动由后续已确认的操作执行。

## 3. 配置与请求契约

`config.env` 新增两个必填字段：

```text
ANSWER_JUDGE_MODEL=GLM-5.2
ANSWER_JUDGE_THINKING_ENABLED=false
```

`CHAT_MODEL` 继续用于 SUT extraction 和 query rewrite；`ANSWER_JUDGE_MODEL` 只用于
`run_e2e_eval.py` 构造的 answer 与 judge adapter。`launch.sh` 通过 `JUDGE_MODEL` 将后者传给 worker。

`ANSWER_JUDGE_THINKING_ENABLED` 只接受 `true|false`：

| 值 | payload | 方法 manifest |
| --- | --- | --- |
| `false` (GLM-5.2) | `{"extra_body": {"thinking": {"type": "disabled"}}}` | `parameters.thinking=disabled` |
| `false` (Qwen) | `{"enable_thinking": false}` | `parameters.thinking=disabled` |
| `false` (other) | `{"thinking": {"type": "disabled"}}` | `parameters.thinking=disabled` |
| `true` | 不发送 `thinking` | `parameters.thinking=provider-default` |

`ANSWER_JUDGE_THINKING_ENABLED=false` 时 `ANSWER_JUDGE_REASONING_EFFORT` 必须为空，避免同时
表达两种冲突的 reasoning 选择。

## 4. 身份与校验

`MethodManifest.chat_models.answer` 和 `.judge` 使用 `ANSWER_JUDGE_MODEL`，并记录
`reasoning_effort`、temperature、token limit 和 thinking 参数。`extract` 与 `query_rewrite`
继续使用 `CHAT_MODEL` 和 `EXTRACT_REASONING_EFFORT`。

任意一项变化都必须改变 `method_fingerprint`：

- Answer/Judge model；
- thinking enabled/disabled；
- reasoning effort；
- prompt、sample selection、query rewrite 开关等既有方法字段。

Provider endpoint、key pool、concurrency、worker、RPM、cooldown、cache reader 和端口不进入
方法指纹。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/development/phase-13-answer-judge-model-thinking.md` | 本阶段契约、测试和完成记录 |
| 修改 | `template/evaluation/model_access/llm_adapter.py` | 显式 thinking disabled 请求参数 |
| 修改 | `template/evaluation/scripts/run_e2e_eval.py` | Answer/Judge 读取并传递 thinking 配置 |
| 修改 | `template/evaluation/control/identity.py` | 独立 QA model、thinking 和冲突校验进入指纹 |
| 修改 | `template/runtime_tools/launch.sh` | 导出 QA model/thinking，写入 frozen manifest 和 run.env |
| 修改 | `config.env.example`、`setup.sh` | 脱敏配置模板和首次安装默认值 |
| 修改 | `README.md` | 配置语义、模型探测和 sample60 A/B 操作说明 |
| 修改 | 相关 unit/integration tests | 请求 payload、配置接线、fingerprint 和 failed closed 校验 |

## 6. 实施步骤

1. 先增加失败测试：thinking disabled 时 payload 精确包含 provider 参数，enabled 时省略。
2. 增加 run_e2e 配置接线测试，证明 answer/judge 使用同一独立 QA model 和 thinking 选择。
3. 增加 identity 测试，证明 QA model 或 thinking 改变 fingerprint，冲突配置被拒绝。
4. 实现 `LLMAdapter`、`run_e2e_eval.py`、identity 和启动器配置传播。
5. 更新模板、README、frozen manifest 和现有测试环境字段。
6. 运行直接测试、全量 `uv` unittest、shell 语法、`compileall` 和 `git diff --check`。
7. 提交单一 commit，同步 GitCode 与远端 kit 后，使用隔离配置验证真实 `GLM-5.2` 请求。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试 | 预期 |
| --- | --- | --- | --- |
| thinking=false 未真正进入 payload | unit | answer/judge adapter binding test | 精确包含 disabled 参数 |
| thinking=true 被误注入 disabled | unit | adapter test | payload 不包含 thinking |
| Answer/Judge 错用 extraction model | unit | `_build_judge` test | 两个 adapter 都使用 QA model |
| thinking/model 未进入 fingerprint | unit | identity test | 任一变化都会修改 fingerprint |
| reasoning 与 disabled thinking 冲突 | unit | identity/run_e2e test | fail closed |
| 启动器未传播 QA model/thinking | integration | launcher contract test | `JUDGE_MODEL` 和 frozen run.env 正确 |
| 回归 | full | `uv` unittest discover | 全部通过 |

## 8. 验收与回滚

- 真实 provider 探测：`GLM-5.2` 在发送字面量 disabled thinking 后必须返回非空 content、
  `reasoning_content=null`、`completion_tokens_details.reasoning_tokens=0`。
- answer/judge business audit 必须记录模型 `GLM-5.2`、reasoning 为空及 thinking payload hash。
- 复用 52 个 source stores 的 rewrite off/on 两次 run 必须产生不同 method fingerprint，且均不新增
  ingest store。
- 回滚：停止对应 run，恢复上一 sealed release 和上一份 config.env；不迁移 RunStore、cache 或
  memory-store manifest。

## 9. 完成记录

- 实现已覆盖 adapter payload、run_e2e 配置接线、MethodManifest/fingerprint、launcher 冻结环境和 reasoning probe。
- `ANSWER_JUDGE_THINKING_ENABLED=false` 时，GLM-5.2 的 Answer/Judge payload 均发送
  `extra_body={"thinking":{"type":"disabled"}}`；同时设置非空
  `ANSWER_JUDGE_REASONING_EFFORT` 会在身份构建、worker 构造和 launcher 校验处 fail closed。
- Answer/Judge model、thinking 和 reasoning 已进入 `method_fingerprint`；部署、key、并发、RPM、cooldown 和 cache policy 未进入。
- 真实 provider 探测通过：`GLM-5.2` 返回 HTTP 200 和非空正文；baseline
  `reasoning_tokens=193`，发送字面量 `extra_body={"thinking":{"type":"disabled"}}` 后
  `reasoning_content=null`、`reasoning_tokens=0`。顶层 `thinking`、
  `enable_thinking=false` 和 `reasoning_effort=none` 均不生效；小写 `glm-5.2` 会被
  上游返回 HTTP 403，因此规范模型名为 `GLM-5.2`。Qwen 模型使用
  `enable_thinking=false`。
- 直接相关测试全部通过；全量 `uv` unittest 结果为 `Ran 270 tests`、`OK (skipped=9)`，跳过项均为 macOS 上不执行的 Linux launcher 测试。
- `compileall`、shell 语法检查和 `git diff --check` 通过。无遗留实现项；远端 A/B run 属于本 Phase 验收中的运行操作，按独立执行记录跟踪。
