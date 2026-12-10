# `mem_eval/model_access` — Business Model Access

业务层模型调用、重试退避、错误分类、阶段策略、诊断采集与数据集 Answer/Judge 协议。

## 模块地图

| 路径 | 职责 |
| --- | --- |
| `retry_policy.py` | 失败分类（`FailureClass`）、退避重试策略（`CallPolicy`）、错误模型与 HTTP 失败分类 |
| `common_call.py` | 调用上下文（`ModelCallContext`）、单次 HTTP 传输（`HttpxTransport`）、内容安全边界与审计落盘 |
| `llm_request.py` / `llm_stage.py` | 规范化 LLM 请求哈希、显式阶段枚举、缓存绕过与结构化协议检查 |
| `llm_audit.py` / `llm_call.py` / `llm_adapter.py` | LLM 业务重试执行、审计记录与 SUT/QA 门面 |
| `embedding_request.py` / `embedding_call.py` / `embedding_adapter.py` | 向量批处理、协议校验与官方 SUT `Embedder` 适配 |
| `evolver_adapter.py` / `sut_embedding.py` / `sut_integration.py` | JiuwenMemory 构图阶段路由、原生第三方 embedding seam 与注册入口 |
| `model_io_capture.py` | 有界、按阶段过滤的只读诊断请求/响应采集 |
| `qa_adapter_factory.py` / `locomo_qa.py` | Answer/Judge 适配器工厂与 LoCoMo 分阶段门面 |
| `task_protocols.py` / `task_protocol_runner.py` | 通用与数据集协议注册、解析及分阶段执行器 |
| `dataset_protocols/` | 各基准数据集原生 Answer/Judge 协议（LongMemEval、LoCoMo、PersonaMem、BEAM、daily-v1 中英文扩展） |

## 行为铁律

- 一个 business attempt 只向本地 Gateway 发送一次 HTTP 请求；重试、超时、退避与语义日志全权归属本包。
- 阶段（`LLMStage`）必须显式传入，严禁从 prompt 文本推断；所有阶段使用 `exact-chat-v1` 且透传原文。
- `EmbeddingAdapter` 必须继承官方 SUT `Embedder` 契约，不得降级为鸭子类型或本地回退。
- 审计行仅记哈希、长度、状态、usage 与关联字段，严禁写入 API Key 或完整 prompt/response；完整诊断仅走有界 `model_io_capture.py`。
- Answer 协议输入严禁暴露标准答案（gold）；标准答案仅在构造 Judge 计划时可用。

## 与其他子目录的边界

- 仅允许依赖 `mem_eval.common.*` 与 `mem_eval.metrics.*`（`mem0_longmemeval_prompt`）；严禁导入 `mem_eval_gateway`、`mem_eval.engine` 或 `mem_eval_workbench`。
- 不在本包放置调度器、key-pool、RunStore 或 artifact 生命周期逻辑。
