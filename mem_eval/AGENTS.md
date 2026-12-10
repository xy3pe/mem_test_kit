# `mem_eval` — Pure Evaluation Core

顶层包 1：纯净评测内核（零 Web/UI/Gateway 内部实现耦合）。按 [全景工程整改设计方案](../docs/architecture/engineering-overhaul-design.md) 以 Strangler Fig 方式在 Stage 2–4 承接原 `template/evaluation/`。

## 模块地图

| 路径 | 职责 |
| --- | --- |
| `common/` | 共享基座：异常、哈希、原子 IO、时间格式化、仓库 URL、脱敏日志、配置装配与 Ports 协议 |

## 行为铁律

- 严禁反向导入 `mem_eval_workbench`、`local-mini8` 或 `mem_eval_gateway` / `template.gateway`。
- 所有新模块须遵守 600 行上限、行宽 100、位置参数 `<= 5`、复杂度 `<= 12` 与完整类型标注。

## 与其他子目录的边界

- 上层 `mem_eval_workbench` 可以依赖 `mem_eval` 公开接口；`mem_eval` 内部保持 `common <- layer2 <- engine` 单向依赖。
