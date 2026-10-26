# Mem2 Evaluation Metrics

本模块把已观测的检索和 QA 结果转换成确定性指标。指标计算不拥有 stage、attempt、key、
retry、cache 或 artifact 生命周期。

## 规则

- IR、session recall、QA 和性能指标必须是纯计算；同一输入重复计算得到同一结果。
- 不在这里发起模型请求。Answer/Judge 的 prompt 和调参事实属于方法身份；实际调用由
  `model_access` 执行业务 attempt。
- 指标按 cutoff、题型、answer session 数和有效样本数给出分组，不把 skipped/invalid 样本
  当零分样本静默计入。
- prompt 文本或哈希影响模型输入时，必须进入 method manifest/fingerprint，不得只存在日志中。
- 保留旧 `llm_judge.py` 的兼容调用只限迁移期；新控制面不得绕过 `model_access`。

## 测试

新增指标测试放 `tests/unit/evaluation/metrics/`，覆盖空输入、重复输入、缺失证据、不同 cutoff
和 session 边界；不访问真实模型或远程服务。
