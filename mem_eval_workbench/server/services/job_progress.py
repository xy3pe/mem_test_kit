"""Read-only, WAL-aware evaluation job projection shared by batches and tasks."""

from __future__ import annotations

import sqlite3
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=512)
def _cached_job_progress(
    db_str: str, mtime_ns: int, size: int, wal_mtime_ns: int, wal_size: int
) -> dict[str, dict[str, int]]:
    del mtime_ns, size, wal_mtime_ns, wal_size
    counts: dict[str, dict[str, int]] = {}
    try:
        conn = sqlite3.connect(f"{Path(db_str).as_uri()}?mode=ro", uri=True, timeout=0.5)
        try:
            cur = conn.execute(
                "SELECT kind, status, COUNT(*) FROM evaluation_jobs GROUP BY kind, status"
            )
            for kind, status, cnt in cur.fetchall():
                bucket = counts.setdefault(str(kind), {"total": 0, "succeeded": 0, "running": 0})
                val = int(cnt)
                bucket[str(status)] = bucket.get(str(status), 0) + val
                bucket["total"] += val
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return counts


def read_job_progress(run_dir: Path) -> dict[str, dict[str, int]]:
    """Inspect SQLite ``evaluation_jobs`` progress counters under ``runtime/run_store.sqlite3``."""
    db_path = Path(run_dir) / "runtime" / "run_store.sqlite3"
    try:
        st = db_path.stat()
    except OSError:
        return {}
    try:
        wst = db_path.with_name(f"{db_path.name}-wal").stat()
        wal_sig = (wst.st_mtime_ns, wst.st_size)
    except OSError:
        wal_sig = (0, 0)
    cached = _cached_job_progress(
        str(db_path.resolve()), st.st_mtime_ns, st.st_size, wal_sig[0], wal_sig[1]
    )
    return {k: dict(v) for k, v in cached.items()}
