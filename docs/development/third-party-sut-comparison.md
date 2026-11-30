# 三个原生引擎的统一模型对比运行指南

本轮对象为 Resurface、Mnemotree、starwingMem。榜单页面是项目发现入口，不是一个可调用
的 SUT。实现与验收门禁见 [Phase 41](phase-41-third-party-native-suts.md)。

## 已冻结的方法

| 项目 | 固定 commit | 原生路径 | 统一模型后的差异 |
| --- | --- | --- | --- |
| Resurface | `2e56bdbc9908b3798b08fde87f03a17ef9e4bc7a` | keyword+dense、RRF、邻居候选、原生 render | embedding 换 BGE-M3，保持归一化、截断与降级 |
| Mnemotree | `6571649e7006bc30c721f708ca3336fbd9a9f196` | EvidenceEngine、aml_options、8K packing、相邻消息 merge | embedding 换 BGE-M3，保留原子 ingest |
| starwingMem | `66e299e027d4b57c57ce60a784b14627e699d4b9` | textual MemoryStore、16K packing、session channel、时间标注、digest、window tag | 暂缓；需要同模型 dense+sparse，保留官方 sparse 权重 0.5，当前 dense-only Gateway 不满足 |

三个引擎原生默认均没有生成式构建组件，不人为增加 LLM 调用；记忆 LLM 的允许模型统一为
Qwen3.8-Flash、关闭思考。Embedding 统一 BAAI/bge-m3/1024；Answer/Judge 使用 GLM-5.2、
关闭思考。四源 Task Protocol、AML Prompt、温度、实际 token 策略沿用 A/B/C 的冻结
memory config；不要因失败题恢复曾使用 32768 而改变本次原始对比设置。

注意：A/B/C 实际冻结配置的 `llm_token_limit_enabled=false`。即使环境变量有
ANSWER_MAX_TOKENS/JUDGE_MAX_TOKENS，实际请求仍不发 max_tokens；以冻结身份与请求为准。

除统一模型和模型传输层的认证、usage、业务 attempt 外，内部处理必须保持固定源码的官方
服务行为。不能为统一预算而修改切块、排序、融合、邻居、packing、时间规则或缓存策略。
统一对外统计用 cl100k_base，不替换引擎内部 o200k_base 预算。`question_only` 沿用
A/B/C 的请求合同；不额外向引擎提供选项、答案或 gold evidence。

| 对照项 | Resurface | Mnemotree |
| --- | --- | --- |
| 官方参照 | `app/main.py`、`Dockerfile` | `service/app.py`、`service/presets.py`、`docker/aml/config.example.json` |
| 构建 | normalizer、Record、Core.write，keyword+dense；embedding gate=64 | EvidenceEngine.add，1200/200 字符切块、原子 ingest；embedding batch=10、并发=8 |
| 检索 | 原生 RRF、邻居各 1、邻居候选、backfill、失败降级和原生 render | 原生 aml_options、hybrid、候选 100/深池 300、role policy、merge、邻居各 1 |
| 内部预算 | 官方默认 | o200k_base，8000 token |
| 对照验证 | 相同输入/向量响应，官方 HTTP handler 与 adapter 返回 ID、内容、顺序、score 一致 | 同左，覆盖长消息、多会话、时间、Top100 和 Top7 |

starwingMem 先前关闭 sparse 的 smoke 只保留为历史接线实验，不能作为满足当前要求的验收
或正式结果。服务当前明确拒绝启动该引擎，待用户决定 sparse 方案后再接入。

## 安装固定源码和依赖

从仓库根目录执行。上游源码位于未跟踪 work，服务启动前校验 commit 与零差异。

```bash
mkdir -p work/third-party
git clone https://github.com/lilysttail/Resurface.git work/third-party/Resurface
git -C work/third-party/Resurface checkout --detach 2e56bdbc9908b3798b08fde87f03a17ef9e4bc7a
git clone https://github.com/kurcontko/mnemotree.git work/third-party/mnemotree
git -C work/third-party/mnemotree checkout --detach 6571649e7006bc30c721f708ca3336fbd9a9f196
git clone https://github.com/seuclkzsd/starwingMem.git work/third-party/starwingMem
git -C work/third-party/starwingMem checkout --detach 66e299e027d4b57c57ce60a784b14627e699d4b9

uv run --no-project --python 3.11 \
  --with-requirements template/evaluation/configs/native-suts.requirements.txt \
  python -c 'import bm25s, Stemmer, sqlite_vec; print("dependencies ready")'
```

依赖单固定项目验证过的 native 库版本，统一上下文计数仍用 tiktoken 0.12.0/cl100k_base。
上游较新的完整服务 requirements 包含其他 track 和实验依赖，此接入只加载上述 textual
内核，不安装多模态或 coding track；不改第三方 tracked 文件。

## 启动服务

先准备共享 LLM/Embedding Gateway。`EMBED_API_KEY` 是本地 Gateway token，不能直接
指向供应商 key；`MEM2_SUT_TOKEN` 是独立服务鉴权 token。密钥从环境注入，不提交。

```bash
export PYTHONPATH="$PWD/template"
export MEM2_SUT_TOKEN="${MEM2_SUT_TOKEN:?set service token}"
export EMBED_API_KEY="${EMBED_API_KEY:?set embedding gateway local token}"

uv run --no-project --python 3.11 \
  --with-requirements template/evaluation/configs/native-suts.requirements.txt \
  python -m evaluation.scripts.serve_memory_sut \
  --kind resurface --source-root work/third-party/Resurface \
  --root work/native-suts/resurface --port 18951 \
  --embedding-url http://127.0.0.1:18937/v1
```

Mnemotree 用独立终端执行同一命令，分别替换；starwing 行仅列预留资源，当前禁止启动：

| kind | source-root | root | port | sut-config |
| --- | --- | --- | ---: | --- |
| mnemotree | work/third-party/mnemotree | work/native-suts/mnemotree | 18952 | template/evaluation/configs/sut.mnemotree.yml |
| starwing | work/third-party/starwingMem | work/native-suts/starwing | 18953 | template/evaluation/configs/sut.starwing.yml |

服务每进程只装配一个 kind；同一 store 的 Add/seal/Search/lifecycle 串行，不同 store 可并行
进入原生引擎。HTTP 线程服务的 listen backlog 为 128，operation 归属使用 ContextVar 传播到
asyncio task 和 provider thread；各服务共用一个 Gateway 总额度，不为每个服务复制独立
供应商池。服务的 `/v1/identity` 必须与 SUT YAML 中 repository/commit/semantic hash
完全一致，错配直接失败。

## 复用 A/B/C 的冻结数据

复用的是相同 history/query 输入，不复用 Jiuwen 的知识库。必须新建第三方 store。
以 A 的 `state`、`selection-manifest.json`、`sampling.daily-v1-aml.yml`、`identity.json` 和
deployment 为冻结来源；B/C 的原始 history/query 应完全相同。

`control.native_comparison.load_source_selections(source_state, data_root)` 使用原始四源文件
重物化；校验 sampling hash、manifest hash、selection digest、query manifest、94 个
history 全部内容和 390 个 query 全部字段。旧源报告要求 canonical content hash 正确。
来源 QA Prompt 文件与当前文件按字节比较；不允许 silent resampling 或换协议。

## 四源真实模型 smoke

此命令在独立目录跑四个 history、每个截取 8 个事件，每源 1 个 query。前 3 源优先保留
gold evidence，仅用于接线验证；PersonaMem 无 event gold，保留同 history 的前 8 条。
因此 smoke 的分数不能当完整数据集效果。全量仍为原来的 94 histories/390 queries。

```bash
export JUDGE_BASE_URL=http://127.0.0.1:18939/v1
export JUDGE_API_KEY="${JUDGE_API_KEY:?set LLM gateway QA token}"

uv run --no-project --python 3.11 \
  --with-requirements template/evaluation/configs/native-suts.requirements.txt \
  python -m evaluation.scripts.run_native_sut_smoke \
  --source-state work/local-daily-v1/arm-a/state \
  --data-root work/datasets/memory-eval-taxonomy \
  --sut-config template/evaluation/configs/sut.resurface.yml \
  --memory-config work/local-daily-v1/arm-a/deployment/evaluation/configs/longmemeval_0804.yml \
  --evaluator-config template/evaluation/configs/evaluator.comparison.yml \
  --output work/native-smoke/resurface-r1 --history-events 8
```

对另外两个 kind 使用对应 sut-config 和新的 output。已存在 output 直接拒绝，避免混入旧
结果。`source-proof.json` 保存全量数据身份与代码 hash，结果由生产 canonical scheduler、
worker、TaskProtocolRunner 和 Reporter 生成，不手拼成功 marker 或分数。

## 正式横向对比

当前已授权的运行顺序：Resurface → Mnemotree。各自完整复用 94 histories / 390 queries。
starwingMem 等用户选择 sparse 方案，不能静默降级后一起启动。发布前从工作区制作独立
clean Git 快照和不可变 deployment，原工作区与 A/B/C release 不改写。

使用 `run_canonical_eval.py` 的现有正式入口：保持 A/B/C 的 sampling config、selection
manifest、四个 raw input 路径、memory config、evaluator config，替换 `--sut-config`、
`--run-id` 和各自 RunStore/artifact/experiment 目录。每个引擎都新建库。

部署时复制当前完整 evaluation overlay 及固定 Jiuwen 依赖，保持 immutable release。
复制 A/B/C memory config 时必须同时复制其引用的 `entity_schema.json` 并验证摘要；不要
只复制单个 YAML。即使第三方不使用 Jiuwen schema，当前 QA 配置解析仍校验冻结文件。
后台服务应持续由 `uv run --with-requirements ...` 托管，不要把临时 uv 环境的解释器路径
单独交给脱离 uv 的长期进程；该路径可能随 uv 退出被清理。
生成 identity 前设置 `CANONICAL_SUT_CONFIG` 为该引擎 YAML；MemorySpec 会绑定 kind、
native commit、semantic hash，protocol 同时绑定完整 SUTSpec 与原 QA config hash。
随后按原 identity CLI build/verify 流程检查。不可复用 A/B/C 的 identity 或部署目录。

对比使用现有 `compare_canonical_runs.py --arm A=... --arm B=... --arm C=...`，继续追加
`--arm Resurface=... --arm Mnemotree=... --arm starwingMem=...`。必须相同 selection、
query manifest、frozen manifest，按 source/canonical family/raw family/Top100 产生效果、
成本、延时、上下文 token 和相邻差值。不同 QA 协议不合成一个混合准确率。

## 指标与完成证据

- Add 逐事件原文、role、timestamp 和 request ID 持久 receipt；请求重放不重复写，payload
  不同拒绝。naive ISO timestamp 与 A/B/C 一样解析后按 UTC 传毫秒；BEAM 非 ISO 日期
  保留原始输入证明，原 A/B/C 解析为无时间，这里同口径，不猜日期。
- 同步 Add wall、history build wall、seal/lazy build wall、native stage spans 独立记录。
  starwing 的 lazy index 在 seal 完成，不能把它漏到第一次 Search 成本之外。
- 每个 provider attempt 都有 token、cache、HTTP 状态、失败、retry 序号、elapsed。
  provider usage 缺失保留 missing；span/cache lookup 不冒充 LLM attempt。内部生成 LLM
  无调用时是 0 calls，不虚构 token。Embedding 与 LLM 成本分开。
- observation 持久化且按 sequence 分页读到 watermark。超过 1000 条不会截断；中断
  running receipt 变为 uncertain，不自动重 Add 或发布 completed。
- Search(100) 原生返回内容和顺序不变；native source_ids/msg_ids/neighbor ID 精确映射
  canonical event/session。无法映射为 unavailable，IR 不当成 0。QA 失败仍留完整检索。
- Search 总延时与原生阶段观测都有记录；Mnemotree 自带 storage retrieval timing。
  Resurface/starwing 暂无可独立证明的 storage-only 延时，保留 null/unsupported，不能
  用 Search 总耗时冒充存储耗时；其 native retrieval span 仍可审计。
- native operation observation 同时保存 service instance、单调时钟起止、store lock wait。
  active operations 由这些区间计算；provider inflight 另用 Gateway 或受控 fixture 计数。
  同 store 的 lock wait 只作诊断，不重复加入 native duration、token 或端到端 wall。
- 返回内容 token 用 cl100k_base 重算；真正送 Answer 的 fragment 在同次 Prompt 渲染
  回调计数。存每题 retrieval SHA256、上下文、Answer、Judge 原输出与评分。
- 原生短缺保留 requested=100、实际返回数和 shortfall_reason，不补齐到 100。

## 回归与故障

```bash
MEM2_NATIVE_TEST_ROOT="$PWD/work/third-party" \
uv run --no-project --python 3.11 \
  --with-requirements template/evaluation/configs/native-suts.requirements.txt \
  python -m unittest \
  tests.integration.evaluation.sut.test_native_concurrency \
  tests.integration.evaluation.sut.test_native_engines \
  tests.unit.evaluation.sut.test_native_service \
  tests.unit.evaluation.model_access.test_sut_embedding -v
```

这些测试使用可运行的两个真实上游引擎、独立进程和 mock embedding HTTP，覆盖来源、重复写、重启、
删除、鉴权、usage、失败/降级、watermark 分页和输入一致性；不代表真实模型质量验收。
真实模型 smoke 与测试产物分开保存。源码 dirty/commit 不符、服务 identity 不符、输入
hash 不符、receipt uncertain、watermark 不完整都 fail closed。

只删除本次 smoke 自有资源。正式 A/B/C 与其失败题 replay 不改写。现有三组定时巡检已
按用户要求取消；本次不创建新的定时任务。完整运行仅包含用户新授权的两个引擎。
