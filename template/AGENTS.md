# Mem2 Template Overlay

`template/` 是部署到目标机后覆盖官方 `jiuwen_memory` 的评测 overlay。这里只实现评测
控制面、Gateway 和运行工具，不修改评测对象的内核语义。

## 模块地图

| 路径 | 职责 | 状态 |
| --- | --- | --- |
| `evaluation/` | benchmark、SUT adapter、控制面、指标和评测 CLI | 当前与目标结构并存 |
| `gateway/` | 正式评测 LLM/BGE 双进程 Gateway，以及独立的公开 caller-key relay | Phase 4 implemented；public relay Phase 38 |
| `runtime_tools/` | 尚未迁移的 scheduler、状态和发布工具 | 维护模式，只减不增 |

## 边界

- 评测 overlay 不通过 monkey patch 把长期业务逻辑写回官方仓库；SUT 差异集中在
  `evaluation/sut/`，迁移完成前暂存于 `evaluation/core/`。
- `evaluation` 可以调用本地 Gateway HTTP 协议，但不得 import Gateway 内部实现。
- Gateway 不得 import `evaluation`、benchmark、metrics、SUT 或 prompt 代码。
- `gateway.public_relay` 只服务公网固定上游转发，不得被正式 run、scheduler 或 worker 装配。
- Public relay 不校验或替换调用方 key；上游负责认证，relay 只做全局准入和一次透明转发。
- 所有跨模块协议只通过 `evaluation/contracts/` 或 Gateway 自己的 shared/protocol 定义。
- `runtime_tools` 的新增能力必须进入最终目标模块；只有当前可运行路径的必要修复可留在这里。
- 不把部署 secret、runtime policy、cache/artifact、PID、日志或远程目录写入本目录源码。

## 开发顺序

1. 确认改动属于哪个 Phase 和 `evaluation` 子模块。
2. 保持当前可运行路径可用，在新模块完成纵切后同一 Phase 删除旧实现。
3. 不预建空 Python 包；创建目录时同时落真实实现、测试和最近的 `AGENTS.md`。
4. 目录边界变化时更新 `docs/architecture/engineering-structure.md` 和本文件。
