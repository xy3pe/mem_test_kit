# Evaluation Contracts

`evaluation.contracts` 保存跨模块共享的纯 schema、canonical serialization 和身份计算。

## 边界

- 不执行网络、模型、SQLite、文件写入或时钟驱动的业务行为。
- 不 import `evaluation.control`、`model_access`、`storage`、SUT、metrics 或 Gateway。
- 不读取环境变量、运行配置或 secret；调用方把已校验数据传入。
- method 语义与 runtime/deployment policy 必须分开，不能重新合并成单一 fingerprint。
- 新增字段前先确认它属于 method、release、hot policy 或 state 中的哪一层。

## 文件

- `specs.py`：canonical JSON、typed errors 和共享 dataclass schema。
- `method_manifest.py`：method allowlist materialization 与 fingerprint。
- `runtime_identity.py`：clean Git release identity、deployment id 和 policy revision。
- `events.py`：event envelope、上下文和 secret guard。
- `benchmark.py`：canonical history/query、`ContextProfile`、query-first selected bundle。
- `task_protocol.py`：answer/judge/evaluate 的纯协议契约和 TaskBinding。
- `native_suts.py`：第三方固定 source commit、repository 与语义配置；不 import 原生 SDK 或执行 IO。
- `governance.py`：turn checkpoint key/status、content-policy incident、治理决策和 cleaned bundle schema。

## 测试

纯函数使用 `tests/unit/evaluation/contracts/`；Git CLI 边界使用
`tests/integration/evaluation/contracts/`。身份字段、canonical bytes 或 secret 过滤变更时必须
先补阻断测试。
