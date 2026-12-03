"""Console-triggered daily routine execution, live monitoring, and graceful stop.

Shares `<reports_root>/.daily-suite.lock` with scheduled cron runs so manual console
triggers and nightly cron never collide, and reports live progress even for cron/CLI runs.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Thread
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import yaml

from . import sut_source
from .daily_console import Conflict, sut_revision


SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?$")
_CLOCK_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_RUN_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,40}$")
_STATE_FILENAME = ".active-daily-run.json"
_RECENT_SOURCES_FILENAME = ".daily-recent-sources.json"
_LAUNCH_LOCK_FILENAME = ".console-daily-launch.lock"
_CONSOLE_ACTIVE_LOCK_FILENAME = ".console-daily-active.lock"
_SUITE_LOCK_FILENAME = ".daily-suite.lock"

SAMPLING_PRESETS: dict[str, dict[str, str]] = {
    "daily_422": {
        "id": "daily_422",
        "label": "422 题正式日评",
        "description": "多数据集日评标准题池（422 题，与定时日评同池）",
        "rel_path": "template/evaluation/configs/multi_dataset_sampling.daily-422.yml",
    },
    "smoke_8": {
        "id": "smoke_8",
        "label": "8 题快速冒烟",
        "description": "4 数据集 × 2 题最小冒烟集（几分钟出结果）",
        "rel_path": "local-mini8/sampling.yml",
    },
}

_BASH_TRAMPOLINE = """set -euo pipefail
source "$_CONSOLE_LOCAL_ENV"
export MINI8_KIT="$_CONSOLE_MINI8_KIT"
export MINI8_REPORTS_ROOT="$_CONSOLE_MINI8_REPORTS_ROOT"
export DAILY_BENCH_ROOT="$_CONSOLE_DAILY_BENCH_ROOT"
if [[ "${_CONSOLE_UPDATE_KIT:-true}" == "true" && -d "$MINI8_KIT/.git" ]]; then
  echo "=== [$(date '+%F %T %Z')] Updating mem_test_kit ($MINI8_KIT) to latest ==="
  "$_CONSOLE_PYTHON" -B "$MINI8_KIT/local-mini8/daily_runner.py" update --skip-sut --skip-competitors --allow-stale-non-sut
fi
export MINI8_SUT="$_CONSOLE_MINI8_SUT"
export MINI8_SUT_REV="$_CONSOLE_MINI8_SUT_REV"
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


def _read_json_safe(path: Path) -> Any:
    if not path.is_file():
        return None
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
    for candidate in (
        kit / "local-mini8" / "local.env",
        bench / "mem_test_kit" / "local-mini8" / "local.env",
    ):
        if candidate.is_file():
            return candidate.resolve()
    return None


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


def get_trigger_defaults(
    reports_root: Path, bench: Path, kit: Path, *, sut_revision_sha: str = ""
) -> dict[str, Any]:
    """Return options for the `#/daily` trigger panel (targets, defaults, presets, recent forks)."""
    reports_root = Path(reports_root).resolve()
    bench = Path(bench).resolve()
    kit = Path(kit).resolve()
    return {
        "available_targets": daily_suite_targets(kit),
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


def _read_job_progress(run_dir: Path) -> dict[str, dict[str, int]]:
    db_path = run_dir / "runtime" / "run_store.sqlite3"
    progress: dict[str, dict[str, int]] = {}
    if db_path.is_file():
        uri = f"file:{db_path}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=0.5)
            try:
                rows = conn.execute(
                    "SELECT kind, status, COUNT(*) FROM evaluation_jobs GROUP BY kind, status"
                ).fetchall()
            finally:
                conn.close()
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
            return progress
        except sqlite3.Error:
            pass

    # Competitor fallback: inspect `scores/*/*/result.json` status and resolve planned count from sibling frozen dir.
    scores_dir = run_dir / "scores"
    retrieval_dir = run_dir / "retrieval"
    if scores_dir.is_dir() or retrieval_dir.is_dir():
        succeeded = failed = 0
        if scores_dir.is_dir():
            for res_path in scores_dir.glob("*/*/result.json"):
                doc = _read_json_safe(res_path)
                if not isinstance(doc, dict):
                    failed += 1
                    continue
                st = str(doc.get("status") or "").strip().lower()
                if st in {"succeeded", "ok", "passed"} or (not st and doc.get("score") is not None):
                    succeeded += 1
                else:
                    failed += 1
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


def _read_cache_summary(run_dir: Path) -> dict[str, Any]:
    event_files = _iter_cache_event_files(run_dir)
    if not event_files:
        return {}
    llm_hits = llm_total = 0
    embed_hits = embed_total = 0
    stages: dict[str, list[int]] = {}
    bytes_budget = 24 * 1024 * 1024
    bytes_read = 0
    for events_path in event_files:
        if bytes_read >= bytes_budget:
            break
        try:
            size = events_path.stat().st_size
            with events_path.open("rb") as handle:
                max_file = min(4 * 1024 * 1024, bytes_budget - bytes_read)
                if size > max_file:
                    handle.seek(size - max_file)
                    handle.readline()
                    bytes_read += max_file
                else:
                    bytes_read += size
                for raw_line in handle:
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
        except OSError:
            continue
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


def _inspect_target_dir(target_dir: Path, *, suite_active: bool = False) -> dict[str, Any]:
    status_doc = _read_json_safe(target_dir / "run-status.json")
    status_doc = status_doc if isinstance(status_doc, dict) else {}
    spec_doc = _read_json_safe(target_dir / "run-spec.json")
    spec_doc = spec_doc if isinstance(spec_doc, dict) else {}
    subj = spec_doc.get("subject") if isinstance(spec_doc.get("subject"), dict) else {}
    cg = spec_doc.get("config_group") if isinstance(spec_doc.get("config_group"), dict) else {}
    locked = _is_file_locked(target_dir / ".daily-run.lock")
    has_report = (target_dir / "daily_eval_report.html").is_file()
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
        "started_at": str(status_doc.get("started_at") or ""),
        "updated_at": str(status_doc.get("updated_at") or ""),
        "note": str(status_doc.get("note") or ""),
        "has_report": has_report,
        "jobs": _read_job_progress(target_dir),
        "cache": _read_cache_summary(target_dir),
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
    reports_root: Path, bench: Path, kit: Path, *, sut_revision_sha: str = ""
) -> dict[str, Any]:
    """Return active daily routine state, live job/cache metrics, countdown, and trigger defaults."""
    reports_root = Path(reports_root).resolve()
    bench = Path(bench).resolve()
    kit = Path(kit).resolve()

    active = _is_file_locked(reports_root / _SUITE_LOCK_FILENAME)
    raw_state = _read_json_safe(reports_root / _STATE_FILENAME)
    state = raw_state if isinstance(raw_state, dict) else {}
    console_pid = state.get("pgid") or state.get("pid")
    console_lock_held = _is_file_locked(reports_root / _CONSOLE_ACTIVE_LOCK_FILENAME)
    console_owned = active and console_lock_held and _pid_alive(console_pid)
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
        reports_root, bench, kit, sut_revision_sha=sut_revision_sha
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
        "sampling_preset": str(state.get("sampling_preset") or "daily_422") if console_owned else "daily_422",
        "planned_targets": list(state.get("targets") or []) if console_owned else [t["target_id"] for t in target_rows],
        "is_official_main": bool(state.get("is_official_main", True)) if console_owned else True,
        "sut_source": active_sut_source,
        "targets": target_rows,
        "cache": batch_cache,
        "log_tail": _tail_text(log_path) if console_owned else "",
        **defaults,
    }


def start_daily_run(
    reports_root: Path,
    bench: Path,
    kit: Path,
    sut: Path,
    payload: Mapping[str, Any],
    *,
    triggered_by: str = "",
    credential: str = "",
    allow_local: bool = False,
) -> dict[str, Any]:
    """Validate parameters, resolve isolated SUT checkout, and spawn detached daily_runner."""
    if not isinstance(payload, Mapping):
        raise ValueError("请求体必须是对象")

    reports_root = Path(reports_root).resolve()
    bench = Path(bench).resolve()
    kit = Path(kit).resolve()
    sut = Path(sut).resolve()
    reports_root.mkdir(parents=True, exist_ok=True)

    available = daily_suite_targets(kit)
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

    raw_deadline = payload.get("deadline_at")
    if raw_deadline is None:
        deadline_at = _default_deadline_from_env(kit, bench)
    elif isinstance(raw_deadline, str):
        deadline_at = raw_deadline.strip()
        if deadline_at and not _CLOCK_HHMM_RE.fullmatch(deadline_at):
            raise ValueError("截止时间格式无效，应为 HH:MM（如 08:00），留空表示不限时")
    else:
        raise ValueError("截止时间必须为字符串（HH:MM）")

    raw_preset = payload.get("sampling_preset", "daily_422")
    if not isinstance(raw_preset, str) or raw_preset not in SAMPLING_PRESETS:
        raise ValueError(f"未知的采样档位：{raw_preset!r}")
    sampling_preset = raw_preset
    sampling_config_path = (kit / SAMPLING_PRESETS[sampling_preset]["rel_path"]).resolve()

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
            raise Conflict("当前已有每日例行评测正在运行，请等待完成或先停止后再启动")

        if sut_source.is_custom_sut_source(src_cfg):
            resolved = sut_source.resolve_sut_source(
                bench,
                src_cfg["repo_url"],
                src_cfg["ref"],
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
        suite_config = run_kit / "local-mini8" / "daily_suite.yml"
        sampling_config_path = (run_kit / SAMPLING_PRESETS[sampling_preset]["rel_path"]).resolve()
        update_kit = bool(payload.get("update_kit", True))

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

        env = os.environ.copy()
        overrides = {
            "MINI8_KIT": str(run_kit),
            "MINI8_SUT": str(effective_sut),
            "MINI8_SUT_REV": effective_commit,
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
            "MINI8_CACHE_DIR": str(bench / "cache"),
            "DAILY_DEADLINE_AT": deadline_at,
            "DAILY_AUTO_UPDATE": "false",
            "PYTHONUNBUFFERED": "1",
        }
        if credential and not env.get("MINI8_PROVIDER_KEYS_FILE") and not env.get("API_KEY"):
            env["API_KEY"] = credential
            env["MINI8_PROVIDER_KEY"] = credential
            env["JUDGE_API_KEY"] = credential

        local_env = _locate_local_env(run_kit, bench)
        if local_env is not None:
            env["_CONSOLE_LOCAL_ENV"] = str(local_env)
            env["_CONSOLE_PYTHON"] = python_bin
            env["_CONSOLE_UPDATE_KIT"] = "true" if update_kit else "false"
            for key, value in overrides.items():
                env[f"_CONSOLE_{key}"] = value
            cmd = ["bash", "-c", _BASH_TRAMPOLINE, "daily-console-launch", *runner_args]
        else:
            env.update(overrides)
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
                raise Conflict("当前已有控制台发起的例行评测正在运行，请等待完成或先停止后再启动") from exc
            with log_path.open("ab") as log_handle:
                header = (
                    f"=== [{started_at}] console daily trigger batch={batch_id} "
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

        state = {
            "pid": proc.pid,
            "pgid": proc.pid,
            "batch_id": batch_id,
            "batch_dir": str((reports_root / batch_id).resolve()),
            "targets": selected_ids,
            "sampling_preset": sampling_preset,
            "deadline_at": deadline_at,
            "deadline_epoch": deadline_epoch,
            "run_tag": run_tag,
            "sut_source": sut_info,
            "is_official_main": is_official_main,
            "started_at": started_at,
            "triggered_by": str(triggered_by or "console"),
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
        "sampling_preset": sampling_preset,
        "deadline_at": deadline_at,
        "sut_source": sut_info,
        "is_official_main": is_official_main,
        "started_at": started_at,
        "triggered_by": state["triggered_by"],
        "log_path": str(log_path),
    }


def stop_daily_run(reports_root: Path, bench: Path, kit: Path) -> dict[str, Any]:
    """Send SIGTERM to the active console-triggered daily routine process group."""
    reports_root = Path(reports_root).resolve()
    if not _is_file_locked(reports_root / _SUITE_LOCK_FILENAME):
        raise Conflict("当前没有正在运行的每日例行评测")
    if not _is_file_locked(reports_root / _CONSOLE_ACTIVE_LOCK_FILENAME):
        raise Conflict("当前运行中的例行并非由控制台启动，无法从控制台直接停止")
    raw_state = _read_json_safe(reports_root / _STATE_FILENAME)
    state = raw_state if isinstance(raw_state, dict) else {}
    pid = state.get("pgid") or state.get("pid")
    if type(pid) is not int or pid <= 1 or not _pid_alive(pid):
        raise Conflict("当前运行中的例行并非由控制台启动，无法从控制台直接停止")
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError as exc:
        raise Conflict("无法向例行进程组发送停止信号") from exc

    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if not _is_file_locked(reports_root / _SUITE_LOCK_FILENAME):
            break
        time.sleep(0.1)
    status = get_daily_run_status(reports_root, bench, kit)
    status["stopping"] = bool(status["active"])
    return status
