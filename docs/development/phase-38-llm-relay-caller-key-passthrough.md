# Phase 38: Public LLM Relay 调用方 Key 直通

状态：implemented

## 1. 权威上下文

- 最终架构：`docs/architecture/longmemeval-final-architecture.md` 第 3.2、3.4、4.4 节。
- 工程结构：`docs/architecture/engineering-structure.md` 第 3、4、5 节。
- Gateway 边界：`template/gateway/AGENTS.md`。
- 前置能力：Phase 3 Gateway 单次转发、Phase 4 response cache、Phase 32 LLM key 调度。

本 Phase 只调整公网 `llm-relay`。正式评测使用的 LLM Gateway 继续执行本地 token
鉴权、共享 key pool、key cooldown、per-key admission 和 response cache 不变量，不属于本 Phase
变更范围。公开 relay 是独立入口，不得被正式 run 装配。

## 2. 目标与不变量

- 目标：调用方在 `Authorization` 中携带的 key 原值就是上游鉴权 key。公开 relay 不校验、
  不替换、不选择 key，直接将该请求携带的 key 转发给固定上游。
- 一个公开 relay request 最多产生一次 upstream request。
- 上游只由配置中的固定 `upstream_base_url` 决定，不接受请求指定 URL、host 或 provider。
- Relay 只读取 `model` 和非敏感 `stream` 控制字段做请求校验；不读取、解释或修改
  prompt、messages、tools、model 和推理参数的语义，请求 body 原样转发。
- `stream=true` 的 OpenAI Chat Completions SSE 必须持续透传，不缓冲整段响应。
- Upstream 的 `401`、`403`、`429`、`5xx`、响应 body 和限流头透明返回。
- Relay 不维护 key pool、key cooldown、quota probe、key state 或 per-key RPM/TPM。
- Relay 只执行固定上游的全局并发准入；调用方负责选择健康 key 并在失败后自行换 key。
- API key、Authorization 值及其摘要不得进入日志、audit 或 metrics。

非目标：

- 不支持 Anthropic Messages、`x-api-key` 或 OpenAI 到 Anthropic 的协议转换。
- 不增加多上游路由、模型映射、key 轮换、cache、业务 retry 或 stage 语义。
- 不改变正式评测 Gateway、method fingerprint、RunStore、artifact 或 cache schema。
- 不保留公开 token 与上游 key 的双模式或兼容回退。

## 3. 当前事实

- 公网 Nginx `/llm-relay/` 当前进入独立 edge 进程。
- Edge 校验公开 token，随后把请求改为内部 Gateway token。
- Gateway 再校验内部 token，并从配置 key pool 选择实际上游 key。
- 结果是调用方鉴权 key、Gateway 内部 token 和上游 key 三者不同。
- 当前公开路由只有 `POST /v1/chat/completions` 和 `GET /v1/models`；前者支持 SSE。
- 当前公开 relay 源码是独立部署覆盖层，未进入本仓库的受控发布源码。

本 Phase 将保留的公开转发能力收敛到 `template/gateway/public_relay.py`，此后只从已提交
commit 构建不可变 release；不直接修改运行中的部署目录。

## 4. 设计与契约

### 4.1 HTTP 接口

公网 URL 保持不变：

```text
POST https://<relay-host>/llm-relay/v1/chat/completions
GET  https://<relay-host>/llm-relay/v1/models
GET  https://<relay-host>/llm-relay/health
```

调用方使用实际上游 key：

```http
Authorization: Bearer <caller-supplied-upstream-key>
Content-Type: application/json
```

Relay 把 `Authorization` 原值转发到 upstream。它不解析 key、不比较 key、不要求 key 存在于
本地配置。缺少 `Authorization` 时也原样转发缺失状态，由 upstream 返回认证错误。

转发头只包含：

- `Authorization`，有值时原样转发。
- `Content-Type`。
- `Accept`。
- `User-Agent`，有值时原样转发。

`X-Mem2-Request-Timeout-Ms` 只控制本地请求预算，不转发。其他 `X-Mem2-*`、`Cookie` 和 arbitrary
headers 不转发。

响应规则：

- Upstream status、body 和 end-to-end headers 透明返回，跳过头 header。
- 非流式响应保持原 body。
- 流式响应继续使用 HTTP chunked transfer 和逐块 flush。
- Relay 只新增 `X-Relay-Service: mem2-llm-relay`、
  `X-Relay-Admission-Wait-Ms` 和 `X-Relay-Upstream-Elapsed-Ms`。
- 不新增 `X-Relay-Key-*`，不按 key 区分响应。

### 4.2 配置

公开 relay 使用独立、严格、启动时不可变的 `relay.json`：

```json
{
  "schema_version": 1,
  "revision": 1,
  "upstream_base_url": "https://provider.example/v1",
  "max_upstream_concurrency": 20,
  "request_timeout_seconds": 600,
  "max_body_bytes": 20971520
}
```

契约：

- 只允许上述字段，不允许 credentials、token、manifest、cache 或 state 字段。
- `revision` 是正整数，并写入启动日志和 audit。
- `upstream_base_url` 只允许无 userinfo、query、fragment 的 HTTP(S) URL，pathname 必须以
  `/v1` 结束。
- `/v1/models` 和 `/v1/chat/completions` 由固定 base 派生，不允许请求覆盖。
- `max_upstream_concurrency`、`request_timeout_seconds` 和 `max_body_bytes` 必须为正数。
- 配置不热更新。上游、并发或超时变化通过新 sealed release 生效；key 轮换不需要修改 relay
  配置。

### 4.3 错误、并发和超时

- 请求 body 必须是 JSON object，且 `model` 必须是非空字符串；否则返回本地 `400`。
- `stream` 读取同一 JSON object；格式错误不得进入 upstream。
- 路由不匹配返回本地 `404`。
- body 超过 `max_body_bytes` 返回本地 `413`。
- 全局 admission 等待超过请求预算返回 `503 relay_overloaded`，且 upstream request 数为 0。
- Upstream 超时返回 `504 upstream_timeout`；其他 transport failure 返回
  `502 upstream_transport_error`。
- Upstream `401/403/429/5xx` 不触发本地 key 冷却、换 key 或 retry，状态和 body 原样返回。
- 请求预算为
  `min(X-Mem2-Request-Timeout-Ms, request_timeout_seconds)`；header 缺失时使用配置硬上限。

### 4.4 审计和指标

每次请求只写一条完成或流中断 audit：

```json
{
  "revision": 1,
  "route": "/v1/chat/completions",
  "status": 200,
  "has_authorization": true,
  "admission_wait_ms": 0.1,
  "upstream_elapsed_ms": 1234.5,
  "stream_complete": true,
  "error": null
}
```

Audit 禁止包含：

- Authorization 或 key 值。
- Key 的明文、摘要、HMAC 或可枚举短 ID。
- Prompt、messages、request body 或 response body。
- Upstream URL 中的 secret 或查询参数。

### 4.5 身份、状态与恢复

- 本 Phase 不改变 evaluator method identity 或 fingerprint。
- 公开 relay 只影响 deployment identity。
- 不持久化 key state；进程重启后没有 key 状态需要恢复。
- 不修改 RunStore、artifact、cache 或 SUT store。

### 4.6 迁移和删除

迁移完成后删除：

- Edge relay 进程、配置和 systemd unit。
- 公开 edge token 文件和内部 Gateway token 文件。
- Gateway manifest 中的 LLM local token。
- LLM key pool、credential、cooldown、quota probe 和 key state 相关公开 relay 配置。
- 旧边缘 `relay_server.py` 与 `passthrough_gateway.py` 部署入口。

不保留公开 token 与调用方 key 双读、双鉴权或自动回退。正式评测 Gateway 的 token pool、
key pool 和 cache 配置不受影响。

## 5. 文件变更

| 动作 | 路径 | 职责 |
| --- | --- | --- |
| 新增 | `docs/development/phase-38-llm-relay-caller-key-passthrough.md` | 本 Phase 执行指南 |
| 新增 | `template/gateway/public_relay.py` | 固定上游、调用方 key 直通、全局 admission 和 SSE 转发 |
| 新增 | `tests/unit/gateway/test_public_relay.py` | 严格执行配置、URL 派生和敏感 audit 字段 |
| 新增 | `tests/integration/gateway/test_public_relay.py` | 使用 mock upstream 验证 key 直通、单次转发、错误透明和 SSE |
| 新增 | `infra/llm_relay/relay.json.example` | 无 secret 的运行时配置模板 |
| 新增 | `infra/llm_relay/mem2-public-llm-relay.service` | 单一公开 relay systemd unit |
| 新增 | `infra/llm_relay/nginx.location.conf` | `/llm-relay/` 到单一 relay 的 Nginx 片段 |
| 新增 | `infra/llm_relay/AGENTS.md` | 固定上游、无本地鉴权和部署切换边界 |
| 修改 | `template/gateway/AGENTS.md` | 区分正式评测 Gateway 与公开 key 直通 relay |
| 修改 | `template/AGENTS.md` | 在 Gateway 模块地图中标记公开 relay 的独立边界 |
| 修改 | `infra/AGENTS.md` | 固定上游、无本地鉴权和部署切换约束 |
| 修改 | `README.md` | 更新公网 URL、调用方 key 和运维入口 |
| 修改 | `tests/integration/gateway/support.py` | 让 fake upstream 支持 GET 和可配置 base path |

## 6. 实施步骤

1. 先新增 strict config、URL 派生和 audit redaction 单元测试。
2. 实现 `public_relay.py`，只复用 `gateway/shared.py` 的通用 header/error helper，不接入正式
   `LLMGatewayRuntime`、manifest、state 或 key pool。
3. 增加 mock upstream 集成测试，证明 chat、models、401/429/5xx 和 SSE 均只转发一次。
4. 增加全局并发测试，证明 admission timeout 不访问 upstream。
5. 更新 Gateway/Infra/README 文档和脱敏配置模板。
6. 从已提交 commit 构建新 release，在独立端口启动并与旧服务并行验证。
7. `nginx -t` 后将 `/llm-relay/` 切到新 release，保留旧 release 作为回滚目标。
8. 观察旧服务 active/queued 清零后停止旧 edge 和 Gateway，再删除旧 token、manifest、key pool
   state 和配置。

## 7. 最小充分测试

| 风险或不变量 | 层级 | 测试文件/命令 | 为什么这一层足够 |
| --- | --- | --- | --- |
| 配置意外保留 credential/token/key pool | unit | `tests.unit.gateway.test_public_relay` | 严格 schema 可阻断旧字段进入生产 |
| 入站 key 被替换或校验 | integration | `tests.integration.gateway.test_public_relay` | Mock upstream 直接断言收到相同 Authorization |
| 一个请求产生多次 upstream | integration | 同上 | 断言 upstream 请求总数为 1 |
| 缺失或无效 key 被 relay 自行 401 | integration | 同上 | 证明状态由 upstream 返回 |
| SSE 被缓冲或转换 | integration | 同上 | 检查分块到达顺序和内容 |
| Admission timeout 仍访问 upstream | integration | 同上 | 证明并发超限时 upstream 请求数为 0 |
| Audit 泄漏 key | unit | `tests.unit.gateway.test_public_relay` | 检查 audit 字段集合和序列化结果 |

Phase 收尾验证：

```bash
uv_test python -m unittest tests.unit.gateway.test_public_relay -v
uv_test python -m unittest tests.integration.gateway.test_public_relay -v
uv_test python -m unittest discover -s tests/unit/gateway -v
uv_test python -m unittest discover -s tests/integration/gateway -v
```

## 8. 验收与回滚

- 行为验收：使用任意调用方 key 请求 chat/models，upstream 收到的 Authorization 值完全一致；
  不需要公开 token 或内部 Gateway token。
- 错误验收：缺失/无效 key 的 `401/403` 来自 upstream 并透明返回；relay 不产生本地认证错误。
- 流式验收：`stream=true` 时首块及时到达，连接持续到 upstream 结束。
- 数据验收：audit 不含 key、key hash、prompt 或 body；正式评测 RunStore/artifact/cache 无变化。
- 性能验收：不新增独立 SLO；保持现有全局并发 20 和 600 秒默认请求上限。
- 回滚：Nginx 切回旧 edge 端口并恢复旧 edge/Gateway；旧 release 在验收完成前保留。
- 安全边界：公开 relay 不提供客户端鉴权，任何能访问公网 URL 的调用方都可携带自己的 key 发起
  上游请求；这是本 Phase 的明确产品选择，必须由固定 upstream 和全局并发限制约束。

## 9. 风险与未决事项

- 风险：公开 relay 是固定上游的开放转发入口，不再具备抵御未授权请求的本地闸门。
- 风险：调用方 key 会经过 relay 进程；客户端必须使用 HTTPS，upstream 应使用 TLS 或可信内网。
- 风险：调用方必须自行识别 key 的 401、403、429 和额度状态，relay 不做健康调度。
- 未决事项：无。

## 10. 实施结果

- 状态：implemented（2026-11-28）
- Release snapshot：`eeda8fef85f21010e6233c0211912752ad33304c`
- 远端 release：`/home/agent-memory/services/llm-relay-v1/releases/eeda8fef85f21010e6233c0211912752ad33304c`
- 当前服务：`mem2-public-llm-relay.service`，监听 `127.0.0.1:18084`。
- Nginx `/llm-relay/` 已从 `18082` 切到 `18084`；切换前备份为
  `/etc/nginx/sites-enabled/aml-memory-https.before-phase38-20261128_101545`。
- 旧 `mem2-llm-relay-edge.service` 和 `mem2-llm-relay.service` 已停止并 disable，
  `18080/18082` 无监听。
- 实际偏离：新 unit 使用独立名称 `mem2-public-llm-relay.service`，避免与运行中的旧
  `mem2-llm-relay.service` 在蓝绿验证阶段冲突。
- 定向测试：public relay unit 5 项、integration 6 项通过。
- Gateway 回归：unit 68 项通过，integration 47 项通过。
- 远端真实 smoke：使用旧 Gateway 配置中的 provider key，直连和公网 chat 均为 `200`；
  models 为 `200`；SSE 为 `200` 且返回 `text/event-stream`；无效 key 由 upstream 返回 `401`。
- Audit smoke：`relay_audit.jsonl` 字段固定，未出现调用方 key。
- 全量回归：577 项中 4 failures、3 errors、13 skipped；失败集中在竞赛 search concurrency、
  rerank fallback overlay 和 LongMemEval protocol `v1/v2` 基线断言，均不涉及本 Phase 文件。
- 遗留项：旧 edge/Gateway 源码、token 文件和 key pool 配置已停止使用但暂留作回滚，确认稳定后
  再从运行时删除；保留旧 release 和 Nginx 备份不影响当前单生产入口。
