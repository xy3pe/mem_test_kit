"""Offline, read-only instance of the configuration workbench for one target report."""

from __future__ import annotations

import json
import os
import sys
from html import escape
from pathlib import Path
from typing import Any, Mapping

import yaml

CONFIG_FILENAME = "daily_eval_config.html"
ASSETS = Path(__file__).with_name("console-ui")


def _snapshot_data(report, run_dir, sut=None):
    template = Path(os.getenv("MINI8_KIT", Path(__file__).resolve().parents[1])) / "template"
    if str(template) not in sys.path:
        sys.path.insert(0, str(template))
    from evaluation.control import canonical_method_profile as methods, console_sdk_profile as sdk
    from evaluation.control import native_profiles, sut_schema
    from evaluation.control.daily_console import COMPETITOR_FIELDS
    from evaluation.storage.profile_yaml import dump, read_snapshot

    target = report["1_test_subject"]
    subject = target["subject_id"]
    group = report["2_config_group"]
    meta = group.get("profile_metadata") or {}
    details = meta.get("profile_details") or {}
    params = group.get("system_params") or {}
    ref = meta.get("config_snapshot")
    title = meta.get("system_profile_name") or group["config_group"]
    stamp = target.get("started_at") or target.get("run_date") or ""
    canonical = params.get("canonical_profile") or {}
    access = params.get("access_mode") or target.get("access_mode") or details.get("access_mode") or canonical.get("access_mode")
    text = None
    doc = {}
    partial = False
    if ref:
        text = read_snapshot(run_dir, ref).decode()
        doc = yaml.safe_load(text)
        title = ref["name"]
        caption = f'{ref["time"]} · {ref["file"]}'
    else:
        # A historical SDK task can still have the exact public profile sealed by the runner.
        sdk_file = run_dir.parent / "sdk-profile.json"
        if (subject == "agent_memory" and params.get("sdk_profile_digest") and run_dir.name == "run"
                and not sdk_file.is_symlink() and sdk_file.is_file()):
            public = json.loads(sdk_file.read_bytes())
            if sdk.digest(public) != params["sdk_profile_digest"]:
                raise ValueError("历史 SDK 配置快照校验失败")
            doc = sdk.validate(public["profile"])
            text = dump(doc)
        partial = text is None
        caption = f'{stamp} · ' + ("历史报告仅归档了部分参数" if partial else "历史 SDK 配置")
    known = set()
    if partial and subject == "agent_memory":
        overrides = {}
        packs = canonical.get("feature_packs")
        if isinstance(packs, list):
            for key in packs:
                overrides.update(methods.FEATURE_PACKS.get(key, {}).get("patch", {}))
            overrides.setdefault("globals.vector_enabled", "hybrid_recall" in packs)
        overrides.update(canonical.get("overrides") or {})
        overrides.update(params.get("memory_overrides") or {})
        for source, path in (("infer", "globals.add_infer"), ("classifier", "classifier.default.target"),
                             ("query_rewrite_enabled", "query_parser.default.params.rewrite_enabled"),
                             ("schema_temporal_enabled", "globals.schema_temporal_enabled"),
                             ("engine", "engine.default.target")):
            if source in params:
                overrides[path] = params[source]
        if "engine" in canonical:
            overrides.setdefault("engine.default.target", canonical["engine"])
        supported = set(methods._flatten_leaf_map(methods.BASE_METHOD_DEFAULTS)) | sdk.BASE.keys() | sdk.OPTIONAL.keys()
        for path, value in overrides.items():
            if path in supported or path == "engine.default.target":
                methods._set_dotted(doc, path, value)
                known.add(path)
    elif partial:
        doc = {k: params[k] for k in COMPETITOR_FIELDS.get(subject, {}) if k in params}

    if partial:
        note = "仅包含从历史报告还原的配置项" if doc else "历史报告没有可还原的配置项"
        text = f"# 部分配置：{note}。\n" + dump(doc)

    model_id = meta.get("model_profile_id") or "archived"
    roles = {key: group.get(source) or {} for key, source in (
        ("construction_llm", "llm"), ("qa_llm", "qa_llm"), ("judge_llm", "judge_llm"), ("embedding", "embedding"))}
    roles["reranker"] = {"model": meta.get("reranker_model")}
    for key, source in (("qa_llm", "qa_model"), ("judge_llm", "judge_model"), ("embedding", "embedding_model")):
        if not roles[key].get("model") and meta.get(source):
            roles[key] = {**roles[key], "model": meta[source]}
    for key, role in (details.get("roles") or {}).items():
        roles[key] = {**role, **roles.get(key, {})} if roles.get(key, {}).get("model") else role
    record = {"name": title, "subject_id": subject, "preferred_model_profile_id": model_id,
              "description": details.get("description", group.get("description", "")),
              "daily_routine": details.get("daily_routine"), "cutoff": group.get("primary_cutoff"),
              "cutoffs": group.get("cutoffs", []), "native_config": doc}
    cat = {}
    initial = None
    if subject == "agent_memory":
        schema = {"parameters": sut_schema.load_sut_schema(sut)["parameters"]}
        cat = methods.catalog(extra_schema=schema)
        method = native_profiles.canvas_method(doc, access or "sdk")
        if not ref and params.get("engine") in cat["engines"]:
            method["engine"] = params["engine"]
        record["method"] = method
        resolved = methods.resolve_canonical_method(method, extra_specs=schema["parameters"])
        initial = {key: resolved[key] for key in ("canonical", "resolved", "sdk_profile")}
    else:
        record["method"] = {"system_params": doc}
    return {
        "subject": subject, "subjectInfo": {"label": target.get("subject_name") or subject,
            "fields": COMPETITOR_FIELDS.get(subject, {}), "config": {}},
        "record": record, "initial": initial, "cat": cat, "access_mode": access,
        "models": {"profiles": [{"id": model_id, "name": meta.get("model_profile_name") or "任务模型",
                                 "roles": roles}]},
        "yaml": text, "partial": partial, "known": sorted(known), "caption": caption,
        "identity": ref["sha256"] if ref else target.get("run_id"), "summary": group if partial else None,
    }


def render_report_config(report: Mapping[str, Any], run_dir: Path, *, sut=None) -> str:
    snapshot = _snapshot_data(report, run_dir, sut or os.getenv("MINI8_SUT"))
    # Inline the workbench for downloadable reports. The sandboxed document needs no network access.
    shell = (ASSETS / "index.html").read_text()
    before, assets = shell.split("<!-- workbench assets -->")
    _, after = assets.split("<!-- end workbench assets -->")
    styles = "\n".join((ASSETS / name).read_text() for name in ("console.css", "plugin-canvas.css"))
    scripts = "\n".join((ASSETS / name).read_text() for name in (
        "console-format.js", "plugin-canvas.js", "native-canvas.js", "profile-editor.js"))
    data = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    body = after.replace('href="#/', 'href="/#/').replace('data-nav="config"', 'data-nav="config" aria-current="page"')
    body = body.replace("本地实例", "只读快照").replace('aria-busy="true"', 'aria-busy="false"')
    bootstrap = """
const snapshot = JSON.parse(document.getElementById("snapshot-data").textContent);
mountProfileDetail({...snapshot, main: document.getElementById("main"), snapshot,
  nativeDoc: snapshot.subject === "agent_memory" ? snapshot.record.native_config : null});
"""
    js = f'<script type="application/json" id="snapshot-data">{data}</script><script>{scripts}\n{bootstrap}</script>'
    before = before.replace("任务管理 · Agent Memory", escape(snapshot["record"]["name"]) + " · 只读配置详情")
    return before + f"<style>{styles}</style>" + body.replace("</body>", js + "</body>")
