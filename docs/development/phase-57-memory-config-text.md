# Phase 57 Agent Memory 配置文本编辑

状态：implemented

## 接口与边界

延续 [Phase 50](phase-50-memory-feature-config.md) 的参数目录和 [Phase 54](phase-54-console-engine-selection.md) 的引擎选择，沿用[目标架构](../architecture/longmemeval-final-architecture.md)、[实施计划](../architecture/longmemeval-implementation-plan.md)和[工程结构](../architecture/engineering-structure.md)中的方法配置和控制面边界。

- 在 `local-mini8/console-ui/` 的 Agent Memory 配置树上方编辑 JSON。引擎、四个评测字段和 `overrides` 对应现有草稿。文本额外列出尚在使用目录默认值的参数 `defaults`，编辑其中的值会产生显式覆盖项。休眠参数和显式写入的默认值在往返后保留。
- `console.js` 提交当前图形配置。`memory-editor.js` 让文本转换和表单提交共用同一个读取入口。文本变动后需要应用或重新从图形生成才能保存、启动。
- `local-mini8/console.py` 提供只读的同源 `POST /api/memory-config/validate`，仅接收 Agent Memory 方法配置。控制面复用 `daily_console.config_from_json` 的校验。校验成功后一次更新树和自定义参数。转换只编辑当前表单。
- 任务快照、运行入口、上游 SDK 和方法指纹沿用原有协议。回滚此页面和校验接口后，已保存的草稿仍可用原编辑器打开。

## 验收

以 `tests/integration/local_mini8/test_daily_console.py` 验证校验接口的字段边界、失败行为和任务目录。执行修改脚本的 `node --check`，在浏览器验证双向转换、休眠设置、自定义值、错误恢复、未应用提示及草稿回读。未决事项为零。

## 验证结果

- 控制台专项 16 项通过，两份脚本通过 `node --check`。全量回归共 748 项，726 项通过、16 项跳过，2 项失败和 4 项报错与改动前一致。
- 在隔离控制台保存并重新打开草稿，核对了引擎、Top K、休眠的时效参数、显式默认值及字符串类型的自定义 KV。非法 JSON 与越界值均可修正后重新转换。切换对象后保留待应用文本。本机 8744 页面完成默认配置的双向转换。
