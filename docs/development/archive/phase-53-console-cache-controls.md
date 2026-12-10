# Phase 53 控制台缓存管理

状态：implemented

## 边界与契约

沿用[目标架构](../architecture/longmemeval-final-architecture.md)的缓存身份规则、[实施计划](../architecture/longmemeval-implementation-plan.md)第 1 节和[工程结构](../architecture/engineering-structure.md)第 4 节。Phase 52 已提供环境目录。`local-mini8/response_transport.py` 实现 LLM 响应和 embedding 向量的读写与 bypass，三种测试对象继续使用同一模式语义。

- 环境页列出两类 SQLite 缓存的文件占用和库数。日评共享目录为 bench/cache，控制台任务使用各自的 cache 子目录。按已存在的库文件及其 WAL、SHM 计量，统计仅访问文件元数据。
- `local-mini8/console.py` 提供 GET /api/cache-usage 和 GET、POST /api/cache-defaults。服务端只接受 llm 与 embedding 布尔值。变更默认值时按单项加锁、原子替换任务根目录的 cache-defaults.json。初始值由 `console_environments.yml` 定义，两项开启。
- `template/evaluation/control/daily_console.py` 在新建任务时保存 cache 设置。编辑与复制沿用原任务的取值，缺少 cache 字段的历史任务按两项开启读取。suite 的 llm_cache_mode 和 embedding_cache_mode 分别使用 read-write 或 bypass，关闭时保留已有数据。
- 前端环境页可刷新统计、设置新建任务默认值。三个对象的基本配置可独立编辑拨片，草稿和详情回显任务本身的取值。默认值或统计读取失败时显示错误。

## 验收与回滚

在 `tests/integration/local_mini8/test_daily_console.py` 验证新旧任务的取值、字段类型、并列默认项更新、独立与共享目录的统计和三类 suite 的模式映射。运行既有 daily pipeline 的 mock transport 缓存测试、全量 unittest、JS 语法及浏览器草稿回显。回滚控制台时保留任务与缓存文件，通过既有 daily suite 继续运行。未决事项为零。

## 验证结果

- 运行固定 uv 环境中的 `python -m unittest tests.integration.local_mini8.test_daily_console tests.integration.local_mini8.test_daily_pipeline`，32 项通过。模拟上游验证了绕过向量缓存后已有向量重新计算，新向量也未写入缓存。
- `node --check local-mini8/console-ui/console.js` 通过。浏览器确认三个对象继承环境默认值，单独覆盖后保存草稿，再修改环境默认值并重新打开草稿，两个拨片保留任务快照的取值。原控制台端口已显示两类缓存的真实占用。
- `python -m unittest discover -s tests -v` 共 732 项，710 项通过，16 项跳过，2 项失败，4 项报错。后六项与 Phase 52 留存的回归结果一致，涉及竞品并发、重排和调度测试。本次验证使用模拟上游及临时草稿。
