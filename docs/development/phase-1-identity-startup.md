# Phase 1: 四层身份与启动切换

状态：implemented

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.5、3.6、4.1、4.8、5.1-5.5 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 5 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 4、5、7 节。
- 前置 Phase：Phase 0 已完成 canonical serialization、method manifest、release identity、RunStore 和
  artifact primitives；12 个 unit tests 与 8 个 integration tests 通过。

## 2. 目标与不变量

- 目标：为 Phase 1 之后启动的新 run 建立 method、deployment、policy、state 四层身份，并用它驱动
  start、resume、launch 和 doctor。旧 run 不迁移、不双读，也不能被新启动器 resume。
- 必须保持的不变量：
  - method identity 只由方法语义、有效模型输入和显式 source allowlist 决定。
  - 相同 kit commit、SUT commit、release contract 和 deployment schema 生成相同 deployment id。
  - 并发、key 集合、key 状态、retry、timeout、cache reader/writer 不进入 method/deployment identity。
  - formal start 只在 kit working tree clean 时构建 release。
  - 部署目录由上游 SUT clone 与本地 evaluation/runtime overlay 组成，不要求整个部署目录 clean。
  - 实际部署的 SUT commit、evaluation overlay 和 runtime overlay 必须能对 identity 中记录的 source hashes 复验。
  - 旧 `RUN_FINGERPRINT`、`run_fingerprint`、`--fingerprint` 在同一 Phase 删除。
- 非目标：不实现业务 Model Access、双进程 Gateway 重构、response cache、RunStore Stage DAG、hot reload、
  Campaign Controller、旧 run migration 或运行中 release 更新。

## 3. 当前事实

- 正式入口：`start_nightly.sh -> template/runtime_tools/launch.sh -> run_affinity.py -> run_shard.sh`。
- `start_nightly.sh` 先确定上游 SUT commit，再 clone 到 `work/deploy/`，覆盖
  `template/evaluation` 和 `template/runtime_tools`，因此部署目录天然带有 overlay 差异。
- `launch.sh` 当前以单个 `--fingerprint` 参数比较 `run.env` 和 `runtime/manifest.txt`。
- `update_state.py` 当前把 `run_fingerprint` 写入 `nightly/state.json`。
- `doctor.sh` 当前只检查主机、依赖和服务，不核对 run identity 或 sealed deployment。
- Phase 0 `MethodManifest` 只有一个 prompt 和一个 chat model，无法表达 extract 与 answer/judge 的
  stage-specific 模型参数；Phase 1 必须将其改为按 stage 索引的映射。
- 远程 SUT commit `88ebf7b6a5f7cd28fbb0dd03cff4e15cd7a2a0f` 已核对以下 allowlist 路径真实存在：
  extractor、evolver、dedup、abstractor、associator、classifier、assembly、local API、retriever、
  fuser、discloser、query parser、OpenAI embedder、OpenAI LLM 和 config。

## 4. 设计与契约

### 4.1 接口和数据

Phase 1 使用一个 canonical `release_identity.json`，由
`template/evaluation/control/identity_cli.py` 生成和验证。文件包含：

```text
schema_version
created_at
release_identity:
  commit_sha                 # kit commit
  sut_commit_sha             # upstream SUT commit
  release_contract_sha256
method_manifest              # 完整 materialized manifest
method_fingerprint
deployment_contract          # 实际 listener 和非热更新部署 schema
runtime_deployment_id
runtime_policy:
  llm / embedding ProviderPolicy
runtime_policy_revisions:
  llm / embedding
runtime_state_snapshot       # 仅审计，不参与 resume
distribution_manifest        # evaluation/runtime overlay 的实际文件 SHA-256
```

`identity_cli.py` 提供四个薄命令：

```text
build        从 clean kit、staged deployment 和当前 non-secret config 生成 identity
fields       输出 start_nightly 所需 identity 字段
decide       比较 state 与 candidate，输出 resume/new_attempt/new_run/refuse 决策
verify       复验 SUT commit、method source、overlay source 和 deployment id
```

`start_nightly.sh` 只负责 clone、overlay、目录选择、调用 CLI 和后台启动；身份规则不写入 shell。

### 4.2 身份与 fingerprint

`method_fingerprint` 包含：

- dataset id/version 和 dataset SHA-256。
- protocol id/version 及当前 full-stack 参数：context mode、granularity、turn 上限、chunk、top-k、
  answer cutoffs、context order、RRF、rerank 和 metric。
- memory config SHA-256、`infer=true`、source retention 和 feature set。
- extract、answer、judge prompt spec；prompt hash 使用对应真实 prompt source bytes。
- 每个 stage 的 chat model、reasoning effort、temperature、effective token limit 和其他请求参数。
- embedding model、dimension、normalization 和请求参数。
- `request_contract_version`、stage 到 request profile 的映射。
- 显式 method source allowlist 的 materialized SHA-256。

`release_identity` 包含：

- clean kit Git commit。
- 上游 SUT commit。
- tracked deployment contract 与 method source allowlist 文件的 canonical hash。

`runtime_deployment_id` 包含 release identity 和实际 `DeploymentContract`。`DeploymentContract` 从
tracked JSON 契约读取 topology、processes、routes、listener role，并绑定当前实际 listener、runtime
config schema hash 和 cache schema hash。

`runtime_policy_revision` 为 LLM 与 embedding 分别计算。它包含并发、RPM/TPM、attempt、timeout、
backoff、cooldown、cache mode 和 opaque key-pool revision。key 值、key 状态、inflight 和 queue 不进入
method/deployment identity。

`runtime_state_snapshot` 只记录启动准备时的空 queue/inflight 状态，不参与 resume。

### 4.3 配置和热更新

本 Phase 不新增 secret 或热更新配置。非 secret 输入继续来自 `config.env`：

- 方法字段：`CHAT_MODEL`、两个 reasoning effort、token-limit switch、answer/judge max tokens、
  embedding model/dimension。
- 运行策略：`CHAT_CONCURRENCY`、`BGE_CONCURRENCY`、BGE RPM/TPM/scope、attempt 和 recovery 值。
- listener：`BGE_PORT`、`EXTRACT_CHAT_PORT`、`QA_CHAT_PORT` 和 Redis/ES/Milvus 标识仅进入 deployment
  contract，不进入 method fingerprint。

key 文件只用于确认配置存在，Phase 1 不读取 key 内容生成身份。动态 key 状态不会阻断 resume。

### 4.4 错误、重试和超时

- clean kit 检查失败、contract 未跟踪、SUT commit 不符、source 缺失、manifest schema 失败：
  启动前 fail closed，退出码非零。
- `running` state：拒绝新启动。
- 同一 method+deployment 且 state 为 `failed`：resume。
- 同一 method、不同 deployment：创建新 attempt，不复用旧 result。
- 不同 method：创建新 run。
- state 为 `complete`：不自动覆盖，提示使用新 label 或后续 Phase 的运行调度能力。
- 旧 state 缺少新身份：判为不可续跑。
- Phase 1 不改变业务请求重试和 timeout 行为。

### 4.5 状态、事务和恢复

`nightly/state.json` 至少保存：

```text
status, run_id, attempt_id, attempt_kind
commit, sut_commit, deploy, result, num_shards
method_fingerprint, runtime_deployment_id
llm_policy_revision, embedding_policy_revision
release_contract_sha256, identity_file
```

`launch.sh` 在写任何 frozen run 文件前执行 `identity_cli verify`：

1. 验证 deployment 的 SUT HEAD 等于 identity 的 `sut_commit_sha`。
2. 重新 materialize method allowlist 并重算 `method_fingerprint`。
3. 验证 distribution manifest 覆盖的 evaluation/runtime overlay 文件逐一匹配，且无未知 source 文件。
4. 重算 `runtime_deployment_id`。
5. 通过后才写 `run.env`、`runtime/identity.json`、`runtime/manifest.txt` 和 `code_hashes.txt`。

resume 时上述文件只校验，不覆盖。

### 4.6 迁移和删除

- 删除 `start_nightly.sh` 中 `METHOD_CODE_SHA`、`RUN_FINGERPRINT`、旧 state 判定和 `--fingerprint`。
- 删除 `launch.sh` 的 `--fingerprint` 参数、`RUN_FINGERPRINT` env 和旧 manifest 比较。
- 删除 `update_state.py` 的 `run_fingerprint` 写入。
- 重写 `tests/test_nightly_resume.py` 的旧 fingerprint 断言，不保留双字段测试。
- `runtime_tools` 仍是迁移期入口，但 Phase 1 只修改其 launch/state 包装职责。
- 旧运行中的 sealed deployment 不受影响；新启动器遇到旧 state 会拒绝 resume。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/control/__init__.py` | 导出 control 身份 API |
| 新增 | `template/evaluation/control/AGENTS.md` | control 模块边界和测试规则 |
| 新增 | `template/evaluation/control/identity.py` | 构造/验证四层身份、distribution manifest、resume 决策 |
| 新增 | `template/evaluation/control/identity_cli.py` | build/fields/decide/verify 薄 CLI |
| 新增 | `template/evaluation/configs/deployment_contract.json` | topology、processes、routes、listener roles 和 schema |
| 新增 | `template/evaluation/configs/method_sources.txt` | 显式方法 source allowlist |
| 修改 | `template/evaluation/contracts/specs.py` | stage-specific prompts/models、protocol parameters、release SUT commit |
| 修改 | `template/evaluation/contracts/runtime_identity.py` | release identity 纳入 SUT commit |
| 修改 | `template/evaluation/contracts/__init__.py` | 导出更新后的 contract API |
| 修改 | `template/evaluation/contracts/AGENTS.md` | 更新身份字段归属 |
| 修改 | `start_nightly.sh` | clean kit、staged release、identity build、resume/new attempt 选择 |
| 修改 | `template/runtime_tools/launch.sh` | identity verify、冻结 identity/manifest、移除旧 fingerprint |
| 修改 | `template/runtime_tools/update_state.py` | 写 run/attempt/四层身份字段 |
| 修改 | `doctor.sh` | 校验 state 与 sealed deployment identity |
| 修改 | `tests/unit/evaluation/contracts/test_method_manifest.py` | 适配 stage-specific manifest |
| 修改 | `tests/integration/evaluation/contracts/test_runtime_identity.py` | 适配 SUT commit |
| 修改 | `tests/test_nightly_resume.py` | 新身份、resume/new attempt 和旧 state 拒绝 |
| 新增 | `tests/unit/evaluation/control/test_identity.py` | method/deployment/policy 隔离和 resume 决策 |
| 新增 | `tests/integration/evaluation/control/test_identity_cli.py` | 临时 Git 的 build/verify/fields |
| 修改 | `README.md` | 新启动身份与 resume 运维说明 |

## 6. 实施步骤

1. 更新 contract schema，使 method manifest 能表达 stage-specific prompt/model 和 protocol 参数；
   release identity 纳入 SUT commit。
2. 先写 control unit/integration tests，覆盖身份隔离、clean kit、overlay 验证和 resume 决策。
3. 新增 deployment contract、method allowlist 和 `evaluation/control` 实现。
4. 修改 `start_nightly.sh`：先验证 clean kit，clone 到 staging，覆盖 overlay，生成 identity，再决定
   resume、new attempt 或 new run。
5. 修改 `launch.sh`：verify identity 后才冻结 run 文件；resume 只校验不覆盖。
6. 修改 `update_state.py` 和 `doctor.sh`。
7. 迁移 `tests/test_nightly_resume.py`，删除所有旧 fingerprint 路径。
8. 运行直接 unit/integration tests、shell syntax、全量 unittest；更新本节结果。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| reasoning、model、prompt、dataset 或 payload source 变化改变 method fingerprint；并发/key 状态不变 | unit | `python3 -m unittest tests.unit.evaluation.control.test_identity -v` | 身份是纯计算，可在临时目录精确验证 |
| clean kit 与 overlay 组合可 build/verify；source 缺失或 overlay 篡改失败 | integration | `python3 -m unittest tests.integration.evaluation.control.test_identity_cli -v` | 需要真实 Git、文件树和 CLI 边界 |
| SUT commit 和 deployment contract 改变 deployment id；policy 不改变它 | integration | `python3 -m unittest tests.integration.evaluation.contracts.test_runtime_identity -v` | 需要真实 Git contract hashing |
| resume 矩阵和旧 state fail closed | unit | `python3 -m unittest tests.unit.evaluation.control.test_identity -v` | state/identity 比较是纯函数 |
| launcher 拒绝缺失/不匹配 identity，resume 不覆盖 frozen files | integration | `python3 -m unittest discover -s tests -p 'test_nightly_resume.py' -v` | shell/Git/文件状态边界必须真实执行 |

Phase 收尾验证：

```bash
python3 -m unittest discover -s tests/unit/evaluation -v
python3 -m unittest discover -s tests/integration/evaluation -v
python3 -m unittest discover -s tests -v
for f in doctor.sh start_nightly.sh template/runtime_tools/*.sh; do bash -n "$f" || exit 1; done
```

## 8. 验收与回滚

- 行为验收：启动日志分别输出 kit commit、SUT commit、method、deployment 和两个 policy revision。
- 数据/状态验收：新 run 的 state、run.env、runtime identity 和 manifest 使用同一组 identity；resume
  不重写 frozen files；旧 state 被拒绝。
- 性能验收：不适用；phase 只增加启动前 hash 和一次 verify。
- 回滚：停止新启动路径并部署上一版 kit commit；Phase 1 生成的 run 不向后迁移。当前运行中的 sealed
  deployment 和旧 runtime 数据不修改。

## 9. 风险与未决事项

- 风险：method allowlist 漏掉影响 payload 的 SUT 或 evaluation 文件。缓解：采用已核对真实路径的保守
  allowlist，并用 distribution manifest 验证所有 overlay 文件；后续拆出 model_access 时继续细化。
- 风险：Phase 1 尚无 RunStore 状态 projection，run/attempt 仍由 state 文件和目录表达。缓解：本 Phase
  只冻结身份和恢复判定，Stage DAG 留给 Phase 5。
- 未决事项：无。

## 10. 实施结果

- 已完成 method/deployment/policy/state 四层身份、stage-specific method manifest、clean-kit + staged deploy 构建、sealed identity 复验和 resume 决策。
- `start_nightly.sh` 已删除 `METHOD_CODE_SHA`、`RUN_FINGERPRINT`、`--fingerprint` 和旧 state 判定；当前矩阵为同 method+deployment resume、同 method 不同 deployment 新 attempt、method 不同新 run。
- `launch.sh` 只接受 `--identity-file --run-id --attempt-id`，冻结 `runtime/identity.json`、`runtime/manifest.txt` 和 `runtime/code_hashes.txt`；resume 可调整分片数和 `--skip-preflight`，但不重写冻结文件。
- `doctor.sh` 对已有 state 同时执行 sealed deployment verify 和 state identity check，且保持只读。
- `tests/test_nightly_resume.py` 已迁移到新身份模型，覆盖 resume/new attempt/new run、旧 state 拒绝、dirty kit、sealed overlay 篡改和 worker 续跑。

本地验证：

```text
python3 -m unittest discover -s tests/unit/evaluation -v    # 16 passed
python3 -m unittest discover -s tests/integration/evaluation -v # 11 passed
bash -n start_nightly.sh doctor.sh template/runtime_tools/launch.sh # passed
python3 -m py_compile ...                                  # passed
```

当前执行机为 Darwin，`tests/test_nightly_resume.py` 因目标环境是 Linux 而按设计 skip；场景已写入测试，正式上线前仍需在 Mem2 Linux 主机执行该测试文件和完整 shell 回归。

上线约束：`start_nightly.sh` 现阶段要求 kit Git 工作区完全干净。本工作区仍有大量未提交 Phase 0/1 文件，因此完成 review 和 commit 前不会错误启动正式 run，也不会影响现有运行中的 sealed deployment。

待实现。
