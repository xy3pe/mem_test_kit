# LongMemEval 工程结构与 Agent 开发约定

状态：canonical engineering structure。
上游架构：[longmemeval-final-architecture.md](longmemeval-final-architecture.md)。
实施顺序：[longmemeval-implementation-plan.md](longmemeval-implementation-plan.md)。

本文定义代码放在哪里、模块之间允许如何依赖，以及各级 `AGENTS.md` 应提供什么信息。
目标不是一次性重排现有代码，而是让 Phase 0-7 的每次改动都有唯一归属，避免
`core`、`runtime_tools` 和根级 shell 再次变成职责混合区。

## 1. 设计原则

1. 先保持当前可运行路径，再在对应 Phase 迁移；不为旧路径增加兼容 shim。
2. 新能力进入明确模块，不继续堆进 `template/evaluation/core` 或 `template/runtime_tools`。
3. 入口层只做参数解析、装配和退出码，不写业务规则。
4. 跨模块协议放在 `evaluation/contracts`，协议对象不执行 IO、不读取配置、不调用模型。
5. Gateway 与评测控制面严格分离。Gateway 不读取 prompt、不判断 stage、不修改 payload。
6. 运行时数据、密钥、cache、SQLite、日志和 artifact 不进入 Git。
7. 目录在第一次出现真实代码时创建，不预建空实现包；`AGENTS.md` 可以先于实现存在。

## 2. 当前结构

```text
.
├── AGENTS.md                 # Agent 项目入口
├── docs/                     # canonical 架构、实施和工程约定
├── mem2-lme                  # 当前统一运维入口
├── *.sh                      # 部署、启动、状态、报告等包装脚本
├── template/
│   ├── evaluation/
│   │   ├── contracts/       # schema、identity、event、canonical serialization
│   │   ├── control/         # Run/Stage/Scheduler/Campaign/finalize/doctor
│   │   ├── model_access/    # business attempt、payload、timeout 和错误语义
│   │   ├── storage/         # ArtifactStore、RunStore、canonical freeze
│   │   ├── sut/             # JiuwenMemory/第三方 adapter、observer 和后端测量
│   │   ├── benchmark/       # 数据集适配和稳定 sample 映射
│   │   ├── metrics/         # IR、Answer/Judge、prompt 和 run summary
│   │   └── scripts/         # evalctl、scheduler_worker 和评测入口
│   ├── gateway/             # LLM/BGE Gateway、key pool、admission 和 cache
│   └── runtime_tools/       # sealed launch/finalize 薄包装、state、发布和诊断
├── tests/                   # unit/integration/e2e 分层回归
├── infra/                   # Docker/基础设施配置
└── mem2-run-health/          # 项目本地只读运行健康检查 skill
```

当前边界：

- 新正式 run 的调度状态只写 RunStore；shell 不再用 completion marker 推断 sample 成败。
- `evaluation/core` 只保留迁移期评测实现，新控制面逻辑不进入该目录。
- `runtime_tools` 只保留 sealed launcher/finalizer 包装、state 投影、发布打包和诊断。
- 新增测试优先放入 `tests/unit/` 和 `tests/integration/` 的镜像模块目录。

## 3. 目标结构

本地日评控制台由 `local-mini8/console.py` 装配 HTTP 入口，`local-mini8/console-ui/` 显示任务与报告。任务编排与有效参数组装归 `evaluation/control`，分数及报告继续由原日评链路生成。
存储浏览器通过 control 读取任务的封存快照和日志。物理查询由 SUT 层按运行分配的范围、索引和集合执行。
任务管理按任务 ID 关联存储与单次报告。两个任务的报告对比读取其封存日报，使用 `local-mini8/daily_summary.py` 的汇总算法与 HTML 模板。

记忆方案以原生 YAML 按内容摘要存储。工作台索引记录名称、版本、评测档位、接入方式和模型预设。启动时冻结每个目标选中的 YAML，运行和报告通过同一 SHA-256 识别快照。报告配置详情读取任务归档，生成可离线查看的只读画布。

```text
.
├── AGENTS.md
├── docs/
│   ├── AGENTS.md
│   ├── architecture/
│   └── development/      # Phase 开发指南、完备性门禁和最小充分测试
├── template/
│   ├── AGENTS.md
│   ├── evaluation/
│   │   ├── AGENTS.md
│   │   ├── contracts/       # ExperimentSpec、MethodManifest、identity、event schema
│   │   ├── control/         # Campaign、Run、Stage、resume、doctor、scheduler
│   │   │                    # 以及 memory store retention、inventory 和人工删除
│   │   │   └── campaign.py  # 多 run admission、worker budget、公平性和汇总
│   │   ├── model_access/    # 业务 attempt、timeout、backoff、payload、stage 映射
│   │   ├── storage/         # ArtifactStore、RunStore、SQLite transaction/lease
│   │   ├── sut/             # jiuwen-memory adapter、observer 和结果采集
│   │   │                    # 以及 Redis/ES/Milvus memory store 只读测量
│   │   ├── benchmark/       # 数据集解析和稳定样本映射
│   │   ├── metrics/         # Answer/Judge、IR/performance/session 指标
│   │   ├── configs/         # 脱敏配置模板与方法参数
│   │   ├── scripts/         # 薄 Python CLI 入口
│   │   └── smoke_test/
│   ├── gateway/
│   │   ├── AGENTS.md
│   │   ├── shared.py        # request/response、metrics 公共契约
│   │   ├── config.py        # provider policy、token pool config 和 hot reload
│   │   ├── runtime.py       # key pool、lease、admission、rate window、drain
│   │   ├── llm_gateway.py
│   │   ├── embedding_gateway.py
│   │   ├── response_cache.py
│   │   ├── cache_profiles.py
│   │   └── cache_metrics.py
│   └── runtime_tools/       # 迁移期存量实现，只减不增
├── tests/
│   ├── AGENTS.md
│   ├── unit/
│   ├── integration/
│   └── e2e/
├── infra/
│   └── AGENTS.md
├── mem2-run-health/
│   ├── SKILL.md             # 项目本地触发规则，不安装为全局 skill
│   └── scripts/
└── *.sh                     # 仅作为 CLI 包装和发布入口
```

目录创建顺序：

- Phase 0：`evaluation/contracts`、`evaluation/storage`。
- Phase 1-2：`evaluation/control` 的第一部分、`evaluation/model_access`。
- Phase 3-4：`gateway`。
- Phase 5：完成 `evaluation/sut`、`evaluation/control` 和 `evaluation/storage` 的主体迁移。
- Phase 6-7：继续扩展 `evaluation/control`、`evaluation/metrics` 和 `evaluation/scripts`。

## 4. 依赖方向

允许：

```text
scripts -> control -> model_access / sut / storage / benchmark / metrics
control -> contracts
model_access -> contracts
storage -> contracts
sut -> contracts
benchmark -> contracts
metrics -> contracts
gateway -> gateway shared/protocol only
root shell -> scripts CLI
```

禁止：

- `gateway` import `evaluation.control`、`evaluation.model_access`、`benchmark`、`metrics` 或 `sut`。
- `contracts` import 具体业务模块、provider SDK、SQLite 实现或 HTTP server。
- `benchmark` 调用 LLM、Gateway、RunStore 或修改 SUT。
- `metrics` 管理重试、key、cache 或 stage checkpoint。
- `model_access` 直接轮询 API key 或访问 upstream endpoint；它只调用本地 Gateway。
- `control.campaign` 管理 provider key、计算上游并发或在每个 run 内创建独立 Gateway。
- `runtime_tools` 新增业务模型调用或长期协议逻辑。
- 业务代码依赖具体入口脚本的文件 marker 作为状态真源。

## 5. 文件归属

| 内容 | 目标位置 |
| --- | --- |
| schema、canonical serialization、identity、event 类型 | `evaluation/contracts/` |
| Campaign/Run/Sample/Stage 编排、resume、doctor、scheduler | `evaluation/control/` |
| prompt payload、业务重试、timeout、错误语义 | `evaluation/model_access/` |
| Artifact 原子写、SQLite RunStore、lease | `evaluation/storage/` |
| JiuwenMemory/第三方原生 API 适配和 observer | `evaluation/sut/` |
| 原生服务 receipt/source/observation SQLite journal | `evaluation/storage/` |
| 第三方模型 provider seam 的 attempt/usage 观测 | `evaluation/model_access/` |
| SUT memory store manifest、Redis/ES/Milvus 只读测量 | `evaluation/sut/` |
| memory store 保留、active 保护、人工删除和 deletion audit | `evaluation/control/` |
| 数据集读取和样本 ID 映射 | `evaluation/benchmark/` |
| IR、QA、session、性能指标 | `evaluation/metrics/` |
| CLI 参数和组件装配 | `evaluation/scripts/` |
| key pool、准入、rate limit、单次转发 | `gateway/` |
| response cache 和 cache key canonicalization | `gateway/` |
| 根级生命周期包装、系统服务入口 | 根目录 shell |
| 临时迁移期存量工具 | `runtime_tools/`，只减不增 |

## 6. AGENTS.md 层级

层级设计参考 `jiuwen_memory` 的根入口、模块级 `AGENTS.md` 和 docs 分工：根文件提供
全局地图，模块文件提供当前实现与本地不变量，canonical 文档承载跨模块决策和设计。
本仓库不复制其提交拆分流程；这里仍按实施 Phase 和最小改动交付。

```text
AGENTS.md
  项目入口：目录地图、命令、架构不变量、测试与交付规则

docs/AGENTS.md
  文档权威等级、canonical/history 边界、更新与归档规则

docs/development/AGENTS.md
  Phase 指南状态机、完备性检查和最小充分测试规则

template/AGENTS.md
  evaluation 与 gateway 的边界、runtime_tools 退出规则、依赖方向

template/evaluation/AGENTS.md
  评测控制面的模块地图和文件落位

template/evaluation/<module>/AGENTS.md
  模块目标、当前实现、行为铁律、输入输出、测试和禁止项

template/evaluation/configs/AGENTS.md
  方法论字段与运维字段分离、secret、默认值和 fingerprint 规则

template/gateway/AGENTS.md
  Gateway 只做单次转发、调度和缓存；禁止业务语义

template/runtime_tools/AGENTS.md
  迁移期存量清单、允许修改范围和删除条件

tests/AGENTS.md
  测试分层、路径映射、真实网络/外部服务规则

infra/AGENTS.md
  基础设施边界、密钥和运行时状态规则
```

`AGENTS.md` 只写稳定约束和当前实现入口，不复制完整架构文档。架构变化先更新
canonical 文档，再同步模块 `AGENTS.md`。

## 7. Phase 迁移规则

每个 Phase 开始前：

1. 在本文和模块 `AGENTS.md` 中确认目标文件归属。
2. 在该 Phase 的 PR 中创建真实模块目录和测试。
3. 更新所有 import 和启动入口，不保留旧文件 shim。
4. 同一 PR 删除被替代的旧路径、旧配置和旧测试。
5. 更新实施计划和对应模块 `AGENTS.md`。

`template/runtime_tools` 的删除条件：

- LLM/BGE Gateway 已迁移到 `template/gateway`。
- Scheduler、finalize、state 和 doctor 已迁移到 `evaluation/control`、`storage` 或根级 CLI。
- 根脚本只调用新 CLI，不再依赖 `runtime_tools` 内部文件。
- 迁移完成后的同一 Phase 删除旧实现，不保留重导出层。

## 8. 测试组织

目标测试路径镜像源码：

```text
template/evaluation/contracts/specs.py -> tests/unit/evaluation/test_specs.py
template/evaluation/model_access/llm_call.py -> tests/unit/model_access/test_llm_call.py
template/evaluation/sut/memory_store_inventory.py -> tests/unit/evaluation/sut/test_memory_store_inventory.py
template/evaluation/control/memory_store_lifecycle.py -> tests/integration/evaluation/control/test_memory_store_lifecycle.py
template/gateway/runtime.py -> tests/unit/gateway/test_runtime.py
```

- `tests/unit/`：纯函数、schema、状态机，不访问网络或外部服务。
- `tests/integration/`：跨模块，使用 mock upstream、临时目录和进程内 SQLite。
- `tests/e2e/`：真实 CLI、真实本地 Gateway、真实服务编排；默认不进入快速单测。
- 现有平铺测试在对应 Phase 迁移，不保留重复副本。
- 新建测试必须能证明一个架构不变量，不能只验证实现细节。

## 9. Agent 工作流

1. 先读根 `AGENTS.md` 和当前目录最近的 `AGENTS.md`。
2. 读 canonical 架构和实施计划中对应章节。
3. 用 `rg` 定位现有实现、调用方和测试。
4. 先写最小纵切实现和阻断测试，再扩展。
5. 修改跨模块边界时，同 PR 更新架构、实施计划、`AGENTS.md` 和测试。
6. 完成后运行最小相关测试，再运行全量 unittest；仅文档改动运行 Markdown 检查。

架构 Phase 必须以 `docs/development/phase-N-<slug>.md` 作为执行入口。指南达到 `ready` 前只做
调查和方案收敛，不写实现；实现偏离指南时先修正指南。测试计划按风险选择最小充分层级，不把
全量回归当作替代针对性验证的手段。

## 10. 完成检查

- 新文件在唯一归属目录。
- 没有新增反向依赖或隐藏 import。
- 没有把业务 retry、prompt 或 stage 语义放进 Gateway。
- 没有第三套状态源。
- 没有旧入口 shim 或双重读取。
- `AGENTS.md`、canonical 文档、代码和测试描述一致。
- 运行数据、密钥和临时材料没有进入 Git。
