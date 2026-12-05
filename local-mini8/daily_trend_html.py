"""Self-contained interactive HTML trend dashboard renderer for daily-trend.json."""

from __future__ import annotations

import json
import math
from html import escape
from typing import Any, Mapping

from failure_diagnosis import FAILURE_TAXONOMY
from report_theme import (
    REPORT_THEME_CSS,
    THEME_INIT_SCRIPT,
    THEME_TOGGLE_SCRIPT,
    render_topbar_html,
)


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(item) for item in value]
    return value


def _safe_json_for_script(obj: Any) -> str:
    return (
        json.dumps(
            _sanitize_json_value(obj),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_daily_trend_html(trend: Mapping[str, Any]) -> str:
    """Render a zero-CDN interactive cross-day evaluation trend dashboard."""
    primary_rows = list(trend.get("primary_rows") or ())
    archived_rows = list(trend.get("archived_rows") or ())
    generated_at = str(trend.get("generated_at") or "")
    date_count = int(trend.get("date_count") or 0)
    report_count = int(trend.get("report_count") or 0)

    raw_keys = {
        str(r.get("selection_key") or "default")
        for r in primary_rows
        if isinstance(r, Mapping)
    } | {
        str(r.get("selection_key") or "default")
        for r in archived_rows
        if isinstance(r, Mapping) and not r.get("is_smoke") and not r.get("is_custom_branch")
    }
    if not raw_keys:
        raw_keys = {
            str(r.get("selection_key") or "default")
            for r in archived_rows
            if isinstance(r, Mapping)
        }

    def _selection_key_priority(sk: str) -> tuple[int, int, str]:
        low = sk.lower()
        is_smoke_key = any(tok in low for tok in ("smoke", "mini", "console-one", "one-"))
        # Prefer formal daily 422 / daily pools first, then higher question count, then alphabetical.
        if low == "daily-v1-422":
            tier = 0
        elif low.startswith("daily") and not is_smoke_key:
            tier = 1
        elif not is_smoke_key:
            tier = 2
        else:
            tier = 3
        has_primary = 0 if any(str(r.get("selection_key") or "default") == sk for r in primary_rows) else 1
        return (tier, has_primary, sk)

    selection_keys = sorted(raw_keys, key=_selection_key_priority) or ["default"]

    payload = {
        "generated_at": generated_at,
        "date_count": date_count,
        "report_count": report_count,
        "selection_keys": selection_keys,
        "primary_rows": primary_rows,
        "archived_rows": archived_rows,
    }
    embedded_json = _safe_json_for_script(payload)

    sel_options = "".join(
        f'<option value="{escape(sk)}">{escape(sk)}</option>' for sk in selection_keys
    )
    topbar_html = render_topbar_html(
        breadcrumbs=[("报告总目录", "./"), ("跨天趋势看板", None)],
        badges=[
            (f"{date_count} 天", "info"),
            (f"{report_count} 份报告", "neutral"),
        ],
    )

    diag_labels_map = {
        "context_noise": "上下文干扰",
        "reasoning_error": "推理/作答错误",
        "format_mismatch": "格式偏差",
        "judge_mismatch": "判分偏差",
        "passed": "通过",
        **{code: str(meta.get("label") or code) for code, meta in FAILURE_TAXONOMY.items()},
    }
    diag_labels_json = _safe_json_for_script(diag_labels_map)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>每日评测历史趋势看板</title>
{THEME_INIT_SCRIPT}
<script>
(function(){{try{{
  var inFrame=false;
  try{{inFrame=window.self!==window.top;}}catch(e){{inFrame=true;}}
  if(inFrame||/[?&]embed=1(?:&|$)/.test(location.search)){{
    document.documentElement.classList.add('is-embed');
    document.documentElement.setAttribute('data-theme','light');
  }}
}}catch(e){{}}}})();
</script>
<style>
{REPORT_THEME_CSS}
html.is-embed{{
  --bg:transparent;
  --shadow-sm:none;
}}
html.is-embed body{{background:transparent;overflow-x:hidden}}
html.is-embed .topbar,html.is-embed header.page-head,html.is-embed footer{{display:none!important}}
html.is-embed .embed-hide{{display:none!important}}
html.is-embed main{{max-width:none;margin:0;padding:0 0 8px}}
html.is-embed .toolbar{{margin:0 0 14px;background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);padding:11px 14px}}
html.is-embed .cards{{margin:0 0 16px}}
html.is-embed h2{{margin:20px 0 10px;font-size:15px;font-weight:650}}
html.is-embed h2::before{{display:none}}
html.is-embed .chart-wrap{{margin:0 0 16px}}
html.is-embed .scroll{{margin:0 0 16px}}
html.is-embed .chip.active{{background:#18181b;border-color:#18181b;color:#ffffff;font-weight:600}}
html.is-embed .card .val.val-accent{{color:var(--ink)}}
.card-actions{{display:flex;align-items:center;gap:10px;margin-top:10px;padding-top:9px;border-top:1px solid var(--line);font-size:12px;font-weight:600}}
.card-actions a{{color:var(--accent)}}
th.col-sticky-r,td.col-sticky-r{{position:sticky;right:0;z-index:2;white-space:nowrap;box-shadow:-1px 0 0 var(--line)}}
th.col-sticky-r{{background:var(--surface-2);z-index:3}}
tbody tr td.col-sticky-r{{background:var(--surface)}}
tbody tr:nth-child(even) td.col-sticky-r{{background:var(--surface-2)}}
tbody tr:hover td.col-sticky-r{{background:var(--surface-hover)}}
.subj-link{{color:var(--ink);font-weight:600}}
.subj-link:hover{{color:var(--accent)}}
</style>
</head>
<body>
{topbar_html}
<main>
<header class="page-head">
  <div class="eyebrow">Mem2 每日多对象记忆评测 · 跨天趋势看板</div>
  <h1>每日评测历史趋势与根因演化</h1>
  <p class="meta">更新时间：{escape(generated_at)} · 累计留存 {date_count} 天 / {report_count} 份报告（主趋势仅含每日最新完整运行，8h 兜底与同日重跑记录单独归档）</p>
</header>

<div class="toolbar">
  <label for="sel-filter"><strong>样本集：</strong></label>
  <select id="sel-filter">{sel_options}</select>
  <div class="chip-group" id="metric-tabs" style="margin-left:8px" role="tablist" aria-label="趋势指标切换">
    <button type="button" class="chip active" data-metric="score">综合均分 (%)</button>
    <button type="button" class="chip" data-metric="retrieval_p95">检索 P95 (ms)</button>
    <button type="button" class="chip" data-metric="retrieval_local_p95">本地检索 P95 (ms)</button>
    <button type="button" class="chip" data-metric="add_turn_p50">写入 P50 (ms/turn)</button>
    <button type="button" class="chip" data-metric="add_effective_turn">写入均摊 (ms/turn)</button>
    <button type="button" class="chip" data-metric="user_e2e_p50">用户 E2E P50 (s)</button>
  </div>
  <div style="margin-left:auto;display:inline-flex;align-items:center;gap:14px;flex-wrap:wrap">
    <label id="auto-scale-wrap" style="font-size:13px;color:var(--muted);display:inline-flex;align-items:center;gap:6px;cursor:pointer">
      <input type="checkbox" id="auto-scale-y" checked> Y 轴自适应缩放
    </label>
    <label style="font-size:13px;color:var(--muted);display:inline-flex;align-items:center;gap:6px;cursor:pointer">
      <input type="checkbox" id="show-incomplete"> 图表包含未完成（8h 兜底）记录
    </label>
  </div>
</div>

<div class="cards" id="kpi-cards"></div>

<h2 id="chart-heading">1. 综合均分跨天演进曲线（虚线标注代码版本变更，点击圆点打开报告）</h2>
<div class="chart-wrap" id="chart-wrap">
  <div class="legend" id="chart-legend"></div>
  <svg class="trend-svg" id="trend-svg" viewBox="0 0 960 320" preserveAspectRatio="xMidYMid meet"></svg>
  <div class="chart-popover" id="chart-popover"></div>
  <div class="tooltip" id="chart-tip">将鼠标悬停在数据点上查看详情，点击图例可显示/隐藏曲线。</div>
</div>

<div class="embed-hide">
<h2>2. 主趋势明细（最新在前）</h2>
<div class="scroll">
  <table>
    <thead>
      <tr>
        <th class="col-nowrap">评测日期</th>
        <th class="col-nowrap">测试对象（配置组）</th>
        <th class="col-nowrap">代码版本</th>
        <th class="num">完成题数</th>
        <th class="num">综合均分</th>
        <th class="num">较上次</th>
        <th class="num">金标召回率</th>
        <th class="num">检索 P50/P95 (ms)</th>
        <th class="num">写入 P50 (ms/turn)</th>
        <th class="col-nowrap">主要错因分布</th>
        <th class="num">LLM Token</th>
        <th class="num">总耗时（秒）</th>
        <th class="num">LLM / Emb 缓存</th>
        <th class="col-nowrap col-sticky-r">报告链接</th>
      </tr>
    </thead>
    <tbody id="primary-tbody"></tbody>
  </table>
</div>

<details id="archived-box">
  <summary id="archived-summary">同日历史重跑与未完成/8h 兜底记录归档</summary>
  <div class="scroll" style="margin-top:10px">
    <table>
      <thead>
        <tr>
          <th class="col-nowrap">批次目录</th>
          <th class="col-nowrap">测试对象（配置组）</th>
          <th class="col-nowrap">代码版本</th>
          <th class="num">完成题数</th>
          <th class="num">综合均分</th>
          <th class="col-nowrap">归档原因</th>
          <th class="num">LLM Token</th>
          <th class="col-nowrap col-sticky-r">报告链接</th>
        </tr>
      </thead>
      <tbody id="archived-tbody"></tbody>
    </table>
  </div>
</details>
</div>

<footer>
  <a href="daily-trend.json" target="_blank" rel="noopener noreferrer">趋势数据 (JSON)</a> · <a href="daily-trend.md" target="_blank" rel="noopener noreferrer">Markdown 版本</a> · <a href="./" target="_blank" rel="noopener noreferrer">全部报告目录</a>
</footer>
</main>
{THEME_TOGGLE_SCRIPT}
<script>
(function(){{
  var DATA = {embedded_json};
  var COLORS = ['#ea580c','#0d9488','#d97706','#6366f1','#db2777','#0284c7','#84cc16'];
  var DIAG_LABELS = {diag_labels_json};
  var allowServerDiff = document.documentElement.classList.contains('is-embed') || !!document.querySelector('meta[name="mem2-console"]');
  var selEl = document.getElementById('sel-filter');
  var incEl = document.getElementById('show-incomplete');
  var autoYEl = document.getElementById('auto-scale-y');
  var autoYWrap = document.getElementById('auto-scale-wrap');
  var metricTabs = document.getElementById('metric-tabs');
  var chartHeading = document.getElementById('chart-heading');
  var activeMetric = 'score';
  var METRICS = {{
    score: {{ field: 'overall_mean_score_percent', title: '1. 综合均分跨天演进曲线（虚线标注代码版本变更，点击圆点打开报告）', label: '综合均分', unit: '%', fixed100: true, digits: 2 }},
    retrieval_p95: {{ field: 'retrieval_p95_ms', title: '1. 检索 P95 时延演进曲线（ms，越低越好）', label: '检索 P95', unit: ' ms', fixed100: false, digits: 1 }},
    retrieval_local_p95: {{ field: 'retrieval_local_p95_ms', title: '1. 本地引擎检索 P95 时延演进曲线（ms，不含外部模型）', label: '本地检索 P95', unit: ' ms', fixed100: false, digits: 1 }},
    add_turn_p50: {{ field: 'add_turn_p50_ms', title: '1. 单轮写入接口返回 P50 时延演进曲线（ms/turn，越低越好）', label: '写入 P50', unit: ' ms', fixed100: false, digits: 1 }},
    add_effective_turn: {{ field: 'add_effective_turn_ms', title: '1. 写入端到端均摊时延演进曲线（含异步排空，ms/turn，越低越好）', label: '写入均摊', unit: ' ms', fixed100: false, digits: 1 }},
    user_e2e_p50: {{ field: 'user_e2e_p50_s', title: '1. 用户侧 E2E P50 时延演进曲线（秒，不含判分）', label: '用户 E2E P50', unit: ' s', fixed100: false, digits: 2 }}
  }};
  var hiddenSeries = {{}};

  function fmtMetric(v, cfg){{
    if (typeof v !== 'number' || !isFinite(v)) return '—';
    return v.toFixed(cfg.digits) + cfg.unit;
  }}

  function esc(s){{ return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }}
  function fmtPct(v, signed){{ if (typeof v !== 'number' || !isFinite(v)) return '—'; return (signed && v > 0 ? '+' : '') + v.toFixed(2) + '%'; }}
  function fmtNum(v, d){{ if (typeof v !== 'number' || !isFinite(v)) return '—'; return d ? v.toFixed(d) : Math.round(v).toLocaleString(); }}
  function fmtBatch(v){{ return String(v == null ? '' : v).replace(/^(\\d{{4}}-\\d{{2}}-\\d{{2}})_(\\d{{2}})-(\\d{{2}})-(\\d{{2}})$/, '$1 $2:$3:$4'); }}
  function fmtXAxis(v){{
    var s = String(v == null ? '' : v);
    var m = /^\\d{{4}}-(\\d{{2}}-\\d{{2}})_(\\d{{2}})-(\\d{{2}})-\\d{{2}}$/.exec(s);
    if (m) return m[1] + ' ' + m[2] + ':' + m[3];
    var d = /^\\d{{4}}-(\\d{{2}}-\\d{{2}})$/.exec(s);
    return d ? d[1] : s;
  }}
  function runDirNameOf(r){{
    var rd = String(r.run_dir || '').trim();
    if (rd) return rd.indexOf('/') !== -1 ? rd.split('/').pop() : rd;
    var rh = String(r.report_html || '').trim();
    var parts = rh.split('/').filter(Boolean);
    return parts.length >= 2 ? parts[parts.length - 2] : '';
  }}
  function deltaBadge(v){{
    if (typeof v !== 'number' || !isFinite(v)) return '<span class="badge flat">—</span>';
    var cls = v > 1e-6 ? 'up' : (v < -1e-6 ? 'down' : 'flat');
    return '<span class="badge ' + cls + '">' + esc(fmtPct(v, true)) + '</span>';
  }}
  function scoreBar(v){{
    if (typeof v !== 'number' || !isFinite(v)) return '<span class="muted">—</span>';
    var w = Math.max(0, Math.min(100, v));
    var cls = v >= 75 ? 'hi' : (v >= 45 ? 'mid' : 'lo');
    return '<span class="score-cell"><strong>' + esc(fmtPct(v)) + '</strong><span class="score-track"><span class="score-fill ' + cls + '" style="width:' + w.toFixed(1) + '%"></span></span></span>';
  }}
  function diagText(d){{
    if (!d || typeof d !== 'object') return '—';
    var parts = Object.keys(d).filter(function(k){{ return k !== 'passed' && d[k] > 0; }})
      .sort(function(a,b){{ return d[b] - d[a]; }})
      .slice(0, 3)
      .map(function(k){{ return (DIAG_LABELS[k] || k) + ':' + d[k]; }});
    return parts.length ? parts.join(' · ') : '无错题';
  }}
  function safeRelHref(raw){{
    if (typeof raw !== 'string') return '';
    var s = raw.trim();
    if (!s || s.charAt(0) === '/' || s.indexOf(':') !== -1 || s.indexOf('//') !== -1 || s.indexOf('\\\\') !== -1 || /(?:^|\\/)\\.\\.(?:\\/|$)/.test(s) || /[?#]/.test(s) || /[\\u0000-\\u001f\\u007f]/.test(s)) return '';
    return s;
  }}
  function fmtDone(r){{
    if (typeof r.succeeded_questions === 'number' && typeof r.planned_questions === 'number') return r.succeeded_questions + '/' + r.planned_questions;
    return '—';
  }}
  function fmtCache(r){{
    return fmtPct(r.llm_cache_hit_rate_percent) + ' / ' + fmtPct(r.embedding_cache_hit_rate_percent);
  }}
  function reportLinks(r){{
    var links = [];
    var rh = safeRelHref(r.report_html);
    if (rh) links.push('<a href="' + esc(rh) + '" target="_blank" rel="noopener noreferrer">报告 ↗</a>');
    var dd = safeRelHref(r.date_dir || r.batch_id || '');
    if (dd && r.has_summary !== false) links.push('<a href="' + esc(dd + '/daily-summary.html') + '" target="_blank" rel="noopener noreferrer">汇总 ↗</a>');
    return links.join(' · ') || '—';
  }}
  function subjectCell(r, bold){{
    var label = (r.subject_name || r.subject_id) + ' (' + r.config_group + ')';
    var inner = bold ? '<strong>' + esc(label) + '</strong>' : esc(label);
    var rh = safeRelHref(r.report_html);
    if (!rh) return inner;
    return '<a class="subj-link" href="' + esc(rh) + '" target="_blank" rel="noopener noreferrer">' + inner + '</a>';
  }}

  function notifyEmbedHeight(){{
    if (!document.documentElement.classList.contains('is-embed')) return;
    try {{
      var mainEl = document.querySelector('main');
      if (!mainEl) return;
      var h = Math.ceil(mainEl.offsetTop + mainEl.offsetHeight + 16);
      if (h > 0 && window.parent && window.parent !== window) {{
        var targetOrigin = (location.origin && location.origin !== 'null') ? location.origin : '*';
        window.parent.postMessage({{ type: 'mem2-daily-trend-height', height: h }}, targetOrigin);
      }}
    }} catch (e) {{}}
  }}

  function render(){{
    var sk = selEl.value;
    var inc = incEl.checked;
    var rowKey = function(r){{ return String(r.run_date || '') + '|' + String(r.date_dir || r.batch_id || ''); }};
    var prim = DATA.primary_rows.filter(function(r){{ return (r.selection_key || 'default') === sk; }})
      .slice().sort(function(a,b){{ return rowKey(a).localeCompare(rowKey(b)); }});
    var arch = DATA.archived_rows.filter(function(r){{ return (r.selection_key || 'default') === sk; }})
      .slice().sort(function(a,b){{ return rowKey(a).localeCompare(rowKey(b)); }});
    var cfg = METRICS[activeMetric] || METRICS.score;
    chartHeading.textContent = cfg.title;
    var valOf = function(r){{ var v = r[cfg.field]; return (typeof v === 'number' && isFinite(v)) ? v : null; }};
    var chartRows = inc
      ? prim.concat(arch.filter(function(r){{ return !r.is_custom_branch && !r.is_smoke && !r.is_complete && valOf(r) != null; }}))
      : prim;
    chartRows = chartRows.slice().sort(function(a,b){{ return rowKey(a).localeCompare(rowKey(b)); }});

    // KPI cards
    var latestBySeries = {{}};
    var prevBySeries = {{}};
    prim.forEach(function(r){{
      var k = (r.subject_name || r.subject_id) + ' (' + r.config_group + ')';
      if (latestBySeries[k]) prevBySeries[k] = latestBySeries[k];
      latestBySeries[k] = r;
    }});
    var cardsHtml = Object.keys(latestBySeries).map(function(k){{
      var r = latestBySeries[k];
      var prev = prevBySeries[k];
      var pct = typeof r.overall_mean_score_percent === 'number' && isFinite(r.overall_mean_score_percent) ? r.overall_mean_score_percent : null;
      var barW = pct == null ? 0 : Math.max(0, Math.min(100, pct));
      var barCls = pct == null ? 'lo' : (pct >= 75 ? 'hi' : (pct >= 45 ? 'mid' : 'lo'));
      var cardActs = [];
      var rh = safeRelHref(r.report_html);
      if (rh) cardActs.push('<a href="' + esc(rh) + '" target="_blank" rel="noopener noreferrer">查看报告 ↗</a>');
      var dd = safeRelHref(r.date_dir || r.batch_id || '');
      if (dd && r.has_summary !== false) cardActs.push('<a href="' + esc(dd + '/daily-summary.html') + '" target="_blank" rel="noopener noreferrer">当日汇总 ↗</a>');
      if (prev && allowServerDiff) {{
        var prevDate = safeRelHref(prev.date_dir || prev.batch_id || '');
        var prevRun = safeRelHref(runDirNameOf(prev));
        var curRun = safeRelHref(runDirNameOf(r));
        if (prevDate && prevRun && dd && curRun) {{
          var diffHref = '/daily-diffs/' + encodeURIComponent(prevDate) + '/' + encodeURIComponent(prevRun) + '/' + encodeURIComponent(dd) + '/' + encodeURIComponent(curRun);
          cardActs.push('<a href="' + esc(diffHref) + '" target="_blank" rel="noopener noreferrer" title="与上期主干 ' + esc(prev.run_date || prevDate) + ' 逐题对比">对比上期 Diff ↗</a>');
        }}
      }}
      return '<div class="card"><div class="label">' + esc(k) + '</div>'
        + '<div class="val val-accent">' + esc(fmtPct(pct)) + '</div>'
        + '<div style="margin:2px 0 8px"><span class="score-track" style="width:100%"><span class="score-fill ' + barCls + '" style="width:' + barW.toFixed(1) + '%"></span></span></div>'
        + '<div class="sub">' + esc(r.run_date) + ' · ' + deltaBadge(r.delta_mean_score_percent) + ' · <code>' + esc(r.commit || '—') + '</code></div>'
        + (cardActs.length ? '<div class="card-actions">' + cardActs.join('<span class="muted">·</span>') + '</div>' : '')
        + '</div>';
    }}).join('') || '<div class="card"><div class="label">当前样本集暂无完整记录</div><div class="val">—</div></div>';
    document.getElementById('kpi-cards').innerHTML = cardsHtml;

    // SVG Chart
    var svg = document.getElementById('trend-svg');
    var tip = document.getElementById('chart-tip');
    var pop = document.getElementById('chart-popover');
    var wrap = document.getElementById('chart-wrap');
    pop.style.display = 'none';
    var seriesMap = {{}};
    var xSet = {{}};
    var useBatchAxis = inc;
    if (!useBatchAxis) {{
      var seenSeriesDate = {{}};
      chartRows.forEach(function(r){{
        var sd = (r.subject_name || r.subject_id) + '|' + r.config_group + '|' + r.run_date;
        if (seenSeriesDate[sd]) useBatchAxis = true;
        seenSeriesDate[sd] = true;
      }});
    }}
    var xKeyOf = function(r){{ return useBatchAxis ? String(r.date_dir || r.batch_id || r.run_date || '') : String(r.run_date || ''); }};
    chartRows.forEach(function(r){{
      if (valOf(r) == null) return;
      var s = (r.subject_name || r.subject_id) + ' (' + r.config_group + ')';
      if (!seriesMap[s]) seriesMap[s] = [];
      seriesMap[s].push(r);
      xSet[xKeyOf(r)] = true;
    }});
    var dates = Object.keys(xSet).sort();
    var seriesNames = Object.keys(seriesMap).sort();
    seriesNames.forEach(function(name){{
      seriesMap[name].sort(function(a, b){{ return xKeyOf(a).localeCompare(xKeyOf(b)); }});
    }});

    document.getElementById('chart-legend').innerHTML = seriesNames.map(function(name, idx){{
      var col = COLORS[idx % COLORS.length];
      var off = hiddenSeries[name] ? 'opacity:0.4;text-decoration:line-through' : '';
      return '<span class="legend-item" data-series="' + esc(name) + '" style="' + off + '"><span class="swatch" style="background:' + col + '"></span>' + esc(name) + '</span>';
    }}).join('');
    document.querySelectorAll('#chart-legend .legend-item').forEach(function(el){{
      el.onclick = function(){{ var n = el.getAttribute('data-series'); hiddenSeries[n] = !hiddenSeries[n]; render(); }};
    }});

    if (!dates.length) {{
      svg.innerHTML = '<text x="480" y="160" text-anchor="middle" fill="var(--muted)" font-size="14">当前筛选下暂无可绘制的数据</text>';
    }} else {{
      var padL = 62, padR = 72, padT = 30, padB = 44, W = 960, H = 320;
      var plotW = W - padL - padR, plotH = H - padT - padB;
      var xOf = function(d){{
        var i = dates.indexOf(d);
        return dates.length === 1 ? padL + plotW / 2 : padL + (plotW * i) / (dates.length - 1);
      }};
      if (autoYWrap) autoYWrap.style.display = cfg.fixed100 ? 'inline-flex' : 'none';
      var minY = 0;
      var maxY = 100;
      var yTicks = [0, 25, 50, 75, 100];
      var obsMin = Infinity, obsMax = -Infinity;
      seriesNames.forEach(function(name){{
        if (hiddenSeries[name]) return;
        seriesMap[name].forEach(function(r){{
          var v = valOf(r);
          if (v != null) {{
            if (v < obsMin) obsMin = v;
            if (v > obsMax) obsMax = v;
          }}
        }});
      }});
      if (cfg.fixed100) {{
        if (autoYEl && autoYEl.checked && isFinite(obsMin) && isFinite(obsMax)) {{
          var rawSpan = Math.max(4, obsMax - obsMin);
          var niceSteps = [2, 5, 10, 20, 25];
          var stepY = niceSteps.find(function(s){{ return rawSpan / s <= 4; }}) || 25;
          minY = Math.max(0, Math.floor((obsMin - stepY * 0.6) / stepY) * stepY);
          maxY = Math.min(100, Math.ceil((obsMax + stepY * 0.6) / stepY) * stepY);
          if (maxY - minY < stepY * 2) {{
            minY = Math.max(0, minY - stepY);
            maxY = Math.min(100, maxY + stepY);
          }}
          yTicks = [];
          for (var tv = minY; tv <= maxY + 1e-6; tv += stepY) yTicks.push(Math.round(tv));
        }}
      }} else {{
        maxY = (isFinite(obsMax) && obsMax > 0) ? obsMax * 1.15 : 100;
        yTicks = [0, 0.25, 0.5, 0.75, 1.0].map(function(ratio){{ return maxY * ratio; }});
      }}
      var ySpan = Math.max(1e-6, maxY - minY);
      var yOf = function(v){{ return padT + plotH * (1 - Math.max(0, Math.min(ySpan, v - minY)) / ySpan); }};
      var defs = [];
      seriesNames.forEach(function(name, idx){{
        var col = COLORS[idx % COLORS.length];
        defs.push('<linearGradient id="grad-' + idx + '" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="' + col + '" stop-opacity="0.18"/><stop offset="100%" stop-color="' + col + '" stop-opacity="0.01"/></linearGradient>');
      }});
      var parts = ['<defs>' + defs.join('') + '</defs>'];
      yTicks.forEach(function(gv, tIdx){{
        var y = yOf(gv);
        var tickTxt = cfg.fixed100 ? Math.round(gv) + '%' : (gv >= 100 ? Math.round(gv) : gv.toFixed(1)) + cfg.unit;
        parts.push('<line x1="' + padL + '" y1="' + y + '" x2="' + (W - padR) + '" y2="' + y + '" stroke="var(--line)" stroke-width="1" stroke-dasharray="' + (tIdx === 0 ? '' : '3,3') + '"/>');
        parts.push('<text x="' + (padL - 8) + '" y="' + (y + 4) + '" text-anchor="end" fill="var(--muted)" font-size="11">' + esc(tickTxt) + '</text>');
      }});
      var maxTicks = useBatchAxis ? 6 : 8;
      var step = Math.max(1, Math.ceil(dates.length / maxTicks));
      dates.forEach(function(d, idx){{
        if (idx % step === 0 || idx === dates.length - 1) {{
          var tx = xOf(d);
          var anchor = tx > (W - padR - 24) ? 'end' : (tx < padL + 24 ? 'start' : 'middle');
          parts.push('<text x="' + tx + '" y="' + (H - 14) + '" text-anchor="' + anchor + '" fill="var(--muted)" font-size="11">' + esc(fmtXAxis(d)) + '</text>');
        }}
      }});
      var commitShownAtX = {{}};
      seriesNames.forEach(function(name, idx){{
        if (hiddenSeries[name]) return;
        var col = COLORS[idx % COLORS.length];
        var pts = seriesMap[name];
        var dAttr = pts.map(function(r, i){{ return (i === 0 ? 'M' : 'L') + xOf(xKeyOf(r)).toFixed(1) + ',' + yOf(valOf(r)).toFixed(1); }}).join(' ');
        if (pts.length > 1) {{
          var firstX = xOf(xKeyOf(pts[0])).toFixed(1);
          var lastX = xOf(xKeyOf(pts[pts.length - 1])).toFixed(1);
          var baseY = yOf(minY).toFixed(1);
          parts.push('<path d="' + dAttr + ' L' + lastX + ',' + baseY + ' L' + firstX + ',' + baseY + ' Z" fill="url(#grad-' + idx + ')"/>');
        }}
        parts.push('<path d="' + dAttr + '" fill="none" stroke="' + col + '" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/>');
        var prevCommit = null;
        var prevCfgFp = null;
        var prevModel = null;
        var prevJudge = null;
        pts.forEach(function(r){{
          var xk = xKeyOf(r);
          var mVal = valOf(r);
          var cx = xOf(xk), cy = yOf(mVal);
          var changeTags = [];
          if (r.commit && prevCommit && r.commit !== prevCommit) changeTags.push(String(r.commit).slice(0, 7));
          if (r.config_fingerprint && prevCfgFp && r.config_fingerprint !== prevCfgFp) changeTags.push('配置:' + String(r.config_fingerprint).slice(0, 6));
          if (r.sut_model && prevModel && r.sut_model !== prevModel) changeTags.push('模型:' + String(r.sut_model).slice(0, 12));
          if (r.judge_model && prevJudge && r.judge_model !== prevJudge) changeTags.push('Judge:' + String(r.judge_model).slice(0, 10));
          if (changeTags.length) {{
            var tagTxt = changeTags.join(' · ');
            var ck = xk + '|' + tagTxt;
            if (!commitShownAtX[ck]) {{
              var stack = commitShownAtX[xk] || 0;
              commitShownAtX[ck] = true;
              commitShownAtX[xk] = stack + 1;
              var isJudgeChg = !!(r.judge_model && prevJudge && r.judge_model !== prevJudge);
              var anchorCol = isJudgeChg ? '#b45309' : col;
              parts.push('<line x1="' + cx + '" y1="' + padT + '" x2="' + cx + '" y2="' + (H - padB) + '" stroke="' + anchorCol + '" stroke-dasharray="3,3" opacity="0.5"/>');
              if (stack < 2) {{
                var tagAnchor = cx > (W - padR - 56) ? 'end' : (cx < padL + 56 ? 'start' : 'middle');
                parts.push('<text x="' + cx + '" y="' + (padT - 8 - stack * 11) + '" text-anchor="' + tagAnchor + '" fill="' + anchorCol + '" font-size="10" font-family="ui-monospace,monospace">' + esc(tagTxt) + '</text>');
              }}
            }}
          }}
          if (r.commit) prevCommit = r.commit;
          if (r.config_fingerprint) prevCfgFp = r.config_fingerprint;
          if (r.sut_model) prevModel = r.sut_model;
          if (r.judge_model) prevJudge = r.judge_model;
          var batchLabel = fmtBatch(r.date_dir || r.batch_id || r.run_date);
          var mDisp = fmtMetric(mVal, cfg);
          var info = name + ' | ' + batchLabel + ' | ' + cfg.label + ' ' + mDisp + ' | Commit ' + (r.commit || '—')
            + (r.config_fingerprint ? ' | 配置 ' + String(r.config_fingerprint).slice(0, 8) : '')
            + (r.sut_model ? ' | 模型 ' + r.sut_model : '')
            + (r.judge_model && r.judge_model !== r.sut_model ? ' | Judge ' + r.judge_model : '')
            + ' | 完成 ' + fmtDone(r);
          var href = safeRelHref(r.report_html);
          parts.push(
            '<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="4.8" fill="' + col + '" stroke="var(--surface)" stroke-width="2" style="cursor:pointer"'
            + ' data-info="' + esc(info) + '" data-href="' + esc(href) + '"'
            + ' data-series="' + esc(name) + '" data-batch="' + esc(batchLabel) + '"'
            + ' data-metric-label="' + esc(cfg.label) + '" data-metric-val="' + esc(mDisp) + '"'
            + ' data-score="' + esc(fmtPct(r.overall_mean_score_percent)) + '" data-commit="' + esc(r.commit || '—') + '"'
            + ' data-done="' + esc(fmtDone(r)) + '" data-tokens="' + esc(fmtNum(r.llm_total_tokens)) + '"/>'
          );
        }});
      }});
      svg.innerHTML = parts.join('');
      svg.querySelectorAll('circle').forEach(function(c){{
        c.addEventListener('mouseenter', function(ev){{
          tip.textContent = c.getAttribute('data-info');
          pop.innerHTML = '<div class="pop-title">' + esc(c.getAttribute('data-series')) + '</div>'
            + '<div class="pop-row"><span>批次</span><strong>' + esc(c.getAttribute('data-batch')) + '</strong></div>'
            + '<div class="pop-row"><span>' + esc(c.getAttribute('data-metric-label')) + '</span><strong>' + esc(c.getAttribute('data-metric-val')) + '</strong></div>'
            + '<div class="pop-row"><span>综合均分</span><strong>' + esc(c.getAttribute('data-score')) + '</strong></div>'
            + '<div class="pop-row"><span>完成题数</span><strong>' + esc(c.getAttribute('data-done')) + '</strong></div>'
            + '<div class="pop-row"><span>代码版本</span><strong>' + esc(c.getAttribute('data-commit')) + '</strong></div>'
            + '<div class="pop-row"><span>LLM Token</span><strong>' + esc(c.getAttribute('data-tokens')) + '</strong></div>';
          pop.style.display = 'block';
          var rect = wrap.getBoundingClientRect();
          var popW = pop.offsetWidth || 250;
          var popH = pop.offsetHeight || 170;
          var x = ev.clientX - rect.left + 14;
          var y = ev.clientY - rect.top - 12;
          if (x + popW > rect.width - 8) x = Math.max(8, ev.clientX - rect.left - popW - 14);
          if (y + popH > rect.height - 8) y = Math.max(8, ev.clientY - rect.top - popH - 12);
          if (y < 8) y = 8;
          pop.style.left = x + 'px';
          pop.style.top = y + 'px';
        }});
        c.addEventListener('mouseleave', function(){{ pop.style.display = 'none'; }});
        c.addEventListener('click', function(){{ var h = safeRelHref(c.getAttribute('data-href')); if (h) window.open(h, '_blank', 'noopener,noreferrer'); }});
      }});
    }}

    // Primary table
    document.getElementById('primary-tbody').innerHTML = prim.slice().reverse().map(function(r){{
      var retPair = (typeof r.retrieval_p50_ms === 'number' || typeof r.retrieval_p95_ms === 'number')
        ? fmtNum(r.retrieval_p50_ms, 1) + ' / ' + fmtNum(r.retrieval_p95_ms, 1)
        : '—';
      var writeTxt = '—';
      if (typeof r.add_turn_p50_ms === 'number') {{
        writeTxt = fmtNum(r.add_turn_p50_ms, 1);
        if (r.write_mode === 'async') {{
          writeTxt += ' / 均摊 ' + fmtNum(r.add_effective_turn_ms, 1) + ' (异步)';
        }}
      }} else if (typeof r.add_effective_turn_ms === 'number') {{
        writeTxt = '均摊 ' + fmtNum(r.add_effective_turn_ms, 1);
      }}
      return '<tr>'
        + '<td class="col-nowrap">' + esc(r.run_date) + '</td>'
        + '<td class="col-nowrap">' + subjectCell(r, true) + '</td>'
        + '<td class="col-nowrap"><code>' + esc(r.commit || '—') + '</code></td>'
        + '<td class="num">' + esc(fmtDone(r)) + '</td>'
        + '<td class="num">' + scoreBar(r.overall_mean_score_percent) + '</td>'
        + '<td class="num">' + deltaBadge(r.delta_mean_score_percent) + '</td>'
        + '<td class="num">' + esc(fmtPct(r.evidence_recall_at_k_percent)) + '</td>'
        + '<td class="num col-nowrap">' + esc(retPair) + '</td>'
        + '<td class="num col-nowrap">' + esc(writeTxt) + '</td>'
        + '<td class="col-nowrap">' + esc(diagText(r.failure_diagnosis_counts)) + '</td>'
        + '<td class="num">' + esc(fmtNum(r.llm_total_tokens)) + '</td>'
        + '<td class="num">' + esc(fmtNum(r.total_wall_seconds, 1)) + '</td>'
        + '<td class="num col-nowrap">' + esc(fmtCache(r)) + '</td>'
        + '<td class="col-nowrap col-sticky-r">' + reportLinks(r) + '</td>'
        + '</tr>';
    }}).join('') || '<tr><td colspan="14" class="meta">暂无完整运行记录。</td></tr>';

    document.getElementById('archived-summary').textContent = '同日历史重跑与未完成/8h 兜底记录归档（共 ' + arch.length + ' 条）';
    document.getElementById('archived-tbody').innerHTML = arch.slice().reverse().map(function(r){{
      var reason = r.completion_reason === 'time_boxed' ? '8h 兜底截断 (time_boxed)' : (r.archive_reason || '—');
      return '<tr>'
        + '<td class="col-nowrap">' + esc(fmtBatch(r.date_dir || r.batch_id || r.run_date)) + '</td>'
        + '<td class="col-nowrap">' + subjectCell(r, false) + '</td>'
        + '<td class="col-nowrap"><code>' + esc(r.commit || '—') + '</code></td>'
        + '<td class="num">' + esc(fmtDone(r)) + '</td>'
        + '<td class="num">' + scoreBar(r.overall_mean_score_percent) + '</td>'
        + '<td class="col-nowrap">' + esc(reason) + '</td>'
        + '<td class="num">' + esc(fmtNum(r.llm_total_tokens)) + '</td>'
        + '<td class="col-nowrap col-sticky-r">' + reportLinks(r) + '</td>'
        + '</tr>';
    }}).join('') || '<tr><td colspan="8" class="meta">暂无归档记录。</td></tr>';
    if (typeof requestAnimationFrame === 'function') requestAnimationFrame(notifyEmbedHeight);
    else notifyEmbedHeight();
  }}

  selEl.addEventListener('change', render);
  incEl.addEventListener('change', render);
  if (autoYEl) autoYEl.addEventListener('change', render);
  if (metricTabs) {{
    metricTabs.addEventListener('click', function(ev){{
      var btn = ev.target.closest('button[data-metric]');
      if (!btn) return;
      activeMetric = btn.getAttribute('data-metric') || 'score';
      metricTabs.querySelectorAll('button[data-metric]').forEach(function(b){{
        b.classList.toggle('active', b === btn);
      }});
      render();
    }});
  }}
  var archBox = document.getElementById('archived-box');
  if (archBox) archBox.addEventListener('toggle', notifyEmbedHeight);
  window.addEventListener('resize', notifyEmbedHeight);
  if (typeof ResizeObserver === 'function') {{
    var mainNode = document.querySelector('main');
    if (mainNode) new ResizeObserver(notifyEmbedHeight).observe(mainNode);
  }}
  render();
}})();
</script>
</body></html>
"""
