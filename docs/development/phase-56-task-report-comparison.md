# Phase 56 工作台任务与报告对比

状态：implemented

## 范围和约束

沿用[评测架构](../architecture/evaluation-system-architecture-evolution.md)的多数据集报告、[最终架构](../architecture/longmemeval-final-architecture.md)第 3 节的分层、[实施计划](../architecture/longmemeval-implementation-plan.md)和[工程结构](../architecture/engineering-structure.md)的只读报告边界。Phase 49、53、55 已实现任务 ID、缓存开关和存储浏览器。

## 实现

- 工作台任务列表显示完整 ID，支持按 ID 搜索和进入对应存储范围。删除重复报告列表及详情内嵌报告，保留任务进度详情，单次报告由新标签页展示。缓存开关与标签使用紧凑同行布局。
- 控制台按登记任务 ID 提供原生单次报告及其 JSON、Markdown 文件。在任务列表依次勾选两个已有报告的任务，新标签页 GET /comparisons/<基线ID>/<对照ID> 返回只读汇总 HTML。复用 local-mini8/daily_summary.py 的输入校验、分组、指标和模板，保留同配置两次运行，区分不同样本集。两个任务的报告必须同时可读。原日评的日期目录、归档与基线规则保持独立。
- 仅使用所选任务目录的报告，无数据库迁移、模型请求或评测启动。报告页面继续使用原有沙箱。旧报告索引书签回到任务列表。

## 验收与回滚

运行 daily_summary、daily_console 专项和全量 unittest，检查 JS 语法。浏览器验证缓存间距、按 ID 跳转、单次报告和勾选两项生成对比。生产任务不足两份时，在独立临时目录使用测试报告验证交互。回滚前端入口和只读接口即可。未决事项为零。

## 验证记录

浏览器在默认端口打开了既有任务的独立 HTML 报告，并按同一完整 ID 读到 39 条存储记忆。两个缓存标签到拨片的实测距离均为 8 px。使用临时测试目录的两个报告完成了选择首项、按 ID 筛选、选择第二项、在新标签页打开汇总和展开逐题差异的流程。工作台实际登记一份任务报告。

通过 `node --check local-mini8/console-ui/console.js`、`git diff --check` 以及 daily_console 和 daily_summary 的 20 项专项测试。全量 740 项，718 项通过，16 项跳过，其余 6 项与 Phase 55 的失败清单逐项相同。
