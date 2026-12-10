# Manual Two-Phase Sample Checkpoint

状态：current（2026-10-26）

## 1. 用途与边界

本手册用于人工核验 persistent scheduler 的两阶段能力，以及部署后真实 sample 0 冒烟。它不恢复旧
`COMPLETE` marker、`SHARD_DONE`、`RECOVERY_ROUNDS` 或 `run_affinity.py` 流程。

必须区分两个事实：

- scheduler 已支持对任意离散 sample cohort 做幂等 enqueue、claim、drain、resume 和 finish。
- 当前 `./mem2-lme start` 仍一次性 enqueue `runtime_tools_nightly_lme500/samples_full.txt`。因此它
  没有“只 enqueue 第一阶段 pending cohort”的正式启动参数，不能把普通 full run 假装成两阶段 run。

本手册不通过直接修改 SQLite、伪造 task、伪造 `COMPLETE` marker 或复制旧结果来制造 checkpoint。
需要自动启动器直接支持两阶段时，应先新增显式启动参数并走新的 Phase 开发门禁。

## 2. Phase Manifest

每次人工 checkpoint 先创建不可变 phase manifest。它只是操作审计和输入校验，不是恢复真源；恢复
真源仍是 `run_store.sqlite3` 中的 `run_schedules`、`scheduler_jobs` 和 `tasks`。

```text
phase-plan.json
  schema_version=1
  source_run_id
  source_result
  pending         第一阶段待执行 sample id
  deferred        第二阶段待执行 sample id
  completed       仅用于对照的已完成 sample id
  pending_sha256
  deferred_sha256
```

约束：

- `pending`、`deferred`、`completed` 三者两两不交。
- 三者的并集必须等于冻结的 500 个 sample id。
- 每个 sample 只能由当前 phase 的 enqueue 创建一次；重复 enqueue 依赖 scheduler job idempotency。
- manifest 写入 `result/runtime/manual-checkpoint/phase-plan.json`，记录生成命令、操作者和生成时间。
- 不把 phase manifest 当成完成标记；finalize 只读取 RunStore projection 和 canonical artifacts。

生成并校验 hash：

```bash
source ./config.env
STATE="$BASE/nightly/state.json"
read -r DEPLOY RESULT RUN_ID < <(
  "$PYTHON_BIN" - "$STATE" <<'PY'
import json
import sys
from pathlib import Path

state = json.loads(Path(sys.argv[1]).read_text())
print(state["deploy"], state["result"], state["run_id"], sep="\t")
PY
)
PLAN_DIR="$RESULT/runtime/manual-checkpoint"
mkdir -p "$PLAN_DIR"

"$PYTHON_BIN" - "$PLAN_DIR/phase-plan.json" "$RUN_ID" "$RESULT" \
  "$PLAN_DIR/pending.txt" "$PLAN_DIR/deferred.txt" \
  "$PLAN_DIR/completed.txt" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

output, run_id, result, *paths = sys.argv[1:]
pending, deferred, completed = [
    [int(line) for line in Path(path).read_text().splitlines() if line.strip()]
    for path in paths
]
cohorts = (pending, deferred, completed)
all_ids = [item for cohort in cohorts for item in cohort]
if any(len(cohort) != len(set(cohort)) for cohort in cohorts):
    raise SystemExit("cohorts must not contain duplicates")
if len(all_ids) != len(set(all_ids)) or len(all_ids) != 500:
    raise SystemExit("cohorts must be disjoint and cover exactly 500 samples")

def digest(values):
    raw = ",".join(str(item) for item in sorted(values)).encode()
    return hashlib.sha256(raw).hexdigest()

payload = {
    "schema_version": 1,
    "source_run_id": run_id,
    "source_result": result,
    "pending": sorted(pending),
    "deferred": sorted(deferred),
    "completed": sorted(completed),
    "pending_sha256": digest(pending),
    "deferred_sha256": digest(deferred),
}
Path(output).write_text(json.dumps(payload, indent=2) + "\n")
PY
```

## 3. Scheduler 两阶段契约

在已经由 sealed deployment 初始化了 RunStore、Gateway、Redis、ES 和 Milvus 的受控环境中，两阶段
操作顺序如下。以下命令不启动正式 finalizer；第一阶段不是完整 run。

```bash
export PYTHONPATH="$DEPLOY"
RUN_STORE="$RESULT/runtime/run_store.sqlite3"
ARTIFACT_ROOT="$RESULT/artifacts"
EVALCTL=("$PYTHON_BIN" -m evaluation.scripts.evalctl)
DATA="$DEPLOY/evaluation/benchmark/data/longmemeval_s_cleaned.json"
```

第一阶段只 enqueue `pending`：

```bash
"${EVALCTL[@]}" scheduler enqueue \
  --run-store "$RUN_STORE" --run-id "$RUN_ID" \
  --data "$DATA" --samples-file "$PLAN_DIR/pending.txt" \
  --scope-org "nightly-$RUN_ID"
```

观察并执行 pending cohort：

```bash
"${EVALCTL[@]}" scheduler resume \
  --run-store "$RUN_STORE" --run-id "$RUN_ID"
"${EVALCTL[@]}" scheduler status \
  --run-store "$RUN_STORE" --run-id "$RUN_ID"
```

第一阶段停止条件：

- `queued=0` 且 `running=0`；
- pending cohort 每个 sample 的最新 scheduler job 为 `succeeded`；
- 不存在最新 `failed`、`blocked` 或 `cancelled` job。

第一阶段完成后执行 `scheduler drain`，第二阶段重新 `resume` 并 enqueue `deferred`：

```bash
"${EVALCTL[@]}" scheduler drain \
  --run-store "$RUN_STORE" --run-id "$RUN_ID"
"${EVALCTL[@]}" scheduler resume \
  --run-store "$RUN_STORE" --run-id "$RUN_ID"
"${EVALCTL[@]}" scheduler enqueue \
  --run-store "$RUN_STORE" --run-id "$RUN_ID" \
  --data "$DATA" --samples-file "$PLAN_DIR/deferred.txt" \
  --scope-org "nightly-$RUN_ID"
```

第二阶段全部 sample 完成后才允许执行密封 finalize：

```bash
"$DEPLOY/runtime_tools_nightly_lme500/finalize.sh"
```

`completed` cohort 只用于人工对照，不自动 enqueue 到新 run，也不复制旧 run artifact。若确实要在
新 run 中重跑 completed cohort，将其移入 `deferred` 并按第二阶段处理；若要继续复用旧 run，使用
同一 run 的 RunStore resume，不创建新 run。

## 4. 当前自动启动器限制

`./mem2-lme start --skip-preflight true` 的行为是：

1. 初始化 RunStore；
2. 立即 enqueue 全量 `samples_full.txt`；
3. 启动 scheduler worker 和 finalizer。

它不会读取 `phase-plan.json`。因此：

- 不要用 `./mem2-lme start` 声称已实现 pending-first 两阶段；
- 一个已经由自动启动器 enqueue 全量的 run，不能在不删 task、不伪造状态的前提下改造成两阶段；
- 需要正式两阶段入口时，应新增显式 `--samples-file` 或 phase-plan 启动参数，并补 start/idempotency/
  finalize 门禁测试；本次 manual runbook 不提供该代码路径。

## 5. 部署后 Smoke

Smoke 使用独立 label，不与正式结果混写。推荐先停止 state 中旧 run，确认旧进程退出，再执行：

```bash
./mem2-lme stop
./mem2-lme status
./mem2-lme doctor
./mem2-lme start --workers 1 --label deploy-smoke --skip-preflight false
```

`--skip-preflight false` 会先真实执行 sample 0，并且只在 sample 0 通过 retrieval health、attempt
manifest、canonical sample publish 后写入：

```text
<RESULT>/PREFLIGHT_SAMPLE0_RETRIEVAL_E2E_PASSED
```

Smoke 验收项：

```bash
source ./config.env
STATE="$BASE/nightly/state.json"
read -r DEPLOY RESULT RUN_ID < <(
  "$PYTHON_BIN" - "$STATE" <<'PY'
import json
import sys
from pathlib import Path

state = json.loads(Path(sys.argv[1]).read_text())
print(state["deploy"], state["result"], state["run_id"], sep="\t")
PY
)
export PYTHONPATH="$DEPLOY"
RUN_STORE="$RESULT/runtime/run_store.sqlite3"

"$PYTHON_BIN" -m evaluation.scripts.evalctl scheduler status \
  --run-store "$RUN_STORE" --run-id "$RUN_ID"
"$PYTHON_BIN" -m evaluation.scripts.evalctl run status \
  --run-store "$RUN_STORE" --run-id "$RUN_ID" --sample-id 0
"$PYTHON_BIN" -m evaluation.scripts.evalctl doctor \
  --run-store "$RUN_STORE" --artifact-root "$RESULT/artifacts" --run-id "$RUN_ID"
"$PYTHON_BIN" -m evaluation.scripts.evalctl gateway status \
  --manifest "$RESULT/runtime/gateway-manifest.json" --provider all
```

必须确认：

- `PREFLIGHT_SAMPLE0_RETRIEVAL_E2E_PASSED` 存在；
- sample 0 最新 scheduler job 为 `succeeded`，RunStore task/Stage projection 一致；
- attempt 的 Answer/Judge 审计记录为 `reasoning_effort=low`，且 manifest 的模型为
  `DeepSeek-V4.1-Flash-1017`；
- LLM Gateway `max_upstream_concurrency=20`，key pool 与指定 current-run JSON 集合一致；
- LLM audit 至少出现一次 cache hit 或合法 cache miss/write，或不启用缓存时明确记录 `bypass`；
- embedding Gateway 健康，ES、Milvus、Redis 健康；
- 无 `EXPERIMENT_FAILED`，无 lease conflict，无解析重试异常增长。

Smoke 完成后按需要停止：

```bash
./mem2-lme stop
```

Smoke 结果不是 500 题正式分数，`status`/`metrics` 的中间比例不得用于对外报告。
