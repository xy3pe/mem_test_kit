# Phase N: <名称>

状态：draft

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 X 节。
- 实施计划：`docs/architecture/longmemeval-implementation-plan.md` 第 X 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 X 节。
- 前置 Phase 及已完成能力：<列出实际前置条件>。

## 2. 目标与不变量

- 目标：<本 Phase 完成后新增的唯一能力>。
- 必须保持的不变量：<可验证事实>。
- 非目标：<本 Phase 明确不做的内容>。

## 3. 当前事实

- 当前入口和调用链：<真实文件与函数>。
- 当前状态真源：<artifact、RunStore、marker 或配置>。
- 已知技术债：<仅列本 Phase 会接触的部分>。
- 与上游 `jiuwen_memory` 的边界：<公共 API、私有字段、observer 或不需要改动>。

## 4. 设计与契约

### 4.1 接口和数据

<输入、输出、schema、排序、canonical serialization。>

### 4.2 身份与 fingerprint

<哪些字段影响方法身份，哪些属于 deployment/runtime policy。无影响也要明确写“无”。>

### 4.3 配置和热更新

<字段名、默认值、来源、是否可热更新、校验和失败行为。>

### 4.4 错误、重试和超时

<业务层与 Gateway 各自负责的行为；不要写“统一处理”。>

### 4.5 状态、事务和恢复

<artifact/event/state/lease 的提交顺序及失败恢复。不适用时写明。>

### 4.6 迁移和删除

<旧入口何时停用，哪些文件、配置、测试和 shim 在同一 Phase 删除。>

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `<path>` | <真实职责> |
| 修改 | `<path>` | <真实变更> |
| 删除 | `<path>` | <删除原因及替代路径> |

## 6. 实施步骤

1. <可执行的纵切步骤，包含先失败测试或验证点>。
2. <下一步>。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| <风险> | unit/integration/e2e | `<command>` | <证明边界> |

Phase 收尾验证：

```bash
<直接测试命令>
<必要的全量回归命令>
```

## 8. 验收与回滚

- 行为验收：<可观察结果>。
- 数据/状态验收：<恢复、hash、事务或兼容结果>。
- 性能验收：<仅在需求明确时填写，否则写“不适用”>。
- 回滚：<sealed release、cache mode、旧 attempt 或停止入口>。

## 9. 风险与未决事项

- 风险：<风险及缓解>。
- 未决事项：无。

未决事项不为空时状态必须保持 `draft`，不得开始编码。

## 10. 实施结果

完成编码后填写：

- 状态：implemented
- 实际偏离：<无或列出，并说明原因>。
- 测试结果：<命令和通过/跳过数量>。
- 遗留项：<无或列出，并指定后续 Phase>。
