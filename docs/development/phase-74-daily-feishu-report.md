# Phase 74 每日评测飞书报告通知

状态：implemented

## 边界

沿用[最终架构的收尾边界](../architecture/longmemeval-final-architecture.md)、[实施计划的运行策略](../architecture/longmemeval-implementation-plan.md)和[工程结构](../architecture/engineering-structure.md)。Phase 67 的告警策略已将通用 Webhook 传入例行执行器。线上控制台和执行器是两个有独立本地变更的 checkout。使用已有完成事件接入独立部署的飞书转换服务，保留原运行流程和两套 checkout。部署配置不参与方法身份。

## 接口与文件

飞书富文本消息以加粗标题开头，报告链接使用可点击的超链接。消息按标题、commitid、任务状态、正确率、报告链接五行发送。取同批次 `daily-summary.json` 中标为基线的 Agent Memory 概览行，正确率使用网页“基线总正确率”的 `overall_mean_score_percent`。从该行指向的单任务报告读取 `1_test_subject.commit`。提交信息缺失时可用概览记录的短 SHA，缺失指标显示“暂无”。多个样本集的基线按各自样本集标出。

- `template/evaluation/control/feishu_report_webhook.py` 处理回环 HTTP POST，将完成事件的完整 `run_date` 映射到控制台的 `/daily-reports/<run_date>/daily-summary.html`。读取已归档的 `.console-suite/suite.json` 的 `trigger_source` 确认控制台定时批次及汇总文件存在。其它事件及非定时批次返回 204。测试、手动运行和历史重建不推送。
- `infra/mem2-feishu-report.service` 固定回环地址，通过 systemd credential 每行读取一个机器人地址，去重后并行投递同一消息。每个机器人单独校验回执，任一失败返回 502。控制台基址、报告根目录和程序版本由部署配置提供。飞书超时小于执行器的 10 秒通知超时。应用回执仅整型 code 为零时成功，错误返回非 2xx 并记录脱敏错误，不自动重发。评测退出码不受影响。
- `local-mini8/README.md` 说明现有 Webhook 策略如何使用转发地址，`template/evaluation/control/AGENTS.md` 记录模块职责。运行配置在服务器上，不提交机密。
- `tests/integration/local_mini8/test_feishu_report_webhook.py` 覆盖本机 HTTP 请求、飞书载荷、成功与失败回执及错误隔离，禁用真实外网。用根目录的 uv 环境执行定向用例及全量 unittest。

## 验收与回滚

在目标机检查报告可访问、服务开机启用和控制台保存的 Webhook 策略；通过非消息事件验证连通性，正式投递由下一次定时批次完成触发。使用固定 commit 发布，无上游 SUT 改动，无数据迁移。还原告警策略并停用转发服务即可回滚。未决事项为零。

## 实施结果

通过控制台现有策略启用了回环接收端。用已归档的定时批次作端到端验证，飞书成功回执后接收端返回 HTTP 204。服务开机自启，原定时计划沿用。

`uv_test python -m pytest -q tests/integration/local_mini8/test_feishu_report_webhook.py tests/integration/local_mini8/test_ops_prune_and_webhook.py` 通过 4 项。全量 `uv_test python -m unittest discover -s tests -v` 执行 912 项，5 项失败、5 项错误、18 项跳过；对照修改前的 909 项，失败和错误用例完全相同。
