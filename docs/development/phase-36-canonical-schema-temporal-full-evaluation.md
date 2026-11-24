# Phase 36: Schema Temporal 全量测评

状态：ready

## 权威上下文

遵循[最终架构](../architecture/longmemeval-final-architecture.md)第 3、4、5 节、
[实施计划](../architecture/longmemeval-implementation-plan.md)第 10、14 节及
[工程结构](../architecture/engineering-structure.md)第 4、5 节。在 Phase 33 的
canonical history/query 入口和 Phase 35 的数据集评估协议上扩展。

## 设计决策

- 全部评测入口取消强制 `retain_source=false`、持久化替换和清除来源字段。由固定
  SUT 的 evolver 决定原文及来源如何保存。保留 LongMemEval 的长 turn 切分；删除旧
  替换函数专用的前文元数据。旧部署保持封存，旧方法的结果不与新方法混算。
- TS 使用官方 `entity_schema` 与 `schema_orchestrating` 目标，保留双路基础检索。
  全量模式按问题文本路由显式 `history` 时间线（询问时间点或先后顺序的措辞），
  其余走普通检索。只使用用户可见的 query 文本及时间，不用题型、答案或证据。
  路由实现、Schema 文件内容、LLM 配置、检索披露、五档 K 和选择清单参与方法身份。
- 从实际落库 Source / Property 的 ID 和来源引用追溯到规范化事件；投影时间线以
  真实显示的 Property 为边界。切分以排名记忆项为单位，先切再映射证据，不能对
  展平后的事件列表切片。候选不足 K 时使用全部候选，每档独立执行数据集原生
  Answer/Judge。报告按数据集和 K 汇总，区分无证据标注、执行失败和正确率为零。
- 扩展现有 `run_canonical_eval.py` 对任意冻结 selection key 的支持。复用 adapter
  和采样配置，以覆盖每个来源的全部题目制作配置。验证 config、原始输入、bundle
  和 query manifest hash；未选择的数据源不要求文件。冒烟通过同一入口选择可覆盖
  证据的三轮，保持原始时间顺序，结果身份与全量隔离。
- Add 以同步公共 API 的返回为完成边界，生成每回合耗时；从已有业务 attempt 审计
  聚合上游和缓存回放 token、重试与缺失量。报告按数据集汇总，不重复计入同 history
  的多个 query。复用现有业务重试、RunStore 依赖和存储失败清理，不在 Gateway
  引入语义逻辑，也不重写已成功的 history。

## 文件与执行顺序

1. SUT `harness.py`、`__init__.py`、旧 Stage pipeline、canonical worker、core
   harness、LongMemEval adapter、finalizer、`run_e2e_eval.py`、发布模板与
   方法源码清单：删除旧来源协议及已无消费者的 `sut/no_source.py` 和专属测试，
   更新既有写入、完整性与发布测试和文档。
2. `control/canonical_launcher.py`、`scripts/run_canonical_eval.py` 及其集成测试：
   支持冻结全量选择与按实际来源检查输入；核验 smoke 的证据覆盖及顺序。
3. `sut/harness.py`、canonical worker、`metrics/evaluation_report.py` 及其单测：
   接通 TS 原生装配、来源投影及五档 QA/指标；从业务审计读取 Add 用量。
4. 使用仓库 `uv_test` 跑直接修改的测试与完整 unittest 回归；在独立版本和目录
   使用真实 SUT、Gateway、三后端跑两个三轮 smoke。逐档核对 Recall/Accuracy
   和 Add 审计；验证对应 Schema 内容进入实际 Answer。
5. 通过启动门禁后以相同方法配置生成全量部署，守护两套数据全集和最终报告。
   运行前验证后端容量和 Gateway 路由。运行期间按用户指定的 5/60 分钟频率核对。
   Gateway 启用读写缓存，冻结四个有效 key；每 key 在飞 10、全局 40、冷却 10 秒，
   共 40 个 worker 槽。若 GLM-5.2 持续出现上游 429 限流，运行时将每 key
   下调为 5、全局下调为 20。连续六次五分钟巡检健康后改为每小时检查。

## 验收与回滚

- 原代码不拦截或删掉 Source；原生带来源单位可以完成构建与验收。
- 两套全量 query ID 与冻结输入逐一相等；五档结果齐全，逐题可追溯，Add 指标
  按 history 和来源可对账；两套正式报告均成功落盘。
- 启动失败时保留证据并用新 sealed deployment 修复；已运行部署不就地编辑。
- 未决事项：无。

## 429 失败题恢复

- 扩展 `evaluation/scripts/canonical_retry.py`，允许以 `--query-id` 选择单题。
  `evaluation/control/canonical_query_recovery.py` 检查冻结 query、RunStore 方法身份、
  成功 history 的构建产物及该题终态；只有 `ModelCallError` 且最终业务审计是
  HTTP 429 `rate_limited` 或 `quota_exceeded` 才允许恢复。内容审核和解析错误不重排。
- 默认只读预览。显式确认后保留失败产物，在 `evaluation/storage/evaluation_jobs.py`
  的短事务中按原 job ID、状态和 lease epoch 重排，并在同事务写控制事件。
  已成功的 history 和其他 query 状态保持不变，无新增 runtime 配置和表。
- 只对终态失败 run 操作；同一身份使用原封存部署和原配置续跑。复用既有标准
  claim/finish 和缓存，不单独写正式结果。源 run 的旧报告、launcher 状态和失败标记
  一起归档到 `runtime/retry-history/`，首题恢复后其余题复用该归档。旧失败日志保存在
  该题的 `retry-history/`，新执行使用独立业务日志。未启动续跑时保留 queued 状态
  供人工检查，不直接改 SQLite；逐题恢复与 coordinator 启动不得并行执行。
- 临时 SQLite 集成测试覆盖状态和事件同事务、成功 history 不变、内容审核和过期
  lease epoch 被拒绝。临时产物测试核对预览、日志备份及失败重排的隔离。

## LoCoMo Judge 解析失败恢复

- 此模式仅处理 `locomo_refined` 题目的 `JSONDecodeError`。用原始业务审计和
  `exact-chat-v1` 响应缓存核对 Judge 请求的分量哈希和响应内容哈希，并用原封存
  LoCoMo 解析器复现异常；不得从异常响应中截取标签生成评分。
- 对终态 run 切换前，使用 SQLite online backup 创建该 run 私有的缓存副本。只从副本
  排除已验证的坏响应，保留原库和快照证据。继续使用同一 Gateway 模型配置及读写缓存，
  同一封存 worker 复跑失败题；恢复后可切回原共享库。所选缓存和操作证据须保存在
  本轮恢复产物中。内容审核阻断题不得进入此路径。
- 先用临时 SQLite 验证仅排除精确匹配的坏响应，正常缓存可继续命中；在原封存部署
  下用只读预览核对真实失败题。缓存切换和队列重排只在协调进程退出后执行。
