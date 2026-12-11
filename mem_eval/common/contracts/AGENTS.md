# `mem_eval.common.contracts` — Pure Domain Data Contracts

纯数据契约、规范化序列化与方法/发布/存储身份模型，隶属层 1 共享基座。

## 行为铁律

- 仅依赖 Python 标准库与 `mem_eval.common.{errors,hashing}`。
- 严禁导入 `sqlite3`、`httpx`、`openai`、`pymilvus`、`elasticsearch`、`redis`、`http.server` 或任何上层模块（`benchmark`、`metrics`、`storage`、`sut`、`model_access`、`engine`、`mem_eval_gateway`、`mem_eval_workbench`）。
- 契约对象均为只读 `frozen=True` dataclass 或 Enum，校验失败统一抛出 `ContractError`（或其子类）。
