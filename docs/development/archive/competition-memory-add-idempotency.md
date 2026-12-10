# 竞赛记忆服务 Add 幂等与并发准入加固

状态：implemented

## 1. 权威上下文

- 项目开发约束：`/Users/flyman/memory_eval/AGENTS.md`。
- 开发门禁：`docs/development/README.md`、`docs/development/AGENTS.md`。
- 相关架构原则：`docs/architecture/longmemeval-final-architecture.md` 第 3.3、4.7、6.4、12.3 节。
- 当前竞赛部署说明：`.assistant-artifacts/竞赛环境/deploy-next/README.md`。
- 当前 API overlay：`.assistant-artifacts/竞赛环境/deploy-next/api-overlay/app.py`。
- 当前运行 API 镜像：`ghcr.io/chin-alt/aml-memory-api:schema-temporal-98ac517-r4`。
- 当前运行 Gateway 镜像：`ghcr.io/chin-alt/aml-memory-api:schema-temporal-98ac517-r3`。
- 当前 API 入口：`POST /add`、`POST /search`、`GET /health`。
- 当前部署约束：单 API 进程、`workers=1`、`AML_MAX_CONCURRENCY=64`，由
  `/app/state/.../service.lock` 阻止同一 state directory 启动多个 worker。

本指南只处理竞赛记忆 API 的服务端并发与幂等语义，不改变 LongMemEval 的 run、method
fingerprint、模型参数、Gateway key 或测评调度。

## 2. 目标与不变量

目标：

- 竞赛端不修改调用代码时，Add 重试不再因为“同一用户已有 Add 在处理”收到
  `409 user_busy`。
- 同一 `(user_id, request_id)` 且 canonical payload digest 相同的并发请求合并为一次实际写入；
  所有等待者返回同一成功响应。
- 同一 `user_id` 的不同 Add 请求按到达顺序串行执行，后到请求等待前一个完成。
- 同一 `user_id` 的 Search 等待已排队的 Add 完成，不能读取半完成或旧 generation。
- 不同 `user_id` 仍可并行执行，直到 `AML_MAX_CONCURRENCY`。
- 真正冲突仍 fail closed：同一 `(user_id, request_id)` 对应不同 payload 时返回
  `409 request_id_payload_conflict`。
- 保持现有 Add 和 Search JSON 响应格式不变。

必须保持的不变量：

- 一个 `(user_id, request_id)` 在任一时刻最多有一个 leader 执行 backend 写入。
- 相同 digest 的 N 个并发重试只产生 1 次 backend Add。
- 同一 `user_id` 的 backend Add/Search 最大并行度为 1。
- 不同用户不受其他用户的长 Add 阻塞。
- 等待队列中的请求不占用 FastAPI/AnyIO worker thread，也不占用正在执行并发槽。
- Search 只会看到已完成的 generation。
- ledger 的 `done`、`dirty`、`generation` 和 `(user_id, request_id)` 唯一约束仍是持久化事实源。
- 服务重启后，没有进程内 in-flight 记录的 `done=0` 请求按现有 dirty recovery 逻辑重建。
- API 不记录 payload 正文、Authorization、API key 或完整 upstream 请求。

非目标：

- 不增加客户端可调用的异步 job、callback、SSE 或轮询 API。
- 不返回 `202 Accepted` 表示尚未写入完成。
- 不改 `request_id`，不清理 ledger，不重建 memory store，不清空 Redis/ES/Milvus。
- 不在本改动中调整 LLM、embedding、Gateway、并发 key、temperature 或 token 参数。
- 不支持多个 API worker 或多实例共享内存锁；部署仍必须是单进程、单实例。
- 不把响应内容持久化为第二份幂等真源；成功响应可由请求 identity 重建。

## 3. 当前事实与故障原因

### 3.1 当前代码路径

以下代码路径描述升级前的故障基线，不是 r4 的最终行为。

```text
POST /add
-> aml_adapter.app.execute("add", payload)
-> MemoryService.add()
-> MemoryService.admission(user_id, "add")
-> global BoundedSemaphore.acquire(blocking=False)
-> per-user stripe lock.acquire(blocking=False)
-> Ledger.prepare()
-> Mem2Backend.add()
-> Ledger.finish()
```

当前 `admission()` 对 Add 使用非阻塞用户锁。抢锁失败立即抛出：

```json
{"error":"user_busy"}
```

HTTP 409，并统一携带 `Retry-After: 2`。真正的 payload 冲突在拿到用户锁之后由
`Ledger.prepare()` 返回：

```json
{"error":"request_id_payload_conflict"}
```

### 3.2 生产证据

- 2026-10-26 的 `/add` 访问日志中，83 次 409 的响应体全部为 21 字节，对应
  `{"error":"user_busy"}`。
- 409 以约 2 秒间隔重复，符合当前 `Retry-After: 2` 的客户端重试行为。
- 单个 Add 实测持续 2027 秒和 11440 秒，后者约 3 小时 10 分钟。
- Nginx 当前业务 location 的 `proxy_read_timeout` 和 `proxy_send_timeout` 为 1800 秒。
- 访问日志存在 5 次 499 和 1 次 504，说明客户端或代理可能先结束等待，而 backend 继续执行。
- 当前 ledger 中 71 条请求全部 `done=1`，15 个用户全部 `dirty=0`，无 pending，
  71 个 `(user_id, request_id)` 全部唯一。

结论：本次 409 不是请求内容冲突，也不是 ledger 脏数据；核心问题是长时间同步 Add 持锁期间，
服务端把“处理中重试”和“同用户并发写入”都映射成了不可恢复的 `user_busy`。

## 4. 设计与契约

### 4.1 对外 API

`POST /add` 请求和成功响应不变：

```json
{
  "request_id": "eval:<run_id>:locomo_refined:conv-0:chunk-0",
  "user_id": "eval:<run_id>:locomo:conv-0",
  "session_id": "eval:<run_id>:sample:0",
  "messages": [
    {
      "role": "user",
      "timestamp": 1704067200000,
      "content": "raw memory text"
    }
  ]
}
```

```json
{
  "success": true,
  "request_id": "eval:<run_id>:locomo_refined:conv-0:chunk-0",
  "user_id": "eval:<run_id>:locomo:conv-0",
  "session_id": "eval:<run_id>:sample:0"
}
```

`POST /search` 请求和成功响应不变：

```json
{
  "query": "Which answer best matches the memory?",
  "options": ["A. First answer", "B. Second answer"],
  "user_id": "eval:<run_id>:locomo:conv-0",
  "top_k": 100
}
```

```json
{
  "data": [
    {
      "id": "mem_123",
      "content": "remembered fact text",
      "score": 0.87,
      "created_at": "2026-07-01T12:00:00Z"
    }
  ]
}
```

### 4.2 Add 状态判定

canonical digest 继续使用当前算法：

```python
canonical = json.dumps(
    request.model_dump(),
    sort_keys=True,
    ensure_ascii=False,
    separators=(",", ":"),
)
digest = hashlib.sha256(canonical.encode()).hexdigest()
```

服务端在处理每个 Add 前按下列顺序判定：

| 持久化/内存状态 | 动作 |
| --- | --- |
| ledger 中同 request identity，digest 不同 | 立即 409 `request_id_payload_conflict` |
| ledger 中同 request identity，`done=1` 且 user `dirty=0` | 直接返回既有成功响应，不调用 backend |
| 进程内有同 request identity 且 digest 相同的 flight | 加入该 flight，等待并复用结果 |
| 进程内有同 request identity 但 digest 不同 | 立即 409 `request_id_payload_conflict` |
| 无 pending flight，ledger 为 new、`dirty=0` 或 `done=0` | 创建 leader，按用户队列执行 |
| 无 pending flight，ledger user `dirty=1` | 创建 leader，按现有 `rebuild()` 恢复 |

`request_id_payload_conflict` 的响应不携带 `Retry-After`，因为更换等待时间不会使请求合法。

### 4.3 同一请求合并

新增进程内 `AddFlight`：

```text
AddFlight
  user_id
  request_id
  digest
  asyncio.Task<dict>
```

- leader task 由 registry 创建一次。
- 所有同 digest follower 使用 `asyncio.shield(task)` 等待，不取消 leader task。
- follower 的 HTTP 连接断开只影响 follower；leader 继续完成并由 ledger 记录成功。
- leader 成功后，当前等待者都收到相同 JSON。
- leader 失败时，当前等待者收到相同 typed error；ledger 保持 dirty，下一次重试进入现有 recovery。
- flight 完成后从 registry 删除；之后的重试由 ledger 的 `done/dirty` 状态处理。
- 同一 request identity 的 payload conflict 在 leader 执行前即可拒绝，不进入用户队列。

### 4.4 同一用户串行

新增 `UserSerialGate`，按 `user_id` 管理 FIFO 等待：

- Add leader 和 Search 都先获取该用户的 gate。
- 同用户不同 `request_id` 的 Add 在 gate 内按到达顺序执行。
- Add 执行期间，同用户 Search 等待，不返回旧 generation 或空结果。
- Search 执行期间，同用户 Add 等待。
- gate 只保护同一用户；不同用户互不阻塞。
- gate 使用 `asyncio.Lock` 的公平等待顺序，并做引用计数清理，避免每出现一个新用户就永久增长锁对象。

### 4.5 全局执行并发

- `AML_MAX_CONCURRENCY=64` 表示正在调用 backend 的最大请求数。
- 新增 `AML_MAX_WAITING_REQUESTS=256`，表示等待用户 gate 或全局执行槽的唯一请求上限。
- 已在 `AddFlight` 中的同 digest follower 不计入唯一请求队列；它们只等待现有 flight，避免重试storm触发 429。
- 唯一请求队列达到上限时返回 `429 capacity_exceeded`，`Retry-After: 30`。
- 等待本身不得占用 FastAPI/AnyIO worker thread；只有获得用户 gate 和全局槽后才通过
  `to_thread.run_sync()` 调用同步 backend。
- `/health` 改为 async，长 Add 或排队不得使健康检查线程饥饿。

### 4.6 API 错误语义

| 状态码 | error code | 含义 | Retry-After |
| --- | --- | --- | --- |
| 422 | `invalid_request` | 请求 schema 非法 | 无 |
| 401 | `unauthorized` | API token 错误 | 无 |
| 409 | `request_id_payload_conflict` | 同 identity，payload digest 不同 | 无 |
| 413 | `payload_too_large` | 超过 `AML_MAX_BODY_BYTES` | 无 |
| 429 | `capacity_exceeded` | 唯一请求等待队列已满 | 30 秒 |
| 503 | `backend_unavailable` | backend 执行失败 | 30 秒 |

删除 `409 user_busy` 和 `425 user_busy`。资源繁忙不再伪装成幂等冲突或用户操作错误。

### 4.7 请求生命周期

```text
request received
-> authenticate and validate
-> compute canonical digest
-> ledger classify
   -> conflict: 409
   -> done+clean: 200
   -> new/recoverable:
      -> get or create AddFlight
         -> existing same digest: await flight
         -> existing different digest: 409
         -> new leader:
            -> reserve user gate in arrival order
            -> acquire global execution slot
            -> Ledger.prepare()
            -> rebuild() if dirty
            -> backend.add()
            -> Ledger.finish()
            -> publish result to all waiters
            -> release global slot and user gate
            -> remove flight
```

Search 生命周期：

```text
request received
-> authenticate and validate
-> reserve user gate in arrival order
-> acquire global execution slot
-> Ledger.user()
-> rebuild() if dirty
-> backend.search()
-> release global slot and user gate
-> return data
```

### 4.8 事务与恢复

- ledger schema 不变，不新增持久化 `in_progress` 状态。
- `done=0` 只表示“意图已落盘但未完成”，并不证明当前进程仍有 in-flight flight。
- 进程内 registry 只负责合并当前进程内的等待者。
- 进程重启后 registry 为空；新的 Add 通过现有 `dirty=1` recovery 重建 generation。
- 当前 `ProcessLock` 和单 worker 约束是内存 registry 正确性的前置条件。
- `Ledger.prepare()`、`Ledger.finish()` 和 unique constraint 保持原事务语义。
- 不迁移或清空现有 ledger；新版本可以直接继续使用
  `/app/state/schema-temporal-deepseek-v41-flash-v2/requests.sqlite3`。

### 4.9 可观测性

实际实现复用现有 `DiagnosticLog.span("api.add")` 记录 API 总耗时，并在 admission 层记录：

- `mode`: `leader | replay_wait`
- `user`: 用户 ID 的 SHA-256 前 12 位
- `request`: request ID 的 SHA-256 前 12 位
- `duration_ms`
- `result`: `ok | request_id_payload_conflict | capacity_exceeded | backend_error`

ledger 的已完成 replay 单独记录 `add_ledger result=replay_hit`。当前实现没有记录队列等待时长、
运行中请求数或等待请求数；排障时使用后端连接数、服务指标和访问日志交叉判断。

禁止记录 payload、prompt、Authorization、API key 和完整 upstream response。

验收日志不得再出现 Add `409 user_busy`。

### 4.10 Nginx 超时

竞争服务业务 location 调整为：

```nginx
proxy_connect_timeout 30s;
proxy_send_timeout 21600s;
proxy_read_timeout 21600s;
```

理由：

- 已观测 Add 最长约 11440 秒。
- 1800 秒会先断开请求，而后端仍继续执行，导致客户端重试与锁持有周期错位。
- 21600 秒是覆盖观测尾延迟的部署上限，不改变 backend 单次 LLM timeout。

该配置只属于部署运维，不进入 memory fingerprint。

## 5. 文件变更

实现位于竞赛 API 镜像源码，不修改 LongMemEval 的 `template/evaluation` 或 `template/gateway`。

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `adapter/aml_adapter/admission.py` | `AddFlight` registry、`UserSerialGate`、queue capacity、请求生命周期 |
| 修改 | `adapter/aml_adapter/service.py` | Add/Search 接入 async coordinator；移除 `user_busy` 分支 |
| 修改 | `adapter/aml_adapter/state.py` | 增加只读 ledger classify/lookup，返回 digest、done 和 user dirty |
| 修改 | `adapter/aml_adapter/app.py` | async Add/Search/health、retry header、typed error 映射 |
| 复用 | `adapter/aml_adapter/diagnostics.py` | 保留现有 API span；不记录 payload、Authorization 或 upstream 正文 |
| 未改 | `adapter/aml_adapter/models.py` | Add/Search schema 保持不变 |
| 修改 | 镜像测试配置 | `AML_MAX_CONCURRENCY=64`、`AML_MAX_WAITING_REQUESTS=256` |
| 新增 | `tests/unit/test_add_admission.py` | digest、flight 合并、冲突、用户 gate 顺序 |
| 新增 | `tests/integration/test_add_admission.py` | FastAPI 并发 Add、重复 Add、同用户 Search 等待 |
| 复用 | `tests/unit/test_add_admission.py` | stale `done=0` 恢复、完成 replay 和失败后重试也在此覆盖 |
| 修改 | 竞赛部署 `server.env.example` | 新等待队列上限 |
| 修改 | 竞赛部署 `README.md` | 新错误语义、并发和 Nginx 超时 |
| 修改 | 竞赛部署 `smoke.py` | 增加并发同 request replay 验证 |

实现时必须把当前镜像内 baseline `service.py` 和 `state.py` 纳入与 `app.py` 相同的可审计
release source，不允许只改运行中的容器。

## 6. 实施步骤

1. 为当前行为补一个失败回归测试：同 request digest 在 backend 未完成时并发两次，现状为一次 200、
   一次 409 `user_busy`。
2. 实现 canonical digest 分类测试：
   - 同 identity、同 digest 合并。
   - 同 identity、不同 digest 返回 `request_id_payload_conflict`。
   - 已完成且 clean 的 replay 不调用 backend。
3. 实现 `AddFlight` registry 和 `asyncio.shield()` 等待，证明 follower 取消不影响 leader。
4. 实现 `UserSerialGate`，证明同用户 A、B、C Add 按 A、B、C 顺序执行且 backend 最大并发为 1。
5. 把 Add controller 接入 `MemoryService`，保留 `Ledger.prepare()`、`rebuild()` 和 `finish()` 的
   现有事务边界。
6. 把 Search 接入同一用户 gate，证明 Add 未完成时 Search 不会读到旧 generation。
7. 将 Add/Search/health 入口改为 async；只在 gate 内通过 `to_thread.run_sync()` 进入同步 backend。
8. 加入唯一请求队列上限和 429 `capacity_exceeded`，确保同 request follower 不占唯一队列名额。
9. 更新错误 header、诊断日志和竞赛部署 smoke。
10. 构建不可变新镜像并部署到隔离测试环境；使用同一 state schema 做恢复测试。
11. 生产发布前暂停新 Add，确认 ledger 无 pending 和用户 `dirty=0`；发布后先跑 smoke，再恢复原任务。

## 7. 最小充分测试

### 7.1 单元测试

文件：`tests/unit/test_add_admission.py`

必须覆盖：

- 相同 `(user_id, request_id)` 和相同 digest 的 64 个并发调用只创建一个 leader。
- 相同 identity、不同 digest 在 backend 调用前返回
  `409 request_id_payload_conflict`。
- 同一用户 A、B、C 三个不同 request 的 backend 最大并发为 1，执行顺序为 A、B、C。
- 不同用户可同时进入执行槽。
- 已完成且 `dirty=0` 的 request 返回 `replay_hit`，backend 调用数为 0。
- `done=0, dirty=1` 且无 flight 时只创建一个 recovery leader。

### 7.2 集成测试

文件：`tests/integration/test_add_admission.py`

使用 FastAPI/ASGI、临时 SQLite 和 fake backend，不访问真实 LLM、embedding、Redis、ES 或 Milvus。

必须覆盖：

- 第一个 Add 阻塞在 fake backend 时，并发提交 64 个同 payload/request_id 请求：
  - backend Add 调用 1 次。
  - 所有请求最终均为 200。
  - 响应 JSON 完全一致。
  - 不出现 `409 user_busy`。
- 同一 `user_id` 的 A、B 两个不同 request 并发提交：
  - B 等待 A。
  - 两个请求最终成功。
  - ledger 顺序为 A、B。
- Add 阻塞期间提交同用户 Search：
  - Search 在 Add 完成前不调用 backend。
  - Add 完成后 Search 使用新 generation。
- 同 request_id 不同 content 返回 409 `request_id_payload_conflict`，且无 `Retry-After`。

follower 取消后 leader 继续完成由 `tests/unit/test_add_admission.py` 在 controller 层覆盖；HTTP 集成层
不重复验证同一取消语义。

### 7.3 恢复测试

不新增独立恢复测试文件；恢复路径合并在 `tests/unit/test_add_admission.py` 和
`tests/integration/test_add_admission.py` 中，避免重复构造相同 fixture。

必须覆盖：

- ledger 中存在 `done=0, dirty=1` 但进程 registry 为空时，新 Add 触发一次 `rebuild()`。
- leader backend 失败后，当前 followers 收到同一 503；下一次重试能进入 recovery。
- 服务重建 registry 后不会把 `done=1, dirty=0` 请求再次写入 backend。

### 7.4 部署 smoke

`.assistant-artifacts/竞赛环境/smoke.py` 覆盖真实 HTTP 路径：

1. 创建唯一 user/request。
2. 并发提交 8 个完全相同 Add，等待全部返回。
3. 断言全部 200 且 response 完全一致。
4. 再提交一次同 payload 的 Add，断言 ledger replay 返回相同响应。
5. 使用原 request_id、修改 content，断言 409 `request_id_payload_conflict`。
6. 执行 Search，断言能检索到已写入内容，并验证陌生 user 返回空结果。
7. 检查日志和响应中不存在 `409 user_busy`。

smoke 不额外创建同用户的第二个合法 request，以控制真实模型调用成本；不同 request 的同用户串行
以及 Search 等待已由 ASGI 集成测试覆盖。

8 个并发足以覆盖真实 HTTP 合并路径；64 个进程内并发由 ASGI 集成测试覆盖，避免部署 smoke
产生不必要的大模型调用。

### 7.5 命令

镜像源码使用 Python 3.11 和 `uv`：

```bash
PYTHONPATH=api-overlay uv run --no-project --python 3.11 \
  --with 'fastapi>=0.115,<1' \
  --with 'httpx==0.28.1' \
  --with 'anyio>=4,<5' \
  python -m unittest discover -s tests/unit -p 'test_add_admission.py' -v

PYTHONPATH=api-overlay uv run --no-project --python 3.11 \
  --with 'fastapi>=0.115,<1' \
  --with 'httpx==0.28.1' \
  --with 'anyio>=4,<5' \
  python -m unittest discover -s tests/integration -p 'test_add_*.py' -v

AML_API_KEY="$(sed -n 's/^AML_API_KEY=//p' server.env)" \
  uv run --no-project --python 3.11 \
  --with 'httpx==0.28.1' \
  python ../smoke.py --base-url http://127.0.0.1:8000
```

直接测试清单：

```text
tests/unit/test_add_admission.py
tests/integration/test_add_admission.py
.assistant-artifacts/竞赛环境/smoke.py
```

不额外增加真实 LLM E2E；本改动的风险集中在 API 并发、等待和 ledger 状态，fake backend 能精确统计
调用次数和并发顺序。

## 8. 验收与回滚

行为验收：

- 同 request concurrent replay 全部 200，backend 只执行一次。
- 同用户不同 Add 串行完成，不返回 `user_busy`。
- 同用户 Search 不读取处理中状态。
- 同 request 不同 payload 仍返回 409 `request_id_payload_conflict`。
- Add/Search 成功响应 schema 与当前完全一致。
- `/health` 在长 Add 和队列等待期间 1 秒内可响应。

数据验收：

- 不新增或清空 ledger 文件。
- 71 条既有 request identity 在升级后仍可 replay。
- `done`、`dirty`、`generation` 语义不变。
- 任意失败后不能出现两个 leader 同时为同一 user 写入。

资源验收：

- 64 个同 request 并发只占 1 个 backend 执行槽。
- 不同用户最多同时占用 `AML_MAX_CONCURRENCY=64` 个执行槽。
- 唯一等待请求超过 `AML_MAX_WAITING_REQUESTS=256` 时返回 429，不在内存中无限排队。

回滚：

- 停止新 Add，等待当前 flight 完成并确认 ledger 无 pending。
- 部署回上一 API 镜像或 overlay。
- 保留同一 state directory；本改动没有 ledger schema migration。
- 回滚不删除已完成的 memory store，不更换 request_id。

## 9. 风险与未决事项

风险：

- 长时间 HTTP 连接会占用 Nginx connection slot，必须根据竞赛并发调整 worker_connections。
- 等待中的 Search 在极端情况下会等待很长时间；这是保持 read-after-write 一致性的代价。
- 单实例内存 registry 不支持多 worker；若未来水平扩容，必须改为分布式 lease/idempotency。
- leader task 的异常如果不被所有 follower 消费，可能产生未取回 exception；实现必须注册 done callback
  或在 flight 清理时读取异常并记录。
- 6 小时代理超时只覆盖已观测尾延迟；若单 Add 再超过上限，仍需要性能治理或 Job API，不能继续无限加
  timeout。

未决事项：无。

## 10. 实施结果（2026-10-27）

实现结果：

- r4 API 镜像从 r3 叠加源码构建，业务代码已固化进镜像；运行时不再 bind mount `app.py`、
  `service.py` 或 `openai_llm.py`。
- 正式 API 镜像：`ghcr.io/chin-alt/aml-memory-api:schema-temporal-98ac517-r4`。
- LLM 和 embedding Gateway 继续使用 r3，避免把 API 并发改动带入代理进程。
- 保持单 API 进程、`workers=1`，不可水平扩容为多个共享同一 state 的实例。
- 模型与并发参数未改变：`DeepSeek-V4.1-Flash-1017`、reasoning effort `low`、temperature `0.0`、
  max_tokens 省略；embedding `BAAI/bge-m3`、1024 维；API 执行并发 64、唯一等待上限 256；
  LLM Gateway 全局并发 20。

验证结果：

- 本地单元测试 6 个通过，本地 ASGI 集成测试 4 个通过。
- 在远端 r4 容器内重新执行同一套测试，6 个单元测试和 4 个集成测试全部通过。
- Canary 和正式 8000 服务均通过真实 smoke：
  `PASS: health, concurrent Add coalescing, idempotent replay, conflict, Search, isolation`。
- 正式 API 容器 `aml-ordinary-api-1` 状态为 healthy，镜像 ID 为
  `sha256:7ab7fd22bd315f21413d5af584f4f85b277323672bcfa28fe66bad3e65b5c0cf`。
- 正式容器只挂载 `aml-ordinary_api-state` 和只读 `runtime/memory.yml`，不再挂载源码 overlay。
- 部署前后 ledger 保持连续：71 条既有请求全部 `done=1` 且用户 `dirty=0`；正式 smoke 后为 72 条，
  仍无 pending 或 dirty 用户。
- 新容器日志未发现新的 `409 user_busy`、429、503 或 Traceback。
- LLM Gateway 有 2 个 active key，无冷却、配额或 RPM 限流；embedding Gateway 有 1 个 active key，
  无限流。
- 同步了远端 `tests/` 目录；canary 容器、`r4-canary-20261027` state 和 `.r4-build` 已清理，
  正式 API state、镜像和 ledger 未删除。

偏离与遗留：

- 未新增独立 `test_add_recovery.py`；恢复行为已由现有单元和集成测试覆盖。
- admission 日志未增加 pending/running/queue wait 指标；当前排障依赖现有 API span、Gateway 指标和
  访问日志。
- 单实例内存 flight registry 仍不支持水平扩容；若未来需要多实例，必须改用分布式 lease/idempotency。
- 6 小时反向代理超时只覆盖已观测尾延迟；超过上限仍需性能治理或异步 Job API。
