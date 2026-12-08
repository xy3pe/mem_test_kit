#!/usr/bin/env bash
set -euo pipefail

example_dir=$(cd "$(dirname "$0")" && pwd)
kit_repo=$(cd "$example_dir/.." && pwd)
if [[ -f "$example_dir/local.env" ]]; then
  source "$example_dir/local.env"
else
  source "$example_dir/local.env.example"
fi
python="$MINI8_WORK/venv/bin/python"

checkout() {
  local repo=$1 dst=$2 revision=$3
  if [[ ! -d "$dst/.git" ]]; then
    git clone --no-checkout "$repo" "$dst"
    git -C "$dst" checkout --detach "$revision"
  fi
  [[ "$(git -C "$dst" rev-parse HEAD)" == "$revision" ]] || {
    echo "Unexpected checkout at $dst (expected $revision)" >&2
    exit 1
  }
}

case "${1:-}" in
  install)
    mkdir -p "$MINI8_WORK"
    if [[ -n "${MINI8_KIT_REV:-}" && "$MINI8_KIT" != "$kit_repo" ]]; then
      if [[ ! -d "$MINI8_KIT/.git" ]]; then
        git init -q "$MINI8_KIT"
        git -C "$MINI8_KIT" fetch -q "$kit_repo" "$MINI8_KIT_REV"
        git -C "$MINI8_KIT" checkout -q --detach FETCH_HEAD
      fi
      [[ "$(git -C "$MINI8_KIT" rev-parse HEAD)" == "$MINI8_KIT_REV" ]]
    fi
    checkout "${MINI8_SUT_REPO:-https://gitcode.com/openJiuwen/agent-memory.git}" \
      "$MINI8_SUT" "${MINI8_SUT_REV:-c64e5644d582cde3381e38c44f1268151c6d9146}"
    if [[ ! -x "$python" ]]; then
      uv venv --python "${MINI8_PYTHON:-3.12}" "$MINI8_WORK/venv"
    fi
    uv pip install --python "$python" "$MINI8_SUT" 'setuptools<81' 'pymilvus==2.4.13' \
      'marshmallow<4' 'redis>=5,<6' 'elasticsearch>=8,<9' 'httpx>=0.27,<1' \
      'fastapi>=0.115' 'uvicorn>=0.30' 'tiktoken>=0.7' 'openai>=1.50' \
      'pyyaml>=6' 'pyarrow==23.0.1' 'huggingface_hub>=1,<2'
    if [[ ! "$example_dir" -ef "$MINI8_WORK" ]]; then
      mkdir -p "$MINI8_WORK/competitors" "$MINI8_WORK/console-ui"
      for file in daily.sh schedule_daily.sh local.env.example sampling.yml daily_suite.yml \
                  suite_config.py failure_diagnosis.py latency_stats.py report_theme.py report_config.py daily_report.py daily_summary.py daily_diff.py daily_trend_html.py daily_prune.py daily_update.py backend_container.py daily_runner.py run.py launch.py backend-up.sh \
                  deepseek_worker.py response_transport.py daily_query.py daily_metrics.py finish_campaign.py; do
        cp -p "$example_dir/$file" "$MINI8_WORK/$file"
      done
      for file in index.html console.css console-format.js plugin-canvas.js plugin-canvas.css native-canvas.js profile-editor.js; do
        cp -p "$example_dir/console-ui/$file" "$MINI8_WORK/console-ui/$file"
      done
      for file in memory_run.py score.py report.py; do
        cp -p "$example_dir/competitors/$file" "$MINI8_WORK/competitors/$file"
      done
    fi
    ;;
  data)
    mkdir -p "$MINI8_DATA"
    hf="$MINI8_WORK/venv/bin/hf"
    "$hf" download xiaowu0162/longmemeval-cleaned longmemeval_s_cleaned.json \
      --repo-type dataset --local-dir "$MINI8_DATA"
    checkout https://github.com/mem-eval-suite/LoCoMo_refined.git "$MINI8_DATA/locomo" \
      887091190789e8d6760e70b9edd696539923dc4f
    "$hf" download bowen-upenn/PersonaMem-v2 benchmark/text/benchmark.csv \
      --repo-type dataset --local-dir "$MINI8_DATA/personamem"
    "$hf" download bowen-upenn/PersonaMem-v2 --repo-type dataset \
      --include 'data/chat_history_32k/*' --local-dir "$MINI8_DATA/personamem"
    "$hf" download Mohammadta/BEAM data/100K-00000-of-00001.parquet \
      --repo-type dataset --local-dir "$MINI8_DATA/beam"
    ;;
  *) echo "Usage: bash local-mini8/setup.sh install|data" >&2; exit 2 ;;
esac
