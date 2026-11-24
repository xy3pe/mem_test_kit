# MemOS LoCoMo Infrastructure

本目录编排远端 MemOS LoCoMo 测评栈，不修改 MemOS 源码或记忆方法。

## 边界

- API 只绑定 `127.0.0.1`；Neo4j、Qdrant、Redis 不发布宿主机端口。
- MemOS 固定 commit，不从运行目录 bind mount 源码；镜像构建后源码只读。
- 真实 token、Neo4j 密码和运行路径只存在于权限 `0600` 的 runtime env，不进入 Git。
- Neo4j heap/pagecache、容器 CPU/内存和日志必须显式有界；不得使用无限 JVM 默认值。
- Redis 只提供 scheduler queue/status 与 AOF；不得把 Redis 用作记忆内容真源。
- scheduler Redis 必须使用 `memos-scheduler-redis` 专用 alias；不得使用可能命中共享网络容器的 `redis` 主机名。
- 正式 LoCoMo 结果、smoke 和 answer/judge 产物目录隔离。
- 停止栈时保留 named volumes；删除 volume 必须由用户明确要求并先确认无 active consumer。

## 文件

- `compose.yml`：memos/neo4j/qdrant/redis/llm-gateway、Gateway 网络和资源上限。
- `render_runtime_env.py`：从 Gateway manifest 生成不含上游 key 的 runtime env。
- `runtime.env.example`：脱敏字段参考。
- `memosctl.py`：render/preflight/simulate/up/build/start/status/smoke/run/stop 薄运维入口。
- `memos_simulation.py`：真实服务器 runner + fake MemOS/LLM 的隔离离线仿真，不启动容器。
- `README.md`：远端构建、smoke、完整测评和保留卷的回滚命令。

## 验证

```bash
uv run --no-project --python 3.11 python -m unittest discover -s tests/unit/infra -p 'test_memos_runtime.py' -v
docker compose -f infra/memos/compose.yml --env-file <runtime.env> config --quiet
```
- 当前 LoCoMo 主链必须是服务器 `locomo/test_locomo_gateway_v1.py`；只允许替换其基线模块 `test_locomo_v5.py` 的 `assemble`。
- 不常驻 evaluation 容器；smoke 和正式 run 使用服务器现有 venv。
- `build/start/smoke/run` 必须要求显式 `--confirm`，并发硬上限为 20。
