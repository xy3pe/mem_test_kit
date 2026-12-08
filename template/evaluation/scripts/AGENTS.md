# Mem2 Evaluation CLI

`scripts/` 是评测控制面的 Python 入口层。每个脚本只做参数解析、配置加载、组件装配、
顶层异常映射和退出码，不承载 stage 规则或模型调用策略。

## 规则

- `run_e2e_eval.py` 只装配 benchmark、control、model_access 和 metrics；复杂流程进入 `control/`。
- `scheduler_worker.py` 只解析 worker 参数、claim job、装配隔离环境和调用 sample pipeline；retry 由 Scheduler 事务决定。
- `canonical_retry.py` 装配失败 history 清理或单个 429 失败 query 的恢复；默认 dry-run，`--confirm` 才修改状态。
- `evalctl.py` 是 run、scheduler、campaign、gateway 和 memory store 运维子命令的薄装配层，不复制 control 规则。
- `compare_canonical_runs.py` 只解析重复的 `NAME=REPORT` 参数并调用 control 对比器写出 JSON/Markdown。
- `serve_memory_sut.py` 装配单 kind 原生服务；`run_native_sut_smoke.py` 装配冻结四源 smoke，业务规则归 control/sut。
- `export_qa_replay_report.py` 只调用 control 导出器并输出结果摘要；不实现指标或 artifact 解析。
- `cache_doctor.py` 只解析 `trace`/`scan`/`evict` 参数并调用 `evaluation.control.cache_doctor`；默认只读/dry-run，不直接操作 SQLite。
- 脚本之间不互相 import 私有实现。共享行为提取到对应模块。
- CLI 参数名是对外接口；新增、重命名或删除时同步 manifest、run.env、README 和测试。
- formal/probe/replay 由显式参数选择，默认行为必须偏保守，不把诊断结果写入 formal 报告。
- 脚本不直接轮询 API key、修改 Gateway payload 或解释 provider 限流。
- shell 入口只包装本目录或目标 CLI；不把 Python 业务逻辑写回 `.sh`。

## 快速检查

```bash
python3 -m unittest discover -s tests -p 'test_metrics_cli.py' -v
python3 template/evaluation/scripts/run_ir_eval.py  # 仅在依赖和本地 smoke 数据可用时
```

新增 CLI 测试使用临时目录和 fake 组件，不依赖真实配置。
