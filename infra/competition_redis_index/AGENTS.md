# Competition Redis Prefix Index

本目录只承载竞赛 API 镜像的 Redis KV 局部索引 overlay 和迁移/审计工具，不承载评测方法或模型语义。

## 边界

- `redis_kv.py` 必须从当前竞赛 API 镜像实际 import 的 baseline 派生，只改变 scope 范围查询、
  原子 CRUD 索引维护和对应私有 helper。
- 业务 payload 的完整 key、value、TTL 和 scope 命名不变；保留索引 key 只作为可重建派生数据。
- 不得修改 `aml_adapter`、Gateway、`runtime/memory.yml`、ledger schema 或模型配置。
- 迁移和审计 CLI 不得读取或输出 API key、模型 key、完整配置或 payload 内容。
- 不支持 Redis Cluster，不引入 RediSearch/Redis Stack，不在索引缺失时回退全 keyspace `SCAN`。
- 生产切换只允许替换目标服务的 `AML_API_IMAGE` 并重建 `api`，不得重建或删除数据 volume。

## 文件职责

- `redis_kv.py`：运行时 Redis KV 实现。
- `prefix_index.py`：backfill、verify、payload/storage/ledger/fingerprint audit 和索引清理 CLI。
- `Dockerfile.commercial`、`Dockerfile.open-source`：分别从两套当前运行镜像派生。
- `README.md`：构建、隔离验证、迁移、切换和回滚命令。
