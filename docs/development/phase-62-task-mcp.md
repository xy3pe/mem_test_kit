# Phase 62 任务管理的 Agent Memory MCP 服务

状态：implemented

## 执行契约

工作台保存接入方式 sdk 或 mcp，历史草稿默认 sdk。MCP 与画布共用 engine、命名实例、YAML 和环境绑定。接入方式写入 suite、方法身份与报告。协议版本、临时端口、凭据和进程状态分开记录，凭据只供本机运行时使用。移除此字段和 MCP 运行装配即可回滚，既有报告保持原始身份。

日评 launcher 在工作进程执行前按冻结 history 的作用域和已有存储分配启动独立原生 Streamable HTTP MCP 服务。写入和查询共用同一历史的存储。进程属于单次任务，回环监听，身份绑定该历史，任务结束回收。工作进程先 initialize 和 tools/list，再通过 tools/call 执行 memory_add、memory_list 和 memory_search。工具错误作为阶段失败，不能退回进程内 SDK。保留原样本冻结、构建清单、评分器与报告。服务只拿运行时配置和所需凭据，端口由系统分配。

## 实施与验收

control 模块管理服务生命期，sut 模块适配原生工具和执行证据，local-mini8 负责现有模型传输的接线。按实际 tools/list 核对上游工具目录。回归覆盖旧草稿、接入方式校验、错误传播和协议返回。用隔离 task 从正常控制台提交一题，核对服务握手、写入 ID、查询结果、评分和关闭证据。SDK 模式维持原运行路径。未决事项为零。

## 上游工具目录和单题验收

在 `f70df2a80e16` 上，原生 `initialize` 返回协议版本 `2025-11-25`，`tools/list` 返回 46 个工具。以下名称均带 `memory_` 前缀，表内省略该前缀。

| 功能 | 工具 |
| --- | --- |
| 写入、变更与摄取 | add、batch_add、add_async、batch_add_async、submit_ingest、check_write、update、batch_update、delete、evolve |
| 检索与检查 | search、list、get、inspect、trace |
| 后台作业 | job_status、job_cancel |
| 连续性与文件 | continuity_task、continuity_relation、continuity_recover、read_md_file、edit_md_file |
| 空间与成员 | create_space、get_space、list_spaces、update_space、archive_space、delete_space、export_space、space_usage、get_space_policy、set_space_policy、list_space_members、add_space_member、remove_space_member |
| 协作维度 | init_collective_dimension、add_collective_members、remove_collective_members、list_collective_members |
| 授权、管理与审计 | grant、revoke、admin_get、admin_set、admin_all、audit、verify_audit |

在 8744 画布启动的 TimlMemBench 中文单题完成 1/1。构建、查询分别握手到同一服务，真实执行 39 次 add、一次 list 和一次 search，任务结束后连接文件移除。按题目历史时间截点召回 0 条，答题得分为 0。独立的当前状态诊断从同题、同配置的另一隔离实例召回 10 条。由于实时 DeepSeek 端点断开连接，最终验收的 Answer 和 Judge 通过完整请求键命中了先前成功的两条模型响应。真实上游评分的失败任务保留，成功报告另有任务编号。
