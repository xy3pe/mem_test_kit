# `mem_eval/sut` — Memory System Under Test Adapters & Observers

记忆引擎的 adapter/observer 边界，支持 JiuwenMemory、Resurface、Mnemotree 与 starwingMem（不含已退役的 MemOS）。

## 模块地图

| 路径 | 职责 |
| --- | --- |
| `protocol.py` / `factory.py` | `MemorySUT` 与 `SUTRuntimeConfigLike` 协议及 HTTP SUT 工厂 |
| `harness.py` / `eval_harness.py` | JiuwenMemory 薄 `MemoryAPI` 适配器（集中锁定私有 observer hook）与语料灌入/查询评估 Harness |
| `observer.py` | Observer 协议、JSON-safe `snapshot_value` 与 `ArtifactObserver` |
| `message_visibility.py` / `schema_temporal.py` | 提问时刻可见性过滤（`t_message <= cutoff`）与 schema-temporal 扩展/溯源翻译 |
| `backend_clients.py` / `memory_store_inventory.py` / `explorer_backends.py` | Redis/ES/Milvus 只读客户端、容量测量与回环诊断浏览器 |
| `http_client.py` / `http_service.py` | `mem-eval-sut-v1` 严格校验 HTTP 客户端与并发服务端 |
| `mcp_client.py` / `mcp_stdio.py` | 原生 Agent Memory MCP 工具面同步适配器与本机回环 stdio 中继 |
| `service_backend.py` / `third_party.py` | 第三方固定源码原生引擎（Resurface/Mnemotree/starwingMem）的持久生命周期与 store 级隔离 |

## 行为铁律

- 私有 observer hook（extract、`_dedup_batch`、`_persist`、`storage.recall`）严格只读，不得修改 candidates、MemoryUnits、检索结果、prompt、timing 或控制流。
- 共享 `SUTAdapter` 时，`storage.recall` 临时计时包装必须在 `_search_lock` 内安装与还原；`EvalHarness.ingest` 只按 seed key 合并 `_key2ids`/`_key_sessions`，严禁整体替换，以免并发 scope 互相抹除溯源。
- 同一 store 的 Add/seal/Search/delete 由 store 级互斥锁保护，不同 store 可并行；`registry_lock` 不得包住原生计算、模型 I/O 或目录清理。
- Operation scope 严格通过 `ContextVar` 隔离；原生任务、provider attempt 与最终 span 持久化后才可返回完成；禁止自动重发 uncertain Add。
- 第三方源码 checkout 必须零差异且匹配冻结 commit；inventory 与 explorer 只读，不得自动删除资源或访问非回环地址。
- LoCoMo Refined 与 LongMemEval 的 `question_time` 仅作提示词参考，不施加 `t_message` 上界过滤。

## 与其他子目录的边界

- 仅允许依赖 `mem_eval.common.*`、`mem_eval.model_access.*` 与 `mem_eval.storage.sut_journal`。
- 严禁导入 `mem_eval_gateway`、`mem_eval.engine` 或 `mem_eval_workbench`；不留 `sys.path.insert` / `sys.path.append` / `spec_from_file_location`。
