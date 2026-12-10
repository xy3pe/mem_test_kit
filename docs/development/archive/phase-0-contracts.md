# Phase 0: 契约、Schema 与测试骨架

状态：implemented

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.3、3.5、3.6、5.1-5.5、5.9 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 4 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3-10 节。
- 前置 Phase：无。Phase 0 只新增模块和测试，不接入正式运行路径。

## 2. 目标与不变量

- 目标：冻结 Phase 1-7 共用的 canonical serialization、method manifest、四层身份中前三层的纯契约、release identity、event schema、artifact 原子写和 RunStore 事务/lease primitives。
- 必须保持的不变量：
  - 相同 canonical 输入产生完全相同的 UTF-8 bytes 和 SHA-256。
  - method fingerprint 对 allowlist 内代码、method 语义和 request contract 敏感，对 retry/log/runtime 参数不敏感。
  - runtime deployment id 只依赖 clean Git commit、tracked deployment contract 和非热更新部署 schema，不依赖 key/runtime state。
  - formal release identity 在 dirty tree、未知 commit 或 contract 未跟踪/缺失时 fail closed。
  - artifact 内容通过临时文件、fsync 和同目录原子 rename 发布；发布的 hash 可重新验证。
  - event、artifact metadata 和 stage state 在同一 SQLite transaction 提交；任一步失败全部回滚。
  - lease 通过 token/epoch/expiry 校验；过期或被替换的 lease 不能提交 Stage。
- 非目标：
  - 不替换旧 `RUN_FINGERPRINT`、旧 manifest 或 `launch.sh`。
  - 不接入 runner、Harness、proxy、scheduler 或 formal run。
  - 不实现 Phase 2 的模型 call、Phase 3 的 Gateway、Phase 4 的 response cache。
  - 不迁移旧 run，不读取或修复旧 marker/artifact。
  - 不提前实现完整 Stage DAG、doctor replay 或 SUT reconcile。

## 3. 当前事实

- 当前正式入口：`start_nightly.sh -> template/runtime_tools/launch.sh -> run_affinity.py -> run_shard.sh`。
- 当前 fingerprint：`start_nightly.sh` 内单一 `RUN_FINGERPRINT`，包含 commit、evaluation 目录代码、endpoint、模型、reasoning、token 配置、存储地址和 attempt 配置。
- 当前状态真源：`nightly/state.json`、各 attempt 目录、shell marker 和日志；Phase 0 不改变这些路径。
- 当前 artifact helper：`template/evaluation/core/audit_artifacts.py` 提供 JSON/hash，但没有不可变原子写和 path traversal 防护。
- 当前没有 RunStore、event schema、release identity 或可复用 lease primitives。
- 与上游 `jiuwen_memory` 的边界：Phase 0 不读取、修改或 import `jiuwen_memory` 私有结构。

## 4. 设计与契约

### 4.1 canonical serialization 与 spec schema

`contracts/specs.py` 定义：

- `ContractError`：schema、hash、路径或身份验证失败的统一 typed error。
- `canonical_json_bytes(value)`：UTF-8、JSON object key 排序、紧凑分隔符、关闭 NaN；dataclass、Enum、tuple、set/frozenset 递归规范化；set 元素按 canonical JSON 排序。
- `canonical_sha256(value)`：对 canonical bytes 计算小写十六进制 SHA-256。
- `TokenLimit`：关闭限制时 effective 固定为 `upstream_default`；开启时必须是正整数。
- `DatasetSpec`、`ProtocolSpec`、`MemorySpec`、`PromptSpec`、`ChatModelSpec`、`EmbeddingModelSpec`：
  - 固定 dataset hash、协议、prompt hash、模型语义参数、sampling 参数和 effective token 语义。
- `MethodManifest`：上述 method 语义、`request_contract_version` 和 `path -> sha256:` code allowlist。
- `ExperimentSpec` 和 `RuntimeProfile`：只描述 run 输入与运行策略，不参与 method fingerprint。
- `DeploymentContract`：topology、process、route、listener、runtime config schema、cache schema。
- `ProviderPolicy`：provider 并发、RPM/TPM、attempt/timeout/backoff、cooldown、cache 和 opaque key-pool revision；不接受原始 key。
- `RuntimeStateSnapshot`：opaque key states、inflight、queue；只用于审计，不进入 deployment id。
- `StageStatus`、`ArtifactRef`、`StageState`、`StageResult`、`Lease`：存储和事件共用契约。
- 所有 hex hash 字段接受 64 位小写 SHA-256；非法 schema 在构造或显式校验时抛出 `ContractError`。

### 4.2 method manifest 与 fingerprint

`contracts/method_manifest.py` 定义：

- `materialize_method_sources(repo_root, allowlist_paths)`：
  - allowlist 必须是仓库相对 POSIX 路径。
  - 拒绝 absolute path、`..`、缺失文件和目录。
  - 对原始文件 bytes 计算 SHA-256，返回按 path 排序的 `{path: "sha256:<hex>"}`。
- `materialize_method_manifest(manifest, repo_root)`：用当前源码 hash 替换 manifest 的 code allowlist。
- `method_fingerprint(manifest)`：先验证 code allowlist 完整，再对完整 canonical manifest 计算 SHA-256。
- method manifest 不读取 runtime config、endpoint、key、并发、retry、timeout 或日志配置。

### 4.3 release identity 与运行身份

`contracts/runtime_identity.py` 定义：

- `ReleaseIdentity`：完整 commit SHA、tracked deployment contract hash、dirty=false。
- `resolve_release_identity(repo_root, contract_paths, expected_commit=None)`：
  - `git rev-parse --verify HEAD^{commit}` 获取完整 commit。
  - 提供 `expected_commit` 时必须等于 HEAD 且是已知 commit。
  - `git status --porcelain` 必须为空，untracked 文件也算 dirty。
  - contract path 必须由 `git ls-files --error-unmatch` 验证为 tracked。
  - 对 `{relative_path: sha256(file)}` 的 canonical bytes 计算 release contract hash。
  - 任意失败抛 `ReleaseIdentityError`。
- `runtime_deployment_id(release_identity, deployment_contract)`：
  - canonical 输入只包含 commit、release contract hash、deployment contract schema。
  - 不接受 key、runtime policy 或 runtime state 参数。
- `runtime_policy_revision(provider_policy)`：对显式 `ProviderPolicy` canonical hash；raw secret 没有字段可进入。
- 不允许把 untracked 文件、绝对路径、secret、key 数量/身份、inflight、queue 或 quota reset 写入 Git identity。

### 4.4 event schema

`contracts/events.py` 定义：

- `EventActor(str, Enum)`：`control | business | gateway`。
- `EventContext`：run 必填；shard/worker/sample/sample attempt/stage execution/session/stage/correlation 可选。
- `Event`：schema version、event id、event type、actor、occurred_at、context、payload。
- `serialize_event(event)`：返回 canonical UTF-8 bytes。
- 递归拒绝 payload 中的明文 `api_key`、`authorization`、`access_token`、`secret`、`password` 字段。
- Artifact 引用使用 `ArtifactRef`，hash 和 size 在 canonical event 中显式记录。

### 4.5 ArtifactStore

`storage/artifact_store.py` 定义：

- `ArtifactStore(root)`：root 必须固定；不接受运行中的任意 host path 写入 schema。
- `put_bytes(relative_path, data)`：
  - 拒绝 absolute path、空路径、`.`、`..`、反斜杠和 root 逃逸。
  - 在目标目录创建唯一 temp file。
  - write -> flush -> fsync(file) -> SHA-256 -> `os.replace` -> fsync(directory)。
  - 目标已存在时拒绝覆盖，保证 artifact 不可变。
  - 异常时删除 temp file。
- `put_json(relative_path, value)` 使用 canonical JSON，末尾仅补文件格式所需换行。
- `validate(ref)` 校验存在、size 和 SHA-256；不匹配抛 `ArtifactIntegrityError`。

### 4.6 RunStore transaction 与 lease

`storage/run_store.py` 使用 SQLite，定义：

- 表：`events`、`artifacts`、`stage_states`、`leases`。
- connection 设置：WAL、foreign keys、busy timeout 5000ms。
- `commit_stage(event, state, lease, now=None)`：
  - `BEGIN IMMEDIATE`。
  - 校验 lease 的 resource、owner、token、epoch 和 expiry。
  - INSERT event。
  - UPSERT artifact metadata。
  - UPSERT stage state。
  - COMMIT；任何异常 ROLLBACK。
- `acquire_lease(resource_id, owner_id, ttl_seconds, now=None)`：只允许获取未占用或已过期 lease；每次获取递增 epoch 并生成 opaque token。
- `get_stage_state(stage_execution_id)` 和 `get_event(event_id)` 用于 reopen 后验证。
- stage event 的 context 必须与 StageState 的 run/sample/stage execution/stage 一致。
- 本 Phase 只提供 primitives，不实现 scheduler、doctor replay、orphan 清理或 SUT reconcile。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `template/evaluation/contracts/__init__.py` | 导出稳定 contract API |
| 新增 | `template/evaluation/contracts/AGENTS.md` | 契约模块边界、禁止项和测试规则 |
| 新增 | `template/evaluation/contracts/specs.py` | canonical serialization、dataclass schema、typed errors |
| 新增 | `template/evaluation/contracts/method_manifest.py` | method source materialize、manifest、fingerprint |
| 新增 | `template/evaluation/contracts/runtime_identity.py` | clean release identity、deployment id、policy revision |
| 新增 | `template/evaluation/contracts/events.py` | event context/envelope、canonical serialization、secret guard |
| 新增 | `template/evaluation/storage/__init__.py` | 导出 ArtifactStore/RunStore |
| 新增 | `template/evaluation/storage/AGENTS.md` | 存储模块边界、事务/原子写规则 |
| 新增 | `template/evaluation/storage/artifact_store.py` | 不可变 artifact 原子写和校验 |
| 新增 | `template/evaluation/storage/run_store.py` | SQLite schema、event/state 事务、lease primitives |
| 新增 | `tests/unit/__init__.py` | 启用 unittest 递归发现 |
| 新增 | `tests/unit/evaluation/__init__.py` | 测试包层级 |
| 新增 | `tests/unit/evaluation/contracts/__init__.py` | contract 测试包 |
| 新增 | `tests/unit/evaluation/storage/__init__.py` | storage 测试包 |
| 新增 | `tests/unit/evaluation/contracts/test_specs.py` | canonical JSON 与 schema sentinel |
| 新增 | `tests/unit/evaluation/contracts/test_method_manifest.py` | allowlist、fingerprint 敏感性和缺失源 |
| 新增 | `tests/integration/__init__.py` | 启用集成测试包层级 |
| 新增 | `tests/integration/evaluation/__init__.py` | 集成测试子包 |
| 新增 | `tests/integration/evaluation/contracts/__init__.py` | Git identity 集成测试包 |
| 新增 | `tests/integration/evaluation/storage/__init__.py` | RunStore 集成测试包 |
| 新增 | `tests/integration/evaluation/contracts/test_runtime_identity.py` | clean release、dirty/unknown/untracked 拒绝、身份隔离 |
| 新增 | `tests/unit/evaluation/contracts/test_event_schema.py` | event canonical、artifact ref、secret 拒绝 |
| 新增 | `tests/unit/evaluation/storage/test_artifact_store.py` | 原子写、hash、不可覆盖、path guard |
| 新增 | `tests/integration/evaluation/storage/test_run_store.py` | 事件/state 同事务、reopen、rollback、lease epoch |
| 修改 | `docs/development/phase-0-contracts.md` | 完成后记录实施结果 |

不修改现有正式入口、旧 fingerprint、proxy、runner、配置模板或运行数据。

## 6. 实施步骤

1. 新增 contracts/storage package 和本地 `AGENTS.md`。
2. 在 `specs.py` 实现 canonical serializer、typed errors 和冻结 dataclass schema。
3. 实现 method source materialization 与 fingerprint。
4. 用临时 Git 仓库实现 clean release identity、contract hash 和 deployment id。
5. 实现 event schema 与 secret guard。
6. 实现 ArtifactStore 原子写、不可覆盖和完整校验。
7. 初始化 RunStore schema，实现 event/artifact/stage state 单事务提交和 lease primitives。
8. 先跑六个针对性测试文件，再跑全量 unittest。
9. 更新本指南为 `implemented`，记录实际偏离和测试结果。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| canonical JSON 对 mapping 顺序、set、dataclass 稳定；token sentinel 正确 | unit | `python3 -m unittest tests.unit.evaluation.contracts.test_specs -v` | 纯函数和 schema，无 IO |
| method source 缺失失败；payload code 改变 fingerprint；非 allowlist retry 代码不影响 | unit | `python3 -m unittest tests.unit.evaluation.contracts.test_method_manifest -v` | 临时文件可精确验证 allowlist 边界 |
| clean commit/contract 可复现；dirty、unknown、untracked contract 拒绝；key snapshot 不影响 deployment id | integration（临时 Git + 文件） | `python3 -m unittest tests.integration.evaluation.contracts.test_runtime_identity -v` | Git 状态必须通过真实 git CLI 验证 |
| event canonical 稳定、artifact ref 合法、secret 字段拒绝 | unit | `python3 -m unittest tests.unit.evaluation.contracts.test_event_schema -v` | serializer 是纯函数 |
| artifact 写后 hash/size 正确；不可覆盖；异常不留下 temp；path traversal 拒绝 | unit（临时目录） | `python3 -m unittest tests.unit.evaluation.storage.test_artifact_store -v` | 文件系统原子性需要真实同目录 rename |
| event/state 同事务；rollback；SQLite reopen；lease epoch/expiry | integration（临时 SQLite） | `python3 -m unittest tests.integration.evaluation.storage.test_run_store -v` | transaction 和 reopen 必须通过真实 SQLite 验证 |

Phase 收尾验证：

```bash
python3 -m unittest discover -s tests/unit/evaluation -v
python3 -m unittest discover -s tests -v
```

不增加 e2e、真实网络、真实 provider、旧 run migration 或正式启动测试，因为 Phase 0 不接入运行路径。

## 8. 验收与回滚

- 行为验收：新模块可从 `template.evaluation.contracts` 和 `template.evaluation.storage` 导入，现有正式入口完全未变。
- 数据/状态验收：canonical hash 可复现；release identity 在 dirty tree fail closed；artifact hash 可验证；event/state 可 reopen；stale lease 不能提交。
- 性能验收：不适用，Phase 0 不做吞吐门槛。
- 回滚：删除新增模块和测试；正式 run 未引用新模块，无需数据迁移。

## 9. 风险与未决事项

- 风险：过度设计 Phase 2-5 行为。缓解：只实现 schema、纯函数和最小 storage primitives，不接 runner/proxy。
- 风险：release identity 测试依赖 host Git 版本。缓解：只使用 `rev-parse`、`status --porcelain`、`ls-files` 和 `cat-file` 稳定命令。
- 风险：SQLite transaction API 提前固化过多。缓解：只冻结 event/artifact/stage state/lease 四张基础表。
- 未决事项：无。

## 10. 实施结果

已完成 contracts 与 storage 的第一版实现，未修改正式 runner、proxy、launch 或运行数据。

### 实际偏离

- Git commit 使用完整 40-64 位小写 Git object SHA 校验，不套用内容 hash 的固定 64 位规则；
  release contract、dataset、prompt、artifact 等 SHA-256 仍固定为 64 位小写十六进制。
- `ReleaseIdentity` 只表示 formal clean identity，构造 `dirty=true` 会直接失败。
- RunStore 的 lease resource 固定为 `stage_execution_id`；Phase 0 不提供通用 job lease 调度语义。

### 验证证据

```text
python3 -m unittest discover -s tests/unit/evaluation -v
12 tests, OK

python3 -m unittest discover -s tests/integration/evaluation -v
8 tests, OK

python3 -m unittest discover -s tests -v
75 tests, OK, 15 skipped (既有 Linux-only nightly tests)
```

- `python3 -m py_compile` 覆盖全部新增 Python 源码与测试，通过。
- `git diff --check` 通过。

### 遗留项

- Phase 1 负责将 release identity、method manifest 和 deployment id 接入启动、resume 与 doctor。
- Phase 5 负责把 Stage DAG、完整状态 projection、doctor replay 和 artifact lifecycle 接到 RunStore。
- Phase 0 不提供旧 run 迁移、兼容双读、网络、真实 provider 或 500 题验证。
