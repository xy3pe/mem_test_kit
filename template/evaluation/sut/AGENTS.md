# Evaluation SUT

`evaluation.sut` 是 JiuwenMemory 的唯一 adapter/observer 边界。

## 边界

- `harness.py` 调用公共 `MemoryAPI.add/search/list/inspect`，集中锁定 SUT 的私有 observer hook。
- 私有 hook 只能读取并生成 JSON-safe snapshot，不得修改 candidates、MemoryUnits、检索结果、
  prompt、timing 或控制流。
- `no_source.py` 保持评测的 `retain_source=false` 业务契约；不得散落回 `core` 或 `scripts`。
- SUT commit、adapter contract 和 private boundary 必须进入 attempt 证明。
- inventory 只读测量 backend，不建立第二状态源，不自动删除资源。

## 文件

- `harness.py`：薄 MemoryAPI adapter。
- `observer.py`：observer protocol、snapshot 和 artifact observer。
- `no_source.py`：evaluation-scoped extraction 替换和校验。
- `backend_clients.py`：按 allocation 装配并关闭 Redis/ES/Milvus 客户端，只用于测量和人工删除。
- `memory_store_inventory.py`：Redis/ES/Milvus 只读测量。

## 测试

使用 fake API/backend，不放宽到真实网络。observer-only 测试必须比较调用参数和返回结果前后
完全一致；私有边界变化必须同步 adapter contract 和 Phase 记录。
