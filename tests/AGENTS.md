# Mem2 Tests

当前测试以标准库 `unittest` 为主，顶格文件是从旧结构继承的回归集。目标测试路径镜像
源码模块；迁移时移动测试和测试名，不保留重复副本。

## 目标布局

```text
tests/unit/evaluation/contracts/
tests/unit/evaluation/model_access/
tests/unit/evaluation/storage/
tests/unit/evaluation/control/
tests/unit/gateway/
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

所有 Python 测试必须使用根 `AGENTS.md` 定义的 `uv_test` 环境，不得直接调用宿主机
`python3`、`pip` 或手工创建测试 venv。`uv_test` 固定 Python 3.11，并通过当前
`FORMAL_BASE_COMMIT` 安装对应 SUT。

```bash
uv_test python -m unittest discover -s tests -v
uv_test python -m unittest discover -s tests/unit/gateway -v
uv_test python -m unittest discover -s tests/integration/gateway -v
uv_test python -m pytest template/evaluation/smoke_test
```

Linux-only nightly launcher 测试在非 Linux 主机上可跳过；不要用 skip 掩盖跨模块回归。
