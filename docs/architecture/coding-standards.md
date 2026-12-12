# Mem Eval Kit 编码与工程规范

状态：canonical coding standards（永久生效）。
上游蓝图：[全景工程整改设计方案](engineering-overhaul-design.md)、[工程结构与 Agent 开发约定](engineering-structure.md)。
对标基准：同组织 `agent-memory`（`pyproject.toml` / `ruff` / `.codecheck.cfg` / `AGENTS.md` 三层体系 / 文档双向同步）与业界工程实践。

---

## 1. Python 编码规范

### 1.1 工具链、格式化与类型检查（由 `pyproject.toml` 强制）
- **Python 版本**：固定 `>= 3.11`。
- **格式化与 Lint**：统一使用 `ruff check` 与 `ruff format`（行宽 `100`，`target-version = "py311"`，`isort.order-by-type = true`）。
  - 规则集：`E, F, W, I, B, UP, SIM, PIE, C90, G, S101, PLR0913, TD, FIX`（豁免 `UP042` 保持 `(str, Enum)` 现有字符串语义；测试目录豁免 `S101` 与参数数量上限）。
  - 圈复杂度阈值：`[tool.ruff.lint.mccabe] max-complexity = 12`。
  - 增量门禁策略（由 `scripts/ruff_diff.py` 统一执行）：**新增 `.py` 文件**必须通过整文件 `ruff check` + `ruff format --check` 零告警；**修改的存量 `.py` 文件**按 `git diff -U0` 变更行精确拦截，确保新改动零技术债且不因存量巨型文件历史告警阻塞紧急修复。
- **静态类型检查**：
  - 所有新文件必须使用 `from __future__ import annotations`。
  - 强制使用 PEP 585 内置泛型（`list[X]`、`dict[K, V]`、`tuple[X, ...]`）与 PEP 604 联合语法（`X | Y`、`X | None`）；抽象基类（`Mapping`、`Sequence`、`Callable`、`Iterator`）从 `collections.abc` 导入；禁止从 `typing` 导入 `List`/`Dict`/`Set`/`Tuple`/`Optional`/`Union`。
  - 所有跨模块公开函数与类方法必须提供完整参数与返回值类型标注；结构化跨模块数据使用 `@dataclass(frozen=True)` 或 `TypedDict`，禁止函数间传递无契约的深层裸 `dict`。
  - 完整门禁对 `mem_eval`、`mem_eval_gateway` 和 `mem_eval_workbench` 全量运行 `mypy`，配置见 `pyproject.toml` 的 `[tool.mypy]`。

### 1.2 静态门禁与 CodeCheck 高频项（对齐 `.codecheck.cfg` 与 `ruff`）
| CodeCheck 规范 | 要求 | 本地对应机审 |
| --- | --- | --- |
| `G.VAR.03` | 禁止函数内重复 `import` 顶层标识符，禁止局部变量/参数遮蔽外层标识符 | `ruff` (`F811`/`F402`) + CodeCheck 预检 |
| `G.CLS.07` | 未访问 `self` 的辅助/桩方法必须标记 `@staticmethod` | CodeCheck 预检 |
| `G.CLS.11` | 单测确需访问 `_private` 成员时显式加 `# pylint: disable=protected-access` | CodeCheck 预检 |
| `G.ERR.04` | 异常转换必须保留异常链 `raise NewError(...) from exc` | `ruff` (`B904`) |
| `G.LOG.01` | 日志一律使用 `logging` + `%s` 懒插值，禁止 f-string 拼日志或用 `print()` 作状态协议 | `ruff` (`G004`) |
| `G.TES.01` | 生产代码禁止保留 `assert` | `ruff` (`S101`) |
| `G.CMT.05` | 生产代码禁止遗留未关闭的 `TODO` / `FIXME` | `ruff` (`TD`/`FIX`) |
| 通用异常纪律 | 禁止裸 `except:` 或静默吞异常的 `except Exception: pass`；必须限定异常并记录原因 | `ruff` (`E722`/`BLE`) |
| 导入边界 | 严禁新增 `sys.path.insert`/`append` 和 `importlib.util.spec_from_file_location` 偷导内部模块 | `tests/architecture/test_hygiene_and_secrets.py` |

---

## 2. 文件与函数规模红线（棘轮机制 Ratchet）

| 维度 | 新增 / 重构代码硬红线 | 存量超标文件策略 |
| --- | --- | --- |
| 生产 `.py` 文件 | 软上限 **400 行**，硬上限 **600 行** | 登记在 `tests/architecture/size_baseline.json`，**只允许逐 PR 缩小，禁止任何 PR 扩大超标文件** |
| 测试 `.py` 文件 | 软上限 **600 行**，硬上限 **800 行** | 同上（棘轮只降不升；大集成测试按场景拆分） |
| 单函数长度 / 复杂度 | 软上限 **50 行**，硬上限 **80 行**；圈复杂度 `C901 <= 12` | 超限必须拆分为职责清晰的子函数 |
| 函数位置参数 | 上限 **5 个**（`PLR0913` 校验，推荐 `<= 4`） | 超出改为 keyword-only 参数或 `@dataclass(frozen=True)` 参数对象 |
| 单 `.js` 模块 | 硬上限 **450 行** | 棘轮只降不升 |
| 单 `.css` 模块 | 硬上限 **400 行** | 按 `tokens / base / layout / components / pages / canvas` 分层拆分 |
| 单 `.sh` 脚本 | 硬上限 **200 行** | 仅作薄包装；超过上限说明业务逻辑泄漏进 Shell，必须回收到 Python |

---

## 3. 异常体系、退出码与 HTTP API 契约

### 3.1 异常层级
统一以 `MemEvalError` 为基类细分领域异常，明确区分重试边界：
- **不可重试（Fail-Closed）**：`ContractError`、`ConfigError`、`SourceError`、`LockConflictError`、认证错误（401/403）、fingerprint/manifest 校验失败。
- **可由业务层按退避矩阵重试**：`GatewayError` 中的限流（429）、服务端 5xx、网络超时与连接中断。

### 3.2 CLI 退出码约定
| 退出码 | 语义 |
| ---: | --- |
| `0` | 正常完成 |
| `1` | 运行失败（评测或任务执行错误） |
| `2` | 参数或配置校验失败 |
| `3` | 到达时间盒上限（`time_boxed`）优雅收尾 |
| `4` | 锁冲突或并发额度受限 |
| `130` / `143` | 收到 `SIGINT` / `SIGTERM` 优雅退出 |

### 3.3 HTTP API 契约（Web 工作台）
- 统一错误响应体：`{"error": {"code": "...", "message": "...", "request_id": "..."}}`（过渡期可保留顶层 `error` 字段兼容，Stage 4 收口）。
- 状态码语义明确：`200/201/202` 成功、`400/422` 参数非法、`403` 同源/权限拒绝、`404` 资源不存在、`409` 状态/锁冲突、`500` 未预期服务端异常。
- 所有请求经统一中间件注入 `request_id`、处理异常映射与安全头；所有写接口强制校验同源 `Origin/Host`、原子落盘并返回最新资源快照。
- 提供标准探活端点 `/healthz`（进程存活）与 `/readyz`（依赖就绪）。

---

## 4. 配置四层隔离与密钥安全红线

1. **四层配置严格分离**：
   - **方法论层**（模型语义、Prompt、检索/构图方法参数）→ 必须进入 `method_fingerprint`；
   - **构建层**（SUT commit、冻结样本清单、后端镜像、构图参数）→ 必须进入 `construction_fingerprint`；
   - **运行时策略层**（workers、timeout、cache_mode、timebox）→ 不进入方法指纹；
   - **部署与密钥层**（主机 IP/域名、端口、API Key、Webhook Secret）→ 仅经环境变量或 `0600` 权限凭据文件注入，**严禁硬编码进源码/模板/文档，严禁落盘至 `task.json`、`suite.json`、identity、报告或日志**。
2. **配置优先级、Fail-Fast 与缓存端点解耦**：
   - 配置加载统一遵循 `CLI 参数 > 进程环境变量 > local.env > suite 默认值`，启动期 1 秒内完成全量合法性校验（Fail-Fast，退出码 `2`），并输出脱敏后的生效配置快照（含来源标记）；
   - LLM 响应缓存命名空间必须绑定逻辑模型标识（`logical_model_id`）而非含 `http/https` 与 IP/端口的物理传输 URL（URL 仅记入 provenance 审计列），避免切换协议/域名/中继导致存量缓存失效。
3. **安全卫生**：
   - 所有日志输出自动过滤 `sk-*`、`PRIVATE-TOKEN`、`Authorization`、`*_API_KEY`；
   - 文件下载/静态路由强制执行路径穿越校验（`target.resolve().is_relative_to(root.resolve())`）；
   - Web 页面强制配置 CSP 响应头，所有动态文本进入 DOM 前必须经 `escapeHTML()` 或 `textContent`。

---

## 5. 存储并发、进程生命周期与磁盘留存

1. **原子落盘与 SQLite**：
   - 所有 JSON/YAML 状态文件写操作必须使用 `atomic_io`（同目录 `NamedTemporaryFile` + `flush` + `fsync` + `os.replace`）。
   - SQLite 统一开启 WAL 模式与显式 `busy_timeout`；使用 `PRAGMA user_version` 管理 schema 演化；只读查询必须使用只读连接（`mode=ro`）。
2. **进程与容器防泄漏**：
   - 所有后台子进程（Gateway、worker、临时后端容器）必须纳入独立进程组（PGID）并在 `runtime/pids.json` 注册。
   - 任务结束、收到 `SIGTERM` 或服务重启/健康检查时，自动扫描并回收无主孤儿进程与已退出临时容器。
3. **自动化磁盘留存策略**：
   - `daily_eval_report.{json,html,md}`、`daily-summary.*` 与 `artifacts/` 长期保留；
   - `canonical-worker/` 大体积调试日志与原始审计按天留存（默认保留最近 3 天正式批次，超期经 `retention.py` 自动清理，支持 `--dry-run`）；
   - `cache/history-stores/` 强制磁盘配额 LRU 淘汰并保护活跃 lease；
   - 数据盘使用率超 `85%` 告警，超 `92%` 拒绝启动新全量批次。

---

## 6. 前端 JS / CSS 工程规范

1. **原生 ES Modules**：前端按 `core/`、`pages/`、`components/` 拆分原生 ES Module（`<script type="module">`），禁止全局命名空间污染与隐式脚本顺序依赖，不引入重型 Node 打包链。
2. **首屏与切页性能**：一级视图统一使用 `viewCache` + `sessionStorage` + 后台静默校验（stale-while-revalidate），切页零白屏闪烁；静态资源必须带内容哈希 `?v=` 不可变缓存参数。
3. **样式分层与响应式**：CSS 按 `tokens / base / layout / components / pages / canvas` 拆分，所有颜色/字号/间距走 CSS 变量；覆盖宽屏（`>= 1440px`）、中屏（`<= 1080px`）、窄屏（`<= 660px`）三档布局。
4. **静态校验与核心逻辑单测**：
   - 所有 `.js` / `.cjs` / `.mjs` 改动必须通过 `node --check`，既有前端逻辑单测（`tests/unit/mem_eval_workbench/frontend/test_*.mjs`）纳入 CI 必跑；
   - Stage 3 拆分 ES Modules 后，`js/core/`（路由、缓存、格式化、状态管理）必须配套 Node 24 原生 `node --test` 纯逻辑单测，并在 CI 中执行静态 ES Module `import` 图校验（零断链、零循环依赖）。

---

## 7. Shell 脚本规范

1. 所有脚本必须以 `#!/usr/bin/env bash` 与 `set -euo pipefail` 开头，且遵守 `.editorconfig`（LF 换行、2 空格缩进）。
2. Shell 仅做环境变量装配、CLI 调用与进程启停，**严禁在 Shell 中编写业务规则、状态机或用文件 marker 推断任务成败**。
3. 所有 `.sh` 必须通过 `bash -n`；`scripts/` 与 `deploy/` 新增脚本在 CI 中执行 `shellcheck` 检查。

---

## 8. 测试金字塔与质量门禁

1. **统一运行与目录镜像**：
   - 统一使用 `uv run pytest`（原生兼容全部 `unittest.TestCase`）；
   - 测试路径 100% 镜像源码目录；公共 fixtures 与内存 Fake 收口在 `tests/conftest.py` 与各模块 `fixtures.py`。
   - `tests/conftest.py` 统一加固 CPython 3.11 `ast.parse` 并发锁（`gh-106905`）及日志/环境隔离。
2. **四层标记**：
   - `architecture`（`< 3s`，离线）：AST 依赖边界、单文件规模 ratchet、禁新增 `sys.path.insert`、密钥、Shell/JS 语法与卫生检查；
   - `unit`（`< 10s`，离线）：纯函数、schema、状态机与基于 Protocol/In-Memory Fake 的逻辑测试，零网络/零 Docker/零真实外部服务；
   - `integration`（`< 30s`）：跨模块协作，使用临时目录、临时 SQLite 与 mock HTTP server；
   - `e2e`：真实容器/CLI/外部 SUT 编排，默认不进快速回归。
3. **覆盖率与 Schema 兼容**：
   - 核心基座（`common/`、`contracts/`、`gateway/`）逐步通过 `pytest-cov` 监控覆盖率；
   - 所有持久化 JSON 携带 `schema_version`；历史已归档报告的只读兼容集中维护在 `reporting/migrations.py`，禁止在业务逻辑中到处散落旧字段 fallback。

---

## 9. 文档双向同步、Git 提交与发布规范

1. **`AGENTS.md` 三层体系**（对标 `agent-memory`）：
   - **根 `AGENTS.md`**（`<= 180` 行）：项目总入口（目录地图、命令、架构铁律、交付标准）；
   - **顶层包 `AGENTS.md`**：包内模块关系与数据流；
   - **子模块 `AGENTS.md`**：固定包含 `## 模块地图`、`## 行为铁律`、`## 与其他子目录的边界` 三节，只写稳定约束与当前实现清单，不写频繁变化的特性流水账。
   - **创建条件**：模块内超 3 个文件且有非平凡协作、存在无法从签名推断的不变量、或对外暴露独立 API 时必须创建；文件数 `<= 3` 且关系线性时无需冗余创建。
2. **文档双向同步与归档分工**：
   - `docs/architecture/`：长期总体架构与工程规范；
   - `docs/specs/SNN-*.md`：跨模块稳定契约、协议与不变量（修订时同步更新「最近一次修订日期」）；
   - `docs/features/FNN-*.md`：重大特性决策、权衡与拒绝方案（记录 why / why-not）；
   - `docs/development/`：仅保留当前活跃 Phase 实施指南，已完成历史 Phase 迁入 `docs/development/archive/`；
   - 读到与代码不一致的文档必须当场同步更新；代码、测试与文档在同一 PR 内交付。
3. **Conventional Commits**：
   - 格式：`<type>(<scope>): <summary>`；
   - `type`：`feat` / `fix` / `refactor` / `perf` / `test` / `docs` / `chore` / `ci`；
   - `scope`：`core` / `benchmark` / `engine` / `gateway` / `daily` / `workbench` / `deploy` / `ci` / `docs`。
4. **不可变发布与回滚**：
   - 禁止在线上主机直接修改代码或保留 `dirty` 工作区；
   - 统一经固定 commit 发布脚本同步单一部署目录、校验 `dirty=0`、重启服务并探活 `/healthz` 与 `/readyz`，失败自动回滚至上一已验证 commit。
