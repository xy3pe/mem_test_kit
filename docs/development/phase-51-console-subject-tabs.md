# Phase 51 本地配置页的测试对象

状态：implemented

## 依据和目标

沿用[目标架构](../architecture/longmemeval-final-architecture.md)的运行身份与 artifact 规则、[实施计划](../architecture/longmemeval-implementation-plan.md)第 1 节和[工程结构](../architecture/engineering-structure.md)第 4 节。Phase 49、50 已提供本地任务和抽样契约。daily_suite.yml、competitors/memory_run.py 与 competitors/score.py 定义两套竞品的真实参数和报告。

## 配置、执行与迁移

- daily_console.py 通过 subject_id 区分 agent_memory、resurface、mnemotree。旧任务缺省为 agent_memory。新竞品配置使用独立的 system_params 校验和对应 suite 模板。模型与样本契约沿用现有校验。草稿仍由文件锁保护，启动冻结所选对象及其方法参数。
- 本地 console.py 提供三组默认配置和本机 SUT 的完整 SHA 与精确匹配标签。范围取自 daily_suite.yml 现有目标。竞品复用 run.py prepare 冻结共同输入，再用 memory_run.py 和 score.py 写入自己的 run 目录。冻结失败即终止。模型访问、重试和报告仍归现有执行器。
- console.js 在配置页提供可键盘操作的三个标签，切回标签保留编辑。任务详情显示自己的测试对象。sample-editor.js 保留既有配额，用已选数大于零判定组开关，删除快捷预设入口、半选样式及多余垂直偏移。隐藏字段不参与提交。Agent Memory 在标签页首显示本机 Git 版本。
- 回滚前端及控制台后可继续通过现有 daily.sh 运行。既有原生报告、任务快照和服务端抽样模板不需修改。未决事项为零。

## 验收

tests/integration/local_mini8/test_daily_console.py 覆盖旧草稿启动比较、对象字段隔离、suite 落点、竞品启动阶段与精确 Git 标签。用根目录 uv 环境运行针对性与全量 unittest。使用本机浏览器验证样本开关对齐、跨视图计数、三个标签的暂存、保存与回显。此项变更的验证使用临时目录和隔离测试数据。

控制台 11 项集成测试通过。全量 728 项中 706 项通过、16 项跳过，2 项失败和 4 项错误与改动前的记录一致。三个前端脚本通过 `node --check`。浏览器中验证了 TimlMemBench 从 1 题关闭至 0 题，再开启至 10 题，切换维度后仍为 10 题。Resurface 的批大小改为 17，切换对象和重开草稿后均保留该值。竞品执行分派使用测试替身验证，本机另验证两个原生适配器的导入。
