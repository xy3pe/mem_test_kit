# Evaluation Storage

`evaluation.storage` 提供不可变 artifact 与 SQLite RunStore 的事务 primitives。

## 边界

- 不推断 stage、prompt、cache profile 或评测成败；调用方传入已构造的 contracts。
- artifact 大对象写文件；SQLite 只保存 event、stage projection、artifact metadata 和 lease。
- 不保存 API key、upstream payload 或明文 secret。
- 所有 stage 终态必须通过同一 SQLite transaction 提交 event、artifact metadata 和 state。
- artifact path 一律相对 store root；拒绝 absolute path、反斜杠和 parent traversal。

## 文件

- `artifact_store.py`：temp file、fsync、atomic publish、SHA-256 和 integrity validation。
- `profile_yaml.py`：按内容摘要保存原生配置版本，在任务目录发布带 UTC 时间的不可变快照，并校验读取的字节。
- `sut_journal.py`：原生 SUT 服务的持久 scope、receipt、source ID 和 observation；不解释模型或 stage 成败。
- `run_store.py`：WAL SQLite schema、lease acquisition、transactional stage commit 和 reopen query。
- `run_store.py` 同时维护 `run_schedules`、`scheduler_jobs`、task projection 和 fenced scheduler lease；claim/finish 的短事务是调度事实源。
- `run_store.py` 同时维护 memory-store active references，供跨 RunStore 删除保护查询。
- `evaluation_jobs.py` 在同一 RunStore 数据库保存 string history/query job、依赖和 lease；query
  job 只能在其 history job succeeded 后 claim；失败 query 重排与控制事件在同一事务提交。
- `turn_checkpoints.py` 在同一 RunStore 数据库保存 turn 级 checkpoint；只有 completed 可用于 resume skip；
  pending/failed 必须 fail closed。
- 读取其他 run 时必须使用 `RunStore(..., read_only=True)`；只读连接固定 `mode=ro` 和
  `PRAGMA query_only=ON`，不得通过普通连接读取 source run。
- SQLite worker 连接固定使用 WAL 和 30 秒 busy timeout；长阶段计算不得包在写事务内。

## 测试

文件系统与 SQLite 边界测试放在 `tests/integration/evaluation/storage/` 或对应 unit 目录，
全部使用临时目录。不得读取正式 run 数据。
