# Phase 52 日评控制台环境目录

状态：implemented

## 边界

遵循[目标架构](../architecture/longmemeval-final-architecture.md)的部署与方法身份分离约束、[实施计划](../architecture/longmemeval-implementation-plan.md)第 1 节及[工程结构](../architecture/engineering-structure.md)第 4 节。Phase 51 已提供三种测试对象。本次登记一个目标执行机，评测继续使用控制台所在节点的启动器。界面区分登记信息、本地依赖和实际启动节点。

## 接口与文件

- 在 `template/evaluation/configs/console_environments.yml` 登记执行机、Python 环境及检索镜像。控制面 `console_environment.py` 校验所选对象的组合，通过 bench 目录中虚拟环境的 pyvenv.cfg 获取 Python 版本。后端组件版本来自项目后端 Dockerfile 的固定基础镜像。竞品 SHA 从当前 bench 中相应适配器 checkout 的 HEAD 读取。缺少依赖以未安装或未检出表示。
- `daily_console.py` 和 `local-mini8/console.py` 通过已有 defaults API 提供目录，草稿保存环境选择，启动冻结登记信息和实际节点。页面和任务均传服务端声明的 ID。Agent Memory 使用日评环境与三合一镜像，竞品可选日评或竞品检索环境，使用原生 SQLite。准备和评分继续使用日评解释器。运维选择不写入抽样或方法指纹。
- `local-mini8/console-ui/` 增加一级环境页和三个测试对象共用的环境选择。历史报告保留原记录，打开旧草稿或复制时补上对象默认值。已有环境缺少竞品专用解释器时，默认选日评解释器。远端安装、连接和服务控制不在本次页面改动范围内。

## 验证与回滚

在 `tests/integration/local_mini8/test_daily_console.py` 验证 checkout 隔离、版本来源、错误组合、草稿往返及解释器选择，运行根目录 uv 测试和受影响 JS 的语法检查。在浏览器核对环境管理、三个标签及任务配置的保存回显。回滚控制台需保留任务目录和原生报告，沿用日评 CLI。未决事项为零。

控制台 12 项集成测试通过，`node --check` 和 `git diff --check` 通过。全量回归 729 项中 707 项通过、16 项跳过，2 项失败和 4 项错误与 Phase 51 的记录一致。浏览器已核对三个对象的版本和环境选项，Resurface 变更解释器后保存、重开的结果一致。此轮验证没有启动模型评测。
