# Mem2 Evaluation Control Plane

评测控制面负责 sample 生命周期、模型业务 attempt、artifact、指标和评测 CLI。它不负责
provider key 调度或 upstream 转发，这些属于 Gateway。

## 目标模块地图

| 模块 | 职责 | 当前状态 |
| --- | --- | --- |
| `contracts/` | schema、method/runtime identity、event、canonical serialization | Phase 0 创建 |
| `control/` | Campaign/Run/Stage/Resume/Doctor/Scheduler/finalize、memory store retention/人工删除 | Phase 1 起逐步创建 |
| `model_access/` | attempt、payload、timeout、backoff、错误语义和业务审计 | Phase 2 创建 |
| `storage/` | ArtifactStore、RunStore、SQLite transaction 和 lease | Phase 0 创建 |
| `sut/` | jiuwen-memory 公共 API adapter、observer 和 memory store 只读测量 | Phase 5 完成 |
| `benchmark/` | 数据集读取、稳定 sample/session 映射 | 已有实现 |
| `metrics/` | IR、QA、session 和性能指标 | 已有实现 |
| `configs/` | 脱敏配置模板和方法参数 | 已有实现 |
| `scripts/` | 薄 Python CLI 和组件装配 | 已有实现 |
| `smoke_test/` | 独立评测 smoke fixture 和测试 | 已有实现 |
| `core/` | 迁移期混合实现 | 只减不增 |

## 依赖方向

```text
scripts -> control -> model_access / sut / storage / benchmark / metrics
all business modules -> contracts
```

- `metrics` 只计算指标，不管理 retry、key、cache、lease 或 stage checkpoint。
- `benchmark` 不调用模型、Gateway、SUT 或 RunStore。
- `model_access` 不直接访问 provider 或 key pool，只调用本地 Gateway。
- `storage` 不推断评测语义；方法身份、stage 名和 artifact schema 由 `contracts` 定义。
- `control.campaign` 可以限制 active run 和每 run worker，但所有 run 必须共享同一 LLM/BGE Gateway 总容量。
- memory store manifest 是成员真源；inventory 和 delete audit 是派生观测/事件，不建立 catalog 状态库。
- memory store 可被多个 run 引用；删除保护必须检查所有 active consumer，而不只检查创建者。
- 召回链路依赖 Redis KV 物化 MemoryUnit；保留 memory store 时必须包含 Redis，不得只保留 ES/Milvus。
- `scripts` 只解析参数、装配组件和返回退出码，不实现业务规则。

## 行为约束

- 一个 business attempt 只发一次本地 Gateway 请求；重试由业务层显式执行。
- 429 rate/quota、401/403 auth、5xx/network、empty output 和 parse failure 必须按最终架构的错误矩阵处理。
- method fingerprint 只包含影响方法论和模型输入/输出语义的变量；并发、key、cache 和 timeout 不进入。
- formal、probe、replay 的结果目录、报告和成功 marker 必须隔离。
- artifact file + hash 是内容真源；RunStore state projection 是正常恢复读路径。
- 不新增文件 marker 状态源、旧 fingerprint 双读或 runtime_tools 兼容 shim。

## 测试

- 新测试按 `tests/unit/evaluation/<module>/`、`tests/integration/...`、`tests/e2e/...` 放置。
- Gateway 使用 mock upstream，RunStore 使用临时 SQLite，SUT 默认使用 fake API。
- 修改 stage 映射、错误矩阵、fingerprint 或 artifact commit 时必须有对应不变量测试。
- 测试统一通过根 `AGENTS.md` 的 `uv_test` 运行；不直接调用宿主机 `python3` 或 `pytest`。
- 当前存量 smoke 使用 `uv_test python -m pytest template/evaluation/smoke_test`；全量 unittest
  从仓库根使用 `uv_test python -m unittest discover -s tests -v` 运行。
