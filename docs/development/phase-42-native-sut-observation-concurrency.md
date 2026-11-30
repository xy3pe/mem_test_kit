# Phase 42: 原生 SUT 并发执行与准确观测

状态：implemented

本指南的实施范围为开发与隔离验证。正式测评的启动、停止、重跑、删除和部署切换按用户的明确运行指令执行；
不得修改正在运行的 sealed deployment。`ready` 表示设计可以实施，不表示新实现已经通过验收。

## 1. 权威上下文

- [最终目标架构](../architecture/longmemeval-final-architecture.md)：第 3.3 节 SUT 完成屏障，
  第 5.1–5.4 节身份，第 5.11 节 observer，第 7、8 节性能、成本和可观测性。
- [最终实施计划](../architecture/longmemeval-implementation-plan.md)：第 1.1 节开发门禁，
  第 14 节不可变发布和回滚。
- [工程结构](../architecture/engineering-structure.md)：第 4–6 节依赖、文件归属和模块约束。
- [Phase 41](phase-41-third-party-native-suts.md)：固定上游源码、provider seam、原生算法一致性、
  receipt、完成语义和模型成本口径。
- [第三方对比运行指南](third-party-sut-comparison.md)：冻结输入、模型与协议、服务及 canonical 运行入口。

前置能力：Resurface、Mnemotree 已有独立 store、持久 receipt/source/observation、HTTP 服务和
canonical worker 的 usage 汇总链路。本 Phase 替换 Phase 41 的“单进程操作锁”实现；其余方法合同继续有效。

## 2. 目标与不变量

目标：取消为了观测归属而持有的进程级执行锁，让不同 history/store 的 Add、seal、Search 并行，
在有足够独立任务时支持 64 个 worker，同时保持每次模型 attempt 的成本和耗时可准确追溯。

必须保持：

1. 输入 event 的内容、role、timestamp、session、顺序以及请求 TopN 不变；不通过改变题面或引擎内部策略提速。
2. 同一 store 的写入和生命周期操作互斥；canonical worker 继续逐 event 等待 Add 返回，维持输入顺序。
3. 不同 store 不因另一 store 的模型调用、原生计算或网络等待而阻塞在适配层全局执行锁上。
4. 每个 observation 属于唯一的 run/history/store/store attempt/operation；检索同时绑定 query 和 retrieval execution。
5. 原生工作、provider attempt 与同步观测写入全部结束后，才能发布成功 receipt、完成状态或 Search watermark。
6. 失败、重试、cache hit、missing usage、延迟构建和原生降级继续如实保留，不用零 token 填补缺失证据。
7. 拆锁前后，确定性 provider 下的 ID、content、score、顺序、来源、短缺原因和 degraded 状态一致。

非目标：本 Phase 不改上游源码、切块、packing、邻居、merge、候选或排序；不提高 Mnemotree 内部 batch/concurrency；
不增加 provider 重试层；不重配共享 Gateway；不解锁 starwingMem；不把同一 store 的 Search 改为并行。
同一 store 的并行 Search 需要独立验证原生线程安全和检索时写回语义，属于后续优化。

## 3. 当前事实

| 位置 | 已核实行为 | 本次处理 |
| --- | --- | --- |
| `template/evaluation/sut/service_backend.py` 的 `NativeSUTBackend` | `self.lock = threading.RLock()` 包住 create/add/seal/status/search/delete/close；`self.context` 为共享归属字段 | 替换执行锁与共享上下文 |
| 同文件 `_engine()` | 已按 store_id 缓存 engine；每个 store 有独立目录 | 保留资源隔离，明确创建、关闭和删除互斥 |
| `template/evaluation/sut/third_party.py` 的 `MnemotreeNative` | 每 store 一个 `EvidenceEngine` 和 `native.sqlite3`；`asyncio.run()` 等待原生 Add/Search | 不改原生完成语义 |
| 同文件 `Embedder.embed_documents()` | batch=10，调用内 semaphore=8，TaskGroup 等待 `asyncio.to_thread(seam.embed, ...)` | 保留并验证上下文贯穿任务和线程 |
| `template/evaluation/model_access/sut_embedding.py` | 每次逻辑调用新建 `ObservedTransport`；每 attempt 在 finally 同步回调 observe | 保留 attempt/retry/usage 归属与同步提交 |
| `template/evaluation/storage/sut_journal.py` | 一个服务 root 共用 `journal.sqlite3`；WAL、每次独立连接、30 秒 busy timeout | 保留短事务，不为模型调用持有 SQLite 写事务 |
| 同文件 `watermark()` | 按 store 查询 `MAX(seq)`，seq 是服务 journal 全局自增值 | 不把 watermark 当本 store 行数或连续序列 |
| `template/evaluation/sut/http_service.py` | 已使用 `ThreadingHTTPServer`，默认 listen backlog=5 会限制 64 路连接 | 保留该实现并将服务 backlog 设为 128 |
| `template/evaluation/scripts/canonical_job_worker.py` | 按 operation 汇总 Add；分页读满 observation watermark；保留 history wall 与 deferred usage | 作为回归边界，不重写汇总链路 |

原生源码固定在 Phase 41 的 commit：Mnemotree `6571649e7006bc30c721f708ca3336fbd9a9f196`，
Resurface `2e56bdbc9908b3798b08fde87f03a17ef9e4bc7a`。本地 checkout 仅作验证依赖，不提交或修改其 tracked 文件。
Mnemotree 自身 SQLite store 有实例级锁；不同 store 使用不同实例，不需要适配层进程锁保护它们。

## 4. 设计与契约

### 4.1 执行锁和生命周期

`NativeSUTBackend` 保留一条执行路径，使用以下字段替换 `self.lock`：

- `_registry_lock: threading.Lock`：只保护 store 锁表、engine 注册表和 closing/closed 标志。
- `_store_locks: dict[str, threading.RLock]`：同一 store 的 create/add/seal/status/search/delete 使用同一把锁。
- `_closing`、`_closed`：禁止关闭过程中新请求重新创建 engine。
- `engines`：继续按 store_id 保存原生实例，访问注册表时受 registry lock 保护。

锁顺序固定：短持 registry lock 取得或创建 store lock → 释放 registry lock → 取得 store lock →
短持 registry lock 再检查服务状态或访问注册表。禁止持 registry lock 等 store lock，禁止跨 store 嵌套持锁。
原生构造、数据库 I/O、模型调用、engine.close 和目录删除全部在 registry lock 外执行。

具体规则：

1. `_store_guard(store_id)` 封装锁获取与二次 closing 检查，返回本次外层操作的 `store_lock_wait_ms`。
   内部 status 查询使用已持锁的私有实现，不重复开启 operation 或计量等待。
2. `_engine()` 仅在已持目标 store lock 时执行。检查 journal 的 identity/deleted 状态，在 registry lock 外构造，
   短持 registry lock 注册。并发 create 同一个 store 只生成一个实例。
3. Add 的 receipt 检查、begin、原生 add、observation 提交、finish 保持在同一个 store 临界区。
   seal/Search/delete 与该 store 的 Add 互斥；其他 store 正常工作。
4. `status()` 对同 store 读取一致快照。`observations()` 继续使用 journal 的独立只读查询路径，允许运行期间分页审计。
5. `delete()` 等本 store 已进入的工作结束后，再关闭 engine、删除自身目录、写 deleted tombstone。
   保留该 store lock 直到 backend.close，避免等待线程与新线程拿到不同锁；deleted store 不得重建。
6. `close()` 先在 registry lock 内置 closing 并快照 store lock，释放 registry lock 后逐个等锁和关闭 engine。
   已开始的工作可完成；已取到锁引用但尚未进入的工作二次检查后拒绝。全部 engine 关闭后才释放 root 的 flock。
   重复 close 幂等；关闭失败不得宣称完成或提前释放 root 所有权。

`RLock` 不提供 FIFO。相同 history 的输入顺序由 canonical worker 顺序发 Add 保证；本 Phase 不承诺
把任意并发客户端发送的 Add 自动重排为历史顺序，也不新增事件排序协议。

### 4.2 operation 上下文与跨线程归属

在 `service_backend.py` 内定义有类型的 `NativeOperationContext` dataclass，包含：

- 冻结的 `SUTScope`、operation_id、trigger_phase、query_id。
- 本次 operation 的计时起点、store_lock_wait_ms。
- 本次 operation 专用的 observation 写入失败标记 `threading.Event`。

每个 backend 持有 `ContextVar[NativeOperationContext | None]`，默认 None。`_operation()` 使用
`token = context_var.set(context)` 建立作用域，并在最外层 finally 中无条件 `reset(token)`。
只拒绝当前执行上下文内的嵌套 operation；不同线程/task 的 operation 可以同时存在。
不得在 dataclass 内存放由其他 operation 复用的 dict、usage 累加器或当前 request 字段。

`_observe()` 只通过当前 ContextVar 取归属，构造独立行并同步调用 `journal.observe()`。
无上下文时明确失败，不退回“最近一次 operation”或进程默认 scope。
所有已有 SUTObservation 字段继续由当前 operation 生成；attempt、logical_request_id、model、cache_status、
http_status、usage_status 和 usage 继续由 provider seam 提供，不合并并发 attempt。

Mnemotree 当前的 asyncio task 与 `to_thread` 路径保留；实现需使用 Python 3.11 的上下文传播语义，
每个 task 使用自己的 context，每次 `to_thread` 继承调用方 context。测试必须经过真实的
`asyncio.run → TaskGroup → to_thread → seam → observe`，不能只在 HTTP 主线程验证 ContextVar。
不增加共享 executor 或后台 observation 队列。若将来接入原生自建线程，必须在每次提交时捕获独立上下文并等待任务结束；
starwing 当前仍因 sparse 能力阻塞，不因本次拆锁重新开放。

### 4.3 完成屏障、watermark 和错误

Add 提交顺序固定：

```text
取得 store lock
  → 校验 scope/receipt，提交 running receipt
  → 建立 operation context
  → 等 native.add 与全部 provider 工作结束
  → 确认所有同步 observe 提交成功，提交 native_operation span
  → 无条件 reset context
  → 提交 completed receipt 与 source 映射
  → 返回 IngestReceipt，释放 store lock
```

seal 在 `complete()` 和 `completion_barrier`、`native_operation` 都提交后才发布 completed/degraded。
Search 在原生结果、provider attempt 和 native span 都提交后读取本 store watermark，随后返回 SearchResult。
保持现有 mutation_revision 的含义；不把它另造为并发计数。

`journal.observe()` 失败时，先设置本 operation 的失败标记再抛错。即使原生降级路径吞掉了 provider 异常，
`_operation()` 退出时也必须检查该标记并失败，不能返回“观测完整”的成功结果。
最终 span 写入失败同样向调用方传播；异常路径也必须清理 ContextVar。
失败 Add 沿用 failed/uncertain 语义，禁止因丢失观测而自动重发已有副作用的请求。

当前 provider 回调是同步写入，原生任务已被等待；屏障不需要轮询或固定 sleep。
不得把收到 HTTP 请求或启动 future 当成 completed，也不得先返回 watermark 再异步补观察行。
worker 读 observation 时按 store + sequence 分页，再按 operation/query 归因。
不同 store 的 seq 交错和间隙正常，不使用 `watermark - before` 推算行数或 token。

业务 retry、timeout 和 backoff 继续由 Model Access 独占；Gateway 继续单次转发和共享准入。
本 Phase 不增加针对锁等待、SQLite 错误或 HTTP 错误的外层自动重试。

### 4.4 指标与计时口径

| 指标/字段 | 范围与处理 |
| --- | --- |
| Add turn `wall_ms`、history `wall_ms` | 保留 worker 的端到端计时，包含相应 HTTP、排队、写入、seal 和观测等待；history wall 不用并发 span 之和替代 |
| `native_operation.duration_ms` | 持 store lock 后的原生 operation 范围；包含其内等待的 provider、业务 backoff 和 provider 观测写入，不含获得 store lock 前的等待 |
| `native_operation.metadata.store_lock_wait_ms` | 记录外层获取 store lock 的等待；属于诊断成本，不重复加入 native duration、token 或已有 wall |
| `native_operation.metadata.started_monotonic_ns`、`finished_monotonic_ns` | 同一次服务进程内原生 operation 的区间；结束点在写最终 span 前，最终 span 落盘后才可返回成功 |
| `native_operation.metadata.service_instance_id` | backend 启动时生成一次的随机 ID；结合 `clock_domain` 区分重启，禁止跨进程相减 monotonic 时间 |
| SearchResult `retrieval_wall_ms` | 保留当前 service 检索计时边界；不将新锁等待偷偷并入它，worker 的 `memory_retrieval_e2e_wall_ms` 继续包含完整 HTTP 调用 |
| provider attempt `duration_ms` | 保留每次本地 Gateway 请求耗时；包括其中 Gateway 排队，独立于 operation/native stage |
| `native_*` 阶段 span | 保留 Mnemotree trace 等原生阶段；可能与 operation/provider 重叠，不累加为检索总 wall |
| usage、retry、cache、missing | 按 operation 归属的 attempt 汇总；span 和 cache lookup 不计 provider calls；cache token 与真实 upstream token 分列 |
| deferred build | seal/lazy 工作继续计入该 history 的构建成本；history usage 已含 deferred，不再重复叠加 |
| Recall/Precision/Hit@N、QA | 沿用现有 gold/provenance/source 协议；不同协议不混成单一 accuracy |
| 返回上下文 token | 返回内容继续以 tiktoken 0.12.0/cl100k_base 统计；实际 Answer context 与原生 8K packing 的 o200k_base 预算分列 |

新增诊断值只放现有 `metadata`，`usage_status=not_applicable` 的 native_operation 仍是 span。
不扩展 HTTP schema、SUTObservation dataclass 或 SQLite schema。
通过原生区间计算 `active_operations` 峰值；provider inflight 使用 Gateway 证据或测试 fixture 的实际进入/退出计数，
不能用“64 个 worker 进程存在”代替有效并发。

### 4.5 身份、配置和热更新

不新增配置项，不保留 `global_lock=true/false` 双路径。`--workers 64` 使用现有 canonical launcher 参数；
worker 数、锁粒度和并发额度属于执行策略，不新增到语义配置或 method fingerprint。
上游 commit、embedding model/dimension、TopN、AML 参数、Answer/Judge prompt 和关闭思考的设置保持不变。

`method_sources.txt` 已包含 service_backend、third_party、sut_journal 和 sut_embedding；本 Phase 不移除这些来源，
不额外切分身份实现。因此当前 source allowlist 可能使新代码的 method_fingerprint 变化，必须据实重新生成 identity，
不能为了复用旧 run 手工保持旧 hash。源码相同、只改 workers 时 fingerprint 应相同。
运行身份记录新代码固定 commit、runtime_deployment_id 和实际 policy revision。
新实现通过新不可变 release 生效，不热补丁当前服务或正在运行的部署。

### 4.6 状态、恢复和删除旧路径

SQLite 仍为现有 SUTJournal 真源；不新建 observation 聚合库、队列或多进程 owner。
root flock 保留，一个 root 仍只能由一个服务进程拥有；不同 engine 的 SQLite 文件不合并。
写事务只包 begin/observe/finish/state 等短写，不能覆盖 provider 网络等待。
进程中断后的 running receipt 继续为 uncertain，重启不得自动重 Add；新 release 验证使用新 root/run/attempt。

同一改动删除 `self.lock` 和 `self.context` 及其串行执行分支，替换旧“所有公开操作串行”说明。
保留 root ownership、同 store 互斥和原生内部锁；不建立旧上下文兼容层或旧 journal 双读逻辑。

## 5. 文件变更

以下是本 Phase 的文件清单。

| 动作 | 路径 | 具体职责 |
| --- | --- | --- |
| 修改 | `template/evaluation/sut/service_backend.py` | 类型化 operation ContextVar、store/registry 锁、观测失败标记、诊断 metadata 与生命周期 |
| 修改 | `template/evaluation/sut/http_service.py` | 保留 ThreadingHTTPServer，将 listen backlog 固定为 128 并启用 daemon request threads |
| 修改 | `tests/unit/evaluation/sut/test_native_service.py` | 拆锁、同 store 互斥、归属、异常清理、观察写入失败、close/delete/重复 create 的回归 |
| 新增 | `tests/integration/evaluation/sut/test_native_concurrency.py` | 临时 journal + 真 HTTP backend + 受控 provider 的 64 store 并发、usage 和 watermark 对账；输出结构化探针结果 |
| 修改 | `tests/integration/evaluation/sut/test_native_engines.py` | 固定真实引擎的多 store 并发、确定性向量、串并行结果与官方 handler parity |
| 修改 | `template/evaluation/sut/AGENTS.md` | 补 store 互斥、上下文归属、join/持久化完成边界，不复制特性设计 |
| 修改 | `docs/development/third-party-sut-comparison.md` | 替换公开操作全局串行说明，补独立新 release 验证和 64 worker 使用边界 |
| 修改 | `docs/development/phase-41-third-party-native-suts.md` | 标注操作锁实现由 Phase 42 替换，保留原生方法与指标约束 |
| 修改 | `docs/development/phase-42-native-sut-observation-concurrency.md` | 实施结束记录实际差异、命令、证据和验收状态 |
| 修改 | `docs/development/README.md` | 建立 Phase 42 入口 |

`third_party.py`、`sut_embedding.py`、`sut_journal.py`、`canonical_job_worker.py`、HTTP 协议和现有
`test_http_contract.py` 为回归边界，当前设计不要求修改。若真实验证发现上下文逃逸或汇总缺陷，先更新本指南的
契约、文件表和对应失败测试，再改必要实现；不借本 Phase 顺带重构这些模块。

## 6. 实施步骤

1. **先写失败测试。** 在现有 native service fixture 加入阻塞 provider，证明两个 store 能同时进入 Add/Search。
   用 Event/Barrier 控制先后，不依赖短 sleep；当前全局锁必须让该测试失败。所有等待设 timeout 并在 finally 释放。
2. **完成最小纵切。** 在 service_backend 内引入 dataclass + ContextVar、registry/store guard，先完成
   create→Add→seal→Search 的两 store 并发与准确归属；随后落实 delete/close 并发约束。
3. **固定观测屏障。** 覆盖 provider 线程回调延迟提交、usage 缺失、重试和 journal 写入失败；验证失败标记、
   最终 span、receipt/state 的先后以及异常后的 ContextVar reset。重复 request 不增加 native write 或 provider attempt。
4. **执行定向单元回归。** 使用第 7 节命令；失败先定位，不放宽现有输入、TopN、source、degraded 或 usage 断言。
5. **64 store HTTP 压测。** 新集成测试通过真实 ThreadingHTTPServer 发送请求。先全部 create，再 64 路 Add，
   全部 seal 后做不同 store Search；fixture 在持锁操作的 provider 入口计数并受控释放。核验 journal 和响应。
6. **真实原生引擎回归。** 固定本地源码，使用确定性 embedding fixture，在各自隔离进程验证 Mnemotree、Resurface。
   比较顺序执行与不同 store 并发执行结果，并保留与官方 handler 的 parity 验证。检查真实 `to_thread` 观察归属。
7. **代码收尾。** 删除全局上下文/执行锁路径，同步模块规则和 Phase 41/运行文档；运行定向及全量回归。
8. **隔离真实模型验证。** 从固定新代码构建新 sealed deployment，独立端口、store root、run/output，执行四源 smoke。
   该步骤需要模型服务可用，不能用 mock 通过代替真实模型指标验收；只读核对输入、usage、wall 和上下文 token。
9. **吞吐验证。** 需要完整负载时，使用新 run 与原冻结 selection，canonical 入口设置 `--workers 64`。
   记录同等输入、cache 状态、Gateway policy 和机器条件下的旧全局锁基线与新实现结果；旧基线只读已有证据或隔离复现。
   不暂停当前 run、不覆盖已完成结果、不复用其 store root。
10. **形成结果。** 把测试通过/跳过、代码 commit/release、新 run 和 audit 证据位置记入实施结果。
    验证未完成时逐项记录，不能只凭 worker 数或合成探针宣布正式吞吐达标。

## 7. 最小充分测试

| 风险/不变量 | 层级与文件 | 必须可失败的断言 |
| --- | --- | --- |
| 不同 store 被全局锁阻塞 | unit：`test_native_service.py` | 第一个 provider 阻塞时，第二 store 的 Add/Search 已进入原生工作 |
| 同 store 写入乱序或重复写 | unit：同上 | 已进入的 Add 未完成前第二 Add/seal/delete 不进入；顺序发 Add 的 receipt/event 顺序一致；重复 request 只写一次 |
| 多任务/线程串账 | integration：`test_native_concurrency.py` | 64 store 的 operation/query/scope 全字段精确匹配；每条 attempt 只归一个 operation，token 总数由 fixture 独立核对 |
| 重试、失败与缺 usage | unit：`test_native_service.py`，现有 `test_sut_embedding.py` | 一个 store 失败不污染另一个；retry 序号和 logical_request_id 正确；missing 不伪造零 token；异常后下次操作归属正确 |
| 提前返回完成或吞掉 observer 异常 | unit：`test_native_service.py` | 阻塞 `journal.observe` 时 Add/seal/Search 未返回；释放后 watermark 包含全部行；写入失败即使被 native 捕获也不返回成功 |
| seq 被错误当作行数 | integration：`test_native_concurrency.py` | store 行交错、单 store 超过 1000 行仍读满；watermark 行存在且归属正确，无截断或跨 store 混入 |
| 生命周期竞态/死锁 | unit：`test_native_service.py` | 同 store 并发 create 只建一个 engine；删除后等待请求拒绝；close 等正在执行的工作且拒绝新进入者；root flock 仍唯一 |
| 原生线程与结果语义变化 | integration：`test_native_engines.py` | 至少四个独立 store 并行经过真实引擎和 provider 线程；ID/content/score/顺序/source/shortfall/degraded 与串行参照一致 |
| 已有 HTTP/指标合同回退 | 定向现有测试 | 原鉴权、TopN 校验、usage、重启、failed/degraded、官方 handler parity 和 worker 汇总断言全部保持 |
| 完整 QA/成本报告 | 隔离 canonical smoke | 四源完整链路有真实模型 attempt、检索快照与上下文 token；报告与 observation/receipt 独立对账 |

从仓库根目录执行；先定义测试入口，依赖锁定沿用现有 native requirements，不向共享环境安装包：

```bash
uv_native_test() {
  uv run --no-project --python 3.11 \
    --with-requirements template/evaluation/configs/native-suts.requirements.txt \
    "$@"
}

uv_native_test python -m unittest \
  tests.unit.evaluation.sut.test_native_service \
  tests.unit.evaluation.model_access.test_sut_embedding \
  tests.integration.evaluation.sut.test_http_contract -v

# 本 Phase 新增此测试文件后执行；纯 fixture，不访问实际模型。
uv_native_test python -m unittest \
  tests.integration.evaluation.sut.test_native_concurrency -v

MEM2_NATIVE_TEST_ROOT="$PWD/work/third-party" \
uv_native_test python -m unittest \
  tests.integration.evaluation.sut.test_native_engines -v

# Phase 收尾：pytest 是根 AGENTS.md 定义的开发测试依赖。
MEM2_NATIVE_TEST_ROOT="$PWD/work/third-party" \
uv run --no-project --python 3.11 \
  --with-requirements template/evaluation/configs/native-suts.requirements.txt \
  --with 'pytest>=8,<9' \
  python -m unittest discover -s tests -v
```

执行前核对 `native-suts.requirements.txt` 的 JiuwenMemory 固定 commit 与当前 `FORMAL_BASE_COMMIT` 一致。
真实原生测试必须没有因缺 `MEM2_NATIVE_TEST_ROOT` 跳过；全部 Python 入口都通过 uv。

### 7.1 64 路探针输出

`test_native_concurrency.py` 使用 `ThreadPoolExecutor(max_workers=64)` 和临时 root，输出以下测量字段的 JSON：
`stores`、`peak_active_operations`、`peak_provider_inflight`、`observation_rows`、`attribution_errors`、
`expected_tokens`、`observed_tokens`、`watermark_checks_passed`、`elapsed_seconds`。
这些值由实际 fixture 计数/journal 查询产生，不写死成功数，不作为模型质量结果。

断言：64 个独立 store 的受控 provider 都进入后才能释放；峰值为 64，归属错误为 0，token 精确相等，
64 个 watermark 检查全部通过。测试同时使用真实 HTTP 与生产 backend，不能绕过服务直接伪造 observation。
真实引擎的四 store 测试负责证明 provider 异步线程传播，不再重复运行一份真实引擎 64 路成本测试。

### 7.2 隔离 smoke 与指标审计

以下命令只在实现、测试完成且具备隔离验证运行授权后执行。先构建并验证新的不可变 deployment，
设置 `PHASE42_ARM` 指向独立 arm，内含 `deployment/` 与服务独占 `stores/`；设置 `PHASE42_SUT_CONFIG`
为独立 YAML，base_url 指向新服务端口。不得把它们设为当前 Mnemotree arm 或正式默认端口。
新服务通过现有 `serve_memory_sut.py` 启动，模型/鉴权从环境注入；输出目录必须尚不存在。
运行前使用项目的 `mem2-eval-launch-gate/SKILL.md` 核对新 release、模型、输入身份、store/cache 隔离和 runtime policy；
门禁结果不替代运行授权，也不使用旧 arm identity 代替新 release 身份。

```bash
export PHASE42_ARM="$PWD/work/phase-42/mnemotree-smoke-arm"
export PHASE42_OUTPUT="$PWD/work/phase-42/mnemotree-smoke-run"
export PHASE42_SUT_CONFIG="$PWD/work/phase-42/sut.mnemotree.yml"
test -d "$PHASE42_ARM/deployment/evaluation"
test -f "$PHASE42_SUT_CONFIG"
test ! -e "$PHASE42_OUTPUT"

PYTHONPATH="$PHASE42_ARM/deployment" \
uv_native_test python -m evaluation.scripts.run_native_sut_smoke \
  --source-state work/local-daily-v1/arm-a/state \
  --data-root work/datasets/memory-eval-taxonomy \
  --sut-config "$PHASE42_SUT_CONFIG" \
  --memory-config work/local-daily-v1/arm-a/deployment/evaluation/configs/longmemeval_0804.yml \
  --evaluator-config "$PHASE42_ARM/deployment/evaluation/configs/evaluator.comparison.yml" \
  --output "$PHASE42_OUTPUT" --history-events 8

# 现有本地只读辅助脚本；不提交 work 文件，不把脚本存在作为生产依赖。
PYTHONPATH="$PHASE42_ARM/deployment" \
uv_native_test python work/native-comparison-v3/audit_metrics.py \
  "$PHASE42_ARM" --state "$PHASE42_OUTPUT/state"
```

audit 脚本需与新 arm 的 `deployment/`、`stores/` 和 smoke 的 `state/` 正确绑定。
自动化测试必须独立覆盖其关键对账不变量；该本地脚本不是新增生产入口。
现有四源 `run_native_sut_smoke` 内部 workers=1，仅验证模型/指标链路；64 路执行由上面的集成探针和隔离负载验证。
完整 94 histories/390 queries 负载使用现有 `run_canonical_eval.py --workers 64`，其余必填参数、
sampling/selection/identity 按运行指南冻结，新 run-store/artifact/exp 三者均独立。

## 8. 验收与回滚

行为与正确性验收：

- 全局执行锁/共享 context 路径已删除；同 store 临界区、root flock、输入顺序和原生算法保持。
- 不同 store 并行的失败测试转绿，单 store 互斥与 lifecycle 测试通过。
- 64 路 HTTP 探针无串账、漏行、重复归因或 watermark 提前发布；真实 Mnemotree/Resurface parity 通过。
- usage 缺失可解释并计入 missing；受控 fixture 中无非预期 missing。journal 写失败不能假完成。
- 四源 smoke 的 IR/QA、token、wall、attempt/cache/retry 与独立证据对齐；mock 分数不冒充真实模型结果。

性能验收：

- 在有 64 个独立 store 任务就绪的受控测试中，适配层允许 64 路原生工作重叠。
- 真实负载报告 active operation 峰值、provider inflight、store lock wait 的 p50/p95/max、
  histories/events/queries 每分钟吞吐、总 wall、Gateway 排队与 429/timeout、CPU/内存及 SQLite busy。
- 相同固定输入、cache 状态和资源限制下，对比全局锁基线。受控 64 路 provider 阻塞测试是硬性并发门槛；
  真实吞吐使用测量值和瓶颈证据验收，不预设与供应商无关的“64 倍”数字。
- 64 workers 不等于 64 个持续 upstream 请求；Gateway admission、RPM/TPM、CPU 和剩余独立 history 数
  可能限制并发。若目标未达到，必须指出限制位置，不能仅以“锁已拆除”宣布吞吐达标。
- 一个 history 内仍串行，末尾只剩少量 history 时会自然降并发；若同 store query 等待成为主要瓶颈，
  记录实测证据并另立并行 Search 需求，不在本 Phase 改原生读取/回写策略。

回滚：新 release 验证失败时保留失败证据，只停止经授权启动的本 Phase 隔离服务/run，恢复部署指针至上一 sealed release。
不得把旧实现接到新 run 中继续、不得跨 release 恢复、不得清理或改写 A/B/C、Resurface 已完成结果及当前 Mnemotree store。
本 Phase 无 schema migration，不需要兼容旧锁路径或数据双读。

## 9. 风险与未决事项

- journal 仍是单 SQLite writer：通过短事务和负载测试控制；若观测写入成为实测瓶颈，先量化并单独设计，
  不提前引入异步队列、分片或外部数据库。
- asyncio 默认线程池、tokenizer 和原生检索可能消耗 CPU/内存：保留原生配置，测量资源上限，不假定网络之外没有瓶颈。
- Resurface 有原生失败降级：用 operation 失败标记区分“provider 缺向量的原生降级”和“观测持久化失败”，后者必须失败。
- 服务 shutdown 与请求线程重叠：用 closing 二次检查及 drain 测试防止 engine 被关闭后重建，root flock 最后释放。
- 真实 provider 返回可能不确定，无法据此证明排序不变：结果 parity 使用确定性模型响应；真实模型只验证运行链和成本证据。
- 未决事项：无。真实模型/Gateway 可用性和后续运行授权属于执行前置条件，不改变本指南的实现设计。

## 10. 实施结果

代码与自动化测试已完成，尚未从脏工作区制作 release 或启动正式测评。

- 实际修改：
  - `service_backend.py` 删除全局 `RLock`/共享 `context`，改为 store 级 RLock、短持 registry lock、
    ContextVar operation、观测写失败闩锁、close/delete drain 和诊断 metadata。
  - `http_service.py` 保留生产 `ThreadingHTTPServer`，将 listen backlog 从默认 5 固定为 128。
  - 新增 64 store HTTP 并发探针，并扩展 fake service、Resurface/Mnemotree 真实引擎与生命周期测试。
  - 同步 Phase 41、第三方运行指南、SUT 模块规则和开发入口。
- 定向测试：26 项全部通过，包含 HTTP contract、usage/retry/missing、官方 handler parity、
  Resurface/Mnemotree 确定性模型集成和 64 store 探针。
- 64 路探针：`peak_active_operations=64`、`peak_provider_inflight=64`、`observation_rows=384`、
  `attribution_errors=0`、`expected_tokens=observed_tokens=1142`、`watermark_checks_passed=64`。
- 全量回归：664 项中 2 failures、4 errors、13 skipped。失败集合与 Phase 41 已记录的环境/存量问题一致：
  competition API/aml_adapter、rerank fixture、缺失 LongMemEval sample60 和 `api:8000` 不可达；
  本 Phase 定向测试全部通过，未在这些无关模块扩大修改。
- 未执行项：没有使用真实模型做四源 smoke，也没有启动 `--workers 64` 的完整 94-history 负载。
  当前运行中的测评和 sealed deployment 未被修改；这些属于新不可变 release 上的人工运行验收，
  需按实际运行授权另行执行。因此本次没有新的正式质量分数、完整吞吐或真实 provider 成本结论。
- 实际偏离：计划预期无需改 HTTP 实现，但 64 路测试暴露默认 backlog=5，因此仅增加并发入口容量，
  未改请求/响应协议。
- 遗留项：新 release 上的四源真实模型 smoke、完整 64-worker 负载及基线与新吞吐对比；
  无已确认的代码正确性阻塞。
