# `mem_eval_workbench` — Daily Runner, Reporting, Web/MCP Server & CLI

顶层包 3：上层接入与展示形态。按 [全景工程整改设计方案](../docs/architecture/engineering-overhaul-design.md) 以 Strangler Fig 方式在 Stage 2–4 逐步吸收 `local-mini8/` 与原 `template/evaluation/control/` 中的控制台业务。

## 模块地图

| 路径 | 职责 |
| --- | --- |
| `reporting/assets.py` + `reporting/assets/` | 每日 HTML 报告外置零 CDN 样式与交互脚本资产 |

## 行为铁律

- 可以依赖 `mem_eval` 公开接口，严禁让 `mem_eval` 或 `mem_eval_gateway` 反向依赖本包。
- 所有外置 `.js` 资产必须通过 `node --check`，单 `.css <= 400` 行，单 `.js <= 450` 行。

## 与其他子目录的边界

- 过渡期内 `local-mini8/` 可以调用本包模块；Stage 3–4 拆解完成并移除旧壳后，本包成为唯一接入层。
