# Mem2 Evaluation Configs

本目录保存可提交的脱敏配置模板和方法参数，不保存真实 key、主机私有值或运行时状态。

## 配置分层

| 类别 | 示例 | 是否进入 method fingerprint |
| --- | --- | --- |
| 方法输入/输出语义 | dataset、prompt、model、reasoning、sampling、effective max tokens | 是 |
| 代码请求契约 | request contract version、stage→profile 映射 | 是 |
| 部署/运行策略 | lane、worker、并发、key pool、retry、timeout、cache reader | 否 |
| 瞬时状态 | active key、inflight、queue、cooldown 剩余时间 | 否 |

## 规则

- `multi_dataset_sampling.example.yml` 展示新测评系统的 source/context-profile/family-quota 结构；
  配置解析由 `evaluation.benchmark.source.parse_sampling_config` 负责。
- `multi_dataset_sampling.daily.yml` 是冻结的 daily 采样合同：13 family 各 30 题、固定
  `selection_key=daily-v1`、LongMemEval S cleaned、LoCoMo full、PersonaMem 32k、BEAM 100k。
- daily 配置不能按运行日期改 selection key；需要变更配额、profile 或协议时，必须创建新配置版本并重跑指纹。
- `multi_dataset_sampling.console-one.yml` 是本地控制台的固定中文单题 smoke 采样合同。
- `console_environments.yml` 定义控制台可选的执行机、解释器和检索镜像及其适用对象，解释器路径相对于 bench 根目录。
- `cache_defaults` 定义本控制台首次使用时两类缓存的默认开关，环境页的修改保存在任务根目录。
- `console_engines.yml` 定义 Agent Memory 对话任务可选择的引擎、初始值及其对具名评测组件的依赖。
- `console_sdk_profile.yml` 是完整 SDK 配置树及 YAML 编辑的公开模板。凭据使用各自角色的引用。
- `console_canvas_features.yml` 描述组件的稀疏方法参数、规则表列与取值范围。未编辑的高级参数沿用被测版本的配置。

- 同一配置字段只能有一个语义归属；不确定时先检查最终架构的身份章节和当前 fingerprint 实现。
- 新增影响模型输出的字段时必须进入 method manifest，并提供 canonical serialization 测试。
- 新增运维字段时不得修改 method fingerprint；需要热更新时同时定义 policy revision 和 schema。
- 配置文件保留稳定默认值；真实 secret 从 `config.env` 或运行目录注入，权限最小化。
- canonical Jiuwen 配置必须显式声明 `memory_api.globals.add_infer`；三组实验配置由
  `prepare_jiuwen_arms` 生成，`jiuwen_arm` 与实际组件必须一致，Schema 内容摘要必须匹配。
- 第三方 `sut.resurface|mnemotree|starwing.yml` 固定 repository/commit/semantic hash，必须与服务 `/v1/identity` 一致。
- `native-suts.requirements.txt` 是原生 textual 服务的 uv 依赖入口；不要安装多模态/coding track 或改共享环境。
- 不提交实验产生的时间戳、UUID、运行 ID、远程路径、日志或测试结果。
- 配置字段改名或删除时同步 `run.env`、CLI、manifest、README、测试和旧路径删除计划，不保留双读。
- 上下文档位统一使用 `ContextProfile.profile_id`：`evidence_only`、`full`、精确 token 档位或
  `<dataset>_<variant>`；不得在各 source 中自造大小写不一致的别名。

## 校验

- 解析失败必须 fail closed，不得静默回退到旧默认值。
- 画布字段、控件类型与适用实现来自 `console_canvas_features.yml`。`console_feature_inventory.yml` 记录固定上游提交、Atlas 行号、功能状态和工厂注册。更新任一来源后运行逐项对照和方案往返回归。
- 测试必须同时覆盖“影响语义的字段改变 fingerprint”和“运维字段不改变 fingerprint”。
- 配置模板应可通过正式启动预检，不依赖开发机环境或网络。
