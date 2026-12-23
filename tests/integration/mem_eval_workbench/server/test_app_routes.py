"""FastAPI TestClient integration tests covering routes, security headers, CSRF, and errors."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from mem_eval_workbench.server import WorkbenchConfig, create_app
from mem_eval_workbench.server.services import daily_index, environment_service

SAME_ORIGIN = {"Origin": "http://testserver"}


def _make_client(tmp_path: Path) -> tuple[TestClient, WorkbenchConfig]:
    bench = tmp_path / "bench"
    sut = tmp_path / "sut"
    root = tmp_path / "tasks"
    reports = bench / "reports"
    bench.mkdir(parents=True)
    sut.mkdir(parents=True)
    reports.mkdir(parents=True)
    cfg = WorkbenchConfig(
        bench=bench,
        sut=sut,
        root=root,
        daily_reports=reports,
        enable_scheduler=False,
        allow_test_host=True,
    )
    app = create_app(cfg)

    def _fake_prune(root_dir: Path, **kw: object) -> dict:
        del root_dir
        return {
            "mode": "apply" if kw.get("apply") else "dry-run",
            "cutoff_date": "2026-04-01",
            "expired_dates": [],
            "totals": {"runs_inspected": 0, "reclaimed_bytes": 0},
        }

    app.state.prune_fn = _fake_prune
    return TestClient(app), cfg


def test_healthz_readyz_and_static_frontend_csp_etag(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    h = client.get("/healthz")
    assert h.status_code == 200
    assert h.json() == {"status": "ok"}
    assert h.headers["X-Request-ID"]
    assert h.headers["X-Content-Type-Options"] == "nosniff"
    assert "script-src 'self'" in h.headers["Content-Security-Policy"]

    r = client.get("/readyz")
    assert r.status_code == 200
    assert r.json()["status"] == "ready"

    idx = client.get("/")
    assert idx.status_code == 200
    assert "text/html" in idx.headers["content-type"]
    ver_match = re.search(r"/static/v/([A-Za-z0-9._-]+)/js/main\.js", idx.text)
    assert ver_match is not None
    asset_ver = ver_match.group(1)
    etag = idx.headers["ETag"]
    assert client.get("/", headers={"If-None-Match": etag}).status_code == 304

    js = client.get("/static/js/main.js")
    assert js.status_code == 200
    assert "javascript" in js.headers["content-type"]
    assert js.headers["Cache-Control"] == "private, no-cache"

    ver_js = client.get(f"/static/v/{asset_ver}/js/pages/tasks-list.js")
    assert ver_js.status_code == 200
    assert "immutable" in ver_js.headers["Cache-Control"]
    assert client.get("/static/v/staleversion0/js/pages/tasks-list.js").status_code == 404
    assert client.get(f"/static/v/{asset_ver}/..%2F..%2Fpyproject.toml").status_code in (400, 404)

    exp = client.get("/explorer/")
    assert exp.status_code == 200
    assert "frame-ancestors 'self'" in exp.headers["Content-Security-Policy"]
    assert client.get("/explorer/js/api.js").status_code == 200
    assert client.get("/explorer/static/js/api.js").status_code == 200


def test_index_shows_kit_commit_at_startup_and_revalidates_on_release(tmp_path: Path) -> None:
    kit = (tmp_path / "kit").resolve()
    cfg = WorkbenchConfig(bench=tmp_path, sut=tmp_path / "sut", root=tmp_path, kit_root=kit)
    initial = "ab12cd34" + "0" * 32
    released = "fedcba98" + "1" * 32
    revisions = {kit: initial}
    with patch.object(environment_service, "checkout_revision", revisions.get):
        client = TestClient(create_app(cfg))
        revisions[kit] = released
        index = client.get("/")
        assert f'title="工作台版本 {initial}">ab12cd34</code>' in index.text
        cached = {"If-None-Match": index.headers["ETag"]}
        assert client.get("/", headers=cached).status_code == 304
        updated = TestClient(create_app(cfg)).get("/", headers=cached)
        assert updated.status_code == 200
        assert f'title="工作台版本 {released}">fedcba98</code>' in updated.text
        assets = re.compile(r'/static/v/[^"]+')
        assert assets.findall(index.text) == assets.findall(updated.text)


def test_versioned_styles_keep_the_exact_source_order(tmp_path: Path) -> None:
    client, cfg = _make_client(tmp_path)
    root = cfg.resolved_frontend_dir()
    source = (root / "index.html").read_text(encoding="utf-8")
    paths = re.findall(r'rel="stylesheet" href="/static/([^"]+)"', source)
    expected = b"\n".join((root / name).read_bytes() for name in paths)
    links = re.findall(r'rel="stylesheet" href="([^"]+)"', client.get("/").text)
    assert len(links) == 1
    sheet = client.get(links[0])
    assert sheet.content == expected
    assert "immutable" in sheet.headers["cache-control"]
    assert client.get(links[0], headers={"If-None-Match": sheet.headers["etag"]}).status_code == 304


def test_index_without_kit_checkout_omits_version(tmp_path: Path) -> None:
    cfg = WorkbenchConfig(bench=tmp_path, sut=tmp_path, root=tmp_path, kit_root=tmp_path)
    index = TestClient(create_app(cfg)).get("/")
    assert index.status_code == 200
    assert "评测工作台" in index.text
    assert "workbench-version" not in index.text


def test_same_origin_csrf_host_and_path_traversal_guards(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)

    # Missing Origin on mutation -> 403 unified error JSON
    no_origin = client.post("/api/tasks", json={"name": "Blocked"})
    assert no_origin.status_code == 403
    err = no_origin.json()["error"]
    assert err["code"] == "origin_forbidden"
    assert err["request_id"] == no_origin.headers["X-Request-ID"]

    # Foreign Origin -> 403
    bad_origin = client.post(
        "/api/tasks",
        json={"name": "Evil"},
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    # Foreign Host -> 403
    bad_host = client.get("/api/defaults", headers={"Host": "evil.example"})
    assert bad_host.status_code == 403
    assert bad_host.json()["error"]["code"] == "host_forbidden"

    # Path traversal rejected (never leaks files outside frontend/reports root)
    trav = client.get("/static/..%2F..%2Fpyproject.toml")
    assert trav.status_code in (400, 404)
    trav2 = client.get("/daily-reports/..%2F..%2Fpyproject.toml/daily-suite-index.md")
    assert trav2.status_code in (400, 404)


def test_frontend_snapshot_hashes_content_and_rejects_stale_versions(tmp_path: Path) -> None:
    bench, sut, root = tmp_path / "bench", tmp_path / "sut", tmp_path / "tasks"
    reports, fe = bench / "reports", tmp_path / "frontend"
    (fe / "js").mkdir(parents=True)
    reports.mkdir(parents=True)
    sut.mkdir(parents=True)
    (fe / "index.html").write_text(
        '<!doctype html><script type="module" src="/static/js/main.js"></script>',
        encoding="utf-8",
    )
    main_js = fe / "js" / "main.js"
    main_js.write_text('console.log("aaaa");\n', encoding="utf-8")

    cfg = WorkbenchConfig(bench=bench, sut=sut, root=root, daily_reports=reports, frontend_dir=fe)
    c1 = TestClient(create_app(cfg))
    v1 = re.search(r"/static/v/([^/]+)/js/main\.js", c1.get("/").text).group(1)

    # Touching mtime only must NOT change content-based version
    st = main_js.stat()
    os.utime(main_js, ns=(st.st_atime_ns + 1_000_000, st.st_mtime_ns + 1_000_000))
    c1_touch = TestClient(create_app(cfg))
    v1_touch = re.search(r"/static/v/([^/]+)/js/main\.js", c1_touch.get("/").text).group(1)
    assert v1_touch == v1

    # Equal-length content change MUST change version, while c1 still serves frozen snapshot
    main_js.write_text('console.log("bbbb");\n', encoding="utf-8")
    assert c1.get(f"/static/v/{v1}/js/main.js").text == 'console.log("aaaa");\n'

    c2 = TestClient(create_app(cfg))
    v2 = re.search(r"/static/v/([^/]+)/js/main\.js", c2.get("/").text).group(1)
    assert v2 != v1
    assert c2.get(f"/static/v/{v2}/js/main.js").text == 'console.log("bbbb");\n'
    assert c2.get(f"/static/v/{v1}/js/main.js").status_code == 404


def test_defaults_ops_eval_sets_and_profiles_api(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)

    defs = client.get("/api/defaults")
    assert defs.status_code == 200
    defs_doc = defs.json()
    assert "113.46" not in defs_doc["config"]["endpoint"]
    assert "sampling" in defs_doc
    assert "sdk_profile" in defs_doc

    # Ops: sut-schema, maintenance prune, alerts policy, cache defaults/usage
    assert client.get("/api/sut-schema").status_code == 200
    prune = client.post(
        "/api/maintenance/prune",
        json={"keep_days": 7, "apply": False, "skip_backend": True},
        headers=SAME_ORIGIN,
    )
    assert prune.status_code == 200
    assert prune.json()["mode"] == "dry-run"

    pol = client.post(
        "/api/alerts/policy",
        json={"enabled": True, "webhook_url": "https://hooks.example.invalid/a"},
        headers=SAME_ORIGIN,
    )
    assert pol.status_code == 200
    assert client.get("/api/alerts/policy").json()["enabled"] is True

    cd = client.post("/api/cache-defaults", json={"llm": False}, headers=SAME_ORIGIN)
    assert cd.status_code == 200
    assert cd.json()["llm"] is False
    assert client.get("/api/cache/defaults").json()["llm"] is False
    assert client.get("/api/cache-usage").status_code == 200

    # Eval sets
    es_create = client.post(
        "/api/eval-sets",
        json={"query_ids": ["q-1", "q-2"], "label": "Repro"},
        headers=SAME_ORIGIN,
    )
    assert es_create.status_code == 201
    es_id = es_create.json()["id"]
    assert client.get(f"/api/eval-sets/{es_id}").json()["query_count"] == 2
    assert (
        client.post(
            "/api/eval-sets/preview", json={"query_ids": ["q-1"]}, headers=SAME_ORIGIN
        ).status_code
        == 200
    )

    # Profiles CRUD & canonical resolve
    models = client.get("/api/model-profiles").json()["profiles"]
    assert models and models[0]["id"] == "default"
    sp_res = client.post(
        "/api/system-profiles",
        json={
            "id": "custom-sp",
            "name": "Custom Scheme",
            "subject_id": "agent_memory",
            "cutoff": 20,
            "method": {
                "base_preset": "baseline_top50",
                "engine": "in_memory",
                "access_mode": "sdk",
            },
        },
        headers=SAME_ORIGIN,
    )
    assert sp_res.status_code == 201
    assert client.get("/api/system-profiles/custom-sp").status_code == 200
    assert (
        client.post(
            "/api/canonical-profile/resolve",
            json={"base_preset": "baseline_top50", "cutoff": 20},
            headers=SAME_ORIGIN,
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/launch/sweep-preview",
            json={"profile_id": "custom-sp", "param_key": "cutoff", "values": [10, 20]},
            headers=SAME_ORIGIN,
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/system-profiles/custom-sp/delete",
            json={},
            headers=SAME_ORIGIN,
        ).status_code
        == 200
    )


def test_unified_error_envelopes_400_404_422(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)

    r404 = client.get("/api/tasks/00000000000000000000000000000000")
    assert r404.status_code == 404
    assert r404.json()["error"]["code"] == "not_found"

    r400 = client.post("/api/eval-sets/preview", json={"query_ids": []}, headers=SAME_ORIGIN)
    assert r400.status_code == 400
    assert r400.json()["error"]["code"] == "bad_request"

    # Malformed JSON triggers 422 validation error envelope
    r422 = client.post(
        "/api/tasks",
        content=b"{not-json",
        headers={**SAME_ORIGIN, "Content-Type": "application/json"},
    )
    assert r422.status_code == 422
    assert r422.json()["error"]["code"] == "validation_error"

    # Verify daily catalog endpoint works even when empty and with a report
    day = tmp_path / "bench" / "reports" / "2026-04-12" / "agent_memory__baseline_top50"
    day.mkdir(parents=True)
    (day / "daily_eval_report.json").write_text(
        json.dumps(
            {
                "1_test_subject": {
                    "subject_id": "agent_memory",
                    "subject_name": "Agent Memory",
                    "repository": "https://gitcode.com/openJiuwen/agent-memory.git",
                    "ref": "mem2.0",
                },
                "2_config_group": {"config_group": "baseline_top50", "primary_cutoff": 50},
                "3_question_results_and_accuracy": {
                    "overall_accuracy": {
                        "overall_mean_score_percent": 80.0,
                        "planned_questions": 422,
                        "succeeded_questions": 422,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    cat = client.get("/api/daily-reports?official_only=1")
    assert cat.status_code == 200
    assert len(cat.json()["days"]) == 1


def test_weekly_trend_isolated_from_daily_and_merges_retries_by_week(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    root = tmp_path / "bench" / "reports"

    def seed(batch: str, meta: dict, score: int, done: int = 1382) -> None:
        day = root / batch
        run = day / "agent_memory__baseline_top50"
        run.mkdir(parents=True)
        (day / ".console-suite").mkdir()
        (day / ".console-suite" / "suite.json").write_text(json.dumps(meta), encoding="utf-8")
        doc = {
            "1_test_subject": {
                "subject_id": "agent_memory",
                "subject_name": "Agent Memory",
                "ref": "mem2.0",
                "selection": {"selection_key": "shared"},
                "is_official_main": meta.get("is_official_main", True),
            },
            "2_config_group": {"config_group": "baseline_top50"},
            "3_question_results_and_accuracy": {
                "overall_accuracy": {
                    "planned_questions": 1382,
                    "succeeded_questions": done,
                    "overall_mean_score_percent": score,
                }
            },
            "4_question_token_usage_by_stage": {"totals_by_stage": {}},
            "6_cache_hit_rate_stats": {},
        }
        (run / "daily_eval_report.json").write_text(json.dumps(doc), encoding="utf-8")

    weekly = {"routine_plan": "weekly_locomo", "trigger": "manual", "is_official_main": False}
    seed("2026-12-05", {"trigger_source": "weekly_schedule"}, 73)
    seed("2026-12-11", {"routine_plan": "daily"}, 60)
    seed("2026-12-12", weekly, 78)
    seed("2026-12-13", weekly, 80)
    seed("2026-12-13_11-00-00", weekly, 96, done=20)
    seed("2026-12-13_12-00-00", {"trigger_source": "profile_suite"}, 99)
    (root / "daily-trend.html").write_text("old daily chart", encoding="utf-8")

    catalog = client.get("/api/daily-reports?period=weekly").json()
    assert len(catalog["days"]) == 4
    assert all(not row["is_formal_daily"] for d in catalog["days"] for row in d["runs"])
    versioned = "/api/daily-reports?period=weekly&revision=true"
    current = client.get(versioned).json()
    revision = current.pop("trend_revision")
    assert current == catalog
    assert client.get(versioned).json()["trend_revision"] == revision
    entry = root / catalog["days"][0]["runs"][0]["run_dir"] / "daily_eval_report.json"
    entry.write_bytes(entry.read_bytes() + b"\n")
    assert client.get(versioned).json()["trend_revision"] != revision
    weekly_doc = client.get("/api/daily/trend?period=weekly").json()
    assert [row["overall_mean_score_percent"] for row in weekly_doc["primary_rows"]] == [73, 80]
    assert weekly_doc["primary_rows"][1]["delta_mean_score_percent"] == 7
    assert len(weekly_doc["archived_rows"]) == 2
    default = client.get("/api/daily/trend").json()
    assert [row["overall_mean_score_percent"] for row in default["primary_rows"]] == [60]
    daily = client.get("/api/daily/trend?period=daily").json()
    assert [row["overall_mean_score_percent"] for row in daily["primary_rows"]] == [60]
    assert daily["primary_rows"][0]["delta_mean_score_percent"] is None
    for period in ("daily", "weekly"):
        html = client.get(f"/daily-reports/daily-trend.html?period={period}&embed=1")
        assert html.status_code == 200
        assert "trend-end-label" in html.text
        assert ("每周评测" in html.text) == (period == "weekly")
    assert client.get("/api/daily/trend?period=bogus").status_code == 422


def _write_daily_report_doc(report_json: Path, score: float) -> None:
    report_json.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "1_test_subject": {
            "subject_id": "agent_memory",
            "subject_name": "Agent Memory",
            "ref": "mem2.0",
            "selection": {"selection_key": "daily-422-v1"},
            "is_official_main": True,
        },
        "2_config_group": {"config_group": "baseline_top50"},
        "3_question_results_and_accuracy": {
            "overall_accuracy": {
                "planned_questions": 422,
                "succeeded_questions": 422,
                "overall_mean_score_percent": score,
            }
        },
        "4_question_token_usage_by_stage": {"totals_by_stage": {}},
        "6_cache_hit_rate_stats": {},
    }
    report_json.write_text(json.dumps(doc), encoding="utf-8")


def test_daily_catalog_and_period_trend_etag_and_server_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = _make_client(tmp_path)
    report_json = (
        tmp_path
        / "bench"
        / "reports"
        / "2026-12-20"
        / "agent_memory__baseline_top50"
        / "daily_eval_report.json"
    )
    _write_daily_report_doc(report_json, 75.5)

    cat_url = "/api/daily-reports?period=daily&revision=true"
    cat_resp = client.get(cat_url)
    assert cat_resp.status_code == 200
    cat_etag = cat_resp.headers["etag"]
    assert cat_resp.headers["cache-control"] == "private, no-cache"
    assert client.get(cat_url, headers={"If-None-Match": cat_etag}).status_code == 304

    build_calls = 0
    orig_period_trend = daily_index.period_trend

    def _spy_period_trend(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return orig_period_trend(*args, **kwargs)

    monkeypatch.setattr(daily_index, "period_trend", _spy_period_trend)
    trend_url = "/daily-reports/daily-trend.html?period=daily&embed=1"
    first = client.get(trend_url)
    assert first.status_code == 200 and build_calls == 1
    trend_etag = first.headers["etag"]
    assert first.headers["cache-control"] == "private, no-cache"

    # Hot cache hit and conditional 304 both skip period_trend recomputation.
    assert client.get(trend_url).content == first.content
    assert client.get(trend_url, headers={"If-None-Match": trend_etag}).status_code == 304
    assert build_calls == 1

    # Distinct byte length guarantees invalidation even on coarse-mtime filesystems.
    _write_daily_report_doc(report_json, 81.25)
    cat_after = client.get(cat_url, headers={"If-None-Match": cat_etag})
    assert cat_after.status_code == 200 and cat_after.headers["etag"] != cat_etag

    trend_after = client.get(trend_url, headers={"If-None-Match": trend_etag})
    assert trend_after.status_code == 200 and trend_after.headers["etag"] != trend_etag
    assert build_calls == 2 and "81.25" in trend_after.text

    other_client, _ = _make_client(tmp_path / "other_instance")
    assert "81.25" not in other_client.get(trend_url).text

    # /api/daily/runs omits historical log_tail, returns ETag, and supports 304.
    (report_json.parents[1] / "daily-trigger.log").write_text("hist-log-line\n", encoding="utf-8")
    runs_resp = client.get("/api/daily/runs")
    assert runs_resp.status_code == 200
    assert runs_resp.headers["cache-control"] == "private, no-cache"
    runs_etag = runs_resp.headers["etag"]
    assert runs_resp.json()["runs"][0]["log_tail"] == ""
    assert client.get("/api/daily/runs", headers={"If-None-Match": runs_etag}).status_code == 304
    detail_resp = client.get("/api/daily/runs/2026-12-20")
    assert detail_resp.status_code == 200 and "hist-log-line" in detail_resp.json()["log_tail"]
