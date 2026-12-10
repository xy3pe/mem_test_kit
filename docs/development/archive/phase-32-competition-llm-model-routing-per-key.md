# Phase 32: 竞赛 LLM 双上游模型映射与独立 Key 并发

状态：deployed（2026-11-13，商业竞赛 next Gateway 已切换）

## 1. 目标

把商业竞赛 LLM Gateway 从单上游升级为两个可调度上游，并保持 API Add/Search 协议、API
鉴权、记忆 namespace、Redis/ES/Milvus scope 和 response cache 语义不变。

目标拓扑：

```text
API model=Qwen3.8-Max
  -> model_routes[Qwen3.8-Max] = qwen3.8-max
  -> eligible upstream:
       affinity-primary: Qwen3.8-Max
       legacy-commercial: qwen3.8-max-0902
  -> selected credential
  -> exactly one upstream request
```

## 2. 配置契约

LLM 配置升级为 `schema_version=3`，不保留 schema 2 双读兼容层。

```json
{
  "schema_version": 3,
  "revision": 6,
  "model_routes": {
    "Qwen3.8-Max": "qwen3.8-max"
  },
  "upstreams": [
    {
      "id": "affinity-primary",
      "url": "http://113.46.219.251:8080/v1/chat/completions",
      "model": "Qwen3.8-Max",
      "canonical_model_id": "qwen3.8-max",
      "request_timeout_seconds": 60
    },
    {
      "id": "legacy-commercial",
      "url": "https://azpro.xunxkj.cn/v1/chat/completions",
      "model": "qwen3.8-max-0902",
      "canonical_model_id": "qwen3.8-max",
      "request_timeout_seconds": 900
    }
  ],
  "credentials": [
    {
      "id": "affinity-key-1",
      "api_key": "<secret>",
      "upstream_id": "affinity-primary",
      "max_inflight": 10
    },
    {
      "id": "legacy-commercial-key-1",
      "api_key": "<secret>",
      "upstream_id": "legacy-commercial",
      "max_inflight": 48
    }
  ]
}
```

固定运行策略：

- affinity 4 个 key：每个 `max_inflight=10`
- legacy 1 个 key：`max_inflight=48`
- 全局并发：`88`
- RPM：每 key `12000`
- key cooldown：`0.5s`
- 全局请求预算：`900s`
- affinity 上游预算：`60s`
- legacy 上游预算：`900s`

## 3. 行为契约

### 3.1 模型映射

- 请求顶层 `model` 必须命中 `model_routes`。
- `model_routes` 的值是 canonical model ID。
- 只有 `canonical_model_id` 等于该值的 upstream 可参与调度。
- 选中 credential 后，Gateway 把发往上游请求的顶层 `model` 改写为该 upstream 的 `model`；
  其余 JSON 字段保持语义不变。
- 上游响应和业务请求协议不改写。
- Cache key 继续使用 `canonical_model_id + 完整规范化请求`，不绑定供应商模型名、URL 或 key。

### 3.2 并发

- `credential.max_inflight` 是该 key 的在飞硬上限。
- 全局 `max_upstream_concurrency=88`。
- 调度仍为 least-inflight + round-robin。
- 一个业务请求最多产生一次 upstream request。

### 3.3 超时和冷却

- 上游 HTTP 调用预算为 `min(请求剩余预算, upstream.request_timeout_seconds)`。
- `httpx.TimeoutException` 返回 typed `504 upstream_timeout`。
- `httpx.HTTPError` 返回 typed `502 upstream_transport_error`。
- HTTP `401`、`403`、`408`、`425`、`429` 和所有 `5xx` 冷却当前 key。
- 超时、transport error 和上述 HTTP 状态只冷却当前 key，不在同一请求内重试。
- 下一次业务 attempt 重新调度其他 active key。
- 冷却结束后 key 自动恢复 active，不设置永久失效或 exhausted 状态。

## 4. 文件

| 动作 | 文件 | 内容 |
| --- | --- | --- |
| 修改 | `template/gateway/config.py` | schema 3、model routes、upstream timeout、credential max inflight |
| 修改 | `template/gateway/runtime.py` | per-key limit、selected upstream timeout、request model rewrite 接口 |
| 修改 | `template/gateway/llm_gateway.py` | alias route、provider model rewrite、错误冷却 |
| 修改 | `template/gateway/AGENTS.md` | schema 和错误矩阵更新 |
| 修改 | `tests/unit/gateway/test_config.py` | schema 3 严格校验 |
| 修改 | `tests/unit/gateway/test_runtime.py` | 不同 key 并发上限 |
| 修改 | `tests/integration/gateway/test_llm_gateway.py` | 双上游模型改写、双上游超时、全错误冷却 |
| 修改 | `infra/competition_gateway_router/nginx.conf.template` | 上游等待上限覆盖 legacy 请求 |
| 修改 | `infra/competition_gateway_router/nginx.main.conf` | worker shutdown 覆盖最长请求 |
| 新增 | 本文件 | Phase 32 执行与验收记录 |

## 5. 测试

最小必须覆盖：

1. `Qwen3.8-Max` 经 Gateway 分别选中 affinity 和 legacy 时，上游分别收到
   `Qwen3.8-Max` 和 `qwen3.8-max-0902`，其他请求字段不变。
2. affinity key 在飞 10 后停止接收；legacy key 尚可继续接收至 48。
3. timeout、transport error、429、500 均将当前 key 置 cooling；下一请求换 key。
4. 冷却 0.5 秒后可恢复 active。
5. cache key 不因供应商 model alias 不同而改变。
6. 一个 Gateway request 始终最多一次 upstream request。

命令：

```bash
uv_test python -m unittest tests.unit.gateway.test_config -v
uv_test python -m unittest tests.unit.gateway.test_runtime -v
uv_test python -m unittest tests.integration.gateway.test_llm_gateway -v
uv_test python -m unittest tests.integration.gateway.test_llm_response_cache -v
```

## 6. 部署与切换

1. 从当前运行 Gateway 源码创建独立 `gateway-v3`，不覆盖 blue 正在使用的源码目录。
2. 创建独立 green runtime 配置，加载 affinity 4 keys 和 legacy 1 key。
3. 启动新 green，直连验证两个渠道：
   - `enable_thinking=false`
   - affinity 响应 `reasoning_content=null`
   - legacy 响应 `reasoning_content=null`
4. 验证 per-key admission、冷却和 cache miss/hit。
5. Router 从旧 green 切到新 green；旧 green 作为 drain 目标保留。
6. 经 router 观察最近请求，必须无协议错误、无异常 timeout、响应正常。
7. 等待旧 Gateway active/queued 为 0，调用 drain 后再停止旧容器。

## 7. 回滚

- Router 切回旧 Gateway 容器。
- 保留旧 `gateway` 源码、旧 green runtime、旧容器和 router 配置备份。
- 不修改 API env、ledger fingerprint、Redis/ES/Milvus namespace 或 API 镜像。

## 8. 验收结果

### 8.1 部署事实

- 新源码目录：`/home/agent-memory/services/aml-commercial-v1/gateway-v3`。
- 新运行时目录：`/home/agent-memory/services/aml-commercial-v1/gateway-runtime-next`。
- 新容器：`aml-commercial-v1-llm-proxy-next-1`，最终 healthy，restart=0。
- Router 当前 active backend：`llm-proxy-next:8000`。
- Router fragment proxy read/send timeout：`905s`；主配置 `worker_shutdown_timeout`：`905s`。
- 配置 revision 6：5 个 credentials；affinity 4 个 key 各 `max_inflight=10`，legacy 1 个
  key `max_inflight=48`；全局并发 88、每 key RPM 12000、冷却 0.5s。
- 旧 `llm-proxy` 与 `llm-proxy-green` 已 drain、停止并保留；Compose 中仅通过 `legacy` profile
  启动，API 默认不再依赖旧 `llm-proxy`。

### 8.2 真实渠道验收

新 Gateway 5 路并发实测覆盖全部 key：

- `affinity-primary` 4 个 key 全部返回 200，provider model 为 `Qwen3.8-Max`。
- `legacy-commercial` key 返回 200，provider model 为 `qwen3.8-max-0902`。
- 两个渠道响应正文均为 `OK`，`reasoning_content=null`。
- 本次 5 路总耗时 36.5s；legacy 1.7s，affinity 12.7-36.5s。
- 5 个 key 最终均为 active，无 cooling/rotation。

Router 切换后真实官网流量观察：

- new Gateway 累计审计 524 次请求，均为单次上游调用。
- 已完成请求状态全部为 200，无 429/502/503/504，无 key 轮换。
- 两个上游在官网流量中持续交替命中；legacy 常见耗时约 1.7-10.4s，affinity 约
  7-48s。
- API 最近 `/commercial/add`、`/commercial/search` 均返回 200。

### 8.3 回归测试

- Gateway unit：63 项通过。
- Gateway integration：41 项通过。
- Infra runtime：21 项通过。
- Router unit：3 项通过。
- Formal sample E2E：1 项通过。
- Dedup cache integration：4 项通过。
- Compose 静态展开确认默认服务只包含 next/router，不自动启动旧 profile 服务。

### 8.4 备份与回滚

- Compose/router 首次 Phase 32 备份时间戳：`20261113_165648`。
- 旧槽 profile/reset 调整前备份时间戳：`20261113_171558`。
- 回滚 Gateway：用 `docker start` 恢复旧 blue/green，再将 router 切回对应容器；旧源码和
  runtime 均未删除。
- 回滚 Compose：恢复上述 `compose.router-override.before-phase32-*` 和
  `compose.router-override.before-profile-*` 备份。
- API env、ledger fingerprint、Redis/ES/Milvus namespace 和 API 镜像均未改变。
- 运维注意：重建 `llm-proxy-next` 后必须执行一次 router `nginx -s reload`，让 Nginx 重新解析
  Docker DNS。最终部署在重建 next 后已执行 reload，并通过 `gateway-router:18000` 实测成功；
  reload 后无新的 Host-unreachable 错误。

遗留项：无阻断项。
