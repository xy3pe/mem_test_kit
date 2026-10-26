# Mem2 Infra

本目录只保存本地/远程辅助基础设施的编排定义，不承载评测业务语义。

## 规则

- Docker Compose、存储端口和健康检查修改不得隐式改变评测方法、模型参数或 fingerprint。
- 基础设施配置只从环境变量/运行时配置读取 secret，不提交真实密码或 key。
- 不把 Redis、Elasticsearch、Milvus 的状态当作评测 checkpoint；RunStore 和 artifact 才是控制面事实源。
- 修改网络、卷、端口或数据路径时，同时检查部署脚本、README 和远程迁移步骤。
- 不在本目录执行会停止主线程测评服务的命令；运维动作必须由用户明确请求并在独立发布流程中执行。
