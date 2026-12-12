# `mem_eval.common` — Dependency-Free Foundation

层 1 共享基座，为全仓提供唯一权威的工具、契约、异常、配置与协议抽象实现。

## 模块地图

| 模块 | 职责 |
| --- | --- |
| `contracts/` | 强类型跨模块数据契约、canonical JSON 序列化与校验 |
| `errors.py` | 领域异常层级、重试边界判定与 CLI 退出码 |
| `hashing.py` | `sha256_file`、`canonical_sha256` 与端点无关 LLM 缓存命名空间 |
| `atomic_io.py` | 同目录临时文件 + `fsync` + `os.replace` 原子读写、`flock` 与公开报告目录权限 |
| `timefmt.py` | 唯一 `Asia/Shanghai` 时区、ISO 时间戳与耗时格式化 |
| `repo_url.py` | 仓库 URL 规范化、短名展示与安全 HTTP(S) 校验 |
| `logging_utils.py` | 自动凭据脱敏过滤器与结构化日志配置 |
| `settings.py` | 分层配置加载（`CLI > env > local.env > defaults`）、Fail-Fast 校验与脱敏快照 |
| `ports.py` | `SUTAdapter`、`BenchmarkSource`、`GatewayClient`、`RunStorePort`、`ArtifactStorePort` 协议 |

## 行为铁律

- 仅依赖 Python 标准库（禁止 import `sqlite3`、`httpx`、`openai`、`pymilvus`、`elasticsearch`、`redis`、`fastapi`、`uvicorn`、`http.server` 或任何上层模块）。
- 全仓禁止再复制 `_sha256_file`、`_atomic_write_*`、`_short_repo_label` 或 `SHANGHAI_TZ`。

## 与其他子目录的边界

- 本目录处于依赖图最底层，可被 `mem_eval.*` 与 `mem_eval_workbench.*` 自由导入，绝不反向依赖任何上层模块。
