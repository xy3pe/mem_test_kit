"""Console-triggered daily routine execution, live monitoring, and graceful stop.

Shares `<reports_root>/.daily-suite.lock` with scheduled cron runs so manual console
triggers and nightly cron never collide, and reports live progress even for cron/CLI runs.
"""

from __future__ import annotations

import fcntl
from functools import lru_cache
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread
from typing import Any, Callable, Mapping
from uuid import uuid4
from zoneinfo import ZoneInfo

import yaml

from . import console_environment as environments
from . import console_ops
from . import console_profiles as profiles
from . import daily_console
from . import sut_source
from .console_sampling import sample_count, sampling_contract
from .daily_console import (
    COMPETITOR_FIELDS,
    DEFAULT as CONSOLE_DEFAULT,
    Conflict,
    now as utc_now_iso,
    sut_revision,
)


SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?$")
_CLOCK_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_RUN_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,40}$")
_STATE_FILENAME = ".active-daily-run.json"
_RECENT_SOURCES_FILENAME = ".daily-recent-sources.json"
_LAUNCH_LOCK_FILENAME = ".console-daily-launch.lock"
_CONSOLE_ACTIVE_LOCK_FILENAME = ".console-daily-active.lock"
_SUITE_LOCK_FILENAME = ".daily-suite.lock"
_SCHEDULE_FILENAME = ".daily-schedule.json"
_SCHEDULE_LOCK_FILENAME = ".daily-schedule.lock"
_REPORT_SUMMARY_CACHE_FILENAME = ".console-report-summary-cache.json"
_REPORT_SUMMARY_CACHE_SCHEMA = 1
_REPORT_SUMMARY_CACHE_MAX_ENTRIES = 2048
_REPORT_SUMMARY_CACHE_LOCK = Lock()
_REPORT_SUMMARY_DISK_CACHE: dict[str, dict[str, Any]] = {}

SAMPLING_PRESETS: dict[str, dict[str, str]] = {
    "daily_422": {
        "id": "daily_422",
        "label": "422 题正式日评",
        "description": "多数据集日评标准题池（422 题，与定时日评同池）",
        "rel_path": "template/evaluation/configs/multi_dataset_sampling.daily-422.yml",
        "console_sample": "extended",
    },
    "smoke_8": {
        "id": "smoke_8",
        "label": "8 题快速冒烟",
        "description": "4 数据集 × 2 题最小冒烟集（几分钟出结果）",
        "rel_path": "local-mini8/sampling.yml",
        "console_sample": "mini",
    },
}

_BASH_TRAMPOLINE = """set -euo pipefail
umask 022
source "$_CONSOLE_LOCAL_ENV"
export MINI8_KIT="$_CONSOLE_MINI8_KIT"
export MINI8_REPORTS_ROOT="$_CONSOLE_MINI8_REPORTS_ROOT"
export DAILY_BENCH_ROOT="$_CONSOLE_DAILY_BENCH_ROOT"
_upd_flags=()
if [[ "${_CONSOLE_UPDATE_KIT:-true}" != "true" ]]; then
  _upd_flags+=(--skip-kit)
fi
if [[ "${_CONSOLE_UPDATE_SUT:-false}" != "true" ]]; then
  _upd_flags+=(--skip-sut)
fi
if [[ "${_CONSOLE_UPDATE_COMPETITORS:-false}" != "true" ]]; then
  _upd_flags+=(--skip-competitors)
fi
if [[ "${_CONSOLE_UPDATE_KIT:-true}" == "true" || "${_CONSOLE_UPDATE_SUT:-false}" == "true" || "${_CONSOLE_UPDATE_COMPETITORS:-false}" == "true" ]]; then
  echo "=== [$(date '+%F %T %Z')] Updating repositories (kit=${_CONSOLE_UPDATE_KIT:-true}, sut=${_CONSOLE_UPDATE_SUT:-false}, competitors=${_CONSOLE_UPDATE_COMPETITORS:-false}) ==="
  "$_CONSOLE_PYTHON" -B "$MINI8_KIT/local-mini8/daily_runner.py" update "${_upd_flags[@]}" --allow-stale-non-sut
fi
export MINI8_SUT="$_CONSOLE_MINI8_SUT"
if [[ -n "${_CONSOLE_MINI8_SUT_REV:-}" ]]; then
  export MINI8_SUT_REV="$_CONSOLE_MINI8_SUT_REV"
else
  unset MINI8_SUT_REV || true
fi
export MINI8_SUT_REPO="$_CONSOLE_MINI8_SUT_REPO"
export MINI8_SUT_REF="$_CONSOLE_MINI8_SUT_REF"
export MINI8_SUT_BRANCH_LABEL="$_CONSOLE_MINI8_SUT_BRANCH_LABEL"
export MINI8_SUT_MR="$_CONSOLE_MINI8_SUT_MR"
export MINI8_SUT_NON_PRIMARY="$_CONSOLE_MINI8_SUT_NON_PRIMARY"
export MINI8_SUITE_CONFIG="$_CONSOLE_MINI8_SUITE_CONFIG"
export MINI8_SAMPLING_CONFIG="$_CONSOLE_MINI8_SAMPLING_CONFIG"
export MINI8_WORK="$_CONSOLE_MINI8_WORK"
export MINI8_DATA="$_CONSOLE_MINI8_DATA"
export MINI8_CACHE_DIR="$_CONSOLE_MINI8_CACHE_DIR"
export DAILY_DEADLINE_AT="$_CONSOLE_DAILY_DEADLINE_AT"
export DAILY_AUTO_UPDATE="false"
export PYTHONUNBUFFERED="1"
for _ov_k in API_KEY MINI8_PROVIDER_KEY QA_API_KEY JUDGE_API_KEY EMBED_API_KEY MINI8_RERANK_KEY DAILY_NOTIFY_WEBHOOK_URL DAILY_GATE_MAX_SCORE_DROP_PCT DAILY_GATE_MAX_RETRIEVAL_P95_INCREASE_PCT DAILY_NOTIFY_ON_JUDGE_CHANGE MINI8_BACKEND_MODE MINI8_BACKEND_IMAGE; do
  _ov_var="_CONSOLE_OVERRIDE_${_ov_k}"
  if [[ -n "${!_ov_var:-}" ]]; then
    export "${_ov_k}=${!_ov_var}"
  fi
done
exec "$@"
"""


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
        tmp_name = handle.name
    os.replace(tmp_name, path)


def _stat_sig_safe(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return 0, 0


@lru_cache(maxsize=2048)
def _read_json_cached(path_str: str, mtime_ns: int, size: int) -> Any:
    del mtime_ns, size
    try:
        return json.loads(Path(path_str).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_json_safe(path: Path) -> Any:
    sig = _stat_sig_safe(path)
    if sig == (0, 0):
        return None
    if sig[1] <= 256 * 1024:
        return _read_json_cached(str(path), sig[0], sig[1])
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _is_file_locked(lock_path: Path) -> bool:
    if not lock_path.is_file():
        return False
    try:
        with lock_path.open("r+b") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)
                return False
    except OSError:
        return False


def _pid_alive(pid: Any) -> bool:
    if type(pid) is not int or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _resolve_next_clock_epoch(deadline_at: str, *, now_epoch: float | None = None) -> float | None:
    match = _CLOCK_HHMM_RE.fullmatch((deadline_at or "").strip())
    if not match:
        return None
    base = time.time() if now_epoch is None else float(now_epoch)
    now_dt = datetime.fromtimestamp(base, tz=SHANGHAI_TZ)
    target = now_dt.replace(hour=int(match.group(1)), minute=int(match.group(2)), second=0, microsecond=0)
    if target <= now_dt:
        target = target + timedelta(days=1)
    return target.timestamp()


def _locate_local_env(kit: Path, bench: Path) -> Path | None:
    return profiles.locate_local_env(kit, bench)


def _default_deadline_from_env(kit: Path, bench: Path) -> str:
    env_val = os.getenv("DAILY_DEADLINE_AT", "").strip()
    if env_val and _CLOCK_HHMM_RE.fullmatch(env_val):
        return env_val
    local_env = _locate_local_env(kit, bench)
    if local_env is not None:
        try:
            text = local_env.read_text(encoding="utf-8", errors="ignore")
            match = re.search(r'DAILY_DEADLINE_AT="\$\{DAILY_DEADLINE_AT:-([0-2]\d:[0-5]\d)\}"', text)
            if not match:
                match = re.search(r'DAILY_DEADLINE_AT="?([0-2]\d:[0-5]\d)"?', text)
            if match and _CLOCK_HHMM_RE.fullmatch(match.group(1)):
                return match.group(1)
        except OSError:
            pass
    return "08:00"


def _load_recent_sources(reports_root: Path) -> list[dict[str, str]]:
    doc = _read_json_safe(reports_root / _RECENT_SOURCES_FILENAME)
    if not isinstance(doc, list):
        return []
    out: list[dict[str, str]] = []
    for item in doc[:8]:
        if isinstance(item, dict) and (item.get("repo_url") or item.get("ref")):
            out.append(
                {
                    "repo_url": str(item.get("repo_url") or ""),
                    "repo_label": str(item.get("repo_label") or sut_source.short_repo_label(str(item.get("repo_url") or ""))),
                    "ref": str(item.get("ref") or ""),
                    "used_at": str(item.get("used_at") or ""),
                }
            )
    return out


def _record_recent_source(reports_root: Path, repo_url: str, ref: str) -> None:
    if not repo_url and not ref:
        return
    if sut_source.is_official_default_source(repo_url, ref):
        return
    existing = _load_recent_sources(reports_root)
    entry = {
        "repo_url": repo_url,
        "repo_label": sut_source.short_repo_label(repo_url),
        "ref": ref,
        "used_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
    }
    deduped = [entry] + [
        item for item in existing if not (item["repo_url"] == repo_url and item["ref"] == ref)
    ]
    try:
        _write_json_atomic(reports_root / _RECENT_SOURCES_FILENAME, deduped[:8])
    except OSError:
        pass


def daily_suite_targets(kit: Path) -> list[dict[str, Any]]:
    """Return available targets defined in `local-mini8/daily_suite.yml`."""
    suite_path = kit / "local-mini8" / "daily_suite.yml"
    if not suite_path.is_file():
        return []
    raw = yaml.safe_load(suite_path.read_text(encoding="utf-8")) or {}
    defaults = raw.get("defaults") if isinstance(raw.get("defaults"), dict) else {}
    default_cutoffs = list(defaults.get("cutoffs") or [50])
    default_primary = int(defaults.get("primary_cutoff") or default_cutoffs[0])
    out: list[dict[str, Any]] = []
    for item in raw.get("targets") or ():
        if not isinstance(item, dict) or not item.get("id"):
            continue
        out.append(
            {
                "id": str(item["id"]),
                "enabled": bool(item.get("enabled", True)),
                "subject_id": str(item.get("subject_id") or ""),
                "subject_name": str(item.get("subject_name") or item["id"]),
                "subject_type": str(item.get("subject_type") or "agent_memory"),
                "config_group": str(item.get("config_group") or ""),
                "description": str(item.get("description") or ""),
                "cutoffs": list(item.get("cutoffs") or default_cutoffs),
                "primary_cutoff": int(item.get("primary_cutoff") or default_primary),
            }
        )
    return out


def _describe_console_routine_target(cfg: Mapping[str, Any], planned: int) -> str:
    subject_id = str(cfg.get("subject_id") or "agent_memory")
    cutoff = cfg.get("cutoff", 50)
    model = str(cfg.get("model") or "")
    parts = [f"{planned} 题", f"Top {cutoff}"]
    if subject_id == "agent_memory":
        parts.append(f"infer={'true' if cfg.get('infer') else 'false'}")
        parts.append(str(cfg.get("classifier") or "llm"))
        if cfg.get("sdk_profile"):
            parts.append("SDK画布")
    elif subject_id == "resurface":
        sp = cfg.get("system_params") or {}
        parts.append(f"batch={sp.get('batch_size', 32)}")
    elif subject_id == "mnemotree":
        sp = cfg.get("system_params") or {}
        parts.append(f"chunk={sp.get('chunk_size', 1200)}/{sp.get('chunk_overlap', 200)}")
    if model:
        parts.append(model)
    return " · ".join(parts)


def routine_suite_targets(
    task_root: Path | None,
    kit: Path,
    *,
    bench: Path | None = None,
) -> list[dict[str, Any]]:
    """Return enabled daily targets built from SystemProfiles (primary) and legacy routine drafts."""
    if task_root is None:
        return []
    root = Path(task_root)
    subjects = daily_console.subject_catalog()
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    # 1. Primary source: SystemProfiles marked daily_routine=True (if system-profiles dir exists)
    sp_dir = root / "system-profiles"
    if sp_dir.is_dir():
        sys_routines = profiles.list_system_profiles(root, kit=kit, routine_only=True)
        mod_list = profiles.list_model_profiles(root, kit=kit, bench=bench)
        default_mp = next((m for m in mod_list if m.get("is_default")), mod_list[0] if mod_list else None)
        models_by_id = {m["id"]: m for m in mod_list}
        for sp in sys_routines:
            pref_mp_id = str(sp.get("preferred_model_profile_id") or "").strip()
            model = models_by_id.get(pref_mp_id) or default_mp
            subject_id = str(sp.get("subject_id") or "agent_memory")
            subject_label = str((subjects.get(subject_id) or {}).get("label") or subject_id)
            config_group = str(sp.get("routine_config_group") or sp["id"])
            tid = str(sp.get("routine_target_id") or f"{subject_id}__{config_group}")
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
            cutoff = int(sp.get("cutoff") or 50)
            cfg = (
                profiles.compile_profile_to_console_config(
                    sp,
                    model,
                    sample="extended",
                    runtime={
                        "cache_scope": "shared",
                        "backend_mode": "ephemeral-docker",
                        "workers": daily_console.default_workers(),
                    },
                    task_root=root,
                )
                if model is not None
                else None
            )
            planned = sample_count("extended")
            meta = profiles.profile_metadata_for_target(sp, model) if model is not None else None
            out.append(
                {
                    "id": tid,
                    "profile_id": str(sp["id"]),
                    "enabled": True,
                    "subject_id": subject_id,
                    "subject_name": subject_label,
                    "subject_type": "agent_memory" if subject_id == "agent_memory" else "competitor",
                    "config_group": config_group,
                    "output_dir": f"{subject_id}__{config_group}",
                    "name": str(sp.get("name") or f"{subject_label} · {config_group}"),
                    "description": _describe_console_routine_target(cfg, planned) if cfg else str(sp.get("description") or ""),
                    "cutoffs": list(sp.get("cutoffs") or [cutoff]),
                    "primary_cutoff": cutoff,
                    "sample": "extended",
                    "planned": planned,
                    "config": cfg,
                    "model_profile": model,
                    "profile_metadata": meta,
                    "from_console_config": True,
                    "from_system_profile": True,
                }
            )

    # 2. Merge any non-shadowed legacy daily_routine task drafts
    routines = daily_console.list_routine_configs(root)
    for task in routines:
        cfg = task.get("config") if isinstance(task.get("config"), dict) else {}
        subject_id = str(cfg.get("subject_id") or "agent_memory")
        subject_label = str((subjects.get(subject_id) or {}).get("label") or subject_id)
        config_group = str(task.get("routine_config_group") or f"routine_{task['id'][:8]}")
        tid = str(task.get("routine_target_id") or f"{subject_id}__{config_group}")
        if tid in seen_ids:
            continue
        seen_ids.add(tid)
        cutoff = int(cfg.get("cutoff") or 50)
        planned = int(task.get("planned") or 0)
        out.append(
            {
                "id": tid,
                "task_id": str(task["id"]),
                "enabled": True,
                "subject_id": subject_id,
                "subject_name": subject_label,
                "subject_type": "agent_memory" if subject_id == "agent_memory" else "competitor",
                "config_group": config_group,
                "output_dir": f"{subject_id}__{config_group}",
                "name": str(cfg.get("name") or f"{subject_label} · {config_group}"),
                "description": _describe_console_routine_target(cfg, planned),
                "cutoffs": [cutoff],
                "primary_cutoff": cutoff,
                "sample": cfg.get("sample"),
                "planned": planned,
                "config": cfg,
                "from_console_config": True,
            }
        )
    return out


_TARGETS_CACHE_LOCK = Lock()
_TARGETS_CACHE: dict[tuple[str, str, str], tuple[tuple[tuple[str, int, int], ...], list[dict[str, Any]]]] = {}


def _targets_cache_signature(kit: Path, task_root: Path | None) -> tuple[tuple[str, int, int], ...]:
    watched: list[Path] = [kit / "local-mini8" / "daily_suite.yml"]
    if task_root is not None and task_root.is_dir():
        watched.append(task_root)
        for sub in ("configs", "system-profiles", "model-profiles"):
            d = task_root / sub
            if d.is_dir():
                watched.append(d)
                try:
                    for child in sorted(d.iterdir()):
                        if child.is_file():
                            watched.append(child)
                except OSError:
                    pass
        try:
            for child in sorted(task_root.iterdir()):
                if child.is_dir():
                    tj = child / "task.json"
                    if tj.is_file():
                        watched.append(tj)
        except OSError:
            pass
    sig: list[tuple[str, int, int]] = []
    for p in watched:
        try:
            st = p.stat()
            sig.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((str(p), 0, 0))
    return tuple(sig)


def available_daily_targets(
    kit: Path,
    task_root: Path | None = None,
    *,
    bench: Path | None = None,
) -> list[dict[str, Any]]:
    """Prefer console-managed routine configs when present; otherwise fall back to daily_suite.yml."""
    import copy

    key = (
        str(Path(kit).resolve()),
        str(Path(task_root).resolve()) if task_root is not None else "",
        str(Path(bench).resolve()) if bench is not None else "",
    )
    sig = _targets_cache_signature(Path(kit), Path(task_root) if task_root is not None else None)
    with _TARGETS_CACHE_LOCK:
        cached = _TARGETS_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return copy.deepcopy(cached[1])
    routine_targets = routine_suite_targets(task_root, kit, bench=bench)
    result = routine_targets if routine_targets else daily_suite_targets(kit)
    with _TARGETS_CACHE_LOCK:
        if len(_TARGETS_CACHE) > 32:
            _TARGETS_CACHE.clear()
        _TARGETS_CACHE[key] = (sig, copy.deepcopy(result))
    return result


def _public_target_item(item: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if k not in {"config", "model_profile", "profile_metadata"}}


def get_trigger_defaults(
    reports_root: Path,
    bench: Path,
    kit: Path,
    *,
    task_root: Path | None = None,
    sut_revision_sha: str = "",
    preloaded_targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return options for the `#/daily` trigger panel (targets, defaults, presets, recent forks)."""
    reports_root = Path(reports_root).resolve()
    bench = Path(bench).resolve()
    kit = Path(kit).resolve()
    raw_targets = (
        preloaded_targets
        if preloaded_targets is not None
        else available_daily_targets(kit, task_root=task_root, bench=bench)
    )
    return {
        "available_targets": [_public_target_item(item) for item in raw_targets],
        "routine_managed": bool(raw_targets and raw_targets[0].get("from_console_config")),
        "default_repo_url": sut_source.OFFICIAL_SUT_REPO,
        "default_ref": sut_source.OFFICIAL_SUT_BRANCH,
        "default_sut_revision": str(sut_revision_sha or "")[:12],
        "default_deadline_at": _default_deadline_from_env(kit, bench),
        "sampling_presets": [
            {"id": v["id"], "label": v["label"], "description": v["description"]}
            for v in SAMPLING_PRESETS.values()
        ],
        "recent_sources": _load_recent_sources(reports_root),
    }


def resolve_ref_preview(
    bench: Path,
    payload: Mapping[str, Any],
    *,
    allow_local: bool = False,
) -> dict[str, Any]:
    """Fast 1-2s ref resolution via `git ls-remote` for UI verification before launching."""
    if not isinstance(payload, Mapping):
        raise ValueError("请求体必须是对象")
    repo_url = str(payload.get("repo_url") or payload.get("sut_repo") or "").strip()
    ref = str(payload.get("ref") or payload.get("sut_ref") or payload.get("sut_branch") or "").strip()
    return sut_source.resolve_sut_source(
        bench,
        repo_url,
        ref,
        allow_local=allow_local,
        materialize=False,
        fast_ls_remote=True,
    )


def _competitor_planned_count(run_dir: Path) -> int:
    candidates = [run_dir / "mini8-selection-manifest.json"]
    spec_path = run_dir / "run-spec.json"
    spec_sig = _stat_sig_safe(spec_path)
    if spec_sig != (0, 0):
        spec_doc = _read_json_cached(str(spec_path), spec_sig[0], spec_sig[1])
        frozen_dir = spec_doc.get("frozen_dir") if isinstance(spec_doc, dict) else None
        if isinstance(frozen_dir, str) and frozen_dir.strip():
            candidates.append(Path(frozen_dir) / "mini8-selection-manifest.json")
    if run_dir.parent.is_dir():
        candidates.extend(sorted(run_dir.parent.glob("_frozen_selection_*/mini8-selection-manifest.json")))
    for manifest_path in candidates:
        manifest = _read_json_safe(manifest_path)
        if isinstance(manifest, dict) and isinstance(manifest.get("sources"), dict):
            total = sum(
                int(v.get("query_count") or 0)
                for v in manifest["sources"].values()
                if isinstance(v, dict)
            )
            if total > 0:
                return total
    identity = _read_json_safe(run_dir / "identity.json")
    if isinstance(identity, dict) and isinstance(identity.get("planned_questions"), int):
        return max(0, int(identity["planned_questions"]))
    return 0


@lru_cache(maxsize=512)
def _read_sqlite_job_progress_cached(
    db_str: str,
    db_sig: tuple[int, int],
    wal_sig: tuple[int, int],
) -> tuple[tuple[str, int, int, int, int, int], ...] | None:
    del db_sig, wal_sig
    uri = f"file:{db_str}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        try:
            rows = conn.execute(
                "SELECT kind, status, COUNT(*) FROM evaluation_jobs GROUP BY kind, status"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    progress: dict[str, dict[str, int]] = {}
    for kind, status, count in rows:
        bucket = progress.setdefault(
            str(kind),
            {"total": 0, "succeeded": 0, "running": 0, "queued": 0, "failed": 0},
        )
        n = int(count or 0)
        bucket["total"] += n
        st = str(status or "")
        if st in bucket:
            bucket[st] += n
        elif st in {"blocked", "error"}:
            bucket["failed"] += n
    return tuple(
        (k, b["total"], b["succeeded"], b["running"], b["queued"], b["failed"])
        for k, b in progress.items()
    )


def _scan_competitor_scores(scores_dir: Path) -> tuple[int, int]:
    succeeded = failed = 0
    try:
        top_entries = list(os.scandir(scores_dir))
    except OSError:
        return 0, 0
    for d1 in top_entries:
        if not d1.is_dir(follow_symlinks=False):
            continue
        try:
            sub_entries = list(os.scandir(d1.path))
        except OSError:
            continue
        for d2 in sub_entries:
            if not d2.is_dir(follow_symlinks=False):
                continue
            res_path = Path(d2.path) / "result.json"
            sig = _stat_sig_safe(res_path)
            if sig == (0, 0):
                continue
            doc = _read_json_cached(str(res_path), sig[0], sig[1])
            if not isinstance(doc, dict):
                failed += 1
                continue
            st = str(doc.get("status") or "").strip().lower()
            if st in {"succeeded", "ok", "passed"} or (not st and doc.get("score") is not None):
                succeeded += 1
            else:
                failed += 1
    return succeeded, failed


@lru_cache(maxsize=512)
def _read_competitor_progress_cached(
    run_dir_str: str,
    scores_sig: tuple[int, int],
    scores_count: int,
    status_sig: tuple[int, int],
    identity_sig: tuple[int, int],
    manifest_sig: tuple[int, int],
) -> tuple[int, int, int]:
    del scores_sig, scores_count, status_sig, identity_sig, manifest_sig
    run_dir = Path(run_dir_str)
    scores_dir = run_dir / "scores"
    succeeded, failed = _scan_competitor_scores(scores_dir) if scores_dir.is_dir() else (0, 0)
    planned = _competitor_planned_count(run_dir)
    return planned, succeeded, failed


def _read_job_progress(run_dir: Path, *, allow_dir_cache: bool = False) -> dict[str, dict[str, int]]:
    db_path = run_dir / "runtime" / "run_store.sqlite3"
    progress: dict[str, dict[str, int]] = {}
    db_sig = _stat_sig_safe(db_path)
    if db_sig != (0, 0):
        wal_sig = _stat_sig_safe(db_path.with_name(db_path.name + "-wal"))
        cached_rows = _read_sqlite_job_progress_cached(str(db_path), db_sig, wal_sig)
        if cached_rows is not None:
            for k, total, succeeded, running, queued, failed in cached_rows:
                progress[k] = {
                    "total": total,
                    "succeeded": succeeded,
                    "running": running,
                    "queued": queued,
                    "failed": failed,
                }
            return progress

    # Competitor fallback: inspect `scores/*/*/result.json` status and resolve planned count from sibling frozen dir.
    scores_dir = run_dir / "scores"
    retrieval_dir = run_dir / "retrieval"
    scores_sig = _stat_sig_safe(scores_dir)
    identity_sig = _stat_sig_safe(run_dir / "identity.json")
    if scores_sig != (0, 0) or retrieval_dir.is_dir() or identity_sig != (0, 0):
        if allow_dir_cache:
            try:
                scores_count = len(os.listdir(scores_dir)) if scores_sig != (0, 0) else 0
            except OSError:
                scores_count = 0
            planned, succeeded, failed = _read_competitor_progress_cached(
                str(run_dir),
                scores_sig,
                scores_count,
                _stat_sig_safe(run_dir / "run-status.json"),
                identity_sig,
                _stat_sig_safe(run_dir / "mini8-selection-manifest.json"),
            )
        else:
            succeeded, failed = _scan_competitor_scores(scores_dir) if scores_sig != (0, 0) else (0, 0)
            planned = _competitor_planned_count(run_dir)
        done = succeeded + failed
        progress["query_eval"] = {
            "total": max(planned, done),
            "succeeded": succeeded,
            "running": 0,
            "queued": max(0, planned - done),
            "failed": failed,
        }
    return progress


def _iter_cache_event_files(run_dir: Path) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path) -> None:
        if path.is_file() and path not in seen:
            seen.add(path)
            files.append(path)

    _add(run_dir / "cache-events.jsonl")
    for pattern in (
        "canonical-worker/*/*/cache-events.jsonl",
        "qa-recovery/*/cache-events.jsonl",
        "artifacts/canonical/*/*/cache-events.jsonl",
        "artifacts/canonical/*/*/*/cache-events.jsonl",
        "scores/*/*/cache-events.jsonl",
    ):
        for candidate in run_dir.glob(pattern):
            _add(candidate)
    return files


_CACHE_EVENT_LOCK = Lock()
_CACHE_EVENT_FILE_STATE: dict[str, dict[str, Any]] = {}
_CACHE_EVENT_FILE_CAP = 4 * 1024 * 1024
# A 4-target daily batch generates ~1,900 cache-events.jsonl files (530*2 + 423 + 422);
# keep enough capacity for ~30 targets so polling never thrashes into full re-parses.
_CACHE_EVENT_STATE_MAX = 16384


def _accumulate_cache_event_lines(
    raw_bytes: bytes,
    llm_hits: int,
    llm_total: int,
    embed_hits: int,
    embed_total: int,
    stages: dict[str, list[int]],
) -> tuple[int, int, int, int]:
    for raw_line in raw_bytes.splitlines():
        if not raw_line:
            continue
        try:
            ev = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        stage = str(ev.get("stage") or "").strip()
        kind = str(ev.get("kind") or ("embedding" if stage == "embedding" else "llm")).strip()
        cstatus = str(ev.get("cache_status") or "").strip().lower()
        if cstatus == "bypass":
            continue
        lookups = ev.get("lookups")
        hits_val = ev.get("hits")
        misses_val = ev.get("misses")
        if kind == "embedding" or stage == "embedding":
            if isinstance(hits_val, int) and isinstance(misses_val, int) and (hits_val + misses_val) > 0:
                embed_hits += max(0, hits_val)
                embed_total += hits_val + misses_val
            elif isinstance(lookups, int) and lookups > 0:
                h = int(hits_val or 0) if isinstance(hits_val, int) else (lookups if cstatus == "hit" else 0)
                embed_hits += max(0, min(lookups, h))
                embed_total += lookups
            else:
                count = int(ev.get("item_count") or ev.get("input_items") or ev.get("count") or 1)
                hit_flag = bool(ev.get("hit")) if "hit" in ev else (cstatus == "hit")
                h = int(ev.get("hit_count")) if ev.get("hit_count") is not None else (count if hit_flag else 0)
                embed_total += max(1, count)
                embed_hits += max(0, min(max(1, count), h))
        else:
            if isinstance(hits_val, int) and isinstance(misses_val, int) and (hits_val + misses_val) > 0:
                h = max(0, hits_val)
                t = hits_val + misses_val
            elif isinstance(lookups, int) and lookups > 0:
                h = max(0, min(lookups, int(hits_val or 0))) if isinstance(hits_val, int) else (lookups if cstatus == "hit" else 0)
                t = lookups
            elif "hit" in ev:
                h = 1 if bool(ev.get("hit")) else 0
                t = 1
            elif cstatus in {"hit", "miss"}:
                h = 1 if cstatus == "hit" else 0
                t = 1
            else:
                continue
            llm_hits += h
            llm_total += t
            st_label = stage or "other"
            pair = stages.setdefault(st_label, [0, 0])
            pair[0] += h
            pair[1] += t
    return llm_hits, llm_total, embed_hits, embed_total


def _read_cache_event_file_incremental(
    events_path: Path,
) -> tuple[int, int, int, int, tuple[tuple[str, int, int], ...]]:
    path_str = str(events_path)
    try:
        st = events_path.stat()
    except OSError:
        return 0, 0, 0, 0, ()
    inode, mtime_ns, size = st.st_ino, st.st_mtime_ns, st.st_size
    with _CACHE_EVENT_LOCK:
        prev = _CACHE_EVENT_FILE_STATE.get(path_str)
        if prev is not None and prev["inode"] == inode and prev["size"] == size and prev["mtime_ns"] == mtime_ns:
            return prev["result"]
        incremental = prev is not None and prev["inode"] == inode and size >= prev["offset"]
        if incremental:
            offset = prev["offset"]
            llm_hits = prev["llm_hits"]
            llm_total = prev["llm_total"]
            embed_hits = prev["embed_hits"]
            embed_total = prev["embed_total"]
            stages = {k: list(v) for k, v in prev["stages"].items()}
        else:
            offset = 0
            llm_hits = llm_total = embed_hits = embed_total = 0
            stages = {}
    try:
        with events_path.open("rb") as handle:
            if not incremental and size > _CACHE_EVENT_FILE_CAP:
                handle.seek(size - _CACHE_EVENT_FILE_CAP)
                handle.readline()
                offset = handle.tell()
            elif incremental and offset > 0:
                handle.seek(offset)
            chunk = handle.read(_CACHE_EVENT_FILE_CAP)
    except OSError:
        return 0, 0, 0, 0, ()
    last_nl = chunk.rfind(b"\n")
    if last_nl >= 0:
        complete = chunk[: last_nl + 1]
        new_offset = offset + last_nl + 1
    elif size == offset + len(chunk):
        # Single-line or final line without trailing newline
        complete = chunk
        new_offset = offset + len(chunk)
    else:
        complete = b""
        new_offset = offset
    if complete:
        llm_hits, llm_total, embed_hits, embed_total = _accumulate_cache_event_lines(
            complete, llm_hits, llm_total, embed_hits, embed_total, stages
        )
    result = (
        llm_hits,
        llm_total,
        embed_hits,
        embed_total,
        tuple((k, v[0], v[1]) for k, v in stages.items()),
    )
    with _CACHE_EVENT_LOCK:
        cur = _CACHE_EVENT_FILE_STATE.get(path_str)
        if cur is None or cur["inode"] != inode or new_offset >= cur["offset"]:
            if len(_CACHE_EVENT_FILE_STATE) >= _CACHE_EVENT_STATE_MAX and path_str not in _CACHE_EVENT_FILE_STATE:
                _CACHE_EVENT_FILE_STATE.pop(next(iter(_CACHE_EVENT_FILE_STATE)))
            _CACHE_EVENT_FILE_STATE[path_str] = {
                "inode": inode,
                "mtime_ns": mtime_ns,
                "size": size,
                "offset": new_offset,
                "llm_hits": llm_hits,
                "llm_total": llm_total,
                "embed_hits": embed_hits,
                "embed_total": embed_total,
                "stages": stages,
                "result": result,
            }
    return result


def _read_cache_summary(run_dir: Path) -> dict[str, Any]:
    event_files = _iter_cache_event_files(run_dir)
    if not event_files:
        return {}
    llm_hits = llm_total = 0
    embed_hits = embed_total = 0
    stages: dict[str, list[int]] = {}
    for events_path in event_files:
        flh, flt, feh, fet, fstages = _read_cache_event_file_incremental(events_path)
        llm_hits += flh
        llm_total += flt
        embed_hits += feh
        embed_total += fet
        for st_label, h, t in fstages:
            pair = stages.setdefault(st_label, [0, 0])
            pair[0] += h
            pair[1] += t
    summary: dict[str, Any] = {}
    if llm_total:
        summary["llm"] = {
            "hits": llm_hits,
            "total": llm_total,
            "hit_rate_percent": round(100.0 * llm_hits / llm_total, 1),
        }
    if embed_total:
        summary["embedding"] = {
            "hits": embed_hits,
            "total": embed_total,
            "hit_rate_percent": round(100.0 * embed_hits / embed_total, 1),
        }
    if stages:
        summary["stages"] = {
            stage: {
                "hits": h,
                "total": t,
                "hit_rate_percent": round(100.0 * h / t, 1) if t else 0.0,
            }
            for stage, (h, t) in sorted(stages.items())
        }
    return summary


def _cache_summary_from_report_section(s6: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(s6, Mapping) or not s6:
        return {}
    cache_summary: dict[str, Any] = {}
    llm_c = s6.get("llm_cache") if isinstance(s6.get("llm_cache"), Mapping) else {}
    emb_c = s6.get("embedding_cache") if isinstance(s6.get("embedding_cache"), Mapping) else {}
    if llm_c.get("hit_rate_percent") is not None:
        cache_summary["llm"] = {
            "hits": int(llm_c.get("hits") or 0),
            "total": int(llm_c.get("lookups") or llm_c.get("total") or 0),
            "hit_rate_percent": float(llm_c["hit_rate_percent"]),
        }
    if emb_c.get("item_hit_rate_percent") is not None or emb_c.get("hit_rate_percent") is not None:
        rate = (
            emb_c.get("item_hit_rate_percent")
            if emb_c.get("item_hit_rate_percent") is not None
            else emb_c.get("hit_rate_percent")
        )
        cache_summary["embedding"] = {
            "hits": int(emb_c.get("item_hits") or emb_c.get("hits") or 0),
            "total": int(emb_c.get("item_lookups") or emb_c.get("lookups") or 0),
            "hit_rate_percent": float(rate),
        }
    return cache_summary


def _resolve_target_started_at(
    target_dir: Path,
    s1: Mapping[str, Any] | None,
    status_doc: Mapping[str, Any] | None,
    *,
    is_running: bool,
) -> str:
    if isinstance(s1, Mapping) and s1.get("started_at"):
        return str(s1["started_at"])
    if isinstance(status_doc, Mapping) and status_doc.get("started_at"):
        return str(status_doc["started_at"])
    timing_path = target_dir / "timing.json"
    timing_sig = _stat_sig_safe(timing_path)
    if timing_sig != (0, 0):
        timing_doc = _read_json_cached(str(timing_path), timing_sig[0], timing_sig[1])
        if isinstance(timing_doc, dict) and timing_doc.get("started_at"):
            return str(timing_doc["started_at"])
    if is_running or (target_dir / "identity.json").is_file():
        mtimes: list[float] = []
        for fname in ("identity.json", "run-spec.json"):
            try:
                mtimes.append((target_dir / fname).stat().st_mtime)
            except OSError:
                pass
        if mtimes:
            return datetime.fromtimestamp(min(mtimes), tz=SHANGHAI_TZ).isoformat(timespec="seconds")
    return ""


def _read_suite_index_entries(batch_dir: Path | None) -> dict[str, dict[str, Any]]:
    """Map target output_dir / target_id -> report entry from `daily-suite-index.json`."""
    if batch_dir is None:
        return {}
    index_path = batch_dir / "daily-suite-index.json"
    sig = _stat_sig_safe(index_path)
    if sig == (0, 0):
        return {}
    doc = _read_json_cached(str(index_path), sig[0], sig[1])
    if not isinstance(doc, dict):
        return {}
    entries: dict[str, dict[str, Any]] = {}
    for row in doc.get("reports") or ():
        if not isinstance(row, dict):
            continue
        out_dir = str(row.get("output_dir") or "").strip()
        tid = str(row.get("target_id") or "").strip()
        if out_dir:
            entries[out_dir] = row
        if tid and tid not in entries:
            entries[tid] = row
    return entries


def _resolve_target_finished_at(
    target_dir: Path,
    s1: Mapping[str, Any] | None,
    status_doc: Mapping[str, Any] | None,
    *,
    is_running: bool,
    started_at: str = "",
    suite_index_entry: Mapping[str, Any] | None = None,
    linked_ended: str = "",
) -> str:
    if is_running:
        return ""
    if isinstance(s1, Mapping) and s1.get("finished_at"):
        return str(s1["finished_at"])
    raw_state = str(status_doc.get("state") or "").strip().lower() if isinstance(status_doc, Mapping) else ""
    status_updated = str(status_doc.get("updated_at") or "").strip() if isinstance(status_doc, Mapping) else ""
    if raw_state not in {"", "running", "preflight"} and status_updated:
        return status_updated

    # Non-terminal run-status.json after process exit means run.py did not flush
    # a final timestamp (e.g. SIGKILL/OOM). Prefer per-target index / runtime evidence
    # over the stale preflight updated_at.
    s_ep = _parse_iso_epoch(started_at) if started_at else None
    if isinstance(suite_index_entry, Mapping):
        idx_finished = str(suite_index_entry.get("finished_at") or "").strip()
        if idx_finished:
            return idx_finished
        idx_elapsed = suite_index_entry.get("elapsed_seconds")
        if (
            s_ep is not None
            and isinstance(idx_elapsed, (int, float))
            and not isinstance(idx_elapsed, bool)
            and idx_elapsed >= 0
        ):
            return datetime.fromtimestamp(s_ep + float(idx_elapsed), tz=SHANGHAI_TZ).isoformat(timespec="seconds")

    mtimes: list[float] = []
    for rel in (
        "runtime/run_store.sqlite3",
        "runtime/cache-events.jsonl",
        "runtime/api_audit.jsonl",
        "runtime/canonical-launcher.json",
        "run.log",
        "timing.json",
    ):
        try:
            mtimes.append((target_dir / rel).stat().st_mtime)
        except OSError:
            pass
    if mtimes:
        latest_mtime = max(mtimes)
        if s_ep is None or latest_mtime >= s_ep:
            return datetime.fromtimestamp(latest_mtime, tz=SHANGHAI_TZ).isoformat(timespec="seconds")

    if linked_ended and linked_ended != status_updated:
        l_ep = _parse_iso_epoch(linked_ended)
        if l_ep is not None and (s_ep is None or l_ep >= s_ep):
            return linked_ended

    return status_updated


def _inspect_target_dir(target_dir: Path, *, suite_active: bool = False) -> dict[str, Any]:
    status_doc = _read_json_safe(target_dir / "run-status.json")
    status_doc = status_doc if isinstance(status_doc, dict) else {}
    spec_doc = _read_json_safe(target_dir / "run-spec.json")
    spec_doc = spec_doc if isinstance(spec_doc, dict) else {}
    subj = spec_doc.get("subject") if isinstance(spec_doc.get("subject"), dict) else {}
    cg = spec_doc.get("config_group") if isinstance(spec_doc.get("config_group"), dict) else {}
    locked = _is_file_locked(target_dir / ".daily-run.lock")
    report_json_path = target_dir / "daily_eval_report.json"
    has_report = (target_dir / "daily_eval_report.html").is_file() or report_json_path.is_file()
    raw_state = str(status_doc.get("state") or "").strip()
    is_competitor_active = (
        suite_active
        and not locked
        and not has_report
        and raw_state in {"", "running", "preflight"}
        and (
            (target_dir / "scores").is_dir()
            or (target_dir / "retrieval").is_dir()
            or (target_dir / "identity.json").is_file()
        )
    )
    is_running = locked or is_competitor_active
    state = raw_state or ("running" if is_running else ("completed" if has_report else "pending"))
    report_s1: Mapping[str, Any] = {}
    cache_summary: dict[str, Any] = {}
    if has_report and not is_running:
        rep_doc = read_daily_report_summary(report_json_path)
        if rep_doc:
            report_s1 = rep_doc.get("1_test_subject") if isinstance(rep_doc.get("1_test_subject"), dict) else {}
            cache_summary = _cache_summary_from_report_section(rep_doc.get("6_cache_hit_rate_stats"))
    if not cache_summary:
        cache_summary = _read_cache_summary(target_dir)
    return {
        "run_name": target_dir.name,
        "target_id": str(spec_doc.get("target_id") or target_dir.name),
        "subject_name": str(subj.get("subject_name") or target_dir.name),
        "config_group": str(cg.get("name") or ""),
        "repository": str(subj.get("sut_repo") or subj.get("repository") or ""),
        "ref": str(subj.get("ref") or subj.get("sut_branch") or ""),
        "commit": str(subj.get("commit") or "")[:12],
        "state": state,
        "is_running": is_running,
        "started_at": _resolve_target_started_at(target_dir, report_s1, status_doc, is_running=is_running),
        "updated_at": str(status_doc.get("updated_at") or ""),
        "note": str(status_doc.get("note") or ""),
        "has_report": has_report,
        "jobs": _read_job_progress(target_dir),
        "cache": cache_summary,
    }


def _discover_active_batch(reports_root: Path, state: dict[str, Any] | None) -> Path | None:
    if state and state.get("batch_id"):
        candidate = reports_root / str(state["batch_id"])
        if candidate.is_dir():
            return candidate
    if not reports_root.is_dir():
        return None
    for child in sorted(reports_root.iterdir(), key=lambda p: p.name, reverse=True):
        if not child.is_dir() or not _DATE_DIR_RE.fullmatch(child.name):
            continue
        for sub in sorted(child.iterdir(), key=lambda p: p.name):
            if not sub.is_dir() or sub.name.startswith((".", "_")):
                continue
            if _is_file_locked(sub / ".daily-run.lock"):
                return child
            st = _read_json_safe(sub / "run-status.json")
            if isinstance(st, dict) and st.get("state") in {"preflight", "running"}:
                return child
    return None


def _tail_text(path: Path | None, *, max_bytes: int = 8192, max_lines: int = 40) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            chunk = handle.read().decode("utf-8", errors="replace")
        lines = chunk.splitlines()
        return "\n".join(lines[-max_lines:])
    except OSError:
        return ""


def _parse_iso_epoch(raw: str) -> float | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def get_daily_run_status(
    reports_root: Path,
    bench: Path,
    kit: Path,
    *,
    task_root: Path | None = None,
    sut_revision_sha: str = "",
    preloaded_targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return active daily routine state, live job/cache metrics, countdown, and trigger defaults."""
    reports_root = Path(reports_root).resolve()
    bench = Path(bench).resolve()
    kit = Path(kit).resolve()

    suite_locked = _is_file_locked(reports_root / _SUITE_LOCK_FILENAME)
    raw_state = _read_json_safe(reports_root / _STATE_FILENAME)
    state = raw_state if isinstance(raw_state, dict) else {}
    console_pid = state.get("pgid") or state.get("pid")
    console_lock_held = _is_file_locked(reports_root / _CONSOLE_ACTIVE_LOCK_FILENAME)
    console_launching = console_lock_held and _pid_alive(console_pid)
    active = suite_locked or console_launching
    console_owned = active and console_launching
    batch_dir = _discover_active_batch(reports_root, state if console_owned else None) if active else None

    target_rows: list[dict[str, Any]] = []
    if batch_dir is not None and batch_dir.is_dir():
        for sub in sorted(batch_dir.iterdir(), key=lambda p: p.name):
            if not sub.is_dir() or sub.name.startswith((".", "_")):
                continue
            target_rows.append(_inspect_target_dir(sub, suite_active=active))

    # Aggregate batch-level cache summary across targets.
    agg_llm_h = agg_llm_t = agg_emb_h = agg_emb_t = 0
    for row in target_rows:
        c = row.get("cache") or {}
        if c.get("llm"):
            agg_llm_h += int(c["llm"]["hits"])
            agg_llm_t += int(c["llm"]["total"])
        if c.get("embedding"):
            agg_emb_h += int(c["embedding"]["hits"])
            agg_emb_t += int(c["embedding"]["total"])
    batch_cache: dict[str, Any] = {}
    if agg_llm_t:
        batch_cache["llm"] = {
            "hits": agg_llm_h,
            "total": agg_llm_t,
            "hit_rate_percent": round(100.0 * agg_llm_h / agg_llm_t, 1),
        }
    if agg_emb_t:
        batch_cache["embedding"] = {
            "hits": agg_emb_h,
            "total": agg_emb_t,
            "hit_rate_percent": round(100.0 * agg_emb_h / agg_emb_t, 1),
        }

    active_sut_source: dict[str, Any] = {}
    if console_owned and isinstance(state.get("sut_source"), dict):
        active_sut_source = dict(state["sut_source"])
    elif target_rows:
        first = target_rows[0]
        repo = first.get("repository") or sut_source.OFFICIAL_SUT_REPO
        active_sut_source = {
            "repo_url": repo,
            "repo_label": sut_source.short_repo_label(repo),
            "ref": first.get("ref") or "",
            "commit": first.get("commit") or "",
        }

    started_at = (
        str(state.get("started_at") or "")
        if console_owned
        else (target_rows[0]["started_at"] if target_rows else "")
    )
    default_deadline = _default_deadline_from_env(kit, bench)
    deadline_at = str(state.get("deadline_at") or "") if console_owned else default_deadline
    now_epoch = time.time()
    started_epoch = _parse_iso_epoch(started_at)
    elapsed_seconds = max(0, int(now_epoch - started_epoch)) if active and started_epoch else None
    deadline_epoch = (
        state.get("deadline_epoch")
        if console_owned and isinstance(state.get("deadline_epoch"), (int, float))
        else (_resolve_next_clock_epoch(deadline_at, now_epoch=started_epoch or now_epoch) if active and deadline_at else None)
    )
    remaining_seconds = (
        max(0, int(float(deadline_epoch) - now_epoch))
        if active and isinstance(deadline_epoch, (int, float))
        else None
    )

    if not active:
        phase = "idle"
    elif not target_rows:
        phase = "starting"
    elif any(r["state"] == "preflight" for r in target_rows):
        phase = "preflight"
    elif any(r["is_running"] or r["state"] == "running" for r in target_rows):
        phase = "running"
    else:
        phase = "reporting"

    log_path: Path | None = None
    if console_owned and state.get("log_path"):
        log_path = Path(str(state["log_path"]))

    defaults = get_trigger_defaults(
        reports_root,
        bench,
        kit,
        task_root=task_root,
        sut_revision_sha=sut_revision_sha,
        preloaded_targets=preloaded_targets,
    )
    return {
        "active": active,
        "phase": phase,
        "can_stop": bool(console_owned),
        "batch_id": batch_dir.name if batch_dir is not None else (str(state.get("batch_id") or "") if console_owned else ""),
        "started_at": started_at,
        "elapsed_seconds": elapsed_seconds,
        "deadline_at": deadline_at,
        "remaining_seconds": remaining_seconds,
        "triggered_by": (
            str(state.get("triggered_by") or "console")
            if console_owned
            else ("cron/cli" if active else "")
        ),
        "trigger_source": (
            str(state.get("trigger_source") or "")
            if console_owned
            else ("cron/cli" if active else "")
        ),
        "sampling_preset": str(state.get("sampling_preset") or "daily_422") if console_owned else "daily_422",
        "is_sweep": bool(state.get("is_sweep", False)) if console_owned else False,
        "planned_targets": list(state.get("targets") or []) if console_owned else [t["target_id"] for t in target_rows],
        "is_official_main": bool(state.get("is_official_main", True)) if console_owned else True,
        "sut_source": active_sut_source,
        "targets": target_rows,
        "cache": batch_cache,
        "log_tail": _tail_text(log_path) if console_owned else "",
        **defaults,
    }


def _load_suite_raw(kit: Path) -> dict[str, Any]:
    suite_path = kit / "local-mini8" / "daily_suite.yml"
    if not suite_path.is_file():
        return {}
    raw = yaml.safe_load(suite_path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def _resolve_env_placeholder(raw: Any, default: Any) -> Any:
    if not isinstance(raw, str):
        return raw if raw is not None else default
    match = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}", raw.strip())
    if not match:
        return raw
    env_val = os.getenv(match.group(1), "").strip()
    return env_val or match.group(2)


def _materialize_routine_suite(
    batch_dir: Path,
    run_kit: Path,
    selected_targets: list[dict[str, Any]],
    *,
    sampling_override: Path | None = None,
    model_profile: dict[str, Any] | None = None,
    trigger_source: str = "",
    is_official_main: bool = True,
    is_sweep: bool = False,
) -> Path:
    """Write a frozen suite.json derived from console routine/profile configs for daily_runner."""
    suite_dir = batch_dir / ".console-suite"
    batch_dir.mkdir(parents=True, exist_ok=True)
    suite_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(batch_dir, 0o755)
        os.chmod(suite_dir, 0o755)
    except OSError:
        pass
    base_suite = _load_suite_raw(run_kit)
    if not base_suite:
        base_suite = yaml.safe_load((daily_console.SUITE).read_text(encoding="utf-8")) or {}
    built_targets: list[dict[str, Any]] = []
    has_agent_target = False
    for idx, item in enumerate(selected_targets):
        cfg = item.get("config")
        if not isinstance(cfg, dict):
            continue
        if str(cfg.get("subject_id") or "agent_memory") == "agent_memory":
            has_agent_target = True
        entry = daily_console.build_target_entry(
            suite_dir,
            run_kit,
            cfg,
            target_id=str(item["id"]),
            config_group=str(item["config_group"]),
            description=str(item.get("name") or item.get("description") or item["config_group"]),
            sampling_override=sampling_override,
            base_suite=base_suite,
            artifact_suffix=f"{idx}_{item['config_group']}",
            model_profile=item.get("model_profile") or model_profile,
            profile_metadata=daily_console.freeze_task_config(suite_dir / "snapshots" / item["id"],
                                                             cfg, item.get("profile_metadata")),
        )
        built_targets.append(entry)
    if not has_agent_target and built_targets:
        prep = next(
            (dict(t) for t in (base_suite.get("targets") or ()) if t.get("subject_type") == "agent_memory"),
            None,
        )
        if prep is not None:
            prep.update(
                id="fixtures",
                sampling_config=built_targets[0]["sampling_config"],
                workers=1,
                enabled=False,
            )
            built_targets.insert(0, prep)
    frozen_suite = {
        **base_suite,
        "trigger_source": str(trigger_source or ""),
        "is_official_main": bool(is_official_main),
        "is_sweep": bool(is_sweep),
        "targets": built_targets,
    }
    suite_path = suite_dir / "suite.json"
    _write_json_atomic(suite_path, frozen_suite)
    try:
        os.chmod(suite_path, 0o644)
    except OSError:
        pass
    return suite_path


def _register_daily_console_tasks(
    task_root: Path,
    reports_root: Path,
    bench: Path,
    kit: Path,
    *,
    batch_id: str,
    selected_ids: list[str],
    sampling_preset: str,
    sut_info: dict[str, Any],
    is_custom_source: bool,
    triggered_by: str,
    trigger_source: str,
    log_path: Path,
    started_at: str,
    selected_target_specs: Mapping[str, Mapping[str, Any]] | None = None,
    is_sweep: bool = False,
) -> list[str]:
    """Register one standard console task per selected daily target so storage & task detail links work."""
    task_root = Path(task_root).resolve()
    task_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    suite = _load_suite_raw(kit)
    suite_defaults = suite.get("defaults") if isinstance(suite.get("defaults"), dict) else {}
    llm_defaults = suite_defaults.get("llm") if isinstance(suite_defaults.get("llm"), dict) else {}
    targets_by_id = {
        str(item["id"]): item
        for item in (suite.get("targets") or ())
        if isinstance(item, dict) and item.get("id")
    }
    preset_info = SAMPLING_PRESETS.get(sampling_preset) or SAMPLING_PRESETS["daily_422"]
    console_sample = preset_info.get("console_sample", "extended")
    try:
        default_planned = sample_count(console_sample)
    except Exception:
        default_planned = 422 if sampling_preset == "daily_422" else 8

    endpoint = str(_resolve_env_placeholder(llm_defaults.get("endpoint"), CONSOLE_DEFAULT["endpoint"]))
    model = str(_resolve_env_placeholder(llm_defaults.get("model"), CONSOLE_DEFAULT["model"]))
    try:
        max_tokens = int(_resolve_env_placeholder(llm_defaults.get("max_tokens"), 65536))
    except (TypeError, ValueError):
        max_tokens = 65536
    try:
        default_workers = int(
            _resolve_env_placeholder(suite_defaults.get("workers"), daily_console.default_workers())
        )
    except (TypeError, ValueError):
        default_workers = daily_console.default_workers()

    created_iso = utc_now_iso()
    task_ids: list[str] = []
    for idx, tid in enumerate(selected_ids):
        override_spec = (selected_target_specs or {}).get(tid)
        spec = override_spec or targets_by_id.get(tid) or {}
        subject_id = str(spec.get("subject_id") or "agent_memory")
        subject_name = str(spec.get("subject_name") or tid)
        config_group = str(spec.get("config_group") or tid)
        out_dir_name = str(spec.get("output_dir") or f"{subject_id}__{config_group}")
        cutoff = int(spec.get("primary_cutoff") or suite_defaults.get("primary_cutoff") or 50)
        sp = spec.get("system_params") if isinstance(spec.get("system_params"), dict) else {}

        source_suffix = ""
        if subject_id == "agent_memory":
            if is_custom_source:
                ref_part = sut_info.get("ref") or sut_info.get("short_commit") or ""
                if sut_source.is_official_default_source(
                    str(sut_info.get("repo_url") or ""), str(sut_info.get("ref") or "")
                ):
                    source_suffix = f"（{ref_part or 'mem2.0'}）"
                else:
                    source_suffix = f"（{sut_info.get('repo_label') or '自定义'}{'@' + ref_part if ref_part else ''}）"
            else:
                source_suffix = "（本机源码）"
        display_name = str(spec.get("name") or f"{subject_name} · {config_group}{source_suffix}")

        planned_count = default_planned
        if isinstance(spec.get("config"), dict):
            cfg = dict(spec["config"])
            cfg["name"] = display_name
            if sampling_preset in SAMPLING_PRESETS and spec.get("_sampling_overridden"):
                cfg["sample"] = console_sample
            try:
                planned_count = sample_count(cfg["sample"])
            except Exception:
                planned_count = int(spec.get("planned") or default_planned)
        elif subject_id == "agent_memory":
            cfg = {
                **CONSOLE_DEFAULT,
                "subject_id": "agent_memory",
                "environment": environments.default_environment("agent_memory", bench),
                "name": display_name,
                "sample": console_sample,
                "endpoint": endpoint,
                "model": model,
                "max_tokens": max_tokens,
                "workers": max(1, min(40, default_workers)),
                "cutoff": cutoff,
                "infer": bool(sp.get("infer", True)),
                "classifier": str(sp.get("classifier") or "llm"),
                "rewrite": bool(sp.get("query_rewrite_enabled", False)),
                "cache": {"llm": True, "embedding": True},
                "cache_scope": "shared",
                "backend_mode": "ephemeral-docker",
                "sut_source": (
                    {"repo_url": str(sut_info.get("repo_url") or ""), "ref": str(sut_info.get("ref") or "")}
                    if is_custom_source
                    else dict(sut_source.EMPTY_SUT_SOURCE)
                ),
                "overrides": {},
            }
        else:
            fields = COMPETITOR_FIELDS.get(subject_id, {})
            cfg = {
                "subject_id": subject_id,
                "environment": environments.default_environment(subject_id, bench),
                "name": display_name,
                "sample": console_sample,
                "endpoint": endpoint,
                "model": model,
                "max_tokens": max_tokens,
                "cutoff": cutoff,
                "cache": {"llm": True, "embedding": True},
                "cache_scope": "shared",
                "system_params": {k: sp[k] for k in fields if k in sp},
            }

        task_id = uuid4().hex
        folder = task_root / task_id
        folder.mkdir(mode=0o700, exist_ok=True)
        run_target = (reports_root / batch_id / out_dir_name).resolve()
        for link_name, dest in (
            ("run", run_target),
            (".lock", run_target / ".daily-run.lock"),
            ("execution.log", log_path.resolve()),
        ):
            link_path = folder / link_name
            if not link_path.exists() and not link_path.is_symlink():
                os.symlink(dest, link_path)

        task_doc = {
            "id": task_id,
            "config": cfg,
            "status": "running" if idx == 0 else "queued",
            "created": created_iso,
            "created_by": str(triggered_by or ("daily-schedule" if trigger_source == "daily_schedule" else "console")),
            "trigger_source": trigger_source,
            "started": started_at if idx == 0 else None,
            "ended": None,
            "completed": 0 if idx == 0 else None,
            "planned": planned_count,
            "score": None,
            "has_report": False,
            "detail": f"每日例行批次 {batch_id} · {tid}",
            "daily_batch_id": batch_id,
            "daily_target_id": tid,
            "daily_run_dir": out_dir_name,
            "daily_sampling_preset": sampling_preset,
            "daily_is_sweep": bool(is_sweep),
            "routine_config_id": str(spec.get("task_id") or ""),
            "sut_revision": str(sut_info.get("commit") or ""),
            "sut_source_resolved": dict(sut_info) if subject_id == "agent_memory" else None,
        }
        _write_json_atomic(folder / "task.json", task_doc)
        task_ids.append(task_id)
    return task_ids


def start_daily_run(
    reports_root: Path,
    bench: Path,
    kit: Path,
    sut: Path,
    payload: Mapping[str, Any],
    *,
    task_root: Path | None = None,
    triggered_by: str = "",
    trigger_source: str = "daily_manual",
    credential: str = "",
    allow_local: bool = False,
    custom_targets: list[dict[str, Any]] | None = None,
    model_profile: dict[str, Any] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate parameters, resolve isolated SUT checkout, and spawn detached daily_runner."""
    if not isinstance(payload, Mapping):
        raise ValueError("请求体必须是对象")

    reports_root = Path(reports_root).resolve()
    bench = Path(bench).resolve()
    kit = Path(kit).resolve()
    sut = Path(sut).resolve()
    reports_root.mkdir(parents=True, exist_ok=True)

    if custom_targets is not None:
        if not custom_targets:
            raise ValueError("请至少选择一个记忆方案")
        available = list(custom_targets)
        available_by_id = {item["id"]: item for item in available}
        selected_ids = [item["id"] for item in available]
        selected_targets = list(available)
        using_console_routines = True
    else:
        available = available_daily_targets(kit, task_root=task_root, bench=bench)
        available_by_id = {item["id"]: item for item in available}
        raw_targets = payload.get("targets")
        if raw_targets is None:
            selected_ids = [item["id"] for item in available if item["enabled"]]
        elif isinstance(raw_targets, list) and all(isinstance(t, str) for t in raw_targets):
            selected_ids = list(dict.fromkeys(t.strip() for t in raw_targets if t.strip()))
        else:
            raise ValueError("targets 必须为目标 ID 列表")
        if not selected_ids:
            raise ValueError("请至少选择一个评测目标")
        unknown = [tid for tid in selected_ids if tid not in available_by_id]
        if unknown:
            raise ValueError(f"未知的例行目标：{', '.join(unknown)}")
        selected_targets = [available_by_id[tid] for tid in selected_ids]
        using_console_routines = bool(selected_targets and all(t.get("from_console_config") for t in selected_targets))

    raw_deadline = payload.get("deadline_at")
    if raw_deadline is None:
        deadline_at = _default_deadline_from_env(kit, bench)
    elif isinstance(raw_deadline, str):
        deadline_at = raw_deadline.strip()
        if deadline_at and not _CLOCK_HHMM_RE.fullmatch(deadline_at):
            raise ValueError("截止时间格式无效，应为 HH:MM（如 08:00），留空表示不限时")
    else:
        raise ValueError("截止时间必须为字符串（HH:MM）")

    raw_preset = payload.get("sampling_preset")
    explicit_sampling_override = False
    sample_kind_hint = str(payload.get("sample_kind") or "").strip().lower()
    is_sweep_run = bool(payload.get("is_sweep", False))
    if raw_preset is None or raw_preset == "from_config":
        if trigger_source == "profile_suite":
            if sample_kind_hint == "mini":
                sampling_preset = "smoke_8"
            elif sample_kind_hint in ("targeted", "custom"):
                sampling_preset = sample_kind_hint
            else:
                sampling_preset = "daily_422"
        else:
            sampling_preset = "daily_422"
    elif isinstance(raw_preset, str) and raw_preset in SAMPLING_PRESETS:
        sampling_preset = raw_preset
        explicit_sampling_override = bool(payload.get("override_sampling", not using_console_routines or raw_preset != "daily_422"))
    else:
        raise ValueError(f"未知的采样档位：{raw_preset!r}")
    preset_meta = SAMPLING_PRESETS.get(sampling_preset) or SAMPLING_PRESETS["daily_422"]
    sampling_config_path = (kit / preset_meta["rel_path"]).resolve()

    raw_tag = payload.get("run_tag", "")
    if not isinstance(raw_tag, str):
        raise ValueError("run_tag 必须为字符串")
    run_tag = raw_tag.strip()
    if run_tag and not _RUN_TAG_RE.fullmatch(run_tag):
        raise ValueError("run_tag 仅支持字母、数字及 . _ -，最长 41 字符")

    if "sut_source" in payload and payload["sut_source"] is not None:
        src_cfg = sut_source.normalize_sut_source(payload["sut_source"], allow_local=allow_local)
    else:
        src_cfg = sut_source.normalize_sut_source(
            {
                "repo_url": payload.get("sut_repo", ""),
                "ref": payload.get("sut_ref", payload.get("sut_branch", "")),
            },
            allow_local=allow_local,
        )

    launch_lock_path = reports_root / _LAUNCH_LOCK_FILENAME
    with launch_lock_path.open("a", encoding="utf-8") as launch_lock:
        fcntl.flock(launch_lock, fcntl.LOCK_EX)
        if _is_file_locked(reports_root / _SUITE_LOCK_FILENAME):
            raise Conflict("当前已有评测批次正在运行，请等待完成或先停止后再启动")

        is_custom_src = sut_source.is_custom_sut_source(src_cfg)
        resolved_remote_sut = is_custom_src or sut_source.has_remote_origin(sut)
        if resolved_remote_sut:
            resolved = sut_source.resolve_sut_source(
                bench,
                src_cfg["repo_url"] if is_custom_src else sut_source.OFFICIAL_SUT_REPO,
                src_cfg["ref"] if is_custom_src else sut_source.OFFICIAL_SUT_BRANCH,
                allow_local=allow_local,
                materialize=True,
                base_sut=sut,
            )
            effective_sut = Path(resolved["checkout_dir"])
            effective_commit = resolved["commit"]
            effective_repo = resolved["repo_url"]
            effective_ref = resolved["ref"]
            effective_branch = resolved["sut_branch"]
            effective_mr = resolved["sut_mr"]
            is_official_main = bool(resolved["is_official_main"])
            sut_info = {
                "repo_url": effective_repo,
                "repo_label": resolved["repo_label"],
                "ref": effective_ref,
                "sut_branch": effective_branch,
                "sut_mr": effective_mr,
                "commit": effective_commit,
                "short_commit": resolved["short_commit"],
                "subject": resolved["subject"],
                "deps_changed": bool(resolved.get("deps_changed")),
                "deps_warning": str(resolved.get("deps_warning") or ""),
            }
            if is_custom_src:
                _record_recent_source(reports_root, effective_repo, effective_ref)
        else:
            effective_sut = sut
            effective_commit = sut_revision(sut)
            effective_repo = sut_source.OFFICIAL_SUT_REPO
            effective_ref = sut_source.OFFICIAL_SUT_BRANCH
            effective_branch = sut_source.OFFICIAL_SUT_BRANCH
            effective_mr = ""
            is_official_main = True
            sut_info = {
                "repo_url": effective_repo,
                "repo_label": sut_source.short_repo_label(effective_repo),
                "ref": effective_ref,
                "sut_branch": effective_branch,
                "sut_mr": "",
                "commit": effective_commit,
                "short_commit": effective_commit[:12],
                "subject": "",
                "deps_changed": False,
                "deps_warning": "",
            }

        if trigger_source == "profile_suite":
            is_official_main = False
        batch_id = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d_%H-%M-%S")
        logs_dir = bench / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = logs_dir / f"daily-console-{batch_id}.log"

        venv_py = bench / "env" / "venv" / "bin" / "python"
        python_bin = str(venv_py) if venv_py.is_file() and os.access(venv_py, os.X_OK) else sys.executable
        bench_kit = bench / "mem_test_kit"
        run_kit = (
            bench_kit.resolve()
            if (bench_kit / "local-mini8" / "daily_runner.py").is_file()
            else kit
        )
        runner_script = run_kit / "local-mini8" / "daily_runner.py"
        sampling_config_path = (run_kit / preset_meta["rel_path"]).resolve()
        if using_console_routines:
            suite_config = _materialize_routine_suite(
                reports_root / batch_id,
                run_kit,
                selected_targets,
                sampling_override=sampling_config_path if explicit_sampling_override else None,
                model_profile=model_profile,
                trigger_source=trigger_source,
                is_official_main=is_official_main,
                is_sweep=is_sweep_run,
            )
        else:
            suite_config = run_kit / "local-mini8" / "daily_suite.yml"
        update_kit = bool(payload.get("update_kit", True))
        update_sut = bool(payload.get("update_sut", False)) and not resolved_remote_sut
        has_competitor_target = any(
            available_by_id[tid].get("subject_type") != "agent_memory" for tid in selected_ids
        )
        update_competitors = bool(payload.get("update_competitors", has_competitor_target))

        runner_args = [
            python_bin,
            "-B",
            str(runner_script),
            "--suite-config",
            str(suite_config),
            "run",
            "--date",
            batch_id,
            "--reports-root",
            str(reports_root),
            "--no-auto-update",
            "--deadline-at",
            deadline_at,
        ]
        if run_tag:
            runner_args.extend(["--run-tag", run_tag])
        for tid in selected_ids:
            runner_args.extend(["--target", tid])

        use_isolated_cache = any(
            isinstance(t.get("config"), dict) and t["config"].get("cache_scope") == "isolated"
            for t in selected_targets
        )
        effective_cache_dir = (reports_root / batch_id / ".isolated-cache").resolve() if use_isolated_cache else (bench / "cache")
        if use_isolated_cache:
            effective_cache_dir.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        overrides = {
            "MINI8_KIT": str(run_kit),
            "MINI8_SUT": str(effective_sut),
            "MINI8_SUT_REV": "" if update_sut else effective_commit,
            "MINI8_SUT_REPO": effective_repo,
            "MINI8_SUT_REF": effective_ref,
            "MINI8_SUT_BRANCH_LABEL": effective_branch,
            "MINI8_SUT_MR": effective_mr,
            "MINI8_SUT_NON_PRIMARY": "false" if is_official_main else "true",
            "MINI8_REPORTS_ROOT": str(reports_root),
            "MINI8_SUITE_CONFIG": str(suite_config),
            "MINI8_SAMPLING_CONFIG": str(sampling_config_path),
            "DAILY_BENCH_ROOT": str(bench),
            "MINI8_WORK": str(bench / "env"),
            "MINI8_DATA": str(bench / "datasets"),
            "MINI8_CACHE_DIR": str(effective_cache_dir),
            "DAILY_DEADLINE_AT": deadline_at,
            "DAILY_AUTO_UPDATE": "false",
            "PYTHONUNBUFFERED": "1",
        }
        post_env_overrides: dict[str, str] = {}
        if using_console_routines:
            first_agent = next(
                (t.get("config") for t in selected_targets if isinstance(t.get("config"), dict) and t.get("subject_id") == "agent_memory"),
                None,
            )
            if isinstance(first_agent, dict):
                if first_agent.get("backend_mode"):
                    overrides["MINI8_BACKEND_MODE"] = str(first_agent["backend_mode"])
                    post_env_overrides["MINI8_BACKEND_MODE"] = str(first_agent["backend_mode"])
                backend_img = (first_agent.get("environment") or {}).get("backend_image")
                if backend_img and backend_img != "sqlite":
                    overrides["MINI8_BACKEND_IMAGE"] = str(backend_img)
                    post_env_overrides["MINI8_BACKEND_IMAGE"] = str(backend_img)
        if credential and not env.get("MINI8_PROVIDER_KEYS_FILE") and not env.get("API_KEY"):
            env["API_KEY"] = credential
            env["MINI8_PROVIDER_KEY"] = credential
            env["JUDGE_API_KEY"] = credential
        for ak, av in console_ops.alert_env_overrides(task_root).items():
            if av:
                env[ak] = av
                post_env_overrides[ak] = av
        if isinstance(extra_env, Mapping):
            for ek, ev in extra_env.items():
                if ev is not None and str(ev):
                    env[str(ek)] = str(ev)
                    if ek != "MINI8_TARGET_MODEL_KEYS":
                        post_env_overrides[str(ek)] = str(ev)

        effective_mp = model_profile
        if not isinstance(effective_mp, dict) and "MINI8_TARGET_MODEL_KEYS" not in env:
            effective_mp = next(
                (t.get("model_profile") for t in selected_targets if isinstance(t.get("model_profile"), dict)),
                None,
            )
        if isinstance(effective_mp, dict):
            cred_env = profiles.effective_credential_env(env, kit=run_kit, bench=bench)
            for key, value in _model_credential_overrides(effective_mp, cred_env, credential).items():
                if key not in post_env_overrides:
                    env[key] = value
                    post_env_overrides[key] = value

        local_env = _locate_local_env(run_kit, bench)
        if local_env is not None:
            env["_CONSOLE_LOCAL_ENV"] = str(local_env)
            env["_CONSOLE_PYTHON"] = python_bin
            env["_CONSOLE_UPDATE_KIT"] = "true" if update_kit else "false"
            env["_CONSOLE_UPDATE_SUT"] = "true" if update_sut else "false"
            env["_CONSOLE_UPDATE_COMPETITORS"] = "true" if update_competitors else "false"
            for key, value in overrides.items():
                env[f"_CONSOLE_{key}"] = value
            for key, value in post_env_overrides.items():
                env[f"_CONSOLE_OVERRIDE_{key}"] = value
            cmd = ["bash", "-c", _BASH_TRAMPOLINE, "daily-console-launch", *runner_args]
        else:
            env.update(overrides)
            env.update(post_env_overrides)
            cmd = runner_args

        started_epoch = time.time()
        started_at = datetime.fromtimestamp(started_epoch, tz=SHANGHAI_TZ).isoformat(timespec="seconds")
        deadline_epoch = _resolve_next_clock_epoch(deadline_at, now_epoch=started_epoch) if deadline_at else None

        active_lock_path = reports_root / _CONSOLE_ACTIVE_LOCK_FILENAME
        active_lock = active_lock_path.open("a", encoding="utf-8")
        try:
            try:
                fcntl.flock(active_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Conflict("当前已有控制台发起的评测批次正在运行，请等待完成或先停止后再启动") from exc
            with log_path.open("ab") as log_handle:
                header = (
                    f"=== [{started_at}] console daily trigger source={trigger_source} batch={batch_id} "
                    f"targets={','.join(selected_ids)} preset={sampling_preset} "
                    f"repo={effective_repo} ref={effective_ref} commit={effective_commit[:12]} "
                    f"official_main={is_official_main} deadline_at={deadline_at or 'none'} ===\n"
                ).encode("utf-8")
                log_handle.write(header)
                log_handle.flush()
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(run_kit),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    pass_fds=(active_lock.fileno(),),
                )
        finally:
            # Close parent handle immediately so only the child process tree owns the flock!
            active_lock.close()

        registered_task_ids: list[str] = []
        if task_root is not None:
            specs_for_reg = {
                tid: {**available_by_id[tid], "_sampling_overridden": explicit_sampling_override}
                for tid in selected_ids
                if tid in available_by_id
            }
            registered_task_ids = _register_daily_console_tasks(
                task_root,
                reports_root,
                bench,
                run_kit,
                batch_id=batch_id,
                selected_ids=selected_ids,
                sampling_preset=sampling_preset,
                sut_info=sut_info,
                is_custom_source=is_custom_src,
                triggered_by=triggered_by,
                trigger_source=trigger_source,
                log_path=log_path,
                started_at=started_at,
                selected_target_specs=specs_for_reg,
                is_sweep=is_sweep_run,
            )

        state = {
            "pid": proc.pid,
            "pgid": proc.pid,
            "batch_id": batch_id,
            "batch_dir": str((reports_root / batch_id).resolve()),
            "targets": selected_ids,
            "task_ids": registered_task_ids,
            "sampling_preset": sampling_preset,
            "is_sweep": is_sweep_run,
            "deadline_at": deadline_at,
            "deadline_epoch": deadline_epoch,
            "run_tag": run_tag,
            "sut_source": sut_info,
            "is_official_main": is_official_main,
            "started_at": started_at,
            "triggered_by": str(triggered_by or "console"),
            "trigger_source": trigger_source,
            "log_path": str(log_path),
        }
        _write_json_atomic(reports_root / _STATE_FILENAME, state)
        Thread(target=proc.wait, daemon=True).start()

        # Wait briefly for daily_runner to acquire .daily-suite.lock (or exit fast).
        wait_until = time.monotonic() + 0.8
        while time.monotonic() < wait_until:
            if _is_file_locked(reports_root / _SUITE_LOCK_FILENAME):
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)

    return {
        "active": True,
        "can_stop": True,
        "pid": proc.pid,
        "batch_id": batch_id,
        "targets": selected_ids,
        "task_ids": registered_task_ids,
        "sampling_preset": sampling_preset,
        "is_sweep": is_sweep_run,
        "deadline_at": deadline_at,
        "sut_source": sut_info,
        "is_official_main": is_official_main,
        "started_at": started_at,
        "triggered_by": state["triggered_by"],
        "trigger_source": trigger_source,
        "log_path": str(log_path),
    }


def _model_credential_overrides(
    model: Mapping[str, Any],
    env: Mapping[str, str],
    credential: str,
    service_keys: Mapping[str, str] | None = None,
) -> dict[str, str]:
    keys = profiles.resolve_model_profile_credentials(
        model, env, fallback_credential=credential, ephemeral_keys=service_keys,
    )
    overrides = {
        "API_KEY": keys["api_key"],
        "MINI8_PROVIDER_KEY": keys["api_key"],
        "QA_API_KEY": keys["qa_api_key"],
        "JUDGE_API_KEY": keys["judge_api_key"],
    }
    for key, role in (("EMBED_API_KEY", "embedding_api_key"), ("MINI8_RERANK_KEY", "reranker_api_key")):
        if keys[role] != "no-auth":
            overrides[key] = keys[role]
    return {key: value for key, value in overrides.items() if value}


def launch_profile_suite(
    reports_root: Path,
    bench: Path,
    kit: Path,
    sut: Path,
    *,
    system_profiles: list[dict[str, Any]],
    model_profile: dict[str, Any] | None,
    sample: Any,
    sut_source_cfg: Mapping[str, Any] | None = None,
    runtime: Mapping[str, Any] | None = None,
    service_keys: Mapping[str, str] | None = None,
    deadline_at: str = "",
    task_root: Path | None = None,
    triggered_by: str = "",
    credential: str = "",
    allow_local: bool = False,
    is_sweep: bool = False,
) -> dict[str, Any]:
    """Launch 2..N SystemProfiles as a single comparison suite batch via daily_runner."""
    if not system_profiles:
        raise ValueError("请至少选择一个记忆方案")
    if model_profile is not None:
        available = [model_profile]
    elif task_root is not None:
        available = profiles.list_model_profiles(task_root, kit=kit, bench=bench)
    else:
        raise ValueError("加载记忆方案的模型预设需要任务目录")
    models_by_id = {m["id"]: m for m in available}
    used_models: dict[str, dict[str, Any]] = {}
    custom_targets: list[dict[str, Any]] = []
    seen_groups: set[str] = set()
    for idx, sp in enumerate(system_profiles):
        model_id = model_profile["id"] if model_profile else sp.get("preferred_model_profile_id") or available[0]["id"]
        if model_id not in models_by_id:
            raise profiles.ModelProfileNotFound(f"{sp['name']} 的 LLM 组件引用的模型预设 {model_id} 不存在")
        model = models_by_id[model_id]
        used_models[model["id"]] = model
        cfg = profiles.compile_profile_to_console_config(
            sp,
            model,
            sample=sample,
            sut_source_cfg=sut_source_cfg,
            runtime=runtime,
            bench=bench,
            allow_local=allow_local,
            task_root=task_root,
        )
        subject = str(sp["subject_id"])
        raw_group = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(sp.get("routine_config_group") or sp["id"])).strip("_") or f"p{idx}"
        group = raw_group[:44]
        if group in seen_groups:
            group = f"{group[:38]}_{idx}"
        seen_groups.add(group)
        tid = f"{subject}__{group}"
        meta = profiles.profile_metadata_for_target(sp, model)
        custom_targets.append({
            "id": tid,
            "enabled": True,
            "subject_id": subject,
            "subject_name": "Agent Memory" if subject == "agent_memory" else subject,
            "subject_type": "agent_memory" if subject == "agent_memory" else "competitor",
            "config_group": group,
            "name": sp["name"],
            "description": sp.get("description") or sp["name"],
            "cutoffs": list(sp.get("cutoffs") or [sp["cutoff"]]),
            "primary_cutoff": int(sp["cutoff"]),
            "from_console_config": True,
            "config": cfg,
            "model_profile": model,
            "profile_metadata": meta,
        })
    cred_env = profiles.effective_credential_env(os.environ, kit=kit, bench=bench)
    model_envs = {
        mid: _model_credential_overrides(model, cred_env, credential, service_keys)
        for mid, model in used_models.items()
    }
    shared_model = next(iter(used_models.values())) if len(used_models) == 1 else None
    extra_env = (model_envs[shared_model["id"]] if shared_model is not None
                 else {"MINI8_TARGET_MODEL_KEYS": json.dumps(model_envs)})
    if sample == "mini":
        sample_kind = "mini"
    elif sample == "extended":
        sample_kind = "extended"
    elif isinstance(sample, Mapping) and sample.get("kind") == "targeted":
        sample_kind = "targeted"
    else:
        sample_kind = "custom"
    return start_daily_run(
        reports_root,
        bench,
        kit,
        sut,
        {
            "deadline_at": deadline_at,
            "sampling_preset": "from_config",
            "sample_kind": sample_kind,
            "is_sweep": bool(is_sweep),
            "override_sampling": False,
            "sut_source": sut_source_cfg,
            "update_kit": False,
            "update_sut": False,
            "update_competitors": False,
        },
        task_root=task_root,
        triggered_by=triggered_by,
        trigger_source="profile_suite",
        credential=extra_env.get("API_KEY") or credential,
        allow_local=allow_local,
        custom_targets=custom_targets,
        model_profile=shared_model,
        extra_env=extra_env,
    )


def stop_daily_run(reports_root: Path, bench: Path, kit: Path) -> dict[str, Any]:
    """Send SIGTERM to the active console-triggered daily routine process group."""
    reports_root = Path(reports_root).resolve()
    suite_locked = _is_file_locked(reports_root / _SUITE_LOCK_FILENAME)
    console_locked = _is_file_locked(reports_root / _CONSOLE_ACTIVE_LOCK_FILENAME)
    raw_state = _read_json_safe(reports_root / _STATE_FILENAME)
    state = raw_state if isinstance(raw_state, dict) else {}
    pid = state.get("pgid") or state.get("pid")
    console_alive = console_locked and type(pid) is int and pid > 1 and _pid_alive(pid)
    if not (suite_locked or console_alive):
        raise Conflict("当前没有正在运行的评测批次")
    if not console_alive:
        raise Conflict("当前运行中的评测批次并非由控制台启动，无法从控制台直接停止")
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError as exc:
        raise Conflict("无法向评测批次进程组发送停止信号") from exc

    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if not _is_file_locked(reports_root / _SUITE_LOCK_FILENAME) and not _is_file_locked(reports_root / _CONSOLE_ACTIVE_LOCK_FILENAME):
            break
        time.sleep(0.1)
    status = get_daily_run_status(reports_root, bench, kit)
    status["stopping"] = bool(status["active"])
    return status


def delete_daily_batch(
    reports_root: Path,
    bench: Path,
    kit: Path,
    batch_id: str,
    *,
    task_root: Path | None = None,
    confirm_batch_id: str = "",
    on_trend_invalidate: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Delete a non-running daily/suite batch directory and its linked console shell tasks."""
    if not _DATE_DIR_RE.fullmatch(batch_id or ""):
        raise ValueError("无效的批次 ID")
    reports_root = Path(reports_root).resolve()
    bench = Path(bench).resolve()
    kit = Path(kit).resolve()
    batch_dir = (reports_root / batch_id).resolve()
    if batch_dir.parent != reports_root or not batch_dir.is_dir():
        raise FileNotFoundError(f"找不到批次 {batch_id}")

    launch_lock_path = reports_root / _LAUNCH_LOCK_FILENAME
    with launch_lock_path.open("a", encoding="utf-8") as launch_lock:
        fcntl.flock(launch_lock, fcntl.LOCK_EX)
        active_status = get_daily_run_status(reports_root, bench, kit, task_root=task_root)
        if active_status.get("active") and active_status.get("batch_id") == batch_id:
            raise Conflict("该批次正在运行中，请先优雅停止后再删除")
        for sub in batch_dir.iterdir():
            if sub.is_dir() and _is_file_locked(sub / ".daily-run.lock"):
                raise Conflict("该批次仍有子任务持有运行锁，请先停止后再删除")

        suite_targets_by_id = {
            item["id"]: item for item in available_daily_targets(kit, task_root=task_root, bench=bench)
        }
        linked_map = _linked_console_tasks_map(task_root)
        summary = _batch_sort_and_aggregate(
            batch_id,
            batch_dir,
            is_active=False,
            active_status=active_status,
            suite_targets_by_id=suite_targets_by_id,
            linked_map=linked_map,
        )
        if (
            summary.get("is_formal_daily")
            and int(summary.get("completed_targets") or 0) > 0
            and str(confirm_batch_id or "").strip() != batch_id
        ):
            raise Conflict("已成功的正式主线日评受保护，禁止直接删除")

        shutil.rmtree(batch_dir)

        removed_tasks: list[str] = []
        if task_root is not None and Path(task_root).is_dir():
            t_root = Path(task_root).resolve()
            for task_file in t_root.glob("*/task.json"):
                if not daily_console.ID.fullmatch(task_file.parent.name):
                    continue
                doc = _read_json_safe(task_file)
                if isinstance(doc, dict) and str(doc.get("daily_batch_id") or "") == batch_id:
                    try:
                        shutil.rmtree(task_file.parent)
                        removed_tasks.append(task_file.parent.name)
                    except OSError:
                        pass

        raw_state = _read_json_safe(reports_root / _STATE_FILENAME)
        if isinstance(raw_state, dict) and raw_state.get("batch_id") == batch_id:
            try:
                (reports_root / _STATE_FILENAME).unlink(missing_ok=True)
            except OSError:
                pass

        for ext in ("html", "json", "md"):
            try:
                (reports_root / f"daily-trend.{ext}").unlink(missing_ok=True)
            except OSError:
                pass
        if on_trend_invalidate is not None:
            try:
                on_trend_invalidate(reports_root)
            except Exception:
                pass

    return {
        "deleted": True,
        "batch_id": batch_id,
        "removed_tasks": removed_tasks,
    }


# ---------------------------------------------------------------------------
# Built-in web-managed daily scheduler (replaces host cron cleanly)
# ---------------------------------------------------------------------------

def default_daily_schedule(
    kit: Path,
    bench: Path,
    *,
    task_root: Path | None = None,
    preloaded_targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    targets = (
        preloaded_targets
        if preloaded_targets is not None
        else available_daily_targets(kit, task_root=task_root, bench=bench)
    )
    enabled_ids = [item["id"] for item in targets if item["enabled"]]
    return {
        "enabled": False,
        "trigger_at": "00:00",
        "timezone": "Asia/Shanghai",
        "deadline_at": _default_deadline_from_env(kit, bench),
        "targets": enabled_ids,
        "sampling_preset": "daily_422",
        "sut_mode": "branch",
        "sut_repo": sut_source.OFFICIAL_SUT_REPO,
        "sut_ref": sut_source.OFFICIAL_SUT_BRANCH,
        "update_kit": True,
        "update_sut": False,
        "update_competitors": True,
        "misfire_grace_minutes": 15,
        "last_triggered_date": "",
        "last_triggered_at": "",
        "last_batch_id": "",
        "last_task_ids": [],
        "last_status": "",
        "last_message": "",
    }


_HOST_CRON_CACHE: tuple[float, bool] | None = None
_HOST_CRON_TTL_SECONDS = 60.0


def detect_host_daily_cron() -> bool:
    """Return True if the current user's crontab still defines MEM2_DAILY_SUITE / daily.sh run."""
    global _HOST_CRON_CACHE
    now = time.monotonic()
    if _HOST_CRON_CACHE is not None and (now - _HOST_CRON_CACHE[0]) < _HOST_CRON_TTL_SECONDS:
        return _HOST_CRON_CACHE[1]
    detected = False
    try:
        res = subprocess.run(
            ["crontab", "-l"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if "daily.sh run" in stripped or "daily_runner.py" in stripped:
                    detected = True
                    break
    except (OSError, subprocess.SubprocessError):
        detected = False
    _HOST_CRON_CACHE = (now, detected)
    return detected


def compute_next_trigger(cfg: Mapping[str, Any], *, now_dt: datetime | None = None) -> str | None:
    if not cfg.get("enabled"):
        return None
    match = _CLOCK_HHMM_RE.fullmatch(str(cfg.get("trigger_at") or "").strip())
    if not match:
        return None
    current = (now_dt or datetime.now(SHANGHAI_TZ)).astimezone(SHANGHAI_TZ)
    today_str = current.strftime("%Y-%m-%d")
    candidate = current.replace(
        hour=int(match.group(1)),
        minute=int(match.group(2)),
        second=0,
        microsecond=0,
    )
    grace = max(1, min(120, int(cfg.get("misfire_grace_minutes") or 15)))
    already_today = str(cfg.get("last_triggered_date") or "") == today_str
    if already_today or current > candidate + timedelta(minutes=grace):
        candidate = candidate + timedelta(days=1)
    return candidate.isoformat(timespec="seconds")


def _load_schedule_merged(
    reports_root: Path,
    bench: Path,
    kit: Path,
    *,
    task_root: Path | None = None,
    preloaded_targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    base = default_daily_schedule(kit, bench, task_root=task_root, preloaded_targets=preloaded_targets)
    saved = _read_json_safe(reports_root / _SCHEDULE_FILENAME)
    if isinstance(saved, dict):
        for key in base:
            if key in saved:
                val = saved[key]
                base[key] = list(val) if isinstance(val, list) else val
    if task_root is not None:
        if preloaded_targets is not None:
            routines = [item for item in preloaded_targets if item.get("from_console_config")]
        else:
            routines = routine_suite_targets(task_root, kit, bench=bench)
        if routines:
            routine_ids = [item["id"] for item in routines]
            valid_set = set(routine_ids)
            filtered = [tid for tid in (base.get("targets") or []) if tid in valid_set]
            base["targets"] = filtered or routine_ids
    return base


def sync_schedule_routine_targets(
    reports_root: Path,
    bench: Path,
    kit: Path,
    task_root: Path,
    *,
    added_target_id: str | None = None,
    removed_target_id: str | None = None,
) -> None:
    """Keep `.daily-schedule.json` targets synchronized when routine configs are added/toggled/deleted."""
    sched_file = Path(reports_root).resolve() / _SCHEDULE_FILENAME
    if not sched_file.is_file():
        return
    lock_path = Path(reports_root).resolve() / _SCHEDULE_LOCK_FILENAME
    with lock_path.open("a", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        cfg = _load_schedule_merged(reports_root, bench, kit, task_root=task_root)
        routines = routine_suite_targets(task_root, kit, bench=bench)
        valid_ids = [item["id"] for item in routines]
        valid_set = set(valid_ids)
        current = [tid for tid in (cfg.get("targets") or []) if tid in valid_set]
        if removed_target_id:
            current = [tid for tid in current if tid != removed_target_id]
        if added_target_id and added_target_id in valid_set and added_target_id not in current:
            current.append(added_target_id)
        fallback_ids = [t["id"] for t in available_daily_targets(kit) if t.get("enabled")]
        cfg["targets"] = current or valid_ids or fallback_ids
        if not valid_ids:
            cfg["enabled"] = False
        _write_json_atomic(sched_file, cfg)


def get_daily_schedule(
    reports_root: Path,
    bench: Path,
    kit: Path,
    *,
    task_root: Path | None = None,
    sut_revision_sha: str = "",
    include_cron_check: bool = True,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    reports_root = Path(reports_root).resolve()
    bench = Path(bench).resolve()
    kit = Path(kit).resolve()
    preloaded = available_daily_targets(kit, task_root=task_root, bench=bench)
    cfg = _load_schedule_merged(reports_root, bench, kit, task_root=task_root, preloaded_targets=preloaded)
    defaults = get_trigger_defaults(
        reports_root,
        bench,
        kit,
        task_root=task_root,
        sut_revision_sha=sut_revision_sha,
        preloaded_targets=preloaded,
    )
    return {
        **cfg,
        "next_trigger_at": compute_next_trigger(cfg, now_dt=now_dt),
        "host_cron_detected": detect_host_daily_cron() if include_cron_check else False,
        **defaults,
    }


def save_daily_schedule(
    reports_root: Path,
    bench: Path,
    kit: Path,
    payload: Mapping[str, Any],
    *,
    task_root: Path | None = None,
    allow_local: bool = False,
    sut_revision_sha: str = "",
    include_cron_check: bool = True,
) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("请求体必须是对象")
    reports_root = Path(reports_root).resolve()
    bench = Path(bench).resolve()
    kit = Path(kit).resolve()
    reports_root.mkdir(parents=True, exist_ok=True)

    available = available_daily_targets(kit, task_root=task_root, bench=bench)
    available_ids = {item["id"] for item in available}

    enabled = payload.get("enabled")
    if type(enabled) is not bool:
        raise ValueError("enabled 必须为布尔值")

    trigger_at = str(payload.get("trigger_at") or "").strip()
    if not _CLOCK_HHMM_RE.fullmatch(trigger_at):
        raise ValueError("触发时间格式无效，应为 HH:MM（如 00:00）")

    raw_deadline = payload.get("deadline_at")
    if raw_deadline is None:
        deadline_at = _default_deadline_from_env(kit, bench)
    elif isinstance(raw_deadline, str):
        deadline_at = raw_deadline.strip()
        if deadline_at and not _CLOCK_HHMM_RE.fullmatch(deadline_at):
            raise ValueError("截止时间格式无效，应为 HH:MM（如 08:00），留空表示不限时")
    else:
        raise ValueError("截止时间必须为字符串")

    raw_targets = payload.get("targets")
    if not isinstance(raw_targets, list) or not all(isinstance(t, str) for t in raw_targets):
        raise ValueError("targets 必须为目标 ID 列表")
    selected_ids = list(dict.fromkeys(t.strip() for t in raw_targets if t.strip()))
    if not selected_ids:
        raise ValueError("请至少选择一个每日例行目标")
    unknown = [tid for tid in selected_ids if tid not in available_ids]
    if unknown:
        raise ValueError(f"未知的例行目标：{', '.join(unknown)}")

    sampling_preset = str(payload.get("sampling_preset") or "daily_422").strip()
    if sampling_preset not in SAMPLING_PRESETS:
        raise ValueError(f"未知的采样档位：{sampling_preset!r}")

    sut_mode = str(payload.get("sut_mode") or "local").strip()
    if sut_mode not in {"local", "branch", "mr"}:
        raise ValueError("sut_mode 必须为 local、branch 或 mr")

    if sut_mode == "local":
        sut_repo = ""
        sut_ref = ""
    else:
        raw_repo = str(payload.get("sut_repo") or "").strip()
        raw_ref = str(payload.get("sut_ref") or "").strip()
        if sut_mode == "mr" and not raw_ref:
            raise ValueError("PR 模式必须填写 PR 号（如 PR#559、!559）或 PR 链接")
        src_cfg = sut_source.normalize_sut_source(
            {"repo_url": "" if (sut_mode == "mr" and re.match(r"^https?://", raw_ref, re.I)) else raw_repo, "ref": raw_ref},
            allow_local=allow_local,
        )
        sut_repo = src_cfg["repo_url"]
        sut_ref = src_cfg["ref"]

    update_kit = payload.get("update_kit", True)
    update_sut = payload.get("update_sut", False)
    update_competitors = payload.get("update_competitors", True)
    for name, val in (
        ("update_kit", update_kit),
        ("update_sut", update_sut),
        ("update_competitors", update_competitors),
    ):
        if type(val) is not bool:
            raise ValueError(f"{name} 必须为布尔值")

    raw_grace = payload.get("misfire_grace_minutes", 15)
    if type(raw_grace) is not int or not 1 <= raw_grace <= 120:
        raise ValueError("misfire_grace_minutes 必须是 1 至 120 的整数")

    lock_path = reports_root / _SCHEDULE_LOCK_FILENAME
    with lock_path.open("a", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        existing = _load_schedule_merged(reports_root, bench, kit, task_root=task_root)
        updated = {
            **existing,
            "enabled": enabled,
            "trigger_at": trigger_at,
            "timezone": "Asia/Shanghai",
            "deadline_at": deadline_at,
            "targets": selected_ids,
            "sampling_preset": sampling_preset,
            "sut_mode": sut_mode,
            "sut_repo": sut_repo,
            "sut_ref": sut_ref,
            "update_kit": update_kit,
            "update_sut": update_sut if sut_mode == "local" else False,
            "update_competitors": update_competitors,
            "misfire_grace_minutes": raw_grace,
        }
        _write_json_atomic(reports_root / _SCHEDULE_FILENAME, updated)

    return get_daily_schedule(
        reports_root,
        bench,
        kit,
        task_root=task_root,
        sut_revision_sha=sut_revision_sha,
        include_cron_check=include_cron_check,
    )


def check_and_run_scheduled_daily(
    reports_root: Path,
    bench: Path,
    kit: Path,
    sut: Path,
    *,
    task_root: Path | None = None,
    credential: str = "",
    allow_local: bool = False,
    now_dt: datetime | None = None,
    launcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate the persisted daily schedule once and trigger if within the daily window."""
    reports_root = Path(reports_root).resolve()
    bench = Path(bench).resolve()
    kit = Path(kit).resolve()
    sut = Path(sut).resolve()
    reports_root.mkdir(parents=True, exist_ok=True)

    current = (now_dt or datetime.now(SHANGHAI_TZ)).astimezone(SHANGHAI_TZ)
    today_str = current.strftime("%Y-%m-%d")

    lock_path = reports_root / _SCHEDULE_LOCK_FILENAME
    with lock_path.open("a", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        cfg = _load_schedule_merged(reports_root, bench, kit, task_root=task_root)
        if not cfg.get("enabled"):
            return {"triggered": False, "reason": "disabled"}
        if str(cfg.get("last_triggered_date") or "") == today_str:
            return {"triggered": False, "reason": "already_triggered_today"}

        match = _CLOCK_HHMM_RE.fullmatch(str(cfg.get("trigger_at") or "").strip())
        if not match:
            return {"triggered": False, "reason": "invalid_trigger_at"}
        trigger_dt = current.replace(
            hour=int(match.group(1)),
            minute=int(match.group(2)),
            second=0,
            microsecond=0,
        )
        grace = max(1, min(120, int(cfg.get("misfire_grace_minutes") or 15)))
        if current < trigger_dt:
            return {"triggered": False, "reason": "before_window"}
        if current > trigger_dt + timedelta(minutes=grace):
            return {"triggered": False, "reason": "past_grace_window"}

        # Persist today's watermark BEFORE launching to prevent duplicate runs across restarts.
        cfg["last_triggered_date"] = today_str
        cfg["last_triggered_at"] = current.isoformat(timespec="seconds")
        cfg["last_status"] = "launching"
        cfg["last_message"] = ""
        _write_json_atomic(reports_root / _SCHEDULE_FILENAME, cfg)

        sut_mode = str(cfg.get("sut_mode") or "local")
        launch_payload = {
            "targets": list(cfg.get("targets") or []),
            "sampling_preset": str(cfg.get("sampling_preset") or "daily_422"),
            "deadline_at": str(cfg.get("deadline_at") or ""),
            "sut_repo": "" if sut_mode == "local" else str(cfg.get("sut_repo") or ""),
            "sut_ref": "" if sut_mode == "local" else str(cfg.get("sut_ref") or ""),
            "update_kit": bool(cfg.get("update_kit", True)),
            "update_sut": bool(cfg.get("update_sut", False)) if sut_mode == "local" else False,
            "update_competitors": bool(cfg.get("update_competitors", True)),
        }
        run_fn = launcher or start_daily_run
        try:
            res = run_fn(
                reports_root,
                bench,
                kit,
                sut,
                launch_payload,
                task_root=task_root,
                triggered_by="daily-schedule",
                trigger_source="daily_schedule",
                credential=credential,
                allow_local=allow_local,
            )
        except Conflict as exc:
            cfg["last_status"] = "skipped_busy"
            cfg["last_message"] = str(exc)[:300]
            _write_json_atomic(reports_root / _SCHEDULE_FILENAME, cfg)
            return {"triggered": False, "reason": "busy", "message": cfg["last_message"]}
        except Exception as exc:
            cfg["last_status"] = "error"
            cfg["last_message"] = str(exc)[:300]
            _write_json_atomic(reports_root / _SCHEDULE_FILENAME, cfg)
            return {"triggered": False, "reason": "error", "message": cfg["last_message"]}

        cfg["last_status"] = "started"
        cfg["last_batch_id"] = str(res.get("batch_id") or "")
        cfg["last_task_ids"] = list(res.get("task_ids") or [])
        cfg["last_message"] = ""
        _write_json_atomic(reports_root / _SCHEDULE_FILENAME, cfg)
        return {"triggered": True, "batch_id": cfg["last_batch_id"], "task_ids": cfg["last_task_ids"]}


class DailyScheduler:
    """Lightweight daemon thread inside console.py that triggers the daily suite on schedule."""

    def __init__(
        self,
        reports_root: Path,
        bench: Path,
        kit: Path,
        sut: Path,
        *,
        task_root: Path | None = None,
        credential: str = "",
        allow_local: bool = False,
        poll_interval_seconds: float = 20.0,
    ) -> None:
        self.reports_root = Path(reports_root).resolve()
        self.bench = Path(bench).resolve()
        self.kit = Path(kit).resolve()
        self.sut = Path(sut).resolve()
        self.task_root = Path(task_root).resolve() if task_root is not None else None
        self.credential = credential
        self.allow_local = allow_local
        self.poll_interval_seconds = max(1.0, float(poll_interval_seconds))
        self._stop = Event()
        self._thread: Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = Thread(target=self._loop, name="mem2-daily-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                result = check_and_run_scheduled_daily(
                    self.reports_root,
                    self.bench,
                    self.kit,
                    self.sut,
                    task_root=self.task_root,
                    credential=self.credential,
                    allow_local=self.allow_local,
                )
                if result.get("triggered"):
                    print(
                        f"[daily-scheduler] triggered batch={result.get('batch_id')} "
                        f"tasks={len(result.get('task_ids') or [])}",
                        flush=True,
                    )
                elif result.get("reason") in {"busy", "error"}:
                    print(
                        f"[daily-scheduler] {result.get('reason')}: {result.get('message')}",
                        flush=True,
                    )
            except Exception as exc:
                print(f"[daily-scheduler] unexpected loop error: {exc}", flush=True)
            self._stop.wait(self.poll_interval_seconds)


# ---------------------------------------------------------------------------
# Unified daily/suite batch listing & detail APIs (for #/tasks & #/suite/<id>)
# ---------------------------------------------------------------------------

def is_smoke_or_mini_run(run_name: str, selection_key: str = "", planned: Any = None) -> bool:
    """Return True for smoke/mini/single-question runs that must not pollute formal daily trend."""
    rname = (run_name or "").strip().lower()
    if rname.endswith(("__smoke", "-smoke", "__mini8", "-mini8")):
        return True
    skey = (selection_key or "").strip().lower()
    if skey:
        if any(tok in skey for tok in ("smoke", "mini", "console-one", "one-", "targeted", "custom")):
            return True
        if skey.startswith("daily"):
            return False
    if isinstance(planned, int) and 0 < planned <= 16:
        return True
    return False


def _linked_console_tasks_map(task_root: Path | None) -> dict[tuple[str, str], dict[str, str]]:
    """Map `(daily_batch_id, daily_target_id_or_run_dir)` -> `{task_id, trigger_source, created_by}`."""
    mapping: dict[tuple[str, str], dict[str, str]] = {}
    if task_root is None:
        return mapping
    root = Path(task_root)
    if not root.is_dir():
        return mapping
    for tfile in root.glob("*/task.json"):
        doc = _read_json_safe(tfile)
        if not isinstance(doc, dict):
            continue
        batch_id = str(doc.get("daily_batch_id") or "").strip()
        target_id = str(doc.get("daily_target_id") or "").strip()
        run_dir = str(doc.get("daily_run_dir") or "").strip()
        task_id = str(doc.get("id") or tfile.parent.name).strip()
        if not (batch_id and task_id):
            continue
        info = {
            "task_id": task_id,
            "trigger_source": str(doc.get("trigger_source") or ""),
            "created_by": str(doc.get("created_by") or ""),
            "routine_config_id": str(doc.get("routine_config_id") or ""),
            "system_profile_id": str(doc.get("system_profile_id") or ""),
            "sampling_preset": str(doc.get("daily_sampling_preset") or ""),
            "is_sweep": bool(doc.get("daily_is_sweep", False)),
            "planned": doc.get("planned"),
            "ended": str(doc.get("ended") or ""),
        }
        if target_id:
            mapping[(batch_id, target_id)] = info
        if run_dir:
            mapping[(batch_id, run_dir)] = info
        run_link = tfile.parent / "run"
        if run_link.is_symlink():
            link_name = run_link.resolve(strict=False).name
            if link_name:
                mapping.setdefault((batch_id, link_name), info)
    return mapping


def _report_summary_cache_locator(resolved_report: Path) -> tuple[Path, str] | None:
    """Return `(cache_file, relative_key)` for reports under `<reports_root>/<batch>/<run>/daily_eval_report.json`."""
    if len(resolved_report.parents) >= 3 and _DATE_DIR_RE.fullmatch(resolved_report.parents[1].name):
        cache_file = resolved_report.parents[2] / _REPORT_SUMMARY_CACHE_FILENAME
        rel_key = f"{resolved_report.parents[1].name}/{resolved_report.parent.name}/{resolved_report.name}"
        return cache_file, rel_key
    return None


def _load_disk_summary_bucket_locked(cache_file: Path) -> dict[str, dict[str, Any]]:
    key = str(cache_file)
    sig = _stat_sig_safe(cache_file)
    state = _REPORT_SUMMARY_DISK_CACHE.get(key)
    if state is not None and state.get("sig") == sig:
        return state["entries"]
    entries: dict[str, dict[str, Any]] = {}
    if sig != (0, 0):
        raw = _read_json_safe(cache_file)
        if isinstance(raw, dict) and raw.get("schema_version") == _REPORT_SUMMARY_CACHE_SCHEMA:
            raw_entries = raw.get("entries")
            if isinstance(raw_entries, dict):
                for rk, rv in raw_entries.items():
                    if (
                        isinstance(rk, str)
                        and isinstance(rv, dict)
                        and isinstance(rv.get("mtime_ns"), int)
                        and isinstance(rv.get("size"), int)
                        and isinstance(rv.get("summary"), dict)
                    ):
                        entries[rk] = rv
    _REPORT_SUMMARY_DISK_CACHE[key] = {"sig": sig, "entries": entries}
    return entries


def _lookup_disk_report_summary(resolved_report: Path, mtime_ns: int, size: int) -> dict[str, Any] | None:
    locator = _report_summary_cache_locator(resolved_report)
    if locator is None:
        return None
    cache_file, rel_key = locator
    with _REPORT_SUMMARY_CACHE_LOCK:
        entries = _load_disk_summary_bucket_locked(cache_file)
        hit = entries.get(rel_key)
        if hit is not None and hit.get("mtime_ns") == mtime_ns and hit.get("size") == size:
            return hit["summary"]
    return None


def _store_disk_report_summary(
    resolved_report: Path,
    mtime_ns: int,
    size: int,
    summary: dict[str, Any],
) -> None:
    locator = _report_summary_cache_locator(resolved_report)
    if locator is None:
        return
    cache_file, rel_key = locator
    with _REPORT_SUMMARY_CACHE_LOCK:
        entries = _load_disk_summary_bucket_locked(cache_file)
        entries[rel_key] = {"mtime_ns": mtime_ns, "size": size, "summary": summary}
        if len(entries) > _REPORT_SUMMARY_CACHE_MAX_ENTRIES:
            keep = sorted(entries.keys(), reverse=True)[:_REPORT_SUMMARY_CACHE_MAX_ENTRIES]
            entries = {k: entries[k] for k in keep}
            _REPORT_SUMMARY_DISK_CACHE[str(cache_file)]["entries"] = entries
        try:
            _write_json_atomic(
                cache_file,
                {"schema_version": _REPORT_SUMMARY_CACHE_SCHEMA, "entries": entries},
            )
            _REPORT_SUMMARY_DISK_CACHE[str(cache_file)]["sig"] = _stat_sig_safe(cache_file)
        except OSError:
            pass


@lru_cache(maxsize=2048)
def _read_daily_report_summary_cached(
    report_path_str: str,
    mtime_ns: int,
    size: int,
) -> dict[str, Any]:
    """Parse only summary sections of a multi-MB `daily_eval_report.json` once per file version."""
    resolved_report = Path(report_path_str)
    disk_hit = _lookup_disk_report_summary(resolved_report, mtime_ns, size)
    if disk_hit is not None:
        return disk_hit
    doc = _read_json_safe(resolved_report)
    if not isinstance(doc, dict):
        return {}
    s1 = doc.get("1_test_subject") if isinstance(doc.get("1_test_subject"), dict) else {}
    s2 = doc.get("2_config_group") if isinstance(doc.get("2_config_group"), dict) else {}
    s3 = doc.get("3_question_results_and_accuracy") if isinstance(doc.get("3_question_results_and_accuracy"), dict) else {}
    s4 = doc.get("4_question_token_usage_by_stage") if isinstance(doc.get("4_question_token_usage_by_stage"), dict) else {}
    s5 = doc.get("5_question_duration_by_stage") if isinstance(doc.get("5_question_duration_by_stage"), dict) else {}
    s6 = doc.get("6_cache_hit_rate_stats") if isinstance(doc.get("6_cache_hit_rate_stats"), dict) else {}
    summary = {
        "1_test_subject": s1,
        "2_config_group": s2,
        "3_question_results_and_accuracy": {
            "overall_accuracy": s3.get("overall_accuracy") if isinstance(s3.get("overall_accuracy"), dict) else {},
            "primary_cutoff": s3.get("primary_cutoff"),
        },
        "4_question_token_usage_by_stage": {
            "totals_by_stage": s4.get("totals_by_stage") if isinstance(s4.get("totals_by_stage"), dict) else {},
        },
        "5_question_duration_by_stage": {
            "latency_profile": s5.get("latency_profile") if isinstance(s5.get("latency_profile"), dict) else {},
        },
        "6_cache_hit_rate_stats": s6,
    }
    _store_disk_report_summary(resolved_report, mtime_ns, size, summary)
    return summary


def read_daily_report_summary(report_path: Path) -> dict[str, Any]:
    """Read compact summary sections for a `daily_eval_report.json`, deduplicating symlinks."""
    try:
        resolved = report_path.resolve()
        st = resolved.stat()
    except OSError:
        return {}
    return _read_daily_report_summary_cached(str(resolved), st.st_mtime_ns, st.st_size)


def _build_batch_target_entry(
    batch_id: str,
    target_dir: Path,
    *,
    suite_active: bool,
    linked_map: dict[tuple[str, str], dict[str, str]],
    routine_by_key: Mapping[str, str] | None = None,
    profile_by_key: Mapping[str, str] | None = None,
    preinspected: Mapping[str, Any] | None = None,
    suite_index_entry: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    run_name = target_dir.name
    report_path = target_dir / "daily_eval_report.json"
    report_doc = read_daily_report_summary(report_path) if report_path.is_file() else {}
    spec_doc = _read_json_safe(target_dir / "run-spec.json")
    spec_doc = spec_doc if isinstance(spec_doc, dict) else {}
    status_doc = _read_json_safe(target_dir / "run-status.json")
    status_doc = status_doc if isinstance(status_doc, dict) else {}

    s1 = report_doc.get("1_test_subject") if isinstance(report_doc.get("1_test_subject"), dict) else {}
    s2 = report_doc.get("2_config_group") if isinstance(report_doc.get("2_config_group"), dict) else {}
    s3 = report_doc.get("3_question_results_and_accuracy") if isinstance(report_doc.get("3_question_results_and_accuracy"), dict) else {}
    s4 = report_doc.get("4_question_token_usage_by_stage") if isinstance(report_doc.get("4_question_token_usage_by_stage"), dict) else {}
    s5 = report_doc.get("5_question_duration_by_stage") if isinstance(report_doc.get("5_question_duration_by_stage"), dict) else {}
    s6 = report_doc.get("6_cache_hit_rate_stats") if isinstance(report_doc.get("6_cache_hit_rate_stats"), dict) else {}
    acc = s3.get("overall_accuracy") if isinstance(s3.get("overall_accuracy"), dict) else {}
    sel = s1.get("selection") if isinstance(s1.get("selection"), dict) else {}
    lp = s5.get("latency_profile") if isinstance(s5.get("latency_profile"), dict) else {}
    lr = lp.get("retrieval") if isinstance(lp.get("retrieval"), dict) else {}
    lw = lp.get("write") if isinstance(lp.get("write"), dict) else {}
    le = lp.get("user_e2e") if isinstance(lp.get("user_e2e"), dict) else {}
    tot = s4.get("totals_by_stage") if isinstance(s4.get("totals_by_stage"), dict) else {}

    spec_subj = spec_doc.get("subject") if isinstance(spec_doc.get("subject"), dict) else {}
    spec_cg = spec_doc.get("config_group") if isinstance(spec_doc.get("config_group"), dict) else {}

    subject_id = str(s1.get("subject_id") or spec_subj.get("subject_id") or "").strip()
    if not subject_id and "__" in run_name:
        subject_id = run_name.split("__", 1)[0]
    subject_name = str(s1.get("subject_name") or spec_subj.get("subject_name") or subject_id or run_name)
    config_group = str(s2.get("config_group") or spec_cg.get("name") or "").strip()
    if not config_group and "__" in run_name:
        parts = run_name.split("__")
        if len(parts) >= 2:
            config_group = parts[1]

    subj_for_official = s1 or spec_subj
    is_official_main = sut_source.is_report_official_main(subj_for_official) if subj_for_official else True
    repo_url = str(s1.get("sut_repo") or s1.get("repository") or spec_subj.get("sut_repo") or spec_subj.get("repository") or "").strip()
    sut_ref = str(s1.get("ref") or s1.get("sut_branch") or spec_subj.get("ref") or spec_subj.get("sut_branch") or "").strip()
    sut_mr = str(s1.get("sut_mr") or spec_subj.get("sut_mr") or "").strip()
    commit = str(s1.get("commit") or spec_subj.get("commit") or "").strip()
    selection_key = str(sel.get("selection_key") or "").strip()
    cutoff = s2.get("primary_cutoff") or s3.get("primary_cutoff") or spec_cg.get("primary_cutoff")

    has_report = report_path.is_file()
    has_html = (target_dir / "daily_eval_report.html").is_file()
    has_md = (target_dir / "daily_eval_report.md").is_file()

    locked = _is_file_locked(target_dir / ".daily-run.lock")
    raw_state = str(status_doc.get("state") or "").strip().lower()
    competitor_active = (
        suite_active
        and not locked
        and not has_report
        and raw_state in {"", "running", "preflight"}
        and (
            (target_dir / "scores").is_dir()
            or (target_dir / "retrieval").is_dir()
            or (target_dir / "identity.json").is_file()
        )
    )
    is_running = locked or (suite_active and raw_state in {"preflight", "running"}) or competitor_active

    if preinspected is not None and (is_running or not has_report):
        jobs = dict(preinspected.get("jobs") or {})
    else:
        jobs = _read_job_progress(target_dir, allow_dir_cache=not is_running) if (is_running or not has_report) else {}
    planned = acc.get("planned_questions")
    succeeded = acc.get("succeeded_questions")
    if planned is None and jobs.get("query_eval"):
        planned = jobs["query_eval"].get("total")
    if succeeded is None and jobs.get("query_eval"):
        succeeded = jobs["query_eval"].get("succeeded")

    score = acc.get("overall_mean_score_percent")
    if is_running:
        status = "running"
    elif has_report:
        if isinstance(planned, int) and planned > 0 and isinstance(succeeded, int) and succeeded < planned:
            status = "interrupted"
        else:
            status = "succeeded"
    elif raw_state == "failed":
        status = "failed"
    elif suite_active:
        status = "queued"
    else:
        status = "interrupted"

    cache_summary = _cache_summary_from_report_section(s6)
    if not cache_summary and is_running:
        cache_summary = (
            dict(preinspected.get("cache") or {})
            if preinspected is not None
            else _read_cache_summary(target_dir)
        )

    is_smoke = is_smoke_or_mini_run(run_name, selection_key, planned)
    is_formal_daily = bool(is_official_main and not is_smoke)
    linked = linked_map.get((batch_id, run_name)) or {}
    group_key = f"{subject_id}__{config_group}" if (subject_id and config_group) else run_name
    target_id_val = str(spec_doc.get("target_id") or group_key)
    routine_cfg_id = (
        linked.get("routine_config_id")
        or (routine_by_key or {}).get(group_key)
        or (routine_by_key or {}).get(target_id_val)
        or (routine_by_key or {}).get(run_name)
        or ""
    )

    profile_id_val = (
        linked.get("system_profile_id")
        or (profile_by_key or {}).get(group_key)
        or (profile_by_key or {}).get(target_id_val)
        or (profile_by_key or {}).get(run_name)
        or ""
    )

    started_at_val = _resolve_target_started_at(target_dir, s1, status_doc, is_running=is_running)
    finished_at_val = _resolve_target_finished_at(
        target_dir,
        s1,
        status_doc,
        is_running=is_running,
        started_at=started_at_val,
        suite_index_entry=suite_index_entry,
        linked_ended=str(linked.get("ended") or ""),
    )

    return {
        "batch_id": batch_id,
        "run_name": run_name,
        "run_dir": f"{batch_id}/{run_name}",
        "target_id": target_id_val,
        "group_key": group_key,
        "subject_id": subject_id or "agent_memory",
        "subject_name": subject_name,
        "config_group": config_group,
        "repository": repo_url,
        "repo_label": sut_source.short_repo_label(repo_url) if repo_url else "",
        "sut_ref": sut_ref,
        "sut_mr": sut_mr,
        "is_official_main": is_official_main,
        "is_smoke": is_smoke,
        "is_formal_daily": is_formal_daily,
        "commit": commit[:12],
        "selection_key": selection_key,
        "cutoff": cutoff,
        "status": status,
        "is_running": is_running,
        "started_at": started_at_val,
        "finished_at": finished_at_val,
        "note": str(status_doc.get("note") or ""),
        "score": score,
        "succeeded": succeeded,
        "planned": planned,
        "jobs": jobs,
        "cache": cache_summary,
        "ret_p50_ms": (lr.get("net_ms") or {}).get("p50"),
        "ret_p95_ms": (lr.get("net_ms") or {}).get("p95"),
        "write_p50_ms": (lw.get("add_ack_ms") or {}).get("p50"),
        "e2e_p50_s": (le.get("net_seconds") or {}).get("p50"),
        "llm_total_tokens": (tot.get("all_llm") or {}).get("total_tokens"),
        "llm_logical_tokens": (tot.get("all_llm") or {}).get("logical_total_tokens"),
        "has_report": has_report,
        "has_html": has_html,
        "has_md": has_md,
        "html_url": f"/daily-reports/{batch_id}/{run_name}/daily_eval_report.html" if has_html else "",
        "json_url": f"/daily-reports/{batch_id}/{run_name}/daily_eval_report.json" if has_report else "",
        "md_url": f"/daily-reports/{batch_id}/{run_name}/daily_eval_report.md" if has_md else "",
        "console_task_id": linked.get("task_id", ""),
        "routine_config_id": routine_cfg_id,
        "profile_id": profile_id_val,
        "linked_trigger_source": linked.get("trigger_source", ""),
        "linked_created_by": linked.get("created_by", ""),
        "linked_sampling_preset": linked.get("sampling_preset", ""),
        "linked_is_sweep": bool(linked.get("is_sweep", False)),
    }


def _dedupe_batch_targets(entries: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Keep the primary latest/valid run per `(subject_id, config_group)` and collapse same-day reruns."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for item in entries:
        key = item["group_key"]
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(item)

    def _rank(item: dict[str, Any]) -> tuple[int, int, int, str, str]:
        return (
            1 if item.get("is_running") else 0,
            1 if (item.get("has_report") and not item.get("is_smoke")) else 0,
            1 if item.get("has_report") else 0,
            str(item.get("finished_at") or item.get("started_at") or ""),
            str(item.get("run_name") or ""),
        )

    primary: list[dict[str, Any]] = []
    archived: list[dict[str, Any]] = []
    for key in order:
        bucket = grouped[key]
        if len(bucket) == 1:
            primary.append(bucket[0])
            continue
        ranked = sorted(bucket, key=_rank, reverse=True)
        primary.append(ranked[0])
        archived.extend(ranked[1:])
    return primary, archived


def _batch_sort_and_aggregate(
    batch_id: str,
    batch_dir: Path | None,
    *,
    is_active: bool,
    active_status: dict[str, Any],
    suite_targets_by_id: dict[str, dict[str, Any]],
    linked_map: dict[tuple[str, str], dict[str, str]],
) -> dict[str, Any]:
    routine_by_key: dict[str, str] = {}
    profile_by_key: dict[str, str] = {}
    for tid_k, spec_v in suite_targets_by_id.items():
        rtid = str(spec_v.get("task_id") or "")
        if rtid:
            routine_by_key[tid_k] = rtid
            if spec_v.get("output_dir"):
                routine_by_key[str(spec_v["output_dir"])] = rtid
        pid = str(spec_v.get("profile_id") or "")
        if pid:
            profile_by_key[tid_k] = pid
            if spec_v.get("output_dir"):
                profile_by_key[str(spec_v["output_dir"])] = pid

    preinspected_map = (
        {
            str(row.get("run_name") or ""): row
            for row in (active_status.get("targets") or [])
            if isinstance(row, Mapping) and row.get("run_name")
        }
        if is_active
        else {}
    )
    suite_index_entries = _read_suite_index_entries(batch_dir)
    raw_entries: list[dict[str, Any]] = []
    if batch_dir is not None and batch_dir.is_dir():
        for sub in sorted(batch_dir.iterdir(), key=lambda p: p.name):
            if not sub.is_dir() or sub.name.startswith((".", "_")):
                continue
            if not (
                (sub / "daily_eval_report.json").is_file()
                or (sub / "run-status.json").is_file()
                or (sub / "run-spec.json").is_file()
                or (sub / ".daily-run.lock").is_file()
                or (sub / "scores").is_dir()
                or (sub / "retrieval").is_dir()
            ):
                continue
            raw_entries.append(
                _build_batch_target_entry(
                    batch_id,
                    sub,
                    suite_active=is_active,
                    linked_map=linked_map,
                    routine_by_key=routine_by_key,
                    profile_by_key=profile_by_key,
                    preinspected=preinspected_map.get(sub.name),
                    suite_index_entry=suite_index_entries.get(sub.name),
                )
            )

    # For active batches, append planned targets that haven't created directories yet as `queued`.
    if is_active:
        seen_ids = {e["target_id"] for e in raw_entries} | {e["run_name"] for e in raw_entries}
        active_preset = str(active_status.get("sampling_preset") or "daily_422")
        active_src = str(active_status.get("trigger_source") or "")
        default_planned = 8 if active_preset == "smoke_8" else 422
        for tid in active_status.get("planned_targets") or []:
            if tid in seen_ids:
                continue
            meta = suite_targets_by_id.get(tid) or {}
            linked = linked_map.get((batch_id, tid)) or {}
            linked_planned = linked.get("planned")
            meta_planned = meta.get("planned")
            if isinstance(linked_planned, int) and linked_planned > 0:
                target_planned = linked_planned
            elif active_preset not in {"targeted", "custom"} and isinstance(meta_planned, int) and meta_planned > 0:
                target_planned = meta_planned
            else:
                target_planned = default_planned
            raw_entries.append(
                {
                    "batch_id": batch_id,
                    "run_name": tid,
                    "run_dir": f"{batch_id}/{tid}",
                    "target_id": tid,
                    "group_key": tid,
                    "subject_id": str(meta.get("subject_id") or "agent_memory"),
                    "subject_name": str(meta.get("subject_name") or tid),
                    "config_group": str(meta.get("config_group") or ""),
                    "repository": "",
                    "repo_label": "",
                    "sut_ref": "",
                    "sut_mr": "",
                    "is_official_main": bool(active_status.get("is_official_main", True)) and active_src != "profile_suite",
                    "is_smoke": active_preset == "smoke_8",
                    "is_formal_daily": (
                        bool(active_status.get("is_official_main", True))
                        and active_preset != "smoke_8"
                        and active_src != "profile_suite"
                    ),
                    "commit": "",
                    "selection_key": "",
                    "cutoff": meta.get("primary_cutoff") or 50,
                    "status": "queued",
                    "is_running": False,
                    "started_at": "",
                    "finished_at": "",
                    "note": "",
                    "score": None,
                    "succeeded": 0,
                    "planned": target_planned,
                    "jobs": {},
                    "cache": {},
                    "ret_p50_ms": None,
                    "ret_p95_ms": None,
                    "write_p50_ms": None,
                    "e2e_p50_s": None,
                    "llm_total_tokens": None,
                    "llm_logical_tokens": None,
                    "has_report": False,
                    "has_html": False,
                    "has_md": False,
                    "html_url": "",
                    "json_url": "",
                    "md_url": "",
                    "console_task_id": linked.get("task_id", ""),
                    "profile_id": str(linked.get("system_profile_id") or meta.get("profile_id") or ""),
                    "linked_trigger_source": linked.get("trigger_source", ""),
                    "linked_created_by": linked.get("created_by", ""),
                    "linked_sampling_preset": linked.get("sampling_preset", ""),
                    "linked_is_sweep": bool(linked.get("is_sweep", False)),
                }
            )

    primary_targets, archived_runs = _dedupe_batch_targets(raw_entries)

    # Order targets cleanly: baseline_top50 first, then agent_memory, then competitors.
    def _target_order(item: dict[str, Any]) -> tuple[int, str]:
        if item["subject_id"] == "agent_memory" and item["config_group"] == "baseline_top50":
            return (0, item["run_name"])
        if item["subject_id"] == "agent_memory":
            return (1, item["run_name"])
        return (2, item["run_name"])

    primary_targets.sort(key=_target_order)

    # Derive batch-level flags, source, timing, and summary metrics.
    agent_targets = [t for t in primary_targets if t["subject_id"] == "agent_memory"]
    linked_is_sweep = any(bool(t.get("linked_is_sweep")) for t in primary_targets)
    linked_preset = next((str(t.get("linked_sampling_preset") or "") for t in primary_targets if t.get("linked_sampling_preset")), "")
    if is_active:
        is_official_main = bool(active_status.get("is_official_main", True))
        sampling_preset = str(active_status.get("sampling_preset") or linked_preset or "daily_422")
        sut_info = dict(active_status.get("sut_source") or {})
        triggered_by = str(active_status.get("triggered_by") or "")
        linked_src = next((t["linked_trigger_source"] for t in primary_targets if t.get("linked_trigger_source")), "")
        trigger_source = (
            str(active_status.get("trigger_source") or "").strip()
            or linked_src
            or (
                "daily_schedule"
                if triggered_by in {"daily", "daily-schedule"}
                else ("daily_manual" if active_status.get("can_stop") else "cron/cli")
            )
        )
        is_sweep = bool(active_status.get("is_sweep", False)) or linked_is_sweep
    else:
        linked_src = next((t["linked_trigger_source"] for t in primary_targets if t.get("linked_trigger_source")), "")
        linked_by = next((t["linked_created_by"] for t in primary_targets if t.get("linked_created_by")), "")
        is_official_main = (
            False
            if linked_src == "profile_suite"
            else (all(t["is_official_main"] for t in agent_targets) if agent_targets else True)
        )
        all_smoke = bool(primary_targets) and all(t["is_smoke"] for t in primary_targets)
        sampling_preset = linked_preset or ("smoke_8" if all_smoke else "daily_422")
        src_t = agent_targets[0] if agent_targets else (primary_targets[0] if primary_targets else {})
        repo = str(src_t.get("repository") or sut_source.OFFICIAL_SUT_REPO)
        sut_info = {
            "repo_url": repo,
            "repo_label": sut_source.short_repo_label(repo),
            "ref": str(src_t.get("sut_ref") or ""),
            "sut_mr": str(src_t.get("sut_mr") or ""),
            "commit": str(src_t.get("commit") or ""),
            "short_commit": str(src_t.get("commit") or "")[:12],
        }
        trigger_source = linked_src or ("daily_schedule" if is_official_main else "daily_manual")
        triggered_by = linked_by or ("daily-schedule" if trigger_source == "daily_schedule" else "daily")
        is_sweep = linked_is_sweep

    if trigger_source == "profile_suite":
        is_official_main = False
    is_smoke = sampling_preset == "smoke_8" or (
        sampling_preset not in {"targeted", "custom"}
        and bool(primary_targets)
        and all(t["is_smoke"] for t in primary_targets)
    )
    is_formal_daily = bool(is_official_main and not is_smoke and trigger_source != "profile_suite")
    kind = "daily_routine" if is_formal_daily else "custom_suite"

    completed_targets = sum(1 for t in primary_targets if t["status"] == "succeeded")
    report_count = sum(1 for t in primary_targets if t["has_report"])
    if is_active:
        batch_status = "running"
    elif primary_targets and completed_targets == len(primary_targets):
        batch_status = "succeeded"
    elif report_count > 0:
        batch_status = "interrupted"
    elif any(t["status"] == "failed" for t in primary_targets):
        batch_status = "failed"
    else:
        batch_status = "interrupted"

    primary_target = next(
        (t for t in primary_targets if t["subject_id"] == "agent_memory" and t["config_group"] == "baseline_top50" and t["score"] is not None),
        next((t for t in primary_targets if t["score"] is not None), None),
    )
    primary_score = primary_target["score"] if primary_target else None
    primary_label = (
        f"{primary_target['subject_name']} ({primary_target['config_group']})"
        if primary_target and primary_target.get("config_group")
        else (primary_target["subject_name"] if primary_target else "")
    )

    started_times = sorted(t["started_at"] for t in primary_targets if t.get("started_at"))
    finished_times = sorted(t["finished_at"] for t in primary_targets if t.get("finished_at"))
    started_at = (active_status.get("started_at") if is_active else "") or (started_times[0] if started_times else "")
    ended_at = "" if is_active else (finished_times[-1] if finished_times else "")

    elapsed_seconds = active_status.get("elapsed_seconds") if is_active else None
    if elapsed_seconds is None and started_at and ended_at:
        s_ep = _parse_iso_epoch(started_at)
        e_ep = _parse_iso_epoch(ended_at)
        if s_ep is not None and e_ep is not None:
            elapsed_seconds = max(0, int(e_ep - s_ep))

    if is_active:
        batch_cache = active_status.get("cache") or {}
    else:
        lh = lt = eh = et = 0
        for t in primary_targets:
            c = t.get("cache") or {}
            if c.get("llm"):
                lh += int(c["llm"].get("hits") or 0)
                lt += int(c["llm"].get("total") or 0)
            if c.get("embedding"):
                eh += int(c["embedding"].get("hits") or 0)
                et += int(c["embedding"].get("total") or 0)
        batch_cache = {}
        if lt > 0:
            batch_cache["llm"] = {"hits": lh, "total": lt, "hit_rate_percent": round(100.0 * lh / lt, 1)}
        if et > 0:
            batch_cache["embedding"] = {"hits": eh, "total": et, "hit_rate_percent": round(100.0 * eh / et, 1)}

    has_summary = bool(batch_dir is not None and (batch_dir / "daily-summary.html").is_file())
    return {
        "batch_id": batch_id,
        "kind": kind,
        "status": batch_status,
        "active": is_active,
        "can_stop": bool(active_status.get("can_stop")) if is_active else False,
        "phase": str(active_status.get("phase") or "running") if is_active else batch_status,
        "is_official_main": is_official_main,
        "is_smoke": is_smoke,
        "is_sweep": is_sweep,
        "is_formal_daily": is_formal_daily,
        "sampling_preset": sampling_preset,
        "triggered_by": triggered_by,
        "trigger_source": trigger_source,
        "started_at": started_at,
        "ended_at": ended_at,
        "elapsed_seconds": elapsed_seconds,
        "deadline_at": str(active_status.get("deadline_at") or "") if is_active else "",
        "remaining_seconds": active_status.get("remaining_seconds") if is_active else None,
        "sut_source": sut_info,
        "has_summary": has_summary,
        "summary_url": f"/daily-reports/{batch_id}/daily-summary.html" if has_summary else "",
        "total_targets": len(primary_targets),
        "completed_targets": completed_targets,
        "report_count": report_count,
        "primary_score": primary_score,
        "primary_label": primary_label,
        "cache": batch_cache,
        "targets": primary_targets,
        "archived_runs": archived_runs,
    }


def list_daily_runs(
    reports_root: Path,
    bench: Path,
    kit: Path,
    *,
    task_root: Path | None = None,
    sut_revision_sha: str = "",
) -> dict[str, Any]:
    """Return unified list of active + historical daily/suite batches for `#/tasks` Tree Table."""
    reports_root = Path(reports_root).resolve()
    bench = Path(bench).resolve()
    kit = Path(kit).resolve()
    preloaded_targets = available_daily_targets(kit, task_root=task_root, bench=bench)
    active_status = get_daily_run_status(
        reports_root,
        bench,
        kit,
        task_root=task_root,
        sut_revision_sha=sut_revision_sha,
        preloaded_targets=preloaded_targets,
    )
    active_batch_id = str(active_status.get("batch_id") or "") if active_status.get("active") else ""
    suite_targets_by_id = {item["id"]: item for item in preloaded_targets}
    linked_map = _linked_console_tasks_map(task_root)

    seen_batches: set[str] = set()
    batches: list[dict[str, Any]] = []

    if active_batch_id:
        candidate = reports_root / active_batch_id
        batches.append(
            _batch_sort_and_aggregate(
                active_batch_id,
                candidate if candidate.is_dir() else None,
                is_active=True,
                active_status=active_status,
                suite_targets_by_id=suite_targets_by_id,
                linked_map=linked_map,
            )
        )
        seen_batches.add(active_batch_id)

    if reports_root.is_dir():
        for child in sorted(reports_root.iterdir(), key=lambda p: p.name, reverse=True):
            if not child.is_dir() or not _DATE_DIR_RE.fullmatch(child.name):
                continue
            if child.name in seen_batches:
                continue
            entry = _batch_sort_and_aggregate(
                child.name,
                child,
                is_active=False,
                active_status=active_status,
                suite_targets_by_id=suite_targets_by_id,
                linked_map=linked_map,
            )
            if entry["targets"] or entry["has_summary"]:
                batches.append(entry)
                seen_batches.add(child.name)

    return {
        "runs": batches,
        "active": active_status,
    }


def get_daily_run_detail(
    reports_root: Path,
    bench: Path,
    kit: Path,
    batch_id: str,
    *,
    task_root: Path | None = None,
    sut_revision_sha: str = "",
) -> dict[str, Any]:
    """Return full detail for one daily/suite batch (`#/suite/<batch_id>`)."""
    if not _DATE_DIR_RE.fullmatch(batch_id or ""):
        raise FileNotFoundError("无效的批次 ID")
    reports_root = Path(reports_root).resolve()
    bench = Path(bench).resolve()
    listing = list_daily_runs(
        reports_root,
        bench,
        kit,
        task_root=task_root,
        sut_revision_sha=sut_revision_sha,
    )
    runs = listing["runs"]
    idx = next((i for i, item in enumerate(runs) if item["batch_id"] == batch_id), None)
    if idx is None:
        raise FileNotFoundError(f"找不到批次 {batch_id}")

    detail = dict(runs[idx])
    older_official = [r for r in runs[idx + 1 :] if r.get("is_formal_daily")]

    enriched_targets: list[dict[str, Any]] = []
    for target in detail.get("targets") or []:
        t_copy = dict(target)
        prev_match = None
        if t_copy.get("has_report"):
            for prev_batch in older_official:
                cand = next(
                    (
                        pt
                        for pt in prev_batch.get("targets") or []
                        if pt.get("has_report")
                        and pt.get("group_key") == t_copy.get("group_key")
                        and pt.get("is_formal_daily")
                    ),
                    None,
                )
                if cand is not None:
                    prev_match = {
                        "batch_id": prev_batch["batch_id"],
                        "run_name": cand["run_name"],
                        "score": cand.get("score"),
                        "diff_url": f"/daily-diffs/{prev_batch['batch_id']}/{cand['run_name']}/{batch_id}/{t_copy['run_name']}",
                    }
                    break
        t_copy["prev_official_baseline"] = prev_match
        enriched_targets.append(t_copy)
    detail["targets"] = enriched_targets

    log_tail = ""
    if detail.get("active") and listing["active"].get("log_tail"):
        log_tail = listing["active"]["log_tail"]
    else:
        log_candidate = bench / "logs" / f"daily-console-{batch_id}.log"
        if log_candidate.is_file():
            log_tail = _tail_text(log_candidate)
    detail["log_tail"] = log_tail
    return detail
