# Phase 64: 四维正交实体底座（System Profile + Model Profile + Run Launcher）

状态：`implemented`

## 目标

将控制台原本耦合在单一 `task.json` 草稿中的四类正交关注点解耦为独立、可复用的一等实体，同时保持与现有 `daily_suite.yml`、任务执行器和历史报告的完全兼容：

1. **System Profile（记忆方案）**：只描述被测对象的方法配置（`subject_id`、`cutoff`/`cutoffs`、`engine`/`access_mode`/方法参数或竞品 `system_params`），不包含代码分支、样本集、API Key、模型地址、端口或运行态；内置不可变版本号 `revision` 与纯方法 `config_fingerprint`，支持 `daily_routine` 标记及两份方案的结构化 `diff`。
2. **Model Profile（模型预设）**：统一托管 5 个模型角色（`construction_llm`、`qa_llm`、`judge_llm`、`embedding`、`reranker`，另支持可选 `rewrite_llm`），严格拆分**语义字段**与**运维传输字段**，分别计算 `sut_model_fingerprint`、`judge_model_fingerprint` 与 `deployment_fingerprint`；落盘仅保存允许的环境变量别名（`api_key_env`），严禁明文密钥落盘。
3. **四要素 Run Launcher（`POST /api/launch` & `#/launch`）**：一屏组合 `代码来源 × 1..N 记忆方案 × 评测题集 × 模型预设/运行参数`；选 1 个方案启动标准单任务，选 2..N 个方案自动以 `#/suite` 对比批次启动并复用 `daily-summary` 与配对 Diff。
4. **链路透传**：`suite_config.py`、`run.py` 与 `daily_report.py` 透传 `system_profile_id`、`model_profile_id`、`config_fingerprint` 与 `judge_model_fingerprint` 至 `mini8-run.json` 和 `2_config_group`，并支持按角色区分 Judge 模型配置。

## 非目标

- 本 Phase 不统一 `memory_overrides` 与 `console_sdk_profile` 的双轨编译（留待 Phase 65 集中收口并删除旧双轨）。
- 本 Phase 不实现 `query_ids` 定向题单与 1D 变体扫描（留待 Phase 66）。
- 本 Phase 不接入静态 SUT Schema 自省与 `daily_prune`/Webhook（留待 Phase 67）。

## 文件变更

- 新增 `template/evaluation/control/console_profiles.py`：`ModelProfile` 与 `SystemProfile` 原子持久化、校验、语义/传输分离 fingerprint、一次性从存量 `daily_routine`/套表迁移、结构化 diff 及 4 要素编译装配。
- 修改 `local-mini8/suite_config.py`：`TargetConfig` 增加可选 `qa_llm`、`judge_llm`、`reranker`、`profile_metadata`（`system_profile_id`/`model_profile_id`/`config_fingerprint`/`judge_model_fingerprint`）。
- 修改 `local-mini8/run.py` 与 `local-mini8/daily_report.py`：在 `mini8-run.json` 与 `2_config_group` 记录方案/模型/Judge 指纹，并将 `judge_llm` 配置透传至 `JUDGE_MODEL`/`JUDGE_BASE_URL`。
- 修改 `template/evaluation/control/daily_console.py` 与 `template/evaluation/control/daily_trigger.py`：支持由 `SystemProfile + ModelProfile` 启动单任务或对比套件，定时调度同步支持 `SystemProfile` 与 `model_profile_id`。
- 修改 `local-mini8/console.py`：新增 `/api/model-profiles*`、`/api/system-profiles*`、`/api/launch` 路由。
- 修改 `local-mini8/console-ui/index.html`、`console.js`、`console.css`：新增 `#/launch` 四要素启动页与 `#/configs` 记忆方案/模型预设管理面板。
- 新增测试：`tests/unit/evaluation/control/test_console_profiles.py` 与 `tests/integration/local_mini8/test_console_profile_launch.py`。

## 接口与数据不变量

- `SystemProfile.config_fingerprint` 只包含方法语义字段，修改名称、描述、`daily_routine` 或端口/地址不会改变 `config_fingerprint`。
- `ModelProfile` 严禁包含明文 API Key（拒绝 `sk-` 前缀或非环境变量标识符的 `api_key_env`）；修改 `base_url`/`rpm`/`timeout`/`api_key_env` 不改变 `sut_model_fingerprint` 或 `judge_model_fingerprint`。
- 切换 `judge_llm` 模型仅改变 `judge_model_fingerprint`，不污染 `sut_model_fingerprint`。
- 所有写盘通过同目录 `NamedTemporaryFile + fsync + os.replace` 与 `fcntl.flock` 串行化。

## 迁移与回滚

- 首次访问时自动将已有 `daily_routine` 任务或 `daily_suite.yml` 默认目标一次性导入 `<root>/system-profiles/`，将 `daily_suite.yml`/`local.env` 默认模型导入 `<root>/model-profiles.json`。
- 历史 `task.json` 与 `daily_eval_report.json` 保持原样可读；回滚本 Phase 不破坏任何既有运行目录或报告。

## 最小测试矩阵

- 单元测试：ModelProfile 5 角色校验、明文密钥拒绝、语义/传输/Judge 指纹隔离；SystemProfile 纯方法校验（拒绝分支/端口/密钥混入）、版本号递增、结构化 diff。
- 集成测试：Console HTTP CRUD（`/api/model-profiles`、`/api/system-profiles`、`/api/system-profiles/diff`）、`/api/launch` 单方案启动与多方案套件物化、`suite_config.py` 与 `daily_report.py` 指纹透传。
- 全量既有 `tests/unit/local_mini8` 与 `tests/integration/local_mini8` 零回归，`node --check` 全部通过。
