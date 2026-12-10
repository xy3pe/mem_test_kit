# Phase 72 LLM 缓存定向刷新、来源元数据与离线诊断

状态：implemented

依据 [最终目标架构](../architecture/longmemeval-final-architecture.md)、[最终实施计划](../architecture/longmemeval-implementation-plan.md) 和 [工程结构](../architecture/engineering-structure.md)，延续 Phase 45（`exact-chat-v1`）与 Phase 46（缓存容错加固）。

## 背景与目标

当前 Gateway 与本地响应缓存存在三类运维与可追溯缺口：

1. **脏行固化**：Gateway 的 `validate_cache_response` 仅校验 HTTP 200、合法 JSON 与非空正文（保持对业务 stage 语义透明）；当业务层 `LLMCall` 发现 `protocol_issue` 并重试时，旧实现通过清空 `X-Mem2-Cache-Profile` 绕过缓存，导致首条已 `INSERT OR IGNORE` 落盘的畸形响应永久滞留在 SQLite 中。
2. **来源不可追溯与串模型风险**：`llm_responses` 表（schema v1）仅记录 `created_at` 与压缩响应体，未记录生成该条缓存的 `upstream_id`、`provider_model` 与 `orig_upstream_elapsed_ms`；`gateway/config.py` 允许多个不同 `provider_model` 在未声明等价关系时映射到同一个 `canonical_model_id`。
3. **缺少离线诊断工具**：排查单样本 badcase 或批量扫描受污染缓存时，缺乏只读溯源与受控清理入口。

## 架构边界与不变量

- Gateway 仍不读取 prompt、不推断 stage、不修改模型参数或 payload；一次 proxy request 最多发一次 upstream request。
- 不引入在线 TTL/LRU，保留复现资产语义；不暴露 HTTP 写接口 `/admin/cache/evict`。
- 缓存控制头（`X-Mem2-Cache-Action`、`X-Mem2-Cache-Key-Sha256`）属于运行时协议与审计元数据，不进入 `method_fingerprint`。

## 设计方案

### 1. Gateway 缓存动作头 `X-Mem2-Cache-Action` 与业务层自愈

- 协议头定义（`template/gateway/shared.py`）：
  - `CACHE_ACTION_HEADER = "X-Mem2-Cache-Action"`，允许值：`default`（缺省或空值）、`bypass`、`refresh`；非法值 fail-closed 返回 `400 invalid_cache_action`。
  - `CACHE_KEY_SHA256_HEADER = "X-Mem2-Cache-Key-Sha256"`：当请求具备合法 `CacheRequestIdentity` 时，Gateway 在响应头与审计日志回传 64 位 hex 摘要（不透明 hash，不含 prompt）。
- 行为矩阵（`template/gateway/runtime.py` 与 `local-mini8/response_transport.py`）：
  - `default`：保持现有 lookup → hit / miss → `INSERT OR IGNORE`。
  - `bypass`：跳过查缓存与写缓存，`X-Mem2-Cache-Status: bypass`。
  - `refresh`：
    - 若未提供 `X-Mem2-Cache-Profile` 或 `cache_mode == "bypass"`，按 `bypass` 处理；
    - 若 `cache_mode == "read-only"`，跳过查缓存且不写库，降级为 `X-Mem2-Cache-Status: bypass`；
    - 若 `cache_mode in {"read-write", "read-write-required"}`，跳过查缓存并转发一次上游，上游响应通过 `validate_cache_response` 后使用 `INSERT OR REPLACE` 覆盖该 `cache_key` 的旧行，响应头回传 `X-Mem2-Cache-Status: miss` 与 `X-Mem2-Cache-Action: refresh`，审计日志记录 `cache_action: "refresh"`，`CacheMetrics` 计入 `write_replaced` 并保持 `write_eligible == write_inserted + write_existing + write_replaced`。
- 业务层自愈（`template/evaluation/model_access/llm_call.py` & `common_call.py`）：
  - 当 `issue and self._retry_protocol_issue` 触发重试且本 stage 启用了缓存 profile 时，后续重试保留 `X-Mem2-Cache-Profile` 并发送 `X-Mem2-Cache-Action: refresh`（替换原先清空 profile 仅绕过的做法）；若本 stage 已通过旁路关闭缓存，则保持空 profile。
  - `gateway_response_fields` 透传 `gateway_cache_action` 与 `cache_key_sha256` 到业务审计行，供离线溯源直接关联 SQLite 主键。

### 2. SQLite `llm_responses` Schema v2 来源元数据与原地迁移

- 升级 `CACHE_DB_SCHEMA_VERSION = 2`（`template/gateway/cache_profiles.py`）。
- 在 `llm_responses` 新增三列（`template/gateway/response_cache.py`）：
  - `upstream_id TEXT NOT NULL DEFAULT ''`
  - `provider_model TEXT NOT NULL DEFAULT ''`
  - `orig_upstream_elapsed_ms REAL`（可空；旧行迁移后为 `NULL`）
- 迁移策略（无损原地升级）：
  - 可写打开（`read_only=False`）遇到 `PRAGMA user_version == 1` 时，在 `BEGIN IMMEDIATE` 事务中按 `PRAGMA table_info(llm_responses)` 补齐缺失列并更新 `PRAGMA user_version = 2`，不丢弃已有缓存行。
  - 只读打开（`read_only=True`）兼容读取未迁移的 v1 库（缺失列返回空串 / `None`），拒绝未知 schema 版本。
- `CachedResponse` 与 `proxy_cache_hit` 审计行补充 `created_at`、`upstream_id`、`provider_model`、`orig_upstream_elapsed_ms`。
- `local-mini8/response_transport.py` 写入 `llm_store().put_sync(...)` 时一并写入 `upstream_id`（上游 URL）、`provider_model`（payload model）与 `orig_upstream_elapsed_ms`（本次 HTTP 耗时）。

### 3. `canonical_model_id` 等价性配置校验

- `template/gateway/config.py`：
  - 禁止 `canonical_model_id` 包含空白或控制字符。
  - 在 `LLMGatewayConfig` 新增可选字段 `equivalent_provider_models: Mapping[str, tuple[str, ...]]`（JSON 中为可选对象 `{canonical_model_id: [provider_model, ...]}`）。
  - 若多个不同 `upstream.model` 映射到同一 `canonical_model_id`，必须在 `equivalent_provider_models[canonical_model_id]` 中显式覆盖所有这些 `provider_model`，否则 fail-closed 抛 `ConfigError`。
  - 提供 `canonical_model_id_has_version_anchor(canonical_model_id)` 辅助检查函数，用于诊断无版本锚点的 `canonical_model_id`。

### 4. 离线 Cache Doctor 诊断工具

- 逻辑模块：`template/evaluation/control/cache_doctor.py`；薄 CLI 入口：`template/evaluation/scripts/cache_doctor.py`。
- 子命令（默认全部只读）：
  - `trace`：按 `--query-id` 读取业务/Gateway 审计日志与可选 `--cache-db`，列出每个 stage 的 `cache_status`、`cache_action`、`protocol_issue`、`elapsed_ms` 及关联缓存行的 `created_at`、`upstream_id`、`provider_model`、`orig_upstream_elapsed_ms`。
  - `scan`：只读扫描 `llm_responses`（可按 `--upstream-id` / `--provider-model` / `--after-ts` / `--before-ts` / `--stage` 过滤，并可关联审计日志中的 `protocol_issue != ""` 记录），汇总来源分布并输出畸形或受污染 `cache_key_sha256` 清单。
  - `evict`：显式离线清理（默认 `--dry-run`，仅在传入 `--confirm-evict` 时于单事务内删除指定 key 或条件匹配行）。

## 涉及文件与迁移删除

- 变更文件：
  - `template/gateway/shared.py`、`template/gateway/cache_profiles.py`、`template/gateway/cache_metrics.py`、`template/gateway/response_cache.py`、`template/gateway/config.py`、`template/gateway/runtime.py`、`template/gateway/AGENTS.md`
  - `template/evaluation/model_access/common_call.py`、`template/evaluation/model_access/llm_call.py`
  - `local-mini8/response_transport.py`
- 新增文件：
  - `template/evaluation/control/cache_doctor.py`、`template/evaluation/scripts/cache_doctor.py`
- 迁移清理：移除 `llm_call.py` 中 `protocol_issue` 重试清空 `attempt_cache_profile` 的旧绕过逻辑，统一改为 `X-Mem2-Cache-Action: refresh`；无双读旧协议兼容层。

## 回滚方案

- 代码回退到 Phase 72 前提交即可恢复 `X-Mem2-Cache-Action` 之前行为；若需将已升级至 v2 的 SQLite 文件回退给仅支持 v1 的旧进程，可在离线备份后通过 `PRAGMA user_version=1`（新列均有默认值）恢复读取或切回升级前备份文件。

## 最小充分测试计划

1. **Gateway 单元与集成测试**：
   - `X-Mem2-Cache-Action`: `default` / `bypass` / `refresh`（`read-write` 覆盖脏行、`read-only` 降级 bypass、未知动作 400 fail-closed）、响应头回传 `X-Mem2-Cache-Key-Sha256` 与 `X-Mem2-Cache-Action`、`CacheMetrics` `write_replaced` 守恒。
   - SQLite v1→v2 无损原地迁移（保留旧行、新行写入 `upstream_id` / `provider_model` / `orig_upstream_elapsed_ms`、`read_only` 兼容读取 v1 库）。
   - `config.py`: 多 `provider_model` 共用同一 `canonical_model_id` 未声明 `equivalent_provider_models` 时 fail-closed，显式声明后通过；含空白的 `canonical_model_id` 拒绝；版本锚点检测函数边界覆盖。
2. **业务层与传输层测试**：
   - `test_llm_call.py`: `retry_protocol_issue=True` 时第 2 次尝试保留 `exact-chat-v1` 并发送 `X-Mem2-Cache-Action: refresh`；审计记录 `cache_key_sha256` 与 `gateway_cache_action`。
   - `local-mini8/response_transport.py`: `refresh` 覆盖已落盘行且记录来源元数据，`read-only` 降级 bypass。
3. **Cache Doctor 测试**：
   - `tests/unit/evaluation/control/test_cache_doctor.py`：单样本 `trace`、离线 `scan`（损坏响应 + 审计 `protocol_issue` 关联 + 来源汇总）以及 `evict`（默认 dry-run、无 `--confirm-evict` 不删、确认后精确删除）。

## 验证记录

- `uv run --offline ... python -m unittest discover -s tests/unit/gateway -v`：**53/53 OK**
- `uv run --offline ... python -m unittest discover -s tests/integration/gateway -v`（含 `test_llm_response_cache.py` 10/10）：**40/40 OK**
- `uv run --offline ... python -m unittest tests/unit/evaluation/model_access/test_llm_call.py tests/unit/evaluation/control/test_cache_doctor.py -v`：**17/17 OK**
- `PYTHONPATH=template:local-mini8 uv run --offline ... python -m unittest local-mini8/test_response_transport.py -v`：**4/4 OK**
