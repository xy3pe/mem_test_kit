# Phase 10: Optional Reasoning Provider Compatibility

状态：implemented（2026-10-27）

## 1. 目标与范围

目标是让新测评框架支持不实现 `reasoning_effort` 的 OpenAI-compatible 模型，而不把该 provider
参数泄漏到请求、身份或最终校验中。

本轮具体用途：

- LLM upstream 使用 `https://azpro.xunxkj.cn/v1`。
- LLM 模型使用 `gpt-4o-mini`。
- Embedding 继续使用当前 run 的 `BAAI/bge-m3`、SiliconFlow endpoint、1024 维和既有并发配置。
- 在独立配置副本中验证连通性和 LLM Gateway response cache，不启动正式 run。

必须保持：

- `reasoning_effort/low` 等已有行为不变。
- 空值表示不在 chat completions payload 中发送 `reasoning_effort`。
- 空值作为显式方法选择进入 `method_fingerprint`，不能与 `low` 或 `high` 混用缓存和 resume。
- answer/judge audit、attempt validation 和 finalizer 接受配置为空的 reasoning 选择，并继续验证
  audit 与配置一致。
- Gateway 缓存仍由显式 cache profile 控制；provider/model/payload 不同的请求使用不同 canonical key。

非目标：

- 不修改 embedding 参数或 embedding cache。
- 不猜测 query rewrite 字段、prompt 或 token。
- 不启动、停止、恢复或发布远端 run。
- 不把 provider key 写入 Git、文档或日志。

## 2. 实现契约

配置字段继续使用 `EXTRACT_REASONING_EFFORT` 和 `ANSWER_JUDGE_REASONING_EFFORT`：

- 非空字符串：正常发送该值。
- 空字符串：identity 保存 `null`，业务层构造 `LLMRequest(reasoning_effort=None)`，Gateway 不注入字段。

启动器的 reasoning probe 只在这两个值至少一个非空时执行。无 reasoning 参数的模型仍会经过本地
Gateway health、样本 0 preflight（未跳过时）和正式业务请求验证。

## 3. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 修改 | `template/evaluation/configs/longmemeval_0804.yml` | 空环境值不再回退到 `low` |
| 修改 | `template/evaluation/control/identity.py` | 空 reasoning 配置映射为 `None` 并进入 identity |
| 修改 | `template/evaluation/scripts/run_e2e_eval.py` | answer/judge 空配置映射为 `None` |
| 修改 | `template/evaluation/control/finalize.py` | audit/finalize 支持并校验 `null` reasoning |
| 修改 | `template/runtime_tools/launch.sh` | 仅在配置了 reasoning 时执行 reasoning-token probe |
| 修改 | `config.env.example` | 说明空值语义 |
| 新增/修改 | identity、CLI、finalize 测试 | 覆盖空值、缓存键和最终校验 |

## 4. 测试门禁

- `ANSWER_JUDGE_REASONING_EFFORT=` 时 adapter 收到的值是 `None`。
- identity 中三个 chat stage 的 reasoning 为 `null`，且 fingerprint 与 `low` 不同。
- finalizer 接受配置为 `null` 且 audit 为 `null` 的 answer/judge，拒绝配置与 audit 不一致。
- 已有非空 reasoning 测试全部通过。
- 全量 `uv` unittest、shell 语法、`git diff --check` 和 Python compileall 通过。

## 5. 完成记录

- 远端直连 `https://azpro.xunxkj.cn/v1` + `gpt-4o-mini`：省略 reasoning 参数时 HTTP 200，
  返回模型 `gpt-4o-mini-2024-07-18`；发送 `reasoning_effort=low` 时 HTTP 400，provider 明确
  返回 `Unrecognized request argument supplied: reasoning_effort`。
- 空 reasoning 已从请求 payload 中省略，同时在 method identity/fingerprint 中保持为显式 `null`，
  不与 `low`、`high` 混用。
- 真实 provider 的隔离 Gateway cache probe 通过：首次请求 cache miss 且产生 1 次 upstream request；
  修改结构 UUID 后再次请求 cache hit，未增加 upstream request，并恢复当前 UUID。
- `uv` 全量 unittest：245 passed，9 skipped（仅 macOS 跳过的 Linux nightly launcher 用例）。
- Python compileall、相关 shell `bash -n` 和 `git diff --check` 均通过。
- 本阶段未启动、停止、恢复或修改任何正式 run；远端正在运行的 `20261027_deploy-smoke5_r1` 未受影响。

## 6. 回滚

恢复两个 reasoning 字段为原来的非空值即可回到原行为。代码不需要 provider 分支或兼容 shim。
