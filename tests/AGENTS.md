# Mem Eval Tests

测试统一由 pytest 收集，单元测试按三个顶层包镜像组织。

## 目录布局

```text
tests/architecture/
tests/unit/mem_eval/
tests/unit/mem_eval_gateway/
tests/unit/mem_eval_workbench/
tests/integration/
tests/e2e/
```

## 规则

- 单元测试不访问真实网络、真实 provider、真实 Redis/ES/Milvus 或远程服务器。
- 临时 SQLite、artifact、PID 和 cache 必须写入 `TemporaryDirectory`；测试结束清理。
- provider 行为用 mock upstream 或进程内 fake；Gateway 测试不得使用真实 key。
- 每个架构不变量至少有一个阻断测试：单次 upstream、cache hit 不占资源、fingerprint 排除运维参数、
  artifact/事件原子性、错误矩阵和 formal/probe 隔离。
- 修 bug 先加最小回归测试；测试失败信息说明业务不变量，不只断言实现细节。
- 不为了适配旧路径复制测试；迁移完成时删除旧测试文件。

## 运行

使用 uv 锁定的 Python 3.11 环境。在仓库根目录运行：

```bash
uv sync --frozen --python 3.11
bash scripts/check.sh --full
uv run --offline pytest tests/unit/mem_eval_gateway
```

依赖真实 Agent Memory SDK 的用例用 `@pytest.mark.jiuwen` 标记，整模块可用 `pytestmark = pytest.mark.jiuwen`。把 SDK 导入放在测试函数内，确保无 SDK 时仍能收集所有用例。基础 CI 选择 `not jiuwen`，独立兼容性任务选择 `jiuwen`，两个分组共同覆盖单元和集成测试。CI 的任一分组缺少结果、失败或跳过都会报错。

Linux-only nightly launcher 测试在非 Linux 主机上可跳过；不要用 skip 掩盖跨模块回归。
