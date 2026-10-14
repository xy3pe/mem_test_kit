#!/usr/bin/env bash
set -euo pipefail

[[ $# -eq 1 ]] || { echo "usage: $0 EXP_DIR" >&2; exit 2; }
EXP=$(realpath "$1")
TOOLS=$(cd "$(dirname "$0")" && pwd)
# shellcheck disable=SC1091
source "$TOOLS/run.env"

[[ "${AUTO_PUBLISH_RESULTS:-0}" == 1 ]] || exit 0
for marker in EXPERIMENT_COMPLETE LONGMEMEVAL_MEM2_NIGHTLY_COMPLETE; do
  [[ -f "$EXP/$marker" ]] || { echo "publish blocked: missing $marker" >&2; exit 3; }
done
[[ ! -e "$EXP/EXPERIMENT_FAILED" ]] || { echo "publish blocked: failed run" >&2; exit 3; }
token_mode=$(stat -c %a "$GITCODE_TOKEN_FILE" 2>/dev/null || stat -f %Lp "$GITCODE_TOKEN_FILE" 2>/dev/null || true)
[[ -s "$GITCODE_TOKEN_FILE" && "$token_mode" == 600 ]] || {
  echo "publish blocked: GitCode token file missing or not mode 600" >&2
  exit 4
}

mkdir -p "$RESULTS_REPO_DIR" "$BASE/nightly" "$BASE/archive_staging"
exec 9>"$BASE/nightly/gitcode_publish.lock"
flock -w 60 9 || { echo "publish lock busy" >&2; exit 5; }

export GIT_ASKPASS="$TOOLS/gitcode_askpass.sh"
export GIT_TERMINAL_PROMPT=0
export GITCODE_USERNAME GITCODE_TOKEN_FILE

if [[ ! -d "$RESULTS_REPO_DIR/.git" ]]; then
  rmdir "$RESULTS_REPO_DIR"
  git clone --branch "$RESULTS_REPO_BRANCH" --single-branch \
    "$RESULTS_REPO_URL" "$RESULTS_REPO_DIR"
fi
[[ "$(git -C "$RESULTS_REPO_DIR" branch --show-current)" == "$RESULTS_REPO_BRANCH" ]] || {
  echo "publish blocked: result checkout is on the wrong branch" >&2
  exit 6
}
[[ -z "$(git -C "$RESULTS_REPO_DIR" status --porcelain)" ]] || {
  echo "publish blocked: result checkout is dirty" >&2
  exit 6
}

git -C "$RESULTS_REPO_DIR" fetch origin "$RESULTS_REPO_BRANCH"
git -C "$RESULTS_REPO_DIR" rebase "origin/$RESULTS_REPO_BRANCH"
git -C "$RESULTS_REPO_DIR" push origin "$RESULTS_REPO_BRANCH"

name=$(basename "$EXP")
relative="$RESULTS_REPO_SUBDIR/$name"
destination="$RESULTS_REPO_DIR/$relative"
staging="$BASE/archive_staging/${name}.$$"

if [[ -d "$destination" ]]; then
  [[ -s "$destination/SHA256SUMS" ]] || exit 7
  echo "already archived: $relative"
else
  "$PY" "$TOOLS/package_completed_run.py" "$EXP" "$staging"
  mkdir -p "$(dirname "$destination")"
  mv "$staging" "$destination"
  git -C "$RESULTS_REPO_DIR" add -- "$relative"
  git -C "$RESULTS_REPO_DIR" \
    -c user.name="${RESULTS_GIT_USER_NAME:-fsw0226}" \
    -c user.email="${RESULTS_GIT_USER_EMAIL:-fsw0226@users.noreply.gitcode.com}" \
    commit -m "results: archive $name"
fi

attempt=1
until git -C "$RESULTS_REPO_DIR" push origin "$RESULTS_REPO_BRANCH"; do
  (( attempt < ${RESULTS_PUSH_ATTEMPTS:-3} )) || exit 8
  attempt=$((attempt + 1))
  sleep 15
done

commit=$(git -C "$RESULTS_REPO_DIR" rev-parse HEAD)
"$PY" - "$EXP/runtime/gitcode_publish_status.json" "$commit" "$relative" <<'PY'
import datetime
import json
import sys
from pathlib import Path

Path(sys.argv[1]).write_text(
    json.dumps(
        {
            "status": "pushed",
            "commit": sys.argv[2],
            "path": sys.argv[3],
            "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        },
        ensure_ascii=False,
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY
echo "pushed commit=$commit path=$relative"
