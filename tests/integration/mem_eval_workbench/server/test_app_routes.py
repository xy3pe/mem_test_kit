"""FastAPI TestClient integration tests covering routes, security headers, CSRF, and errors."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from mem_eval_workbench.server import WorkbenchConfig, create_app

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
    assert "/static/v/" in idx.text
    assert "/js/main.js" in idx.text
    etag = idx.headers["ETag"]
    assert client.get("/", headers={"If-None-Match": etag}).status_code == 304

    js = client.get("/static/js/main.js")
    assert js.status_code == 200
    assert "javascript" in js.headers["content-type"]
    assert js.headers["Cache-Control"] == "private, no-cache"

    ver_js = client.get("/static/v/abc123def456/js/pages/tasks-list.js")
    assert ver_js.status_code == 200
    assert "immutable" in ver_js.headers["Cache-Control"]
    assert client.get("/static/v/abc123def456/..%2F..%2Fpyproject.toml").status_code in (400, 404)

    exp = client.get("/explorer/")
    assert exp.status_code == 200
    assert "frame-ancestors 'self'" in exp.headers["Content-Security-Policy"]
    assert client.get("/explorer/js/api.js").status_code == 200
    assert client.get("/explorer/static/js/api.js").status_code == 200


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


def test_defaults_ops_eval_sets_and_profiles_api(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)

    defs = client.get("/api/defaults")
    assert defs.status_code == 200
    defs_doc = defs.json()
    assert "113.46" not in defs_doc["config"]["endpoint"]
    assert "samples" in defs_doc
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
