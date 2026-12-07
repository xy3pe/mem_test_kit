# Public LLM Relay Infrastructure

本目录部署独立公网 LLM relay。它不使用正式评测 Gateway 的 token pool、key pool、state 或 cache。

## 边界

- 固定上游来自 `relay.json` 的 `upstream_base_url`，不得从请求读取 provider URL。
- 调用方 `Authorization` 原值直接作为上游鉴权；relay 不校验、替换、冷却或选择 key。
- 缺失或无效 key 由 upstream 返回，relay 不生成本地认证 401。
- 只提供 `POST /v1/chat/completions`、`GET /v1/models` 和 `GET /health`。
- 全局 upstream 并发上限必须在配置中显式设置；无 per-key 状态。
- API key、Authorization、prompt、request body 和 response body 不进入 audit 或 Nginx access log。

## 文件

| 文件 | 职责 |
| --- | --- |
| `relay.json.example` | 无 secret 的严格配置模板 |
| `mem2-public-llm-relay.service` | 单进程 relay systemd unit |
| `nginx.location.conf` | `/llm-relay/` 到固定本机端口的 Nginx 片段 |

## 发布

1. 从已提交 commit 构建不可变 release，并在隔离端口启动。
2. 使用 mock upstream 验证单次转发、key 直通和 SSE；再用现有 provider key 做真实 smoke。
3. `nginx -t` 后 reload 切换；旧 release 在验收完成前保留用于回滚。
4. 旧 edge、token 文件、manifest 和 key pool 在确认无 active consumer 后删除。
