"""Offline, read-only configuration snapshot renderer for one daily report."""

from __future__ import annotations

import json
from collections.abc import Mapping
from html import escape
from pathlib import Path
from typing import Any

import yaml

from mem_eval.common.hashing import canonical_sha256
from mem_eval.storage.profile_yaml import dump as dump_yaml
from mem_eval.storage.profile_yaml import read_snapshot
from mem_eval_workbench.reporting.assets import load_report_asset
from mem_eval_workbench.reporting.theme import (
    REPORT_THEME_CSS,
    THEME_INIT_SCRIPT,
    THEME_TOGGLE_SCRIPT,
    render_topbar_html,
    safe_json_for_script,
)

CONFIG_FILENAME = "daily_eval_config.html"

_PARAM_TO_DOTTED: tuple[tuple[str, str], ...] = (
    ("infer", "globals.add_infer"),
    ("classifier", "classifier.default.target"),
    ("query_rewrite_enabled", "query_parser.default.params.rewrite_enabled"),
    ("schema_temporal_enabled", "globals.schema_temporal_enabled"),
    ("engine", "engine.default.target"),
)

_COMPETITOR_PARAM_KEYS: dict[str, tuple[str, ...]] = {
    "resurface": ("recall_paths", "rerank_enabled", "stem_english", "neighbour_candidates"),
    "mnemotree": ("chunk_size", "chunk_overlap", "batch_size", "tokenizer"),
    "starwing": ("adapter", "batch_size", "embed_max_concurrency"),
}


def _set_dotted(doc: dict[str, Any], path: str, value: Any) -> None:
    parts = [part for part in path.split(".") if part]
    if not parts:
        return
    cursor: dict[str, Any] = doc
    for part in parts[:-1]:
        existing = cursor.get(part)
        if not isinstance(existing, dict):
            existing = {}
            cursor[part] = existing
        cursor = existing
    cursor[parts[-1]] = value


def _reconstruct_partial_doc(
    subject: str,
    params: Mapping[str, Any],
    canonical: Mapping[str, Any],
) -> tuple[dict[str, Any], set[str]]:
    doc: dict[str, Any] = {}
    known: set[str] = set()
    if subject == "agent_memory":
        overrides: dict[str, Any] = {}
        packs = canonical.get("feature_packs")
        if isinstance(packs, list):
            overrides.setdefault("globals.vector_enabled", "hybrid_recall" in packs)
        for key in ("overrides", "memory_overrides"):
            src = canonical if key == "overrides" else params
            raw = src.get(key)
            if isinstance(raw, Mapping):
                overrides.update(raw)
        for source, dotted in _PARAM_TO_DOTTED:
            if source in params:
                overrides[dotted] = params[source]
        if "engine" in canonical:
            overrides.setdefault("engine.default.target", canonical["engine"])
        for dotted_path, value in overrides.items():
            if isinstance(dotted_path, str) and "." in dotted_path:
                _set_dotted(doc, dotted_path, value)
                known.add(dotted_path)
    else:
        allowed = _COMPETITOR_PARAM_KEYS.get(subject)
        if allowed:
            doc = {k: params[k] for k in allowed if k in params}
        else:
            doc = {k: v for k, v in params.items() if k != "canonical_profile"}
    return doc, known


def _collect_roles(group: Mapping[str, Any], meta: Mapping[str, Any]) -> dict[str, Any]:
    details = (
        meta.get("profile_details") if isinstance(meta.get("profile_details"), Mapping) else {}
    )
    role_sources = (
        ("construction_llm", "llm"),
        ("qa_llm", "qa_llm"),
        ("judge_llm", "judge_llm"),
        ("embedding", "embedding"),
    )
    roles: dict[str, Any] = {role_key: dict(group.get(src) or {}) for role_key, src in role_sources}
    roles["reranker"] = {"model": meta.get("reranker_model")}
    for role_key, source in (
        ("qa_llm", "qa_model"),
        ("judge_llm", "judge_model"),
        ("embedding", "embedding_model"),
    ):
        if not roles[role_key].get("model") and meta.get(source):
            roles[role_key] = {**roles[role_key], "model": meta[source]}
    raw_detail_roles = details.get("roles")
    if isinstance(raw_detail_roles, Mapping):
        for role_key, role_val in raw_detail_roles.items():
            if not isinstance(role_val, Mapping):
                continue
            existing = roles.get(role_key) or {}
            roles[role_key] = {**role_val, **existing} if existing.get("model") else dict(role_val)
    return roles


def _load_frozen_or_sdk_yaml(
    *,
    subject: str,
    run_dir: Path,
    ref: Mapping[str, Any] | None,
    params: Mapping[str, Any],
) -> tuple[str | None, dict[str, Any], str | None, str]:
    if ref:
        try:
            text = read_snapshot(run_dir, ref).decode("utf-8")
        except ValueError as exc:
            raise ValueError(f"配置快照校验失败: {exc}") from exc
        doc = yaml.safe_load(text) or {}
        if not isinstance(doc, dict):
            doc = {}
        return (
            text,
            doc,
            str(ref.get("name") or ""),
            f"{ref.get('time', '')} · {ref.get('file', '')}",
        )

    sdk_file = run_dir.parent / "sdk-profile.json"
    sdk_digest = params.get("sdk_profile_digest")
    has_sdk_context = subject == "agent_memory" and bool(sdk_digest) and run_dir.name == "run"
    if has_sdk_context and not sdk_file.is_symlink() and sdk_file.is_file():
        public = json.loads(sdk_file.read_bytes())
        if canonical_sha256(public) != str(sdk_digest):
            raise ValueError("历史 SDK 配置快照校验失败")
        profile = public.get("profile")
        doc = dict(profile) if isinstance(profile, Mapping) else {}
        return dump_yaml(doc), doc, None, "历史 SDK 配置"
    return None, {}, None, ""


def build_config_snapshot(
    report: Mapping[str, Any],
    run_dir: Path,
) -> dict[str, Any]:
    """Assemble the read-only configuration snapshot data for a daily report."""
    target = report["1_test_subject"]
    subject = str(target["subject_id"])
    group = report["2_config_group"]
    meta = group.get("profile_metadata") or {}
    details = meta.get("profile_details") or {}
    params = group.get("system_params") or {}
    ref = meta.get("config_snapshot") if isinstance(meta.get("config_snapshot"), Mapping) else None
    title = str(meta.get("system_profile_name") or group["config_group"])
    stamp = str(target.get("started_at") or target.get("run_date") or "")
    canonical = params.get("canonical_profile") or {}
    access = (
        params.get("access_mode")
        or target.get("access_mode")
        or details.get("access_mode")
        or canonical.get("access_mode")
    )

    text, doc, ref_title, ref_caption = _load_frozen_or_sdk_yaml(
        subject=subject,
        run_dir=run_dir,
        ref=ref,
        params=params,
    )
    if ref_title:
        title = ref_title
    partial = text is None
    known: set[str] = set()
    if partial:
        doc, known = _reconstruct_partial_doc(subject, params, canonical)
        note = "仅包含从历史报告还原的配置项" if doc else "历史报告没有可还原的配置项"
        text = f"# 部分配置：{note}。\n" + dump_yaml(doc)
        caption = f"{stamp} · 历史报告仅归档了部分参数"
    else:
        caption = ref_caption or f"{stamp} · 历史 SDK 配置"

    model_id = str(meta.get("model_profile_id") or "archived")
    roles = _collect_roles(group, meta)
    record = {
        "name": title,
        "subject_id": subject,
        "preferred_model_profile_id": model_id,
        "description": details.get("description", group.get("description", "")),
        "daily_routine": details.get("daily_routine"),
        "cutoff": group.get("primary_cutoff"),
        "cutoffs": group.get("cutoffs", []),
        "native_config": doc,
    }
    return {
        "subject": subject,
        "subjectInfo": {"label": target.get("subject_name") or subject, "config": {}},
        "record": record,
        "access_mode": access,
        "models": {
            "profiles": [
                {
                    "id": model_id,
                    "name": meta.get("model_profile_name") or "任务模型",
                    "roles": roles,
                }
            ]
        },
        "yaml": text,
        "partial": partial,
        "known": sorted(known),
        "caption": caption,
        "identity": ref["sha256"] if ref else target.get("run_id"),
        "summary": group if partial else None,
    }


def _render_roles_table(roles: Mapping[str, Any]) -> str:
    rows: list[str] = []
    for role_key, label in (
        ("construction_llm", "建库 LLM"),
        ("qa_llm", "作答 LLM"),
        ("judge_llm", "判分 LLM"),
        ("embedding", "Embedding"),
        ("reranker", "Reranker"),
    ):
        cfg = roles.get(role_key)
        if not isinstance(cfg, Mapping) or not any(v not in (None, "", {}) for v in cfg.values()):
            continue
        model = str(cfg.get("model") or "—")
        endpoint = str(cfg.get("endpoint") or "—")
        rows.append(
            f"<tr><td>{escape(label)}</td><td><code>{escape(model)}</code></td>"
            f"<td><code>{escape(endpoint)}</code></td></tr>"
        )
    if not rows:
        return '<p class="note">无模型配置明细。</p>'
    return (
        '<div class="scroll"><table><thead><tr>'
        "<th>模型角色</th><th>模型名称</th><th>服务地址</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


def render_report_config(
    report: Mapping[str, Any],
    run_dir: Path,
    *,
    sut: str | None = None,
) -> str:
    """Render an offline, zero-CDN, read-only configuration snapshot HTML page."""
    _ = sut
    snapshot = build_config_snapshot(report, Path(run_dir))
    record = snapshot["record"]
    roles = snapshot["models"]["profiles"][0]["roles"]
    data_json = safe_json_for_script(snapshot)
    script_js = load_report_asset("config_snapshot.js")
    topbar_html = render_topbar_html(
        breadcrumbs=[
            ("每日评测报告", "daily_eval_report.html"),
            (f"{record['name']} · 只读快照", None),
        ],
        badges=[
            ("只读快照", "info"),
            (
                "部分还原" if snapshot["partial"] else "完整冻结快照",
                "warn" if snapshot["partial"] else "pass",
            ),
        ],
    )
    summary_json = (
        f"<details><summary>历史报告原始配置摘要</summary>"
        f"<pre>{escape(json.dumps(snapshot['summary'], ensure_ascii=False, indent=2))}</pre>"
        "</details>"
        if snapshot["partial"] and snapshot.get("summary")
        else ""
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(str(record["name"]))} · 只读配置详情</title>
{THEME_INIT_SCRIPT}
<style>
{REPORT_THEME_CSS}
</style>
</head>
<body>
{topbar_html}
<main id="main" data-nav="config" aria-current="page" aria-busy="false">
<header class="page-head">
  <div class="eyebrow">只读配置快照 · {escape(str(snapshot["subjectInfo"]["label"]))}</div>
  <h1>{escape(str(record["name"]))}</h1>
  <p class="meta">
    {escape(str(snapshot["caption"]))} · 标识
    <code>{escape(str(snapshot["identity"] or "—"))}</code>
  </p>
</header>
<section>
  <h2>模型角色配置</h2>
  {_render_roles_table(roles)}
</section>
<section>
  <h2>原生 YAML 配置快照
    <button type="button" id="copy-yaml-btn" class="chip" style="margin-left:auto">
      复制 YAML
    </button>
  </h2>
  <pre id="snapshot-yaml-pre">{escape(str(snapshot["yaml"]))}</pre>
  {summary_json}
</section>
</main>
<script type="application/json" id="snapshot-data">{data_json}</script>
{THEME_TOGGLE_SCRIPT}
<script>{script_js}</script>
</body></html>
"""


_snapshot_data = build_config_snapshot

__all__ = [
    "CONFIG_FILENAME",
    "build_config_snapshot",
    "render_report_config",
]
