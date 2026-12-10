# Mem2 Evaluation Kit 全景工程整改设计方案

状态：canonical engineering overhaul blueprint（已确认执行）。
对标参考：同组织 `agent-memory` 工程规范（顶层多包物理隔离、`pyproject.toml` + `ruff` + `pytest` + `conftest` 内存夹具、`.codecheck.cfg`、`AGENTS.md` 三层体系、`docs/specs` + `docs/features` 双向同步、`.githooks/pre-commit`）及业界工程实践。
配套规范：[编码与工程规范](coding-standards.md)、[工程结构与 Agent 开发约定](engineering-structure.md)、[最终目标架构](longmemeval-final-architecture.md)。

> 文档权威约定：新代码归属、编码红线与 Stage 0–5 迁移路径以本文和 [编码与工程规范](coding-standards.md) 为准；历史目录过渡边界参考 [engineering-structure.md](engineering-structure.md)，后者在 Stage 4 完成后合并收口。

---

## 1. 背景与现状诊断

经过三代演进（LongMemEval 远程夜跑套件 → 多数据集 Canonical 控制面 → 每日评测与 Web 工作台），仓库积累了显著的结构性技术债（基线实测：**454 个 `.py` 共 150,414 行、70 个 `.py` 超 600 行、94 处 `sys.path`/`importlib` 绕道、479 处非测试 `os.environ` 直读、133 处非测试 `print()`**），必须进行一次彻底、系统且分阶段零停机的工程整改：

1. **三代目录并存、职责错位且存在未清点遗留**：
   - 第一代遗留套件（根目录 `mem2-lme` + 11 个 `*.sh`、`template/runtime_tools/`、`template/evaluation/core/`、`template/bootstrap_bootstrap/`、`template/locomo/`）尚未彻底收口或归档；
   - 第二代核心控制面 `template/evaluation/control/` 被塞入 45+ 文件，底层调度内核（Scheduler / Stage / Doctor / Lifecycle）与 15+ 上层控制台业务（`daily_console.py`、`daily_trigger.py`、`console_*.py`、`canvas_features.py`、`native_profiles.py`）混在一起，且已出现 2 条内核反向依赖 `local-mini8`（`console_ops.py -> daily_prune`、`daily_console.py -> backend_container`）；
   - 第三代现行生产主力仍使用临时实验名 `local-mini8/`，承载了日评执行器、报告生成引擎、竞品评测、MCP 宿主、临时 Docker 容器与整个 Web 工作台，且目录内混入了历史报告 `local-mini8/reports/` 与测试文件 `test_response_transport.py`。
2. **巨型单体文件（God Files）泛滥**：
   - 生产代码超 600 行与前端超 450/400 行的高频核心文件：`daily_report.py`（6,586 行）、`console.css`（3,760 行）、`daily_trigger.py`（3,531 行）、`console.js`（3,010 行）、`daily_runner.py`（2,873 行）、`daily_summary.py`（2,762 行）、`memory-inspector.js`（2,486 行）、`daily_diff.py`（2,089 行）、`gateway/runtime.py`（2,007 行）、`canonical_job_worker.py`（1,989 行）、`canonical_launcher.py`（1,810 行）、`console.py`（1,708 行）、`daily_console.py`（1,645 行）、`console_profiles.py`（1,612 行）、`run_store.py`（1,603 行）、`explorer/app.js`（1,407 行）、`profile-workbench.js`（1,358 行）、`run.py`（1,354 行）。
3. **重复实现、非标准导入与外部依赖紧耦合**：
   - 此前根目录无 `pyproject.toml`，到处依赖 `sys.path.insert`（94 处）绕道导入；
   - `_sha256_file`、`atomic_write_json`、`_short_repo_label`、时区与耗时格式化、4 份 HTML 报告主题 CSS/JS 在多处各自复制；
   - 单元测试与 `JiuwenMemory` 远程 GitCode 依赖耦合，导致 CI 难以离线秒级跑完单元回归；
   - 多代配置模型叠加并存，部分配置与文档硬编码了真实远端主机 IP。
4. **自动化质量门禁、文档体系与运维治理缺口**：
   - 缺乏统一的 `ruff` / `mypy` / `.codecheck.cfg` / 依赖方向 AST 校验 / 文件规模棘轮（ratchet）/ CI 自动化门禁；
   - `docs/development/` 累计 74+ 份 `phase-*.md`，缺少归档边界与 `specs/SNN`、`features/FNN` 的稳定分工；
   - 远端主机曾存在双份代码目录、无孤儿进程自动回收机制、无自动化磁盘留存裁剪策略。

---

## 2. 目标目录架构与功能物理隔离

对标 `agent-memory` 的 **顶层多包隔离布局**（无 `src/` 套壳，支持标准 `pip/uv` 可编辑安装与 `package-data` 静态资源打包），将全仓收敛为 **3 个边界清晰的顶层 Python 包 + 标准化配套目录**：

```text
mem_test_kit/
├── pyproject.toml                       # 唯一依赖、包发现、package-data、CLI、ruff、mypy、pytest、uv 镜像
├── uv.lock                              # 锁定依赖版本，消除宿主机环境漂移
├── .codecheck.cfg                       # 对齐 openLiBing CodeCheck 排除配置
├── .editorconfig                        # 统一编码、换行符与缩进
├── .githooks/pre-commit                 # 本地语法/架构快检 + 文档双向同步钩子
├── .github/workflows/ci.yml             # PR 自动质量门禁（静态 + 架构 + 离线单测）
├── AGENTS.md                            # 项目唯一总入口（<= 180 行）
├── README.md                            # 项目简介与快速上手
├── config.env.example                   # 脱敏环境模板
│
├── mem_eval/                            # 【顶层包 1】评测内核（纯净、可复用、零 Web/UI 依赖）
│   ├── AGENTS.md
│   ├── common/                          #   【层 1】共享基座（零业务依赖）
│   │   ├── contracts/                   #     强类型 schema、identity、event、canonical JSON
│   │   ├── ports.py                     #     核心 Protocol/ABC（SUTAdapter/BenchmarkSource/GatewayClient/RunStore）
│   │   ├── settings.py                  #     统一强类型配置加载与依赖注入（收敛 os.environ）
│   │   ├── errors.py                    #     统一异常体系与可重试/不可重试分类
│   │   ├── hashing.py                   #     唯一 sha256_file / canonical_sha256 实现
│   │   ├── atomic_io.py                 #     唯一原子文件读写 + flock 封装
│   │   ├── timefmt.py                   #     唯一时区（Asia/Shanghai）与耗时格式化
│   │   ├── repo_url.py                  #     唯一仓库短名 / ref 规范化
│   │   └── logging_utils.py             #     结构化日志（含 run_id/task_id/correlation_id）与凭据脱敏
│   ├── benchmark/                       #   【层 2】数据集适配、题型映射、采样与冻结（零 LLM/SUT）
│   │   ├── sources/                     #     longmemeval / locomo / personamem / beam / daily_v1_catalog
│   │   ├── task_family.py
│   │   ├── selection.py                 #     query-first & targeted 选择算法
│   │   └── registry.py                  #     SourceRegistry & parse/materialize 唯一入口
│   ├── storage/                         #   【层 2】RunStore(SQLite WAL + user_version)、ArtifactStore、lease、journal
│   ├── model_access/                    #   【层 2】business attempt、retry/backoff、prompt/protocol、audit
│   ├── sut/                             #   【层 2】JiuwenMemory 与竞品统一 Adapter、observer、后端探测
│   ├── metrics/                         #   【层 2】IR / QA / Latency / Cache 纯指标计算
│   └── engine/                          #   【层 3】执行引擎（仅留纯内核调度，不含任何控制台逻辑）
│       ├── scheduler.py                 #     History/Query DAG 调度器与 worker 池
│       ├── launcher.py                  #     CanonicalLauncher、冻结校验、artifact 物化
│       ├── store_lifecycle.py           #     memory store 保留/复用/回收、history_store_cache
│       ├── doctor.py                    #     一致性修复、event replay、cache_doctor
│       └── workers/                     #     agent_memory_worker、competitor_worker
│
├── mem_eval_gateway/                    # 【顶层包 2】独立双进程网关（物理隔离，零业务耦合）
│   ├── AGENTS.md
│   ├── shared.py                        #   请求/响应协议与指标契约
│   ├── config.py                        #   provider policy、key pool、热更新
│   ├── runtime.py                       #   lease、admission、rate limit、单次转发
│   ├── llm_gateway.py
│   ├── embedding_gateway.py
│   └── cache/                           #   response_cache、cache_profiles、cache_metrics
│
├── mem_eval_workbench/                  # 【顶层包 3】接入形态：日评编排 + 报告引擎 + HTTP/MCP 工作台 + CLI
│   ├── AGENTS.md
│   ├── daily/                           #   【日评编排】（取代原 local-mini8/ 后端脚本）
│   │   ├── runner.py                    #     批量执行、时间盒优雅截断
│   │   ├── suite_config.py              #     daily_suite.yml schema 解析与装配
│   │   ├── sut_source.py                #     Git / PR / Fork 隔离 checkout
│   │   ├── backend_container.py         #     ephemeral-docker 生命周期、直连 IP、ES 水位
│   │   └── retention.py                 #     自动化磁盘留存裁剪（worker 日志/快照 LRU/孤儿进程回收）
│   ├── reporting/                       #   【报告引擎】（拆解 daily_report / summary / diff / trend）
│   │   ├── aggregator.py                #     题目/延迟/Token/缓存统计聚合
│   │   ├── markdown.py                  #     Markdown 渲染
│   │   ├── html.py                      #     HTML 报告渲染
│   │   ├── diff.py                      #     同题配对 Diff（原 daily_diff.py）
│   │   ├── summary.py                   #     当日多目标汇总（原 daily_summary.py）
│   │   ├── trend.py                     #     跨天趋势构建与 HTML（原 daily_trend_html.py）
│   │   ├── migrations.py                #     历史旧版报告 JSON 只读兼容集中出口
│   │   └── assets/                      #     外置 report.css / report.js（零内嵌千行字符串）
│   ├── server/                          #   【HTTP 工作台】（拆解 console.py + daily_trigger.py + daily_console.py）
│   │   ├── app.py                       #     声明式路由装配、统一中间件（request_id/gzip/etag/origin/CSP/错误映射）
│   │   ├── routes/                      #     tasks / daily / profiles / eval_sets / storage / ops / health
│   │   └── services/                    #     task / schedule / profile / sampling / env / explorer / ops
│   ├── mcp/                             #   【MCP 接入形态】（收编 daily_mcp_host.py + mcp_services.py）
│   ├── frontend/                        #   【Web 前端】（原生 ES Modules，零 Node 构建链）
│   │   ├── index.html
│   │   ├── styles/                      #     tokens / base / layout / components / pages / canvas
│   │   ├── js/                          #     main.js + core/ + pages/ + components/
│   │   └── explorer/                    #     存储浏览器子视图
│   └── cli/                             #   【薄 CLI 入口】（注册至 pyproject.toml [project.scripts]）
│       ├── eval_cli.py                  #     mem-eval
│       ├── daily_cli.py                 #     mem-daily
│       └── workbench_cli.py             #     mem-workbench
│
├── configs/                             # 脱敏配置模板（sampling/、suites/、memory/、profiles/、environments.example.yml）
├── datasets/                            # 轻量化 canonical 目录索引（大文件不入 Git）
├── deploy/                              # 部署与基础设施资产（Dockerfiles、compose、backend entrypoint、systemd/nginx、release.sh）
├── skills/                              # 项目本地 Skill 收拢目录（或过渡保留 mem2-eval-launch-gate/ 与 mem2-run-health/）
├── scripts/                             # 极简研发/运维包装脚本（check.sh，严禁写业务逻辑）
├── tests/                               # 100% 镜像三顶层包（统一 pytest 运行，原生兼容 unittest）
│   ├── conftest.py                      #   AST 并发锁、日志/环境隔离、内存 Fake 夹具（零外网）
│   ├── architecture/                    #   依赖边界、文件规模 ratchet、禁 sys.path、密钥与前端卫生检查
│   ├── unit/
│   ├── integration/
│   └── e2e/
└── docs/                                # 对齐 agent-memory 文档体系
    ├── AGENTS.md
    ├── architecture/                    #   总架构、目录规范、编码规范（canonical）
    ├── specs/                           #   SNN-*.md 跨模块稳定契约（只写契约与不变量）
    ├── features/                        #   FNN-*.md 特性设计、决策与拒绝方案
    ├── development/                     #   当前活跃 Phase 指南；历史 Phase 0–73 迁入 development/archive/
    └── research/                        #   数据集调研与专题分析
```

### 2.1 全仓存量目录与特殊资产去向清单（消除盲区）

| 现存路径 | 现状说明 | 整改归属与处置 | 阶段 |
| --- | --- | --- | --- |
| `mem2-lme` + 11 个根 `*.sh`、`template/runtime_tools/`、`template/evaluation/core/` | 第一代夜跑套件与迁移壳 | 核实远端 0 线上引用后彻底退役删除 | Stage 1 |
| `template/bootstrap_bootstrap/` | 仅剩 `start_nightly.sh` 引用 | 随第一代夜跑套件一并删除 | Stage 1 |
| `template/locomo/` + `tests/e2e/locomo/` | LoCoMo 独立网关 overlay | 核实是否仍有独立回归需求：需保留则收编至 `mem_eval/benchmark/sources/locomo` + `mem_eval/engine/locomo_runner.py`，否则退役 | Stage 1 / 4 |
| `template/gateway/public_relay.py` + `mem2-public-llm-relay.service` | 线上主机 `113.47.11.30` 常驻运行中的 LLM 中继服务（引用 `gateway.public_relay`） | Stage 4 归位至 `mem_eval_gateway/public_relay.py` 时，必须通过 `deploy/systemd/` 同步更新线上 unit 与启动路径并探活验证，严禁无联动直接删旧路径 | Stage 4 |
| `infra/docker-compose.yml`、`elasticsearch-index-template.json`、`infra/memos/` | 基础设施编排与 MemOS 容器 | 迁入 `deploy/` 统一管理（`deploy/compose/`、`deploy/memos/`），不再与 `infra/` 双轨并存 | Stage 4 |
| `infra/competition_*`（6 个竞赛 overlay） | 历史竞赛镜像补丁 | Stage 1 核实是否仍在竞赛线上使用：已结束则归档退役；仍活跃则隔离收归 `deploy/overlays/competition/`，排除在评测核心包之外 | Stage 1 / 4 |
| `local-mini8/reports/`（12 个实验报告目录） | 违反「报告不入 Git」红线的历史产物 | Stage 1 移出 Git（必要摘要迁至 `docs/research/`），`.gitignore` 屏蔽报告目录 | Stage 1 |
| `local-mini8/test_response_transport.py` | 散落在业务目录的单测 | Stage 1 迁入 `tests/unit/local_mini8/`（Stage 4 镜像至 `tests/unit/mem_eval_workbench/`） | Stage 1 |
| `local-mini8/daily_mcp_host.py`、`control/mcp_services.py` | 工作台 MCP 接入形态 | Stage 4 统一归入 `mem_eval_workbench/mcp/` | Stage 4 |
| `template/evaluation/conftest.py`、`smoke_test/` | 评测包内测试夹具与冒烟 | 统一收口至根目录 `tests/conftest.py` 与 `tests/e2e/smoke/` | Stage 4 |
| `mem2-eval-launch-gate/`、`mem2-run-health/` | 项目本地只读/门禁 Skill | 保持项目内独立、不装为全局 skill；可在 Stage 4 统一移至 `skills/` 或保留根路径并同步更新 `AGENTS.md` | Stage 4 |
| `jiuwenmemory-locomo-1013-evaluation.md`、`VERSION` | 根级散落报告与旧发布版本号 | 报告迁入 `docs/research/`；`VERSION` 统一由 `pyproject.toml` 管理并删除孤立文件 | Stage 1 |

### 2.2 严格单向依赖规则（机审强制执行）

```mermaid
flowchart TD
    CLI["cli / scripts (薄入口)"] --> WB["mem_eval_workbench"]
    WB --> DAILY["workbench.daily / reporting / mcp"]
    WB --> ENGINE["mem_eval.engine"]
    DAILY --> ENGINE
    ENGINE --> BENCH["mem_eval.benchmark"]
    ENGINE --> SUT["mem_eval.sut"]
    ENGINE --> MODEL["mem_eval.model_access"]
    ENGINE --> STORE["mem_eval.storage"]
    ENGINE --> METRICS["mem_eval.metrics"]
    BENCH --> COMMON["mem_eval.common"]
    SUT --> COMMON
    MODEL --> COMMON
    STORE --> COMMON
    METRICS --> COMMON
    MODEL -. "仅 HTTP 协议，严禁 Python import" .-> GW["mem_eval_gateway"]
```

强制约束（由 `tests/architecture/test_import_boundaries.py` 用 AST 扫描拦截，同时覆盖过渡期 `template/*` / `local-mini8/*` 与目标期 `mem_eval*`）：
1. `mem_eval.common`（过渡期 `evaluation.contracts`）严禁 import 上层业务模块、provider SDK、SQLite 或 HTTP server。
2. `mem_eval_gateway`（过渡期 `template.gateway`）与评测业务模块互相禁止 Python import。
3. `benchmark` / `metrics` 严禁 import `engine` / `control` / `sut` / `storage` / `workbench` 或发起网络请求。
4. `mem_eval` 内核严禁反向 import `mem_eval_workbench`（过渡期 `local-mini8`），`metrics` 严禁依赖 `storage`；当前存量 3 条违规边（`console_ops.py -> daily_prune`、`daily_console.py -> backend_container`、`metrics/run_summary.py -> evaluation.storage.run_store`）锁入 `import_boundary_baseline.json` 禁止新增，并在 Stage 1–3 清零。
5. 除 `cli/`、`server/app.py` 与 `common/settings.py` 装配入口外，新代码禁止散落直读 `os.environ` 获取运行策略。
6. 严禁新增 `sys.path.insert` / `sys.path.append` 和 `importlib.util.spec_from_file_location` 偷导内部代码。

### 2.3 核心抽象、离线测试解耦与 Schema 演化

1. **Ports & Adapters + 内存 Fake（对标 `agent-memory/tests/conftest.py`）**：
   - 在 `mem_eval/common/ports.py` 定义 `SUTAdapter`、`BenchmarkSource`、`GatewayClient`、`RunStore` 等 `Protocol` / ABC；
   - 单元测试通过 `tests/conftest.py` 提供的 In-Memory Fake 实现运行，**零外网、零 GitCode 拉包、零 Docker**，保障 PR CI 秒级跑完 `architecture + unit`；
   - 真实 `JiuwenMemory` 集成测试显式标记 `@pytest.mark.integration` / `@pytest.mark.e2e`，由依赖锁定的完整环境按需执行。
2. **统一配置注入、Fail-Fast 校验与单一依赖真相源（收敛 479 处 `os.environ`）**：
   - 新增 `mem_eval/common/settings.py`（冻结 dataclass），明确配置加载优先级：**CLI 参数 > 进程环境变量 > `local.env` > `suite.yml` 默认值**；启动 1 秒内完成全量类型/端口/URL/路径校验（Fail-Fast，退出码 `2`），并提供脱敏生效配置打印（含来源标记 `cli`/`env`/`default`），消除运行数十分钟后才暴露配置缺失的风险；
   - `console_environments.yml` 等含真实主机 IP 的文件拆分为脱敏模板 `*.example.yml` + 环境变量注入，源码与文档禁止硬编码真实生产 IP；
   - 依赖收敛为唯一真相源：`pyproject.toml` 声明兼容版本区间、`uv.lock` 锁精确版本，消除脚本/CI/文档多处重复手写依赖版本；不在提交进仓库的 `pyproject.toml` 中硬编码区域默认镜像源（国内机器通过 `UV_DEFAULT_INDEX` 按需加速）。
3. **缓存键与物理传输端点解耦 & 持久化 Schema 演化契约**：
   - LLM 响应缓存命名空间必须基于**逻辑模型标识（`logical_model_id`）**而非含 `http/https`、IP 或端口的物理请求 URL；物理端点仅写入 provenance 审计列（`upstream_id`），彻底杜绝切换 HTTPS / 域名 / 中继时导致几十万条存量 SQLite 缓存失效；
   - SQLite（`RunStore`、`response_cache`）强制使用 `PRAGMA user_version` 管理 schema 版本与显式迁移函数，不静默忽略缺列；
   - 持久化 JSON（`task.json`、`suite.json`、`daily_eval_report.json`）强制携带 `schema_version`，历史旧版只读兼容集中维护在 `reporting/migrations.py`。
4. **重构安全网（Golden Snapshot）与 Web 框架选型前置决策**：
   - **Golden Master 保护网**：Stage 3 拆解任何巨型模块（`daily_report.py`、`daily_summary.py`、`daily_diff.py`、`daily_runner.py`、`console.py`）前，必须先固化固定输入的输出黄金快照（报告 JSON/MD/Diff 结构、`method_fingerprint` / `construction_fingerprint` 黄金向量、HTTP API 路由状态码契约），确保拆解期间零行为漂移；
   - **Web 控制台框架 ADR**：Stage 3 拆解裸 `BaseHTTPRequestHandler` + 手写正则路由前，先通过轻量 ADR 明确选型——**推荐采用轻量 ASGI（`FastAPI` / `Starlette` + `Pydantic v2` + `Uvicorn`）**替代手写 HTTP 解析，自动获得请求体校验、统一中间件、OpenAPI 契约与免 TCP 端口的 `TestClient`（若坚持零新增 Web 依赖则显式固化极简 Router/Middleware 契约）。

---

## 3. 无用代码删除与重复代码精简计划

原则：**先核实静态引用 + 远端进程/cron/systemd → 单 PR 彻底删除 → 绝不留重导出 shim**。

### 3.1 无用 / 退役代码清理目标
1. **第一代远程夜跑套件与残留壳**：核实远端主机的 0 线上引用后，整体退役删除根目录 `mem2-lme` + 11 个 `*.sh`、`template/runtime_tools/`、`template/evaluation/core/`、`template/bootstrap_bootstrap/` 与孤立 `VERSION`。
2. **一次性专题脚本、历史入库报告与散落单测**：清理 `local-mini8/infer_off*.py`、`compare_warm.py`、`finish_campaign.py`、无引用 `samples_*.txt`、`reasoning_mode_probe.py`；移出 `local-mini8/reports/`（摘要归入 `docs/research/`）；将 `local-mini8/test_response_transport.py` 迁入 `tests/unit/`。
3. **多代配置模型收敛**：工作台统一以 `SystemProfile + ModelProfile` 为唯一真相，下线旧草稿编辑页（`#/config`）与旧 `memory_overrides` 双轨兼容代码；历史任务只读展示走 `migrations.py` 集中适配。
4. **重复测试与历史 Phase 文档收编**：将 `tests/` 顶层平铺旧测试归位至镜像子目录并删除重复副本；将已完成的 `docs/development/phase-0`～`phase-73` 归档至 `docs/development/archive/`，后续跨模块契约落 `docs/specs/SNN-*.md`，特性决策落 `docs/features/FNN-*.md`。
5. **远端单目录收敛与脱敏**：将远端评测主机上重复维护的双份代码目录收口为单一受控发布目录，清除代码/配置/文档中的硬编码公网 IP。

### 3.2 跨文件重复实现收口目标
| 重复能力 | 原分散位置 | 统一唯一归属 |
| --- | --- | --- |
| 文件哈希与 canonical SHA256 | `run.py`、`launch.py`、`canonical_launcher.py`、`native_comparison.py` | `mem_eval.common.hashing` |
| 原子文件写 + `fsync` + `flock` | `daily_console.py`、`console_sampling.py`、`run.py`、`daily_trigger.py`、`history_store_cache.py` | `mem_eval.common.atomic_io` |
| 仓库短名 / 分支 PR 格式化 | `sut_source.py`、`daily_report.py`、`console.js` | `mem_eval.common.repo_url` |
| 时区（`Asia/Shanghai`）与耗时格式化 | `daily_console.py`、`daily_trigger.py`、`daily_report.py`、`daily_runner.py` | `mem_eval.common.timefmt` |
| 报告公共主题 CSS / JS | `daily_report.py`、`daily_summary.py`、`daily_diff.py`、`daily_trend_html.py` | `mem_eval_workbench/reporting/assets/` |
| 缓存事件解析与命中率汇总 | `daily_trigger.py`、`daily_console.py`、`daily_report.py` | `mem_eval.metrics.cache_stats` |
| 抽样解析与定向过滤 | 已在 PR #62 收口至 `benchmark/source.py` | `mem_eval.benchmark.registry` |
| 环境变量解析与运行时装配 | 全仓 479 处散落 `os.environ`/`os.getenv` | `mem_eval.common.settings` |

---

## 4. 六阶段低风险实施路线与验收 KPI

每个阶段单独建 Phase 指南、单独提交 PR、独立回归验收与可回滚：

| 阶段 | Phase 编号 | 主题 | 核心交付物 | 退出验收 KPI |
| --- | --- | --- | --- | --- |
| **Stage 0** | Phase 74 | **立规范与自动门禁** | 落盘设计文档与编码规范、`pyproject.toml`（含兼容区间/ruff/mypy/pytest）、`.codecheck.cfg`、`.editorconfig`、`tests/conftest.py`、`scripts/ruff_diff.py`（新增全量+存量 diff 行精确拦截）、`tests/architecture/`（含相对导入解析的依赖边界 + 规模棘轮 + 禁 `sys.path` + 密钥与 `.js`/`.cjs` 语法检查）、`scripts/check.sh`、`.githooks/pre-commit`、`.github/workflows/ci.yml`（含 Node 逻辑单测与离线 Python 单测） | 全部架构护栏测试通过且反例可拦截、CI 绿灯、新代码 100% 受门禁保护且不阻塞存量文件小修复 |
| **Stage 1** | Phase 75 | **清无用与退役代码** | 核实远端 `113.47.11.30` 线上服务（含 `mem2-eval-console`、`mem2-public-llm-relay`、`agent-memory-model-server`）引用后，删除第一代套件/`bootstrap_bootstrap`/一次性脚本/`local-mini8/reports`/重复旧测试，迁出散落测试，清理硬编码 IP，砍掉 3 条存量跨层违规依赖，归档 `docs/development/archive/` | 无用文件清零、`import_boundary_baseline.json` 归零、全量回归通过、线上零影响 |
| **Stage 2** | Phase 76 | **新包骨架、公共基座与 Ports 抽象** | **Strangler Fig 起步**：建立顶层 `mem_eval/` 与 `mem_eval_workbench/` 包骨架并注册可编辑安装；落盘 `mem_eval.common.{hashing,atomic_io,timefmt,repo_url,errors,logging_utils,settings,ports}`（含启动期 Fail-Fast 与脱敏配置打印）、端点无关缓存键契约与 `reporting/assets/`；引入内存 Fake 解耦离线单测并全仓去重 7 类工具 | 新包可编辑安装就绪、重复工具 0 副本、报告 4 文件不再内嵌重复 CSS/JS、CI 离线跑通核心单测 |
| **Stage 3** | Phase 77 | **Strangler Fig 拆即归位（P0→P1）** | 先为待拆巨型模块补齐 **Golden Snapshot / Contract 安全网**并完成 Web 框架选型 ADR；**拆出的新模块直接落位至 `mem_eval_workbench/` 与 `mem_eval/engine/`（只搬一次家，原旧文件留薄过渡壳直至拆空即删）**；**P0 批**：拆解高频巨型生产文件（`daily_report.py`、`daily_trigger.py`、`daily_runner.py`、`daily_summary.py`、`daily_diff.py`、`console.py`、`daily_console.py`、`console_profiles.py`、`canonical_launcher.py`、`run.py`、`console.js`、`memory-inspector.js`、`profile-workbench.js`、`console.css`）；**P1 批**：拆解其余超 600 行模块及超 800 行测试文件；为前端 `js/core/` 补 `node --test` 单测与静态 ES Module 导入图检查（无断链/循环依赖） | **全仓生产 `.py <= 600` 行、测试 `.py <= 800` 行、单 `.js <= 450` 行、单 `.css <= 400` 行**，`size_baseline.json` 清零，Golden Snapshot 与 fingerprint 零漂移 |
| **Stage 4** | Phase 78 | **旧壳清零、Gateway 联动迁移与锁文件收口** | 清理 `local-mini8/` 与 `template/` 剩余薄壳；将 `template/gateway/`（含 `public_relay.py`）迁入 `mem_eval_gateway/` 并通过 `deploy/systemd/` 与 `mem2-public-llm-relay.service` 联动切换；将 `infra/` 收编至 `deploy/`；生成 `uv.lock`、注册 `[project.scripts]` 统一 CLI 入口并清零全部 `sys.path.insert` | `sys.path.insert` = **0**、`spec_from_file_location` = **0**、单向依赖 100% 机审通过、`uv run --frozen pytest` 全绿、线上中继与工作台零中断 |
| **Stage 5** | Phase 79 | **运维、留存与不可变发布闭环** | 落地 `retention.py`（`canonical-worker/` 定时裁剪 + 磁盘水位保护）、孤儿进程回收、`deploy/release.sh` 单目录不可变发布与自动回滚（收口远端 `mem_test_kit`/`console-kit` 双目录漂移）、全仓 `ruff` + `mypy` 严控模式与文档双向同步终检 | 一键发布/回滚演练通过、远端单目录运行、零僵尸进程、零文档漂移 |
