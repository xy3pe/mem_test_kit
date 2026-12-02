# Phase 45: 统一 LLM 响应缓存为 `exact-chat-v1`、彻底移除历史 UUID 规范化与补齐拒写审计

状态：implemented

## 1. 权威上下文

- 最终架构：[docs/architecture/longmemeval-final-architecture.md](../architecture/longmemeval-final-architecture.md)（共享响应缓存、Gateway 透明转发与单一生产实现不变量）。
- 工程结构：[docs/architecture/engineering-structure.md](../architecture/engineering-structure.md)（模块职责边界与删除旧路径规范）。
- 前置 Phase：[docs/development/phase-44-ephemeral-backend-timebox-and-speedup.md](phase-44-ephemeral-backend-timebox-and-speedup.md)（实测发现新版 `mem2.0` 全链路使用确定性短 ID、不再包含随机 UUID）。

## 2. 目标与不变量

- **目标**：
  1. **单一生产缓存 Profile（`exact-chat-v1`）**：将 Gateway LLM 响应缓存 allowlist 收缩为唯一的 `exact-chat-v1`，彻底删除历史 UUID profile（`extract-v1`、`schema-extract-v1`、`dedup-single-v1`、`dedup-batch-v1`）与 `template/gateway/uuid_normalization.py`。
  2. **彻底移除客户端 UUID 改写与双层校验**：删除 `template/evaluation/model_access/source_id_normalization.py`、移除 `LLMAdapter` 的 `normalize_extract_source_ids` 改写路径、移除 `longmemeval_0804.yml` / `identity.py` / `config.env.example` / `local.env.example` 中的 `EXTRACT_SOURCE_ID_NORMALIZATION` 配置；将全部 `LLMStage` 统一映射到 `exact-chat-v1`。
  3. **全路径透明与无静默漏写**：
     - Gateway 与 `local-mini8/response_transport.py` 都不再做任何 UUID 替换/恢复或旧 profile 回退，始终按完整规范化请求精确查/写缓存，且原样透传上游请求与响应；
     - 在主干 Gateway (`template/gateway/runtime.py`) 与 `local-mini8/response_transport.py` 的全部缓存拒写路径（包括 `CacheResponseInvalid` 与 `protocol_issue`）显式记录 `cache_write_rejected` 审计字段，消除静默丢弃。
  4. **保持现有 SQLite 缓存 100% 向前复用**：保留 `CACHE_KEY_VERSION = 2`、`CACHE_DB_SCHEMA_VERSION = 1`、`profile_id = "exact-chat-v1"` 与 `source_count = 0` 的既有键与表结构，线上已积累的 `exact-chat-v1` 响应无需重建即可直接命中。
- **必须保持的不变量**：
  - Response cache 仅以完整 canonical request key 命中；Gateway 不读取 prompt、不判断 stage、不改写用户消息正文（仅 schema 3 上游模型别名重写除外）。
  - 未知 cache profile 仍 fail-closed 返回 HTTP 400 `unknown_cache_profile`（不再兼容已删除的历史 UUID profile 名称）。
  - 同一能力只保留一条生产实现，不留双读兼容层或回退 shim。
  - `ResponseCacheStore` 的 SQLite WAL、完整性校验、first-writer-wins 与 `read-write-required` 完备性语义不变。
- **非目标**：
  - 不修改 Embedding 缓存格式与逻辑（`embedding-vectors.sqlite3` 原本即为纯精确文本哈希）。
  - 不修改 `template/evaluation/scripts/memos_locomo_server.py` 与 `infra/memos/memosctl.py` 中用于核验远端冻结目录的外部静态哈希清单。
  - 不修改线上运行中容器或主动触发线上评测。

## 3. 根因与问题清单

1. **主干 Gateway 尚未修复且会报 400 / 静默漏写**：`template/gateway/runtime.py` 对 `dedup-single-v1`/`dedup-batch-v1` 在新版无 UUID prompt 上直接返回 HTTP 400 `invalid_cache_request`，对 `extract-v1` 则静默 `except CacheResponseInvalid: pass` 丢弃非空响应。
2. **客户端 `LLMAdapter` 隐藏误伤风险**：`longmemeval_0804.yml` 默认开启 `llm_normalize_extract_source_ids: true` 且把 `abstract`/`associate`/`classify` 也标为 `stage: extract`；一旦用户输入正文偶然包含 `[ID: <uuid>]`，`LLMAdapter` 会篡改发给模型的文本并开启严格 `source_id` / `confidence` 校验，导致重试 4 次后直接失败。
3. **`protocol_issue` 拒写缺少审计字段**：`local-mini8/response_transport.py` 在 `protocol_issue(stage, content)` 非空时跳过 `enqueue()`，但未记录 `cache_write_rejected`。
4. **重复代码与无效绕路**：`uuid_normalization.py` 与 `source_id_normalization.py` 维护了两套高度重复的正则/JSON 解析代码；每次新版请求都要先走老 UUID profile 失败或扫 0 后再回退 `exact-chat-v1`。

## 4. 文件变更与迁移删除清单

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 删除 | `template/gateway/uuid_normalization.py` | 移除历史 UUID 占位符替换与恢复模块 |
| 删除 | `template/evaluation/model_access/source_id_normalization.py` | 移除客户端历史 UUID 改写与严格 schema 校验模块 |
| 修改 | `template/gateway/cache_profiles.py` | 仅保留 `EXACT_CHAT_V1`（`exact-chat-v1`），将 `validate_and_normalize_response` 精简为纯校验 `validate_cache_response`，删除 `restore_cached_response` 与全部 UUID/dedup 契约代码 |
| 修改 | `template/gateway/runtime.py` | 命中时直接返回 `cached.body`；写入校验失败时在 `proxy_request` 审计行记录 `cache_write_rejected` |
| 修改 | `template/evaluation/model_access/llm_stage.py` | 全部 `LLMStage` 统一映射到 `exact-chat-v1`；清理 `protocol_issue` 重复 `return ""` |
| 修改 | `template/evaluation/model_access/llm_adapter.py` | 移除 `normalize_extract_source_ids` 参数及 UUID 替换/恢复路径 |
| 修改 | `template/evaluation/model_access/sut_integration.py` | 移除 `llm_normalize_extract_source_ids` 配置透传 |
| 修改 | `template/evaluation/control/identity.py` | 移除 `EXTRACT_SOURCE_ID_NORMALIZATION` 环境变量与 `chat_models["extract"].parameters["source_id_normalization"]` |
| 修改 | `template/evaluation/configs/longmemeval_0804.yml` | 移除 `llm_normalize_extract_source_ids` |
| 修改 | `template/evaluation/configs/deployment_contract.json` | 将 `cache_schema.profile_id` 更新为 `exact-chat-v1` |
| 修改 | `template/locomo/cache_probe.py` | 将 warm probe header 更新为 `exact-chat-v1` |
| 修改 | `local-mini8/response_transport.py` | 移除 `extract-v1` 回退与 `restore_cached_response`；`protocol_issue` / `response_check` 跳过缓存时记录 `cache_write_rejected` |
| 修改 | `infra/competition_schema_cache/entity_schema_extractor.py` | 将 `X-Mem2-Cache-Profile` 更新为 `exact-chat-v1` |
| 修改 | `config.env.example`、`local-mini8/local.env.example` | 移除已废弃的 `EXTRACT_SOURCE_ID_NORMALIZATION` 模板项 |
| 修改 | `template/gateway/AGENTS.md`、`template/evaluation/model_access/AGENTS.md`、`infra/AGENTS.md`、`infra/competition_schema_cache/AGENTS.md`、`infra/competition_schema_cache/README.md`、`docs/architecture/engineering-structure.md`、`docs/development/README.md` | 同步单一 `exact-chat-v1` 契约与目录结构 |
| 删除 | `tests/unit/gateway/test_uuid_normalization.py`、`tests/unit/evaluation/model_access/test_source_id_normalization.py`、`tests/integration/evaluation/model_access/test_extraction_source_id_cache.py`、`tests/integration/gateway/test_locomo_cache_fixture.py` | 删除只验证已移除 UUID 占位符机制的历史测试 |
| 修改 | `tests/unit/gateway/test_cache_profile.py`、`tests/integration/gateway/test_llm_response_cache.py`、`tests/integration/gateway/test_llm_gateway.py`、`tests/integration/gateway/test_cache_concurrency.py`、`tests/integration/competition_memory/test_schema_extract_cache.py`、`tests/integration/evaluation/model_access/test_dedup_cache_contract.py`、`tests/unit/evaluation/model_access/test_stage_mapping.py`、`tests/unit/evaluation/model_access/test_llm_call.py`、`tests/unit/evaluation/model_access/test_llm_adapter.py`、`tests/unit/evaluation/control/test_identity.py`、`tests/unit/local_mini8/test_extract_cache_fallback.py` | 覆盖单一 `exact-chat-v1`、拒绝历史 profile、正文含 `[ID: <uuid>]` 透传不误伤、以及 `cache_write_rejected` 审计不变量 |

## 5. 身份、配置、行为差异与回滚边界

- **method_fingerprint**：移除了 `longmemeval_0804.yml` 中的 `llm_normalize_extract_source_ids` 与 `identity.py` 中的 `source_id_normalization` 字段，将按预期刷新 `method_fingerprint`；不再为已删除能力保留空壳开关。
- **SQLite 缓存兼容性**：`exact-chat-v1` 的 `cache_key` 计算方式与表结构完全不变（`source_count` 固定为 `0` 以保持 `CACHE_DB_SCHEMA_VERSION=1` 兼容），线上 `llm-responses.sqlite3` 中已有的 10.7 万条 `exact-chat-v1` 缓存记录可直接命中复用；历史上残留的少量 `extract-v1` 空行自然不再被查到，无破坏性影响。
- **归档竞赛 overlay 破坏性变更**：由于当前只测试最新 `mem2.0`，已移除历史 `schema-extract-v1`；归档目录 `infra/competition_schema_cache/` 的请求头已同步切至 `exact-chat-v1`（跨不同随机 UUID 不再命中同一条缓存，如再部署必须先停/改 API 再同步更新 `gateway/cache_profiles.py` 与 `gateway/runtime.py`，详见 `infra/competition_schema_cache/README.md`）。
- **主干 Gateway 与 `local-mini8` 协议校验边界**：为保持 Gateway 不判断 stage 的架构不变量与 10.7 万条 `exact-chat-v1` 既有缓存 100% 复用，主干 Gateway 仅执行 HTTP 2xx / 合法 JSON 对象 / 非空 `choices[].message.content` / 非 `length`/`content_filter` 校验；`local-mini8` 传输层额外执行阶段 `protocol_issue` 校验。若主干 Gateway 遇到偶发 200 非 JSON 坏响应被写入，可通过按 `cache_key` 删除对应行或重建受影响条目清理。
- **写缓存失败隔离**：主干 Gateway 与 `local-mini8` 在 `enqueue()` 丢写时均不抛错中断已成功的上游 200 响应，统一在审计行记录 `cache_write_rejected = "cache_write_dropped"`。
- **回滚**：本 Phase 仅涉及代码与配置模板，不改动 SQLite schema；若需回退直接 `git revert` 对应提交即可。

## 6. 最小充分测试矩阵

| 不变量 / 风险 | 层级 | 测试位置 |
| --- | --- | --- |
| 仅 `exact-chat-v1` 可用，旧 UUID profile (`extract-v1`/`schema-extract-v1`/`dedup-single-v1`/`dedup-batch-v1`) 全部 fail-closed 抛 `CacheProfileError` | unit | `tests/unit/gateway/test_cache_profile.py` |
| `exact-chat-v1` 对正文含 `[ID: <uuid>]` 的消息零改写，且对 `length`/`content_filter`/空内容/非 2xx 拒绝入库 | unit | `tests/unit/gateway/test_cache_profile.py` |
| 全部 `LLMStage` 映射到 `exact-chat-v1`，`LLMAdapter` 不再改写含 `[ID: <uuid>]` 的 user 消息或误触发旧校验 | unit | `tests/unit/evaluation/model_access/test_stage_mapping.py`、`test_llm_adapter.py`、`test_llm_call.py` |
| 主干 Gateway 命中跳过上游/key 池、持久化重启可命中、`CacheResponseInvalid` 写入 `cache_write_rejected` 审计、历史 profile 返回 400 | integration | `tests/integration/gateway/test_llm_response_cache.py`、`test_llm_gateway.py`、`test_cache_concurrency.py` |
| `local-mini8` 对新版 extract（含正文带 `[ID: <uuid>]`）走 `exact-chat-v1` 正常入库与命中，`protocol_issue` 拒写显式记入 `cache_write_rejected` | unit | `tests/unit/local_mini8/test_extract_cache_fallback.py` |
| 竞赛 Schema overlay 走 `exact-chat-v1` 正常命中且保持其余调用 bypass | integration | `tests/integration/competition_memory/test_schema_extract_cache.py` |
| 全仓库回归与 shell 语法检查无破坏 | regression | `uv_test python -m unittest discover -s tests -v` + `bash -n` |

## 7. 完成记录

- **实际变更**：按第 4 节清单落地全部删除与改造（净删除约 1,850 行历史 UUID 规范化与测试代码），并同步更新 `tests/integration/evaluation/model_access/test_dedup_cache_contract.py` 适配 `exact-chat-v1` 及 `cache_write_rejected` 审计断言。
- **验证结果**（`uv run --offline --no-project --python 3.11 ...` + `JiuwenMemory @ c64e5644`）：
  - `tests/unit/gateway`：45/45 OK（含 `finish_reason` 大小写、多 choice 截断、`message: null`、reasoning-only 用例）
  - `tests/unit/evaluation/model_access`：91/91 OK
  - `tests/unit/evaluation/control`：81/81 OK
  - `tests/unit/local_mini8`：32/32 OK（含 `bypass`/`read-write` 下非法 profile 返回 400、畸形 200 JSON、以及 `enqueue() == False` 返回 200 并记 `cache_write_dropped`）
  - `local-mini8/test_response_transport.py`：3/3 OK
  - `tests/integration/gateway`：39/39 OK（含 `bypass` 下历史 profile 返回 400 与 `read-write-required` 拒写完备性）
  - `tests/integration/evaluation/model_access`：11/11 OK
  - `tests/integration/competition_memory/test_schema_extract_cache.py`：2/2 OK
  - `tests/integration/local_mini8`：26/26 OK
  - `tests/e2e/locomo/test_locomo_gateway_chain.py` + `tests/e2e/evaluation/`：5/5 OK
  - 全量 `bash -n` 与 Markdown 文档卫生检查：OK
- **未执行 / 剩余事项**：
  - 尚未提交/推送分支或同步到 `113.47.11.30`，待用户确认后提交 PR 并部署。
  - `longmemeval_0804.yml` 与 `identity.py` 移除已废弃的 `source_id_normalization` 字段后会按预期刷新 `method_fingerprint`；线上现有 10.7 万条 `exact-chat-v1` SQLite 缓存键完全不变，继续 100% 复用。
