# Phase 49 本地日评任务控制台

状态：implemented

## 权威上下文

遵循[最终架构](../architecture/longmemeval-final-architecture.md)的身份与 artifact 约束、[实施计划](../architecture/longmemeval-implementation-plan.md)第 1 节及[工程结构](../architecture/engineering-structure.md)第 3–5 节。Phase 40 已定义同一题目的运行、评分与报告。现有 local-mini8/run.py 的 prepare/run、daily_report.py 的单组报告是生产入口。

## 接口与文件

- local-mini8/console.py 装配只绑定回环的 HTTP 服务和独立任务进程。local-mini8/console-ui/ 提供任务列表、配置编辑和任务报告视图，沿用日报样式。
- template/evaluation/control/daily_console.py 管理本地草稿、启动与查询，以每任务独立目录和文件锁协调；原子替换 task.json。GET /api/tasks、/api/tasks/{id}、/api/defaults；POST /api/tasks 创建，POST /api/tasks/{id}/save 编辑草稿，POST /api/tasks/{id}/start 启动已保存配置。GET /reports/{id} 仅返回该任务生成的 HTML。运行状态从子进程退出、持锁情况和真实 report 读取。终态不可再次启动。进程异常退出标记中断。
- template/evaluation/control/memory_overrides.py 校验点路径及类型并写入有效的 memory_api 方法参数。local-mini8/run.py 在构造最终配置、计算方法身份和启动 worker 之前应用覆盖。部署路径、凭据和 Python 组件选择不接受 KV 注入。任务名仅用于 UI。存储连接、时间与 worker 数属于部署/运行策略。
- 固定单题配置 template/evaluation/configs/multi_dataset_sampling.console-one.yml 只选 TimlMemBench 中文撤回授权一题，原始对话与原生评分协议完整。页面也暴露已有 8/390/422/444 题配置。默认单题、Top 10、单 worker、直接写入、关键词分类；本地评测环境来自 DAILY_BENCH_ROOT。每任务独立缓存与输出；API 密钥仅经内存传递。
- 通过 typed JSON 校验模型、存储端口、配置项；HTTP 写操作校验 Host、Origin 和 JSON。单任务锁覆盖子进程生命周期。启动/失败不影响其他任务；模型重试由原有运行链路负责；服务不自动重复执行失败任务。

## 验收与回滚

先验证草稿保存/冻结、重复启动、参数实际传入、评分分母及孤立失败，再从浏览器启动单题并核对原生报告、输入与模型调用。最小集成测试位于 tests/integration/local_mini8/test_daily_console.py，运行根目录 uv_test 和 unittest；收尾跑全量回归。回滚可停止本地控制台并使用现有 daily.sh，既有日报与任务目录均保留。无需迁移旧数据或删除旧实现。未决事项为零。

### 本地 SUT 版本

本轮 smoke 使用官方 mem2.0 最新 HEAD 的独立 checkout。服务启动时通过 --sut 指定干净源码，记录 SHA，启动子进程时再次核验并固定到 run-spec。运行解释器复用 bench/env/venv，源码经 runner 的 PYTHONPATH 优先装配。仓库通用回归继续使用 FORMAL_BASE_COMMIT。配置页和任务详情均展示 SUT 提交。

### KV 扩展

配置表单支持手输点路径及标量值。内置参数有范围检查；检索器、融合器和召回器的 params 可接收当前 SUT 实现支持的附加算法参数。保留组件引用、后端位置及鉴权字段由运行器装配。写入与启动前校验共享同一函数，持久化的是类型化后的值。

## 实施结果

- 浏览器验收覆盖创建与编辑草稿、配置冻结、启动单题、复制配置、查询任务与内嵌原生报告。真实 smoke 使用官方 mem2.0 源码、独立存储和指定的模型。39 条历史事件完成写入，检索返回 0 条，作答与判分各产生一次成功上游请求。报告忠实记录 1/1 题执行成功、该题 0 分。运行产物留在本地任务目录。
- 运行 `uv_test python -m unittest discover -s tests/integration/local_mini8 -v`，25 项通过。`node --check local-mini8/console-ui/console.js` 和 `git diff --check` 通过。
- 全量 `uv_test python -m unittest discover -s tests -v` 共 720 项，698 项通过、16 项跳过、2 项失败、4 项错误。六项异常在未修改的 master 上复现，涉及竞赛服务/aml_adapter、rerank fallback 和 LongMemEval 测试样本。
