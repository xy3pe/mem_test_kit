# Phase 67: 静态 SUT Schema 自省、磁盘清理（`daily_prune`）与回归门禁 Webhook

状态：`implemented`

## 目标

完成四阶段方案的防漂移与运维收尾：

1. **静态声明式 SUT Schema 自省（0 代码执行）**：新增 `template/evaluation/control/sut_schema.py`，直接 `json.loads()` 读取被测仓的 `config_schema.json`（或 `docs/config_schema.json`），严格校验并剥离部署/密钥字段后动态注入 `canonical_method_profile` 校验与目录；老分支无该文件或格式损坏时优雅回退至内置 Schema 并记录 `source: "bundled_fallback"`。
2. **接通 `daily_prune.py` 磁盘与产物清理**：新增 `POST /api/maintenance/prune`（默认 `apply=false` dry-run 预览，显式 `apply=true` 执行），在 `#/environments` 提供可视化的保留天数配置、可回收空间预览与二次确认清理（永久保留全部报告）。
3. **接通回归门禁与 Webhook 告警策略**：新增 `<root>/alert-policy.json` 持久化、`GET/POST /api/alerts/policy` 接口及 `#/environments` 配置卡片，并将已启用的 `DAILY_NOTIFY_WEBHOOK_URL` 自动注入 `daily_trigger.py` 发起的例行/套件运行。
4. **文档同步与全量回归**：同步更新 `docs/development/README.md`、`template/evaluation/control/AGENTS.md` 与 `local-mini8/console-ui/AGENTS.md`。

## 非目标

- 严禁在控制台进程内执行 `python -m jiuwen_memory...` 以防未信任 Fork/MR 分支带来任意代码执行或 venv 依赖冲突。

## 文件变更

- 新增 `template/evaluation/control/sut_schema.py`：静态 `config_schema.json` 解析、安全过滤与内置回退。
- 新增 `template/evaluation/control/console_ops.py`：`daily_prune` 控制台封装与回归门禁 Webhook 策略原子读写。
- 修改 `template/evaluation/control/daily_trigger.py`：启动运行前自动读取已启用的告警策略并透传 `DAILY_NOTIFY_WEBHOOK_URL`。
- 修改 `local-mini8/console.py`：接入 `GET /api/sut-schema`、`POST /api/maintenance/prune`、`GET/POST /api/alerts/policy`，并在 `/api/canonical-profile/*` 注入动态 SUT Schema 参数约束。
- 修改 `local-mini8/console-ui/console.js` 与 `local-mini8/console-ui/profile-workbench.js`：在 `#/environments` 挂载静态 Schema 来源、磁盘清理与 Webhook 门禁卡片。
- 修改 `docs/development/README.md`、`template/evaluation/control/AGENTS.md`、`local-mini8/console-ui/AGENTS.md`。
- 新增测试：`tests/unit/evaluation/control/test_sut_schema_and_ops.py` 与 `tests/integration/local_mini8/test_ops_prune_and_webhook.py`。

## 最小测试矩阵

- 单元测试：静态 `config_schema.json` 加载、非法/密钥字段剥离、缺失与损坏文件优雅回退、Webhook 策略校验（拒绝带凭据或非 HTTP(S) URL）、`daily_prune` dry-run/apply 调用。
- 集成测试：`/api/sut-schema`、`/api/canonical-profile/resolve` 消费 SUT 静态参数约束、`/api/maintenance/prune` dry-run & apply、`/api/alerts/policy` 读写与 `daily_trigger` 注入。
- 全量回归：`tests/unit/local_mini8`、`tests/integration/local_mini8`、`tests/unit/evaluation/control`、全部 JS `node --check`、shell `bash -n`。
