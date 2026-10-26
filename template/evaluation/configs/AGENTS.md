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

- 同一配置字段只能有一个语义归属；不确定时先检查最终架构的身份章节和当前 fingerprint 实现。
- 新增影响模型输出的字段时必须进入 method manifest，并提供 canonical serialization 测试。
- 新增运维字段时不得修改 method fingerprint；需要热更新时同时定义 policy revision 和 schema。
- 配置文件保留稳定默认值；真实 secret 从 `config.env` 或运行目录注入，权限最小化。
- 不提交实验产生的时间戳、UUID、运行 ID、远程路径、日志或测试结果。
- 配置字段改名或删除时同步 `run.env`、CLI、manifest、README、测试和旧路径删除计划，不保留双读。

## 校验

- 解析失败必须 fail closed，不得静默回退到旧默认值。
- 测试必须同时覆盖“影响语义的字段改变 fingerprint”和“运维字段不改变 fingerprint”。
- 配置模板应可通过正式启动预检，不依赖开发机环境或网络。
