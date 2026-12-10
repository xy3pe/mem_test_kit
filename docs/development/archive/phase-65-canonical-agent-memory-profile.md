# Phase 65: 单一 Agent Memory 配置真源（Canonical Method Profile + Feature Packs + 三层同源视图）

状态：`implemented`

## 目标

彻底收口 Agent Memory 在控制台中的双轨配置（`memory_overrides` 日评树 vs `console_sdk_profile` 闭集 YAML），建立单一纯方法真源与三层双向同源视图：

1. **单一纯方法真源（`schema_version: 2`）**：由 `base_preset` + `feature_packs` + 稀疏 `overrides` + `engine` / `access_mode` 组成，**严格剥离** URL、端口、API Key、timeout 和索引前缀，采用开放式稀疏覆写（不再因 `mem2.0` 新增字段触发闭集校验失败）。
2. **声明式能力开关包（Feature Packs）**：覆盖 `write_infer`、`hybrid_recall`、`query_rewrite`、`schema_temporal`、`entity_recall`、`layered_index`、`api_rerank`、`overlap_rerank`，自动联动依赖与互斥校验。
3. **三层双向同源视图**：
   - Level 1 · 能力开关与高频参数（默认）
   - Level 2 · 插件流程画布（复用 `mountPluginCanvas` 实时同步同一真源）
   - Level 3 · YAML / 相对基线 Diff 视图（支持「完整 YAML」与「仅看相对基线 Diff」切换与反向应用）
4. **统一编译链路**：`run.py` 支持直接消费 canonical profile 编译至 `mini8-memory.json`；两种等效写法（通过 Feature Pack 或等价 override）产生完全一致的 `config_fingerprint`。

## 非目标

- 不破坏历史已完成 `daily_eval_report.json` 与既有 `test_daily_console.py` 的只读/存量任务接口。
- 不在本 Phase 引入动态 SUT Schema 自省（留待 Phase 67 注入验证器）。

## 文件变更

- 新增 `template/evaluation/control/canonical_method_profile.py`：Base Presets、Feature Packs、开放式稀疏覆写校验、纯方法解析、双向 YAML 转换、相对基线 Diff、画布投影与 `run.py` 统一编译器。
- 修改 `template/evaluation/control/console_profiles.py`：新创建的种子 Agent Memory 方案升级为 canonical 格式；校验与编译直接走 `canonical_method_profile`。
- 修改 `local-mini8/run.py`：支持直接消费 `canonical_method_profile` 统一装配 `mini8-memory.json`。
- 修改 `local-mini8/console.py`：新增 `GET /api/canonical-profile/catalog`、`POST /api/canonical-profile/resolve`、`POST /api/canonical-profile/from-yaml`。
- 修改 `local-mini8/console-ui/profile-workbench.js`：为 `#/profiles` 方案编辑器接入三层同源视图（Level 1 能力开关 / Level 2 插件画布 / Level 3 完整 YAML & 相对基线 Diff）。
- 新增测试：`tests/unit/evaluation/control/test_canonical_method_profile.py`。

## 架构不变量

- `base_preset + feature_packs + overrides` 编译后的有效纯方法树决定了 `config_fingerprint`；等效配置无论由包开关还是手工覆写生成，指纹严格一致。
- 禁止部署字段（URL/端口/密钥/timeout/索引前缀）进入 canonical method profile 或 `overrides`。
- `api_rerank` 与 `overlap_rerank` 互斥；`schema_temporal` 自动要求 `write_infer`。

## 最小测试矩阵

- 单元测试：8 个 Feature Pack 展开与联动、互斥/前置校验、开放式新字段放行、部署/密钥键拦截、完整 YAML 双向 roundtrip、相对基线 Diff、等效配置指纹一致性、`compile_canonical_to_memory_api` 装配校验。
- 集成测试：`/api/canonical-profile/*` HTTP 路由与 `SystemProfile` 保存/启动往返、既有 38+ 回归测试全绿、`node --check` 全部通过。
