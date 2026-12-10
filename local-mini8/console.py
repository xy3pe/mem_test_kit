"""Serve the local daily task console, or supervise a single detached task."""

from __future__ import annotations

import argparse
from functools import lru_cache
import getpass
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
from threading import Lock, Thread
import time
import yaml
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT / "template"))
from evaluation.control import daily_console as tasks
from evaluation.control import canonical_method_profile as canonical_profile
from evaluation.control import console_explorer as explorer
from evaluation.control import console_ops
from evaluation.control import console_profiles as profiles
from evaluation.control import console_sampling as sampling
from evaluation.control import daily_trigger
from evaluation.control import sut_schema
from evaluation.control import sut_source
from evaluation.sut.explorer_backends import BackendError, local_url
from daily_diff import diff_runs, render_daily_diff_html, render_daily_diff_markdown
from daily_report import DATASET_LABELS, TASK_FAMILY_LABELS
from report_config import CONFIG_FILENAME, render_report_config
from daily_runner import build_daily_trend, render_daily_trend_markdown, write_daily_trend
from daily_summary import build_task_comparison, render_daily_summary_html
from daily_trend_html import render_daily_trend_html
from report_theme import DAILY_QUESTION_LAYOUT, sanitize_json_value

DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?$")
RUN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,160}$")
REMOTE_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
DAILY_REPORT_EXT_MIME = {"html": "text/html", "md": "text/plain", "json": "application/json"}
_REPORT_LAYOUT = DAILY_QUESTION_LAYOUT.encode()
_ARCHIVED_LAYOUT = re.compile(br'<style id="daily-question-layout">.*?</style>\s*<script>.*?</script>', re.DOTALL)
SUBJECT_REPORT_ETAG = "config-link-v1-" + hashlib.sha256(_REPORT_LAYOUT).hexdigest()[:12]


def _parse_public_origin(raw: str | None) -> tuple[str, str] | None:
    if not raw:
        return None
    val = raw.strip().rstrip("/")
    parsed = urlsplit(val)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"无效的 --public-origin：{raw!r}，应为 http(s)://host[:port]")
    return f"{parsed.scheme}://{parsed.netloc}", parsed.netloc


def _allowed_hosts_and_origins(server) -> tuple[set[str], set[str]]:
    port = server.server_port
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    pub = getattr(server, "public_origin", None)
    if pub:
        origin_str, netloc = pub
        hosts.add(netloc)
        origins.add(origin_str)
    return hosts, origins


def _request_user(headers, server) -> str:
    if not getattr(server, "public_origin", None):
        return ""
    raw = (headers.get("X-Remote-User") or "").strip()
    return raw if REMOTE_USER_RE.fullmatch(raw) else ""


def _daily_reports_root(server) -> Path:
    custom = getattr(server, "daily_reports", None)
    if custom is not None:
        return Path(custom).resolve()
    return (Path(server.bench) / "reports").resolve()


def _safe_daily_child(base: Path, *parts: str) -> Path:
    root = base.resolve()
    candidate = root
    for part in parts:
        if not part or part in {".", ".."} or "/" in part or "\\" in part:
            raise FileNotFoundError("无效的报告路径")
        candidate = candidate / part
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise FileNotFoundError("路径越界")
    return resolved


@lru_cache(maxsize=2048)
def _parse_daily_report_entry(
    jpath_str: str,
    day_name: str,
    sub_name: str,
    mtime_ns: int,
    size: int,
) -> dict | None:
    del mtime_ns, size
    doc = daily_trigger.read_daily_report_summary(Path(jpath_str))
    if not doc:
        return None
    s1 = doc.get("1_test_subject") if isinstance(doc.get("1_test_subject"), dict) else {}
    s2 = doc.get("2_config_group") if isinstance(doc.get("2_config_group"), dict) else {}
    s3 = doc.get("3_question_results_and_accuracy") if isinstance(doc.get("3_question_results_and_accuracy"), dict) else {}
    s4 = doc.get("4_question_token_usage_by_stage") if isinstance(doc.get("4_question_token_usage_by_stage"), dict) else {}
    s5 = doc.get("5_question_duration_by_stage") if isinstance(doc.get("5_question_duration_by_stage"), dict) else {}
    acc = s3.get("overall_accuracy") if isinstance(s3.get("overall_accuracy"), dict) else {}
    sel = s1.get("selection") if isinstance(s1.get("selection"), dict) else {}
    lp = s5.get("latency_profile") if isinstance(s5.get("latency_profile"), dict) else {}
    lr = lp.get("retrieval") if isinstance(lp.get("retrieval"), dict) else {}
    lw = lp.get("write") if isinstance(lp.get("write"), dict) else {}
    le = lp.get("user_e2e") if isinstance(lp.get("user_e2e"), dict) else {}
    tot = s4.get("totals_by_stage") if isinstance(s4.get("totals_by_stage"), dict) else {}
    repo_url = str(s1.get("sut_repo") or s1.get("repository") or "").strip()
    sut_ref = str(s1.get("ref") or s1.get("sut_branch") or "").strip()
    sut_mr = str(s1.get("sut_mr") or "").strip()
    is_official_main = sut_source.is_report_official_main(s1)
    selection_key = str(sel.get("selection_key") or "")
    planned = acc.get("planned_questions")
    is_smoke = daily_trigger.is_smoke_or_mini_run(sub_name, selection_key, planned)
    is_formal_daily = bool(is_official_main and not is_smoke)
    return {
        "date": day_name,
        "run_name": sub_name,
        "run_dir": f"{day_name}/{sub_name}",
        "subject_id": str(s1.get("subject_id") or ""),
        "subject_name": str(s1.get("subject_name") or sub_name),
        "config_group": str(s2.get("config_group") or ""),
        "repository": repo_url,
        "repo_label": sut_source.short_repo_label(repo_url) if repo_url else "",
        "sut_ref": sut_ref,
        "sut_mr": sut_mr,
        "is_official_main": is_official_main,
        "is_smoke": is_smoke,
        "is_formal_daily": is_formal_daily,
        "commit": str(s1.get("commit") or "")[:12],
        "selection_key": selection_key,
        "cutoff": s2.get("primary_cutoff") or s3.get("primary_cutoff"),
        "score": acc.get("overall_mean_score_percent"),
        "succeeded": acc.get("succeeded_questions"),
        "planned": planned,
        "ret_p50_ms": (lr.get("net_ms") or {}).get("p50"),
        "ret_p95_ms": (lr.get("net_ms") or {}).get("p95"),
        "write_p50_ms": (lw.get("add_ack_ms") or {}).get("p50"),
        "e2e_p50_s": (le.get("net_seconds") or {}).get("p50"),
        "llm_total_tokens": (tot.get("all_llm") or {}).get("total_tokens"),
        "llm_logical_tokens": (tot.get("all_llm") or {}).get("logical_total_tokens"),
    }


@lru_cache(maxsize=512)
def _batch_suite_non_official_cached(suite_path_str: str, mtime_ns: int, size: int) -> bool:
    del mtime_ns, size
    try:
        doc = json.loads(Path(suite_path_str).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    return str(doc.get("trigger_source") or "").strip() == "profile_suite" or (
        doc.get("is_official_main") is False
    )


def _batch_suite_non_official(day_dir: Path) -> bool:
    suite_path = day_dir / ".console-suite" / "suite.json"
    sig = _stat_sig(suite_path)
    if sig == (0, 0):
        return False
    return _batch_suite_non_official_cached(str(suite_path), sig[0], sig[1])


def _profile_suite_batch_ids(task_root: Path | None) -> set[str]:
    if task_root is None or not Path(task_root).is_dir():
        return set()
    out: set[str] = set()
    for tfile in Path(task_root).glob("*/task.json"):
        try:
            doc = json.loads(tfile.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and str(doc.get("trigger_source") or "").strip() == "profile_suite":
            bid = str(doc.get("daily_batch_id") or "").strip()
            if bid:
                out.add(bid)
    return out


def _daily_reports_catalog(
    reports_dir: Path,
    *,
    official_only: bool = False,
    task_root: Path | None = None,
) -> dict:
    root = reports_dir.resolve()
    if not root.is_dir():
        return {"available": False, "reports_dir": str(root), "has_trend": False, "days": []}
    non_official_batches = _profile_suite_batch_ids(task_root)
    days = []
    for day_dir in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
        if not day_dir.is_dir() or not DATE_DIR_RE.fullmatch(day_dir.name):
            continue
        raw_entries = []
        for sub in sorted(day_dir.iterdir(), key=lambda p: p.name):
            if not sub.is_dir() or not RUN_NAME_RE.fullmatch(sub.name):
                continue
            jpath = sub / "daily_eval_report.json"
            try:
                st = jpath.stat()
            except OSError:
                continue
            cached = _parse_daily_report_entry(
                str(jpath), day_dir.name, sub.name, st.st_mtime_ns, st.st_size
            )
            if cached is None:
                continue
            entry = dict(cached)
            entry["has_html"] = (sub / "daily_eval_report.html").is_file()
            raw_entries.append(entry)
        if not raw_entries:
            continue
        agent_entries = [
            item for item in raw_entries if item.get("subject_id") == "agent_memory"
        ]
        batch_non_official = (
            day_dir.name in non_official_batches
            or _batch_suite_non_official(day_dir)
            or (
                bool(agent_entries)
                and all(not bool(item.get("is_official_main", True)) for item in agent_entries)
            )
        )
        if batch_non_official:
            for item in raw_entries:
                item["is_official_main"] = False
                item["is_formal_daily"] = False
        runs = [item for item in raw_entries if not official_only or item["is_formal_daily"]]
        if runs:
            days.append({
                "date": day_dir.name,
                "has_summary": (day_dir / "daily-summary.html").is_file(),
                "runs": runs,
            })
    has_trend = bool(days)
    return {"available": True, "reports_dir": str(root), "has_trend": has_trend, "days": days}


def _resolve_diff_cutoff(base_dir: Path, head_dir: Path, raw_cutoff: str | None) -> int | None:
    """Resolve optional ?cutoff= or automatically pick the highest common cutoff when primary cutoffs differ."""
    if raw_cutoff is not None and str(raw_cutoff).strip():
        txt = str(raw_cutoff).strip()
        if not txt.isdigit() or int(txt) <= 0:
            raise ValueError(f"无效的 cutoff 参数: {raw_cutoff!r}")
        return int(txt)
    try:
        bdoc = json.loads((base_dir / "daily_eval_report.json").read_text(encoding="utf-8"))
        hdoc = json.loads((head_dir / "daily_eval_report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    b_prim = (bdoc.get("3_question_results_and_accuracy") or {}).get("primary_cutoff")
    h_prim = (hdoc.get("3_question_results_and_accuracy") or {}).get("primary_cutoff")
    if b_prim == h_prim:
        return None
    b_cuts = {int(c) for c in ((bdoc.get("2_config_group") or {}).get("cutoffs") or ([b_prim] if b_prim else [])) if str(c).isdigit()}
    h_cuts = {int(c) for c in ((hdoc.get("2_config_group") or {}).get("cutoffs") or ([h_prim] if h_prim else [])) if str(c).isdigit()}
    common = sorted(b_cuts & h_cuts, reverse=True)
    return common[0] if common else None


@lru_cache(maxsize=2048)
def _read_task_report_match_key(
    jpath_str: str,
    mtime_ns: int,
    size: int,
) -> tuple[str, str, int | None] | None:
    del mtime_ns, size
    doc = daily_trigger.read_daily_report_summary(Path(jpath_str))
    if not doc:
        return None
    s1 = doc.get("1_test_subject") if isinstance(doc.get("1_test_subject"), dict) else {}
    s2 = doc.get("2_config_group") if isinstance(doc.get("2_config_group"), dict) else {}
    sel = s1.get("selection") if isinstance(s1.get("selection"), dict) else {}
    task_sel = str(sel.get("selection_key") or "").strip()
    task_cutoff = s2.get("primary_cutoff")
    task_subject = str(s1.get("subject_id") or "").strip()
    return task_subject, task_sel, task_cutoff


def _match_daily_baseline(folder: Path, task: dict, daily_catalog: dict) -> dict | None:
    """Find the latest official main daily report matching this completed task's selection & cutoff."""
    if not task.get("has_report"):
        return None
    jpath = (folder / "run" / "daily_eval_report.json").resolve()
    try:
        st = jpath.stat()
    except OSError:
        return None
    parsed = _read_task_report_match_key(str(jpath), st.st_mtime_ns, st.st_size)
    if parsed is None:
        return None
    raw_subject, task_sel, raw_cutoff = parsed
    task_cutoff = raw_cutoff or task.get("config", {}).get("cutoff")
    task_subject = raw_subject or str(task.get("config", {}).get("subject_id") or "agent_memory")

    official_candidates = []
    for day in daily_catalog.get("days") or ():
        for run in day.get("runs") or ():
            if not run.get("is_official_main", True):
                continue
            if not run.get("planned") or not run.get("succeeded"):
                continue
            official_candidates.append(run)

    if not official_candidates:
        return None

    def _pick(predicate):
        return next((r for r in official_candidates if predicate(r)), None)

    def _same_cutoff(r):
        return task_cutoff is None or r.get("cutoff") == task_cutoff

    matched = (
        _pick(
            lambda r: r.get("subject_id") == task_subject
            and task_sel
            and r.get("selection_key") == task_sel
            and _same_cutoff(r)
            and r.get("succeeded") == r.get("planned")
        )
        or _pick(
            lambda r: r.get("subject_id") == task_subject
            and task_sel
            and r.get("selection_key") == task_sel
            and _same_cutoff(r)
        )
        or _pick(
            lambda r: r.get("subject_id") == task_subject
            and _same_cutoff(r)
            and r.get("config_group") == "baseline_top50"
            and r.get("succeeded") == r.get("planned")
        )
        or _pick(lambda r: r.get("subject_id") == task_subject and _same_cutoff(r))
    )
    if matched is None:
        return None
    date_part = matched["date"]
    run_part = matched["run_name"]
    return {
        "date": date_part,
        "run_name": run_part,
        "subject_name": matched["subject_name"],
        "config_group": matched["config_group"],
        "score": matched.get("score"),
        "cutoff": matched.get("cutoff"),
        "selection_key": matched.get("selection_key", ""),
        "diff_url": f"/task-vs-daily-diff/{task['id']}/{date_part}/{run_part}",
    }

ASSETS = Path(__file__).with_name("console-ui")
STATIC = {"/": ("index.html", "text/html"), "/console.css": ("console.css", "text/css"),
          "/console-format.js": ("console-format.js", "text/javascript"),
          "/console.js": ("console.js", "text/javascript"),
          "/profile-workbench.js": ("profile-workbench.js", "text/javascript"),
          "/profile-editor.js": ("profile-editor.js", "text/javascript"),
          "/plugin-canvas.js": ("plugin-canvas.js", "text/javascript"),
          "/native-canvas.js": ("native-canvas.js", "text/javascript"),
          "/plugin-canvas.css": ("plugin-canvas.css", "text/css"),
          "/sample-editor.js": ("sample-editor.js", "text/javascript"),
          "/memory-editor.js": ("memory-editor.js", "text/javascript"),
          "/memory-inspector.js": ("memory-inspector.js", "text/javascript")}
STATIC.update({"/explorer": ("explorer/index.html", "text/html"),
               "/explorer/app.js": ("explorer/app.js", "text/javascript"),
               "/explorer/style.css": ("explorer/style.css", "text/css")})
_ASSET_VERSION_RE = re.compile(rb'((?:href|src)=")(/[^"?]+\.(?:css|js))(")')
_TREND_REBUILD_LOCK = Lock()
_TREND_REBUILDING: set[str] = set()
_DEFAULTS_CACHE_LOCK = Lock()
_DEFAULTS_CACHE: dict[tuple, tuple[float, bytes, str]] = {}
_DEFAULTS_CACHE_TTL_SECONDS = 15.0


def _render_versioned_html(raw: bytes) -> bytes:
    """Append mtime/size query versions to local JS/CSS URLs so browsers can cache them immutably."""

    def _replace(match: re.Match[bytes]) -> bytes:
        prefix, asset_url, suffix = match.group(1), match.group(2), match.group(3)
        entry = STATIC.get(asset_url.decode("ascii", errors="ignore"))
        if not entry:
            return match.group(0)
        try:
            st = (ASSETS / entry[0]).stat()
            ver = f"{st.st_mtime_ns:x}-{st.st_size:x}".encode("ascii")
        except OSError:
            return match.group(0)
        return prefix + asset_url + b"?v=" + ver + suffix

    return _ASSET_VERSION_RE.sub(_replace, raw)


def _schedule_daily_trend_rebuild(d_root: Path) -> None:
    key = str(d_root.resolve())
    with _TREND_REBUILD_LOCK:
        if key in _TREND_REBUILDING:
            return
        _TREND_REBUILDING.add(key)

    def _worker() -> None:
        try:
            write_daily_trend(d_root)
        except Exception:
            pass
        finally:
            with _TREND_REBUILD_LOCK:
                _TREND_REBUILDING.discard(key)

    Thread(target=_worker, daemon=True, name="daily-trend-rebuild").start()


def _inject_console_report_meta(
    raw: bytes,
    *,
    task_id: str | None = None,
    route: str = "daily",
    config_href: str = "",
) -> bytes:
    """Inject console-only <meta> markers into HTML reports served by console.py.

    Avoids sandboxed fetch() calls (blocked by default-src 'none' / Origin: null)
    while keeping offline static HTML files completely free of console-only hooks.
    """
    tags = ['<meta name="mem2-console" content="1">']
    if route:
        tags.append(f'<meta name="mem2-console-route" content="{route}">')
    if task_id and re.fullmatch(r"[a-f0-9]{32}", str(task_id)):
        tags.append(f'<meta name="mem2-console-task" content="{task_id}">')
    if config_href:
        if b'id="q-detail-table"' in raw and _REPORT_LAYOUT not in raw:
            head, end, body = raw.partition(b"</head>")
            if end:
                head = _ARCHIVED_LAYOUT.sub(b"", head, count=1)
                raw = head + _REPORT_LAYOUT + b"\n" + end + body
        relative_href = f'href="{CONFIG_FILENAME}"'.encode()
        if relative_href in raw:
            # The task report also has an extensionless URL, where a sibling link resolves differently.
            raw = raw.replace(relative_href, f'href="{config_href}"'.encode())
        else:
            # Add native links to the original archived markup without rewriting the file.
            tags.append(f"""<script>document.addEventListener('DOMContentLoaded', () => {{
  const row = [...document.querySelectorAll('#s2 tbody tr')].find(r => r.cells[0]?.textContent === '配置组');
  const cell = row?.cells[1];
  if (!cell || cell.querySelector('a')) return;
  const name = cell.textContent.split(' — ')[0];
  if (!name) return;
  const link = document.createElement('a');
  link.href = '{config_href}';
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  link.textContent = name;
  cell.replaceChildren(link, cell.textContent.slice(name.length));
  const card = [...document.querySelectorAll('.card')].find(c => c.querySelector('.label')?.textContent === '配置组');
  card?.querySelector('.val')?.replaceChildren(link.cloneNode(true));
}});</script>""")
    inject = ("\n" + "\n".join(tags)).encode("utf-8")
    marker = b"<head>"
    idx = raw.find(marker)
    if idx != -1:
        pos = idx + len(marker)
        return raw[:pos] + inject + raw[pos:]
    return raw


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match or not etag:
        return False
    target = etag.strip()
    if target.startswith("W/"):
        target = target[2:].strip()
    for token in if_none_match.split(","):
        cand = token.strip()
        if cand == "*":
            return True
        if cand.startswith("W/"):
            cand = cand[2:].strip()
        if cand == target:
            return True
    return False


def _file_etag(st: os.stat_result, suffix: str = "") -> str:
    tag = f"{st.st_mtime_ns:x}-{st.st_size:x}"
    if suffix:
        tag += f"-{suffix}"
    return f'"{tag}"'


def _bytes_etag(data: bytes) -> str:
    return f'"{hashlib.sha256(data).hexdigest()[:24]}"'


def _stat_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return 0, 0


@lru_cache(maxsize=8)
def _cached_canonical_catalog_response(
    sut_str: str,
    schema_sig: tuple[int, int],
    features_sig: tuple[int, int],
    sdk_sig: tuple[int, int],
    inventory_sig: tuple[int, int],
) -> tuple[bytes, str]:
    del schema_sig, features_sig, sdk_sig, inventory_sig
    loaded_schema = sut_schema.load_sut_schema(Path(sut_str))
    payload = canonical_profile.catalog(extra_schema=loaded_schema)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return data, _bytes_etag(data)


class ConsoleHTTPServer(ThreadingHTTPServer):
    # Python's default TCPServer.request_queue_size is 5, which overflows on
    # browser refresh when Nginx fans out 9+ simultaneous static-asset requests
    # under heavy evaluation CPU load, triggering Linux SYN drops and multi-second
    # TCP retransmit stalls.
    request_queue_size = 128
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    disable_nagle_algorithm = True

    def report_config(self, run_dir: Path):
        source = _safe_daily_child(run_dir, "daily_eval_report.json")
        if source.is_file():
            report = json.loads(source.read_bytes())
            if not isinstance(report, dict) or not isinstance(report.get("1_test_subject"), dict) or not (report.get("2_config_group") or {}).get("config_group"):
                raise FileNotFoundError("该报告缺少配置快照")
            data = render_report_config(report, run_dir, sut=self.server.sut).encode()
        else:
            data = _safe_daily_child(run_dir, CONFIG_FILENAME).read_bytes()
        etag = _bytes_etag(data)
        return self.respond(200, data, "text/html", report=True, etag=etag)

    def _send_security_headers(self, *, report: bool = False, explorer_page: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        csp = ("sandbox allow-scripts allow-downloads allow-popups allow-popups-to-escape-sandbox; default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'"
               if report else "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        if explorer_page:
            csp = "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'self'"
        self.send_header("Content-Security-Policy", csp)

    def _send_not_modified(
        self,
        etag: str,
        *,
        report: bool = False,
        explorer_page: bool = False,
        cache_control: str = "private, no-cache",
    ) -> None:
        self.send_response(304)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache_control)
        self.send_header("Vary", "Accept-Encoding")
        self._send_security_headers(report=report, explorer_page=explorer_page)
        self.end_headers()

    def respond(
        self,
        code,
        content,
        content_type="application/json",
        *,
        report=False,
        explorer_page=False,
        etag: str | None = None,
        cache_control: str | None = None,
    ):
        if code == 200 and etag and _etag_matches(self.headers.get("If-None-Match"), etag):
            return self._send_not_modified(
                etag,
                report=report,
                explorer_page=explorer_page,
                cache_control=cache_control or "private, no-cache",
            )
        data = content if isinstance(content, bytes) else json.dumps(content, ensure_ascii=False).encode()
        accept_encoding = (self.headers.get("Accept-Encoding") or "").lower()
        use_gzip = code == 200 and len(data) >= 1024 and "gzip" in accept_encoding
        if use_gzip:
            data = gzip.compress(data, compresslevel=5)
        self.send_response(code)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        if etag:
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control or "private, no-cache")
        else:
            self.send_header("Cache-Control", cache_control or "no-store")
        self._send_security_headers(report=report, explorer_page=explorer_page)
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self, post=False, delete=False):
        try:
            host = self.headers.get("Host", "")
            allowed_hosts, allowed_origins = _allowed_hosts_and_origins(self.server)
            if host not in allowed_hosts:
                return self.respond(403, {"error": "仅限授权入口访问"})
            url = urlsplit(self.path)
            path = url.path
            req_origin = self.headers.get("Origin")
            if path.startswith(("/explorer", "/api/explorer")) and req_origin not in (None, *allowed_origins):
                return self.respond(403, {"error": "仅限同源页面访问"})
            if delete:
                if req_origin not in allowed_origins:
                    return self.respond(403, {"error": "仅接受同源页面发起删除"})
            if post:
                if req_origin not in allowed_origins or self.headers.get_content_type() != "application/json":
                    return self.respond(403, {"error": "仅接受同源页面提交的 JSON"})
                length = int(self.headers.get("Content-Length") or 0)
                limit = 2 * 1024 * 1024 if path.startswith("/api/system-profiles") else 262144
                if not 0 < length <= limit:
                    return self.respond(413, {"error": "无效的请求长度"})
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("请求必须为对象")
            if not post and not delete and path in STATIC:
                name, mime = STATIC[path]
                asset_path = ASSETS / name
                if mime == "text/html":
                    raw_html = _render_versioned_html(asset_path.read_bytes())
                    etag = _bytes_etag(raw_html)
                    if _etag_matches(self.headers.get("If-None-Match"), etag):
                        return self._send_not_modified(etag, explorer_page=path == "/explorer")
                    return self.respond(200, raw_html, mime, explorer_page=path == "/explorer", etag=etag)
                etag = _file_etag(asset_path.stat())
                cache_ctrl = (
                    "private, max-age=86400, immutable"
                    if "v=" in (url.query or "")
                    else "private, no-cache"
                )
                if _etag_matches(self.headers.get("If-None-Match"), etag):
                    return self._send_not_modified(
                        etag, explorer_page=False, cache_control=cache_ctrl
                    )
                return self.respond(
                    200,
                    asset_path.read_bytes(),
                    mime,
                    explorer_page=False,
                    etag=etag,
                    cache_control=cache_ctrl,
                )
            root = self.server.task_root
            if post and path == "/api/memory-profile/convert":
                return self.respond(200, tasks.sdk.convert(body))
            if post and path == "/api/memory-config/validate":
                return self.respond(200, tasks.validate_memory_config(body))
            if not post and not delete and path == "/api/sut-schema":
                raw = json.dumps(sut_schema.load_sut_schema(self.server.sut), ensure_ascii=False).encode("utf-8")
                return self.respond(200, raw, etag=_bytes_etag(raw))
            if not post and not delete and path == "/api/canonical-profile/catalog":
                sut_path = Path(self.server.sut)
                data, etag = _cached_canonical_catalog_response(
                    str(sut_path.resolve()),
                    _stat_sig(sut_path / "evaluation_schema.json"),
                    _stat_sig(KIT / "template/evaluation/configs/console_canvas_features.yml"),
                    _stat_sig(KIT / "template/evaluation/configs/console_sdk_profile.yml"),
                    _stat_sig(KIT / "template/evaluation/configs/console_feature_inventory.yml"),
                )
                return self.respond(200, data, etag=etag)
            if not post and not delete and path == "/api/canonical-profile/source-fields":
                return self.respond(200, sut_schema.source_parameter_reads(self.server.sut, self.server.revision))
            if post and path == "/api/canonical-profile/resolve":
                loaded_schema = sut_schema.load_sut_schema(self.server.sut)
                method = body
                if "legacy_method" in body:
                    if not isinstance(body["legacy_method"], dict):
                        raise ValueError("历史方案的方法配置必须是对象")
                    method = canonical_profile.migrate_legacy_method_to_canonical(body["legacy_method"])
                resolved = canonical_profile.resolve_canonical_method(method, extra_specs=loaded_schema.get("parameters"))
                try:
                    raw_cutoff = body.get("cutoff", 50)
                    cutoff_val = int(raw_cutoff) if str(raw_cutoff).isdigit() else 50
                    raw_cutoffs = body.get("cutoffs")
                    if isinstance(raw_cutoffs, list) and raw_cutoffs:
                        cutoffs_val = sorted({int(c) for c in raw_cutoffs if str(c).isdigit()} | {cutoff_val})
                    else:
                        cutoffs_val = [cutoff_val]
                    resolved["system_config_fingerprint"] = profiles.compute_system_config_fingerprint(
                        "agent_memory", cutoff_val, cutoffs_val, resolved["canonical"],
                    )
                except (ValueError, TypeError, KeyError):
                    pass
                return self.respond(200, resolved)
            if post and path == "/api/canonical-profile/from-yaml":
                loaded_schema = sut_schema.load_sut_schema(self.server.sut)
                resolved = canonical_profile.canonical_from_full_yaml(
                    str(body.get("yaml") or ""),
                    base_preset=str(body.get("base_preset") or "baseline_top50"),
                    engine=str(body.get("engine") or "in_memory"),
                    access_mode=str(body.get("access_mode") or "sdk"),
                    extra_specs=loaded_schema.get("parameters"),
                )
                try:
                    raw_cutoff = body.get("cutoff", 50)
                    cutoff_val = int(raw_cutoff) if str(raw_cutoff).isdigit() else 50
                    raw_cutoffs = body.get("cutoffs")
                    cutoffs_val = sorted({int(c) for c in raw_cutoffs if str(c).isdigit()} | {cutoff_val}) if isinstance(raw_cutoffs, list) and raw_cutoffs else [cutoff_val]
                    resolved["system_config_fingerprint"] = profiles.compute_system_config_fingerprint(
                        "agent_memory", cutoff_val, cutoffs_val, resolved["canonical"],
                    )
                except (ValueError, TypeError, KeyError):
                    pass
                return self.respond(200, resolved)
            if post and path == "/api/canonical-profile/from-sdk":
                loaded_schema = sut_schema.load_sut_schema(self.server.sut)
                resolved = canonical_profile.canonical_from_sdk_profile(
                    body.get("sdk_profile") if isinstance(body.get("sdk_profile"), dict) else {},
                    base_preset=str(body.get("base_preset") or "baseline_top50"),
                    engine=str(body.get("engine") or "in_memory"),
                    access_mode=str(body.get("access_mode") or "sdk"),
                    current_method=body.get("current_method") if isinstance(body.get("current_method"), dict) else None,
                    extra_specs=loaded_schema.get("parameters"),
                )
                try:
                    raw_cutoff = body.get("cutoff", 50)
                    cutoff_val = int(raw_cutoff) if str(raw_cutoff).isdigit() else 50
                    raw_cutoffs = body.get("cutoffs")
                    cutoffs_val = sorted({int(c) for c in raw_cutoffs if str(c).isdigit()} | {cutoff_val}) if isinstance(raw_cutoffs, list) and raw_cutoffs else [cutoff_val]
                    resolved["system_config_fingerprint"] = profiles.compute_system_config_fingerprint(
                        "agent_memory", cutoff_val, cutoffs_val, resolved["canonical"],
                    )
                except (ValueError, TypeError, KeyError):
                    pass
                return self.respond(200, resolved)
            if post and path == "/api/maintenance/prune":
                from daily_prune import prune_reports_root
                res = console_ops.run_maintenance_prune(
                    _daily_reports_root(self.server),
                    prune_fn=prune_reports_root,
                    keep_days=body.get("keep_days", 7),
                    apply=body.get("apply", False),
                    skip_backend=body.get("skip_backend", False),
                )
                return self.respond(200, res)
            if path == "/api/alerts/policy":
                if post:
                    return self.respond(200, console_ops.save_alert_policy(root, body))
                return self.respond(200, console_ops.get_alert_policy(root))
            remote_user = _request_user(self.headers, self.server)
            if path == "/api/model-profiles":
                if post:
                    saved = profiles.save_model_profile(root, body, kit=KIT, bench=self.server.bench, created_by=remote_user)
                    return self.respond(201, saved)
                return self.respond(200, {"profiles": profiles.list_model_profiles(root, kit=KIT, bench=self.server.bench)})
            match = re.fullmatch(r"/api/model-profiles/([a-zA-Z0-9][a-zA-Z0-9._-]{0,63})(?:/(delete))?", path)
            if match:
                mp_id, action = match.groups()
                if delete or (post and action == "delete"):
                    return self.respond(200, profiles.delete_model_profile(root, mp_id, kit=KIT, bench=self.server.bench))
                if post and action is None:
                    return self.respond(200, profiles.save_model_profile(root, body, profile_id=mp_id, kit=KIT, bench=self.server.bench, created_by=remote_user))
                if not post and not delete and action is None:
                    return self.respond(200, profiles.get_model_profile(root, mp_id, kit=KIT, bench=self.server.bench))
            if not post and not delete and path == "/api/system-profiles/diff":
                qp = dict(parse_qsl(url.query))
                id_a = str(qp.get("a") or "").strip()
                id_b = str(qp.get("b") or "").strip()
                if not id_a or not id_b:
                    raise ValueError("请指定两份需要对比的记忆方案 ID（a 与 b）")
                return self.respond(200, profiles.diff_system_profiles(root, id_a, id_b, kit=KIT))
            if post and path == "/api/system-profiles/text":
                if "yaml" in body:
                    profile = profiles.parse_system_profile_yaml(body["yaml"], subject=body.get("subject", "agent_memory"),
                                                                access_mode=body.get("access_mode", "sdk"))
                else:
                    draft = body.get("profile")
                    if not isinstance(draft, dict):
                        raise ValueError("请选择原生 YAML 或画布方案")
                    profile = {**draft, **profiles.validate_system_profile(
                        {**draft, "name": draft.get("name") or "未命名方案"},
                        extra_specs=sut_schema.load_sut_schema(self.server.sut)["parameters"])}
                profile["native_config"] = profiles.native.validate(profiles.native_document(profile, self.server.sut),
                                                                    profile["subject_id"])
                profile["source_method"] = profile["method"]
                return self.respond(200, {"yaml": profiles.native.dump(profile["native_config"]),
                                          "profile": profile})
            if path == "/api/system-profiles":
                if post:
                    extra_specs = sut_schema.load_sut_schema(self.server.sut).get("parameters")
                    saved = profiles.save_system_profile(root, body, kit=KIT, sut=self.server.sut, created_by=remote_user, extra_specs=extra_specs)
                    if saved.get("daily_routine"):
                        daily_trigger.sync_schedule_routine_targets(
                            _daily_reports_root(self.server),
                            self.server.bench,
                            KIT,
                            root,
                            added_target_id=saved.get("routine_target_id"),
                        )
                    return self.respond(201, saved)
                qp = dict(parse_qsl(url.query))
                subj_filter = str(qp.get("subject_id") or "").strip() or None
                routine_only = str(qp.get("routine_only") or "").strip().lower() in {"1", "true", "yes"}
                return self.respond(200, {"profiles": profiles.list_system_profiles(root, kit=KIT, subject_id=subj_filter, routine_only=routine_only)})
            match = re.fullmatch(r"/api/system-profiles/([a-zA-Z0-9][a-zA-Z0-9._-]{0,63})(?:/(delete))?", path)
            if match:
                sp_id, action = match.groups()
                if delete or (post and action == "delete"):
                    prev_sp = profiles.get_system_profile(root, sp_id, kit=KIT)
                    res = profiles.delete_system_profile(root, sp_id, kit=KIT)
                    removed_tid = prev_sp.get("routine_target_id") or sp_id
                    for leg in tasks.list_routine_configs(root):
                        if leg.get("routine_target_id") == removed_tid:
                            tasks.set_daily_routine(tasks.task_dir(root, leg["id"]), False)
                    daily_trigger.sync_schedule_routine_targets(
                        _daily_reports_root(self.server),
                        self.server.bench,
                        KIT,
                        root,
                        removed_target_id=removed_tid,
                    )
                    return self.respond(200, res)
                if post and action is None:
                    prev_tid = ""
                    try:
                        prev_tid = str(profiles.get_system_profile(root, sp_id, kit=KIT).get("routine_target_id") or "")
                    except FileNotFoundError:
                        pass
                    extra_specs = sut_schema.load_sut_schema(self.server.sut).get("parameters")
                    saved = profiles.save_system_profile(root, body, profile_id=sp_id, kit=KIT, sut=self.server.sut, created_by=remote_user, extra_specs=extra_specs)
                    if saved.get("daily_routine"):
                        daily_trigger.sync_schedule_routine_targets(
                            _daily_reports_root(self.server),
                            self.server.bench,
                            KIT,
                            root,
                            added_target_id=saved.get("routine_target_id"),
                        )
                    elif prev_tid:
                        for leg in tasks.list_routine_configs(root):
                            if leg.get("routine_target_id") == prev_tid:
                                tasks.set_daily_routine(tasks.task_dir(root, leg["id"]), False)
                        daily_trigger.sync_schedule_routine_targets(
                            _daily_reports_root(self.server),
                            self.server.bench,
                            KIT,
                            root,
                            removed_target_id=prev_tid,
                        )
                    return self.respond(200, saved)
                if not post and not delete and action is None:
                    return self.respond(200, profiles.get_system_profile(root, sp_id, kit=KIT))
            if not post and not delete and path == "/api/eval-sets/questions":
                return self.respond(200, sampling.targeted_question_catalog(KIT, bench=self.server.bench))
            if post and path == "/api/eval-sets/preview":
                qids = body.get("query_ids")
                return self.respond(200, sampling.preview_targeted_queries(KIT, qids, bench=self.server.bench))
            if post and path == "/api/eval-sets":
                created_es = sampling.save_eval_set(
                    root,
                    body.get("query_ids"),
                    label=str(body.get("label") or ""),
                    source_run=str(body.get("source_run") or ""),
                )
                return self.respond(201, created_es)
            match = re.fullmatch(r"/api/eval-sets/([a-f0-9]{16,32})", path)
            if not post and not delete and match:
                return self.respond(200, sampling.get_eval_set(root, match[1]))
            if post and path == "/api/launch/sweep-preview":
                base_pid = str(body.get("profile_id") or "").strip()
                if not base_pid:
                    raise ValueError("请选择一个基准记忆方案（profile_id）")
                base_prof = profiles.get_system_profile(root, base_pid, kit=KIT)
                variants = profiles.preview_1d_sweep(
                    base_prof,
                    str(body.get("param_key") or ""),
                    body.get("values"),
                )
                return self.respond(200, {"base_profile_id": base_pid, "variants": variants})
            if post and path == "/api/launch":
                raw_pids = body.get("profile_ids")
                if not isinstance(raw_pids, list) or not raw_pids or not all(isinstance(x, str) and x.strip() for x in raw_pids):
                    raise ValueError("请选择至少一个记忆方案（profile_ids）")
                pid_list = list(dict.fromkeys(x.strip() for x in raw_pids))
                sys_profs = [profiles.get_system_profile(root, pid, kit=KIT) for pid in pid_list]
                sweep_spec = body.get("sweep")
                if isinstance(sweep_spec, dict) and sweep_spec.get("param_key"):
                    if len(sys_profs) != 1:
                        raise ValueError("1D 参数扫描仅支持基于单个基准记忆方案展开")
                    variants = profiles.preview_1d_sweep(
                        sys_profs[0],
                        str(sweep_spec.get("param_key") or ""),
                        sweep_spec.get("values"),
                    )
                    sys_profs = [v["profile"] for v in variants]
                sample_spec = body.get("sample", "mini")
                sut_src_cfg = body.get("sut_source")
                rt_cfg = body.get("runtime") if isinstance(body.get("runtime"), dict) else {}
                raw_svc_keys = body.get("service_keys")
                if raw_svc_keys is None:
                    svc_keys = {}
                else:
                    allowed_svc = {
                        "api_key",
                        "qa_api_key",
                        "judge_api_key",
                        "embedding",
                        "embedding_api_key",
                        "reranker",
                        "reranker_api_key",
                    }
                    if (
                        not isinstance(raw_svc_keys, dict)
                        or set(raw_svc_keys) - allowed_svc
                        or any(
                            not isinstance(v, str) or len(v) > 2048 or any(ord(c) < 32 for c in v)
                            for v in raw_svc_keys.values()
                        )
                    ):
                        raise ValueError("服务凭据格式无效")
                    svc_keys = raw_svc_keys
                allow_local_sut = bool(getattr(self.server, "allow_local_sut", False))
                is_sweep_launch = bool(isinstance(sweep_spec, dict) and sweep_spec.get("param_key"))
                mp_id = body.get("model_profile_id")
                if len(sys_profs) == 1 and not mp_id:
                    mp_id = sys_profs[0].get("preferred_model_profile_id")
                mod_prof = profiles.get_model_profile(root, str(mp_id).strip(), kit=KIT, bench=self.server.bench) if mp_id else None
                if len(sys_profs) == 1:
                    if mod_prof is None:
                        mod_prof = profiles.list_model_profiles(root, kit=KIT, bench=self.server.bench)[0]
                    started = tasks.launch_from_profile(
                        root,
                        Path(__file__).resolve(),
                        self.server.credential,
                        self.server.bench,
                        self.server.sut,
                        self.server.revision,
                        system_profile=sys_profs[0],
                        model_profile=mod_prof,
                        sample=sample_spec,
                        sut_source_cfg=sut_src_cfg,
                        runtime=rt_cfg,
                        service_keys=svc_keys,
                        created_by=remote_user,
                        max_concurrent=getattr(self.server, "max_concurrent", 0),
                        allow_local_sut=allow_local_sut,
                        reports_root=_daily_reports_root(self.server),
                        name_override=str(body.get("name") or ""),
                    )
                    return self.respond(201, {"mode": "single", "task": started})
                batch = daily_trigger.launch_profile_suite(
                    _daily_reports_root(self.server),
                    self.server.bench,
                    KIT,
                    self.server.sut,
                    system_profiles=sys_profs,
                    model_profile=mod_prof,
                    sample=sample_spec,
                    sut_source_cfg=sut_src_cfg,
                    runtime=rt_cfg,
                    service_keys=svc_keys,
                    deadline_at=str(body.get("deadline_at") or ""),
                    task_root=root,
                    triggered_by=remote_user or "console",
                    credential=self.server.credential,
                    allow_local=allow_local_sut,
                    is_sweep=is_sweep_launch,
                )
                return self.respond(202, {"mode": "suite", "batch": batch})
            if path.startswith("/api/explorer"):
                return self.explorer(path, dict(parse_qsl(url.query)), body if post else None)
            if path == "/api/cache-defaults":
                policy = tasks.update_cache_default(root, body) if post else tasks.cache_defaults(root)
                return self.respond(200, policy)
            if not post and path == "/api/cache-usage":
                return self.respond(200, tasks.cache_usage(root, self.server.bench))
            if not post and path == "/api/defaults":
                live_rev, live_tags = sut_source.latest_official_main_revision(
                    self.server.bench, self.server.revision, self.server.tags
                )
                cache_key = (
                    str(Path(self.server.bench).resolve()),
                    str(Path(root).resolve()),
                    live_rev,
                    tuple(live_tags),
                    bool(self.server.credential),
                    remote_user,
                    getattr(self.server, "max_concurrent", 0),
                    _stat_sig(Path(root) / "cache-defaults.json"),
                )
                now = time.monotonic()
                cached_resp = None
                with _DEFAULTS_CACHE_LOCK:
                    entry = _DEFAULTS_CACHE.get(cache_key)
                    if entry is not None and (now - entry[0]) < _DEFAULTS_CACHE_TTL_SECONDS:
                        cached_resp = (entry[1], entry[2])
                if cached_resp is not None:
                    raw, etag = cached_resp
                else:
                    payload = {**tasks.defaults(self.server.bench, cache=tasks.cache_defaults(root)),
                               "revision": live_rev, "tags": live_tags,
                               "dataset_labels": DATASET_LABELS, "family_labels": TASK_FAMILY_LABELS,
                               "sdk_profile": tasks.sdk.catalog(), "key_available": bool(self.server.credential),
                               "current_user": remote_user,
                               "max_concurrent": getattr(self.server, "max_concurrent", 0)}
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    etag = _bytes_etag(raw)
                    with _DEFAULTS_CACHE_LOCK:
                        if len(_DEFAULTS_CACHE) > 32:
                            _DEFAULTS_CACHE.clear()
                        _DEFAULTS_CACHE[cache_key] = (now, raw, etag)
                return self.respond(200, raw, etag=etag)
            if path == "/api/tasks":
                allow_local_sut = bool(getattr(self.server, "allow_local_sut", False))
                if post:
                    created = tasks.create(
                        root,
                        body,
                        self.server.bench,
                        created_by=remote_user,
                        allow_local_sut=allow_local_sut,
                    )
                    if created.get("daily_routine"):
                        daily_trigger.sync_schedule_routine_targets(
                            _daily_reports_root(self.server),
                            self.server.bench,
                            KIT,
                            root,
                            added_target_id=created.get("routine_target_id"),
                        )
                    return self.respond(201, created)
                daily_root = _daily_reports_root(self.server)
                daily_cat = None
                rows = []
                for p in root.glob("*/task.json"):
                    if not tasks.ID.fullmatch(p.parent.name):
                        continue
                    item = tasks.inspect_task(p.parent, reports_root=daily_root)
                    if item.get("has_report"):
                        if daily_cat is None:
                            daily_cat = _daily_reports_catalog(daily_root)
                        matched = _match_daily_baseline(p.parent, item, daily_cat)
                        if matched is not None:
                            item["matched_daily_baseline"] = matched
                    rows.append(item)
                return self.respond(200, sorted(rows, key=lambda t: (t["created"], t["id"]), reverse=True))
            if not post and path == "/api/daily-reports":
                query_params = dict(parse_qsl(url.query))
                official_only = str(query_params.get("official_only") or "").strip().lower() in {"1", "true", "yes"}
                return self.respond(
                    200,
                    _daily_reports_catalog(
                        _daily_reports_root(self.server),
                        official_only=official_only,
                        task_root=root,
                    ),
                )
            if not post and path == "/api/daily/runs":
                live_rev, _ = sut_source.latest_official_main_revision(
                    self.server.bench, self.server.revision, self.server.tags
                )
                return self.respond(
                    200,
                    daily_trigger.list_daily_runs(
                        _daily_reports_root(self.server),
                        self.server.bench,
                        KIT,
                        task_root=root,
                        sut_revision_sha=live_rev,
                    ),
                )
            match = re.fullmatch(r"/api/daily/runs/(\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?)(?:/(delete))?", path)
            if match:
                batch_id, action = match.groups()
                if delete or (post and action == "delete"):
                    confirm_bid = str((body or {}).get("confirm_batch_id") or "").strip() if isinstance(body, dict) else ""
                    return self.respond(
                        200,
                        daily_trigger.delete_daily_batch(
                            _daily_reports_root(self.server),
                            self.server.bench,
                            KIT,
                            batch_id,
                            task_root=root,
                            confirm_batch_id=confirm_bid,
                            on_trend_invalidate=lambda p: (
                                write_daily_trend(p) if _daily_reports_catalog(p)["days"] else None
                            ),
                        ),
                    )
                if not post and not delete and action is None:
                    live_rev, _ = sut_source.latest_official_main_revision(
                        self.server.bench, self.server.revision, self.server.tags
                    )
                    return self.respond(
                        200,
                        daily_trigger.get_daily_run_detail(
                            _daily_reports_root(self.server),
                            self.server.bench,
                            KIT,
                            batch_id,
                            task_root=root,
                            sut_revision_sha=live_rev,
                        ),
                    )
            if not post and path == "/api/daily/trigger-defaults":
                live_rev, _ = sut_source.latest_official_main_revision(
                    self.server.bench, self.server.revision, self.server.tags
                )
                return self.respond(
                    200,
                    daily_trigger.get_trigger_defaults(
                        _daily_reports_root(self.server),
                        self.server.bench,
                        KIT,
                        task_root=root,
                        sut_revision_sha=live_rev,
                    ),
                )
            if post and path == "/api/daily/resolve-ref":
                return self.respond(
                    200,
                    daily_trigger.resolve_ref_preview(
                        self.server.bench,
                        body,
                        allow_local=bool(getattr(self.server, "allow_local_sut", False)),
                    ),
                )
            if not post and path == "/api/daily/runs/active":
                live_rev, _ = sut_source.latest_official_main_revision(
                    self.server.bench, self.server.revision, self.server.tags
                )
                return self.respond(
                    200,
                    daily_trigger.get_daily_run_status(
                        _daily_reports_root(self.server),
                        self.server.bench,
                        KIT,
                        task_root=root,
                        sut_revision_sha=live_rev,
                    ),
                )
            if path == "/api/daily/schedule":
                live_rev, _ = sut_source.latest_official_main_revision(
                    self.server.bench, self.server.revision, self.server.tags
                )
                if post:
                    return self.respond(
                        200,
                        daily_trigger.save_daily_schedule(
                            _daily_reports_root(self.server),
                            self.server.bench,
                            KIT,
                            body,
                            task_root=root,
                            allow_local=bool(getattr(self.server, "allow_local_sut", False)),
                            sut_revision_sha=live_rev,
                        ),
                    )
                return self.respond(
                    200,
                    daily_trigger.get_daily_schedule(
                        _daily_reports_root(self.server),
                        self.server.bench,
                        KIT,
                        task_root=root,
                        sut_revision_sha=live_rev,
                    ),
                )
            if post and path == "/api/daily/runs":
                return self.respond(
                    202,
                    daily_trigger.start_daily_run(
                        _daily_reports_root(self.server),
                        self.server.bench,
                        KIT,
                        self.server.sut,
                        body,
                        task_root=root,
                        triggered_by=remote_user or "console",
                        trigger_source="daily_manual",
                        credential=self.server.credential,
                        allow_local=bool(getattr(self.server, "allow_local_sut", False)),
                    ),
                )
            if post and path == "/api/daily/runs/stop":
                return self.respond(
                    200,
                    daily_trigger.stop_daily_run(
                        _daily_reports_root(self.server), self.server.bench, KIT
                    ),
                )
            match = re.fullmatch(
                r"/task-vs-daily-diff/([a-f0-9]{32})/(\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?)/([A-Za-z0-9][A-Za-z0-9._-]{0,160})(?:/(task-base))?(?:/daily_diff\.(html|json|md))?",
                path,
            )
            if not post and match:
                task_id, d_date, d_run, order_seg, ext = match.groups()
                ext = ext or "html"
                query_params = dict(parse_qsl(url.query))
                task_is_base = bool(order_seg == "task-base") or str(query_params.get("base") or "").strip().lower() == "task"
                folder = tasks.task_dir(root, task_id)
                task = tasks.read_task(folder)
                if not task["has_report"]:
                    raise FileNotFoundError("任务尚未生成报告")
                d_root = _daily_reports_root(self.server)
                daily_dir = _safe_daily_child(d_root, d_date, d_run)
                if not (daily_dir / "daily_eval_report.json").is_file():
                    raise FileNotFoundError("日评报告不存在")
                daily_task_id = explorer.resolve_report_task(root, date=d_date, run_name=d_run) or ""
                cur_mem_task_id = task_id if (task.get("config") or {}).get("subject_id", "agent_memory") == "agent_memory" else ""
                req_cutoff = query_params.get("cutoff")
                if task_is_base:
                    eff_cutoff = _resolve_diff_cutoff(folder / "run", daily_dir, req_cutoff)
                    diff_doc = diff_runs(folder / "run", daily_dir, cutoff=eff_cutoff)
                    pair_tasks = [
                        {"role": "基线任务", "id": task_id, "task_id": cur_mem_task_id, "name": task["config"]["name"], "report_href": f"/reports/{task_id}/daily_eval_report.html"},
                        {"role": "对照日评", "id": f"{d_date}/{d_run}", "task_id": daily_task_id, "name": diff_doc["head"]["label"], "report_href": f"/daily-reports/{d_date}/{d_run}/daily_eval_report.html"},
                    ]
                    back_href, back_label = "/#/tasks", "任务管理"
                    export_href = f"/task-vs-daily-diff/{task_id}/{d_date}/{d_run}/task-base"
                else:
                    eff_cutoff = _resolve_diff_cutoff(daily_dir, folder / "run", req_cutoff)
                    diff_doc = diff_runs(daily_dir, folder / "run", cutoff=eff_cutoff)
                    pair_tasks = [
                        {"role": "正式日评基线", "id": f"{d_date}/{d_run}", "task_id": daily_task_id, "name": diff_doc["base"]["label"], "report_href": f"/daily-reports/{d_date}/{d_run}/daily_eval_report.html"},
                        {"role": "当前任务", "id": task_id, "task_id": cur_mem_task_id, "name": task["config"]["name"], "report_href": f"/reports/{task_id}/daily_eval_report.html"},
                    ]
                    back_href, back_label = f"/#/task/{task_id}", "任务详情"
                    export_href = f"/task-vs-daily-diff/{task_id}/{d_date}/{d_run}"
                if ext == "json":
                    return self.respond(200, json.dumps(sanitize_json_value(diff_doc), ensure_ascii=False, indent=2, allow_nan=False).encode(), "application/json", report=True)
                if ext == "md":
                    return self.respond(200, render_daily_diff_markdown(diff_doc).encode(), "text/plain", report=True)
                html = render_daily_diff_html(
                    diff_doc,
                    console_tasks=pair_tasks,
                    back_href=back_href,
                    back_label=back_label,
                    export_base_href=export_href,
                )
                return self.respond(200, html.encode(), "text/html", report=True)
            match = re.fullmatch(r"/diffs/([a-f0-9]{32})/([a-f0-9]{32})(?:/daily_diff\.(html|json|md))?", path)
            if not post and match:
                base_id, head_id, ext = match.groups()
                ext = ext or "html"
                pair = []
                for role, ident in (("基线任务", base_id), ("对照任务", head_id)):
                    folder = tasks.task_dir(root, ident)
                    task = tasks.read_task(folder)
                    if not task["has_report"]:
                        raise FileNotFoundError("任务尚未生成报告")
                    pair.append((role, ident, task["config"]["name"], folder / "run", (task.get("config") or {}).get("subject_id", "agent_memory") == "agent_memory"))
                query_params = dict(parse_qsl(url.query))
                eff_cutoff = _resolve_diff_cutoff(pair[0][3], pair[1][3], query_params.get("cutoff"))
                diff_doc = diff_runs(pair[0][3], pair[1][3], cutoff=eff_cutoff)
                if ext == "json":
                    return self.respond(200, json.dumps(sanitize_json_value(diff_doc), ensure_ascii=False, indent=2, allow_nan=False).encode(), "application/json", report=True)
                if ext == "md":
                    return self.respond(200, render_daily_diff_markdown(diff_doc).encode(), "text/plain", report=True)
                html = render_daily_diff_html(
                    diff_doc,
                    console_tasks=[
                        {"role": role, "id": ident, "task_id": ident if is_am else "", "name": name, "report_href": f"/reports/{ident}/daily_eval_report.html"}
                        for role, ident, name, _, is_am in pair
                    ],
                    back_href="/#/tasks",
                    back_label="任务管理",
                    comparison_href=f"/comparisons/{base_id}/{head_id}",
                    export_base_href=f"/diffs/{base_id}/{head_id}",
                )
                return self.respond(200, html.encode(), "text/html", report=True)
            match = re.fullmatch(
                r"/daily-diffs/(\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?)/([A-Za-z0-9][A-Za-z0-9._-]{0,160})/(\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?)/([A-Za-z0-9][A-Za-z0-9._-]{0,160})(?:/daily_diff\.(html|json|md))?",
                path,
            )
            if not post and match:
                d_a, r_a, d_b, r_b, ext = match.groups()
                ext = ext or "html"
                d_root = _daily_reports_root(self.server)
                dir_a = _safe_daily_child(d_root, d_a, r_a)
                dir_b = _safe_daily_child(d_root, d_b, r_b)
                if not (dir_a / "daily_eval_report.json").is_file() or not (dir_b / "daily_eval_report.json").is_file():
                    raise FileNotFoundError("日评报告不存在")
                query_params = dict(parse_qsl(url.query))
                eff_cutoff = _resolve_diff_cutoff(dir_a, dir_b, query_params.get("cutoff"))
                diff_doc = diff_runs(dir_a, dir_b, cutoff=eff_cutoff)
                if ext == "json":
                    return self.respond(200, json.dumps(sanitize_json_value(diff_doc), ensure_ascii=False, indent=2, allow_nan=False).encode(), "application/json", report=True)
                if ext == "md":
                    return self.respond(200, render_daily_diff_markdown(diff_doc).encode(), "text/plain", report=True)
                tid_a = explorer.resolve_report_task(root, date=d_a, run_name=r_a) or ""
                tid_b = explorer.resolve_report_task(root, date=d_b, run_name=r_b) or ""
                html = render_daily_diff_html(
                    diff_doc,
                    console_tasks=[
                        {"role": "基线日评", "id": f"{d_a}/{r_a}", "task_id": tid_a, "name": diff_doc["base"]["label"], "report_href": f"/daily-reports/{d_a}/{r_a}/daily_eval_report.html"},
                        {"role": "对照日评", "id": f"{d_b}/{r_b}", "task_id": tid_b, "name": diff_doc["head"]["label"], "report_href": f"/daily-reports/{d_b}/{r_b}/daily_eval_report.html"},
                    ],
                    back_href="/#/daily",
                    back_label="日评趋势",
                    export_base_href=f"/daily-diffs/{d_a}/{r_a}/{d_b}/{r_b}",
                )
                return self.respond(200, html.encode(), "text/html", report=True)
            if not post and path in {"/daily-reports", "/daily-reports/"}:
                self.send_response(302)
                self.send_header("Location", "/#/daily")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            match = re.fullmatch(r"/daily-reports/(\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?)/?", path)
            if not post and match:
                self.send_response(302)
                self.send_header("Location", f"/#/suite/{match[1]}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            match = re.fullmatch(r"/daily-reports/daily-trend\.(html|json|md)", path)
            if not post and match:
                ext = match[1]
                d_root = _daily_reports_root(self.server)
                target = _safe_daily_child(d_root, f"daily-trend.{ext}")
                stale = not target.is_file()
                if not stale:
                    try:
                        t_mtime = target.stat().st_mtime
                        src_mtimes = []
                        for tpl_rel in (
                            "local-mini8/daily_trend_html.py",
                            "local-mini8/daily_runner.py",
                            "local-mini8/report_theme.py",
                        ):
                            tpl_p = KIT / tpl_rel
                            if tpl_p.is_file():
                                src_mtimes.append(tpl_p.stat().st_mtime)
                        for day_dir in d_root.iterdir():
                            if not day_dir.is_dir() or not DATE_DIR_RE.fullmatch(day_dir.name):
                                continue
                            for sub in day_dir.iterdir():
                                if not sub.is_dir() or not RUN_NAME_RE.fullmatch(sub.name):
                                    continue
                                rp = sub / "daily_eval_report.json"
                                if rp.is_file():
                                    src_mtimes.append(rp.stat().st_mtime)
                        stale = bool(src_mtimes) and t_mtime < max(src_mtimes)
                    except OSError:
                        stale = True
                if target.is_file():
                    if stale:
                        _schedule_daily_trend_rebuild(d_root)
                    etag = _file_etag(target.stat(), "trend")
                    if not stale and _etag_matches(self.headers.get("If-None-Match"), etag):
                        return self._send_not_modified(
                            etag,
                            report=True,
                            cache_control="private, max-age=15, must-revalidate",
                        )
                    data = target.read_bytes()
                    if ext == "html":
                        data = _inject_console_report_meta(data, route="trend")
                    return self.respond(
                        200,
                        data,
                        DAILY_REPORT_EXT_MIME[ext],
                        report=True,
                        etag=etag,
                        cache_control="private, max-age=5, must-revalidate" if stale else "private, max-age=15, must-revalidate",
                    )
                if _daily_reports_catalog(d_root)["days"]:
                    written = False
                    try:
                        write_daily_trend(d_root)
                        written = target.is_file()
                    except OSError:
                        written = False
                    if not written:
                        trend_doc = build_daily_trend(d_root)
                        if ext == "json":
                            return self.respond(200, json.dumps(sanitize_json_value(trend_doc), ensure_ascii=False, indent=2, allow_nan=False).encode(), "application/json", report=True)
                        if ext == "md":
                            return self.respond(200, render_daily_trend_markdown(trend_doc).encode(), "text/plain", report=True)
                        html_bytes = _inject_console_report_meta(render_daily_trend_html(trend_doc).encode(), route="trend")
                        return self.respond(200, html_bytes, "text/html", report=True)
                    if target.is_file():
                        etag = _file_etag(target.stat(), "trend")
                        data = target.read_bytes()
                        if ext == "html":
                            data = _inject_console_report_meta(data, route="trend")
                        return self.respond(
                            200,
                            data,
                            DAILY_REPORT_EXT_MIME[ext],
                            report=True,
                            etag=etag,
                            cache_control="private, max-age=15, must-revalidate",
                        )
                raise FileNotFoundError("跨天趋势看板尚未生成")
            match = re.fullmatch(r"/daily-reports/(\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?)/daily-suite-index\.md", path)
            if not post and match:
                d_root = _daily_reports_root(self.server)
                target = _safe_daily_child(d_root, match[1], "daily-suite-index.md")
                return self.respond(200, target.read_bytes(), "text/plain", report=True)
            match = re.fullmatch(r"/daily-reports/(\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?)/daily-summary\.(html|json|md)", path)
            if not post and match:
                d_root = _daily_reports_root(self.server)
                target = _safe_daily_child(d_root, match[1], f"daily-summary.{match[2]}")
                return self.respond(200, target.read_bytes(), DAILY_REPORT_EXT_MIME[match[2]], report=True)
            match = re.fullmatch(r"/daily-reports/(\d{4}-\d{2}-\d{2}(?:_\d{2}-\d{2}-\d{2})?)/([A-Za-z0-9][A-Za-z0-9._-]{0,160})/(?:daily_eval_report\.(html|json|md)|daily_eval_config\.html)", path)
            if not post and not delete and match:
                d_root = _daily_reports_root(self.server)
                if match[3] is None:
                    return self.report_config(_safe_daily_child(d_root, match[1], match[2]))
                target = _safe_daily_child(d_root, match[1], match[2], f"daily_eval_report.{match[3]}")
                resolved_tid = explorer.resolve_report_task(root, date=match[1], run_name=match[2]) if match[3] == "html" else ""
                etag = _file_etag(target.stat(), f"{SUBJECT_REPORT_ETAG}-{resolved_tid or ''}" if match[3] == "html" else "")
                if _etag_matches(self.headers.get("If-None-Match"), etag):
                    return self._send_not_modified(etag, report=True)
                data = target.read_bytes()
                if match[3] == "html":
                    data = _inject_console_report_meta(data, task_id=resolved_tid, route="daily",
                                                       config_href=f"/daily-reports/{match[1]}/{match[2]}/{CONFIG_FILENAME}")
                return self.respond(200, data, DAILY_REPORT_EXT_MIME[match[3]], report=True, etag=etag)
            match = re.fullmatch(r"/comparisons/([a-f0-9]{32})/([a-f0-9]{32})", path)
            if not post and match:
                selected = []
                for ident in match.groups():
                    folder = tasks.task_dir(root, ident)
                    task = tasks.read_task(folder)
                    if not task["has_report"]:
                        raise FileNotFoundError("任务尚未生成报告")
                    selected.append((ident, task["config"]["name"], folder / "run"))
                summary = build_task_comparison(selected)
                return self.respond(200, render_daily_summary_html(summary).encode(), "text/html", report=True)
            match = re.fullmatch(r"/reports/([a-f0-9]{32})(?:/(?:daily_eval_report\.(html|json|md)|daily_eval_config\.html))?", path)
            if not post and not delete and match:
                folder = tasks.task_dir(root, match[1])
                if path.endswith("/" + CONFIG_FILENAME):
                    return self.report_config(folder / "run")
                ext = match[2] or "html"
                mime = {"html": "text/html", "md": "text/plain", "json": "application/json"}[ext]
                target = folder / "run" / f"daily_eval_report.{ext}"
                etag = _file_etag(target.stat(), f"{SUBJECT_REPORT_ETAG}-{match[1]}" if ext == "html" else "")
                if _etag_matches(self.headers.get("If-None-Match"), etag):
                    return self._send_not_modified(etag, report=True)
                data = target.read_bytes()
                if ext == "html":
                    data = _inject_console_report_meta(data, task_id=match[1], route="task",
                                                       config_href=f"/reports/{match[1]}/{CONFIG_FILENAME}")
                return self.respond(200, data, mime, report=True, etag=etag)
            match = re.fullmatch(r"/api/tasks/([a-f0-9]{32})(?:/(save|start|stop|routine|delete))?", path)
            if match:
                folder = tasks.task_dir(root, match[1])
                allow_local_sut = bool(getattr(self.server, "allow_local_sut", False))
                if not post and not match[2]:
                    daily_root = _daily_reports_root(self.server)
                    item = tasks.inspect_task(folder, reports_root=daily_root)
                    matched = _match_daily_baseline(
                        folder, item, _daily_reports_catalog(daily_root)
                    )
                    if matched is not None:
                        item["matched_daily_baseline"] = matched
                    return self.respond(200, item)
                if post and match[2] == "save":
                    prev_task = tasks.read_task(folder)
                    prev_routine = bool(prev_task.get("daily_routine"))
                    prev_tid = prev_task.get("routine_target_id")
                    saved = tasks.save(folder, body, self.server.bench, allow_local_sut=allow_local_sut)
                    now_routine = bool(saved.get("daily_routine"))
                    if prev_routine != now_routine or now_routine:
                        daily_trigger.sync_schedule_routine_targets(
                            _daily_reports_root(self.server),
                            self.server.bench,
                            KIT,
                            root,
                            added_target_id=saved.get("routine_target_id") if now_routine else None,
                            removed_target_id=prev_tid if (prev_routine and not now_routine) else None,
                        )
                    return self.respond(200, saved)
                if post and match[2] == "routine":
                    if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
                        raise ValueError("enabled 必须为布尔值")
                    prev_task = tasks.read_task(folder)
                    prev_tid = prev_task.get("routine_target_id")
                    updated = tasks.set_daily_routine(folder, body["enabled"])
                    daily_trigger.sync_schedule_routine_targets(
                        _daily_reports_root(self.server),
                        self.server.bench,
                        KIT,
                        root,
                        added_target_id=updated.get("routine_target_id") if body["enabled"] else None,
                        removed_target_id=prev_tid if not body["enabled"] else None,
                    )
                    return self.respond(200, updated)
                if (delete and not match[2]) or (post and match[2] == "delete"):
                    prev_task = tasks.read_task(folder)
                    prev_tid = prev_task.get("routine_target_id") if prev_task.get("daily_routine") else None
                    removed = tasks.delete_task(folder, reports_root=_daily_reports_root(self.server))
                    if prev_tid:
                        daily_trigger.sync_schedule_routine_targets(
                            _daily_reports_root(self.server),
                            self.server.bench,
                            KIT,
                            root,
                            removed_target_id=prev_tid,
                        )
                    return self.respond(200, removed)
                if post and match[2] == "stop":
                    task_doc = tasks.read_task(folder)
                    if task_doc.get("daily_batch_id"):
                        daily_root = _daily_reports_root(self.server)
                        daily_trigger.stop_daily_run(daily_root, self.server.bench, KIT)
                        return self.respond(200, tasks.inspect_task(folder, reports_root=daily_root))
                    return self.respond(200, tasks.stop(folder))
                if post and match[2] == "start":
                    config = tasks.config_from_json(
                        body.get("config"), self.server.bench, allow_local_sut=allow_local_sut
                    )
                    key = body.get("key") or ""
                    if not isinstance(key, str) or len(key) > 2048 or any(ord(c) < 32 for c in key):
                        raise ValueError("API Key 格式无效")
                    endpoint = (tasks.sdk.llm_endpoint(config["sdk_profile"], config["endpoint"], os.environ)
                                if config.get("sdk_profile") else config["endpoint"])
                    if not key and endpoint == tasks.DEFAULT["endpoint"]:
                        key = self.server.credential
                    keys = body.get("service_keys") or {}
                    if (not isinstance(keys, dict) or set(keys) - {"embedding", "reranker"} or
                        any(not isinstance(v, str) or len(v) > 2048 or any(ord(c) < 32 for c in v) for v in keys.values())):
                        raise ValueError("服务凭据格式无效")
                    return self.respond(
                        202,
                        tasks.start(
                            folder,
                            Path(__file__).resolve(),
                            key,
                            self.server.bench,
                            config,
                            self.server.sut,
                            self.server.revision,
                            service_keys=keys,
                            max_concurrent=getattr(self.server, "max_concurrent", 0),
                            allow_local_sut=allow_local_sut,
                            reports_root=_daily_reports_root(self.server),
                        ),
                    )
            self.respond(404, {"error": "页面不存在"})
        except profiles.ModelProfileNotFound as error:
            self.respond(404, {"error": str(error)})
        except FileNotFoundError:
            self.respond(404, {"error": "所选任务、记录或资源尚不存在"})
        except BackendError as exc:
            self.respond(503, {"error": str(exc)})
        except tasks.Conflict as exc:
            self.respond(409, {"error": str(exc)})
        except (ValueError, TypeError, KeyError) as exc:
            self.respond(400, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except (OSError, subprocess.CalledProcessError):
            self.respond(500, {"error": "本机任务存储或执行进程不可用"})

    def explorer(self, path, params, body):
        root = self.server.task_root
        mcp = getattr(self.server, "explorer_mcp", "")
        if path == "/api/explorer" and body is None:
            return self.respond(
                200,
                {"tasks": explorer.task_catalog(root, reports_root=_daily_reports_root(self.server)), "mcp": bool(mcp)},
            )
        if path == "/api/explorer/resolve-report" and body is None:
            date_val = str(params.get("date") or "").strip()
            run_val = str(params.get("run") or "").strip()
            return self.respond(200, {"task_id": explorer.resolve_report_task(root, date=date_val, run_name=run_val)})
        match = re.fullmatch(r"/api/explorer/([0-9a-f]{32})/stores", path)
        if match and body is None:
            wanted_history = params.get("history")
            return self.respond(200, explorer.store_catalog(tasks.task_dir(root, match[1]), history=wanted_history))
        match = re.fullmatch(r"/api/explorer/([0-9a-f]{32})/questions", path)
        if match and body is None:
            return self.respond(200, explorer.task_questions_catalog(tasks.task_dir(root, match[1])))
        match = re.fullmatch(r"/api/explorer/(mcp|[0-9a-f]{32}/(?:[0-9a-f]{64}|logs-only))/([a-z]+)", path)
        if not match or (match[2] == "logs") != (body is None):
            return self.respond(404, {"error": "未知的浏览器接口"})
        source, operation = match.groups()
        if source == "mcp":
            status, result = explorer.mcp_read(mcp, operation, body, params, self.headers.get("Authorization"))
            return self.respond(status, result)
        ident, store = source.split("/")
        folder = tasks.task_dir(root, ident)
        if operation == "logs":
            return self.respond(200, explorer.log_page(folder, params))
        return self.respond(200, explorer.task_read(folder, store, operation, body))

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch(post=True)

    def do_DELETE(self):
        self.dispatch(delete=True)


def _warmup_console_caches(server) -> None:
    """Pre-warm heavy read-only report summary & defaults caches right after startup."""
    try:
        tasks.defaults(server.bench, cache=tasks.cache_defaults(server.task_root))
        tasks.sdk.catalog()
        daily_root = _daily_reports_root(server)
        daily_trigger.list_daily_runs(
            daily_root,
            server.bench,
            KIT,
            task_root=server.task_root,
        )
        _daily_reports_catalog(daily_root, task_root=server.task_root)
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=["serve", "worker"], default="serve")
    parser.add_argument("--port", type=int, default=8744)
    parser.add_argument("--root", type=Path, default=KIT / "work/console-tasks")
    parser.add_argument("--bench", type=Path, default=Path(os.environ.get("DAILY_BENCH_ROOT", "/Volumes/data1/agent-memory-daily-bench")))
    parser.add_argument("--daily-reports", type=Path, help="Optional scheduled daily reports directory (defaults to <bench>/reports)")
    parser.add_argument("--sut", type=Path, required=True, help="Clean Agent Memory source checkout")
    parser.add_argument("--task-dir", type=Path)
    parser.add_argument("--ask-key", action="store_true", help="Read a credential for the default endpoint without echo")
    parser.add_argument("--credential-env", help="Optional environment variable name carrying default endpoint API key")
    parser.add_argument("--public-origin", help="Optional trusted reverse-proxy origin, e.g. https://113.47.11.30")
    parser.add_argument("--max-concurrent", type=int, default=2, help="Max simultaneously running console tasks (0 = unlimited)")
    parser.add_argument("--explorer-mcp-url", help="Optional loopback HTTP origin of an active upstream MCP Explorer")
    parser.add_argument("--allow-local-sut-repos", action="store_true", help="Allow local filesystem git paths as custom SUT repositories (dev/test only)")
    args = parser.parse_args()
    bench = args.bench.resolve()
    sut = args.sut.resolve()
    if args.action == "worker":
        from backend_container import ephemeral_backend
        with console_ops.use_backend_factory(ephemeral_backend):
            return tasks.execute(args.task_dir.resolve(), KIT, bench, sut)
    os.umask(0o077)
    root = args.root.resolve()
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    revision = tasks.sut_revision(sut)
    pub_origin = _parse_public_origin(args.public_origin)
    if args.ask_key:
        key = getpass.getpass("Default provider key: ")
    elif args.credential_env:
        key = os.environ.get(args.credential_env, "").strip()
    else:
        key = ""
    with ConsoleHTTPServer(("127.0.0.1", args.port), Handler) as http:
        http.task_root, http.bench, http.sut, http.revision, http.credential = root, bench, sut, revision, key
        http.daily_reports = args.daily_reports.resolve() if args.daily_reports else (bench / "reports").resolve()
        http.public_origin = pub_origin
        http.max_concurrent = max(0, int(args.max_concurrent))
        http.allow_local_sut = bool(args.allow_local_sut_repos)
        http.tags = tasks.sut_tags(sut, revision)
        http.explorer_mcp = local_url(args.explorer_mcp_url, "http") if args.explorer_mcp_url else ""
        tasks.ensure_default_routine_configs(
            root, bench, KIT, allow_local_sut=http.allow_local_sut
        )
        profiles.list_system_profiles(root, kit=KIT, sut=sut)
        scheduler = daily_trigger.DailyScheduler(
            http.daily_reports,
            bench,
            KIT,
            sut,
            task_root=root,
            credential=key,
            allow_local=http.allow_local_sut,
        )
        scheduler.start()
        Thread(
            target=_warmup_console_caches,
            args=(http,),
            name="mem2-console-warmup",
            daemon=True,
        ).start()
        print(f"http://127.0.0.1:{http.server_port}/   Agent Memory {revision}", flush=True)
        try:
            http.serve_forever()
        finally:
            scheduler.stop()


if __name__ == "__main__":
    raise SystemExit(main())
