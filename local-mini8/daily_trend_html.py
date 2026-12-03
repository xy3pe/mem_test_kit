"""Self-contained interactive HTML trend dashboard renderer for daily-trend.json."""

from __future__ import annotations

import json
import math
from html import escape
from typing import Any, Mapping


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

    selection_keys = sorted(
        {str(r.get("selection_key") or "default") for r in primary_rows + archived_rows}
    ) or ["default"]

    payload = {
        "primary_rows": primary_rows,
        "archived_rows": archived_rows,
        "selection_keys": selection_keys,
    }
    embedded_json = _safe_json_for_script(payload)

    sel_options = "".join(
        f'<option value="{escape(sk)}">{escape(sk)}</option>' for sk in selection_keys
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>每日评测历史趋势看板</title>
<style>
:root{{--ink:#162d35;--muted:#4d656c;--line:#d2dde0;--accent:#00685c;--bg:#f5f7f6;--card:#f8fbfa}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.6 system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
main{{max-width:1380px;margin:0 auto;padding:28px clamp(16px,3vw,42px) 56px;background:#fff;box-shadow:0 1px 4px rgba(16,42,50,.06)}}
header{{border-bottom:3px solid var(--accent);padding-bottom:14px;margin-bottom:20px}}
.eyebrow{{font-size:13px;font-weight:600;color:var(--accent)}}
h1{{margin:6px 0 8px;font-size:26px;line-height:1.25}}
h2{{margin:28px 0 10px;font-size:19px;border-left:4px solid var(--accent);padding-left:10px}}
.meta{{margin:0;color:var(--muted);font-size:13.5px}}
.toolbar{{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:14px 0}}
select{{border:1px solid var(--line);border-radius:6px;padding:5px 10px;font-size:13.5px;background:#fff;color:var(--ink)}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin:14px 0}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 14px}}
.card .label{{font-size:12px;color:var(--muted)}}
.card .val{{font-size:20px;font-weight:700;color:var(--accent);margin:4px 0}}
.card .sub{{font-size:12.5px;color:var(--muted)}}
.chart-wrap{{border:1px solid var(--line);border-radius:8px;background:#fcfefd;padding:14px;margin:10px 0 18px}}
.legend{{display:flex;flex-wrap:wrap;gap:12px;margin-bottom:10px;font-size:13px}}
.legend-item{{display:inline-flex;align-items:center;gap:6px;cursor:pointer}}
.swatch{{width:12px;height:12px;border-radius:3px;display:inline-block}}
svg.trend-svg{{width:100%;height:300px;display:block}}
.tooltip{{font-size:12.5px;color:var(--muted);margin-top:8px;min-height:20px}}
.scroll{{overflow-x:auto;margin:8px 0 16px}}
table{{border-collapse:collapse;width:100%;font-size:13.5px;font-variant-numeric:tabular-nums}}
th,td{{border-bottom:1px solid var(--line);padding:7px 9px;text-align:left;vertical-align:middle}}
th{{background:#eaf3f0;white-space:nowrap;font-weight:600;line-height:1.35}}
th.num,td.num{{text-align:right;white-space:nowrap}}
th.col-nowrap,td.col-nowrap{{white-space:nowrap}}
tbody tr:nth-child(even){{background:#f9fbfb}}
.badge{{display:inline-block;padding:1px 7px;border-radius:4px;font-size:12px;font-weight:600;white-space:nowrap}}
.badge.up{{background:#e3f5ec;color:#0b6b41}}
.badge.down{{background:#fdecec;color:#a61d24}}
.badge.warn{{background:#fff3d6;color:#8c5400}}
.badge.flat{{background:#eef2f4;color:#4d656c}}
code{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;background:#f0f4f5;padding:1px 4px;border-radius:3px}}
a{{color:var(--accent)}}
details{{margin-top:16px;border:1px solid var(--line);border-radius:8px;padding:10px 14px;background:#fafcfc}}
summary{{cursor:pointer;font-weight:600;color:var(--muted)}}
footer{{margin-top:28px;padding-top:12px;border-top:1px solid var(--line);color:var(--muted);font-size:12.5px}}
</style>
</head>
<body><main>
<header>
  <div class="eyebrow">Mem2 Evaluation Kit · 跨天历史趋势看板</div>
  <h1>每日评测准确率、错因与成本演化</h1>
  <p class="meta">更新时间：{escape(generated_at)} · 累计留存 {date_count} 天 / {report_count} 份评测报告 · 主表仅展示每日最新完整运行（同日重跑与未完成记录归档至底部）</p>
</header>

<div class="toolbar">
  <label for="sel-filter"><strong>样本集筛选：</strong></label>
  <select id="sel-filter">{sel_options}</select>
  <label><input type="checkbox" id="show-incomplete"> 图表包含未完成（8h 兜底）记录</label>
</div>

<div class="cards" id="kpi-cards"></div>

<h2>1. 综合均分演进曲线（含 SUT Commit 变更锚点）</h2>
<div class="chart-wrap">
  <div class="legend" id="chart-legend"></div>
  <svg id="trend-svg" class="trend-svg" viewBox="0 0 960 300" preserveAspectRatio="xMidYMid meet"></svg>
  <div class="tooltip" id="chart-tip">将鼠标悬停在数据点上查看当日准确率、SUT Commit、金标召回率与 Token 消耗；点击节点打开详细报告。</div>
</div>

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
        <th class="col-nowrap">主要错因分布</th>
        <th class="num">LLM Token</th>
        <th class="num">总耗时（秒）</th>
        <th class="num">LLM / Emb 缓存</th>
        <th class="col-nowrap">报告链接</th>
      </tr>
    </thead>
    <tbody id="primary-tbody"></tbody>
  </table>
</div>

<details id="archived-box">
  <summary id="archived-summary">同日历史重跑与未完成/8h 兜底记录归档</summary>
  <div class="scroll">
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
          <th class="col-nowrap">报告链接</th>
        </tr>
      </thead>
      <tbody id="archived-tbody"></tbody>
    </table>
  </div>
</details>

<footer>
  <a href="daily-trend.json">趋势数据 (JSON)</a> · <a href="daily-trend.md">Markdown 版本</a> · <a href="./">全部报告目录</a>
</footer>
</main>
<script>
(function(){{
  var DATA = {embedded_json};
  var COLORS = ['#00685c','#1f6feb','#d97706','#c92a2a','#7c3aed','#0891b2','#4b5563'];
  var selEl = document.getElementById('sel-filter');
  var incEl = document.getElementById('show-incomplete');
  var hiddenSeries = {{}};

  function esc(s){{ return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }}
  function fmtPct(v, signed){{ if (typeof v !== 'number' || !isFinite(v)) return '—'; return (signed && v > 0 ? '+' : '') + v.toFixed(2) + '%'; }}
  function fmtNum(v, d){{ if (typeof v !== 'number' || !isFinite(v)) return '—'; return d ? v.toFixed(d) : Math.round(v).toLocaleString(); }}
  function deltaBadge(v){{
    if (typeof v !== 'number' || !isFinite(v)) return '<span class="badge flat">—</span>';
    var cls = v > 1e-6 ? 'up' : (v < -1e-6 ? 'down' : 'flat');
    return '<span class="badge ' + cls + '">' + esc(fmtPct(v, true)) + '</span>';
  }}
  function diagText(d){{
    if (!d || typeof d !== 'object') return '—';
    var parts = Object.keys(d).filter(function(k){{ return k !== 'passed' && d[k] > 0; }})
      .sort(function(a,b){{ return d[b] - d[a]; }})
      .slice(0, 3)
      .map(function(k){{ return k + ':' + d[k]; }});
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
    if (rh) links.push('<a href="' + esc(rh) + '" rel="noopener noreferrer">报告</a>');
    var dd = safeRelHref(r.date_dir || r.batch_id || '');
    if (dd) links.push('<a href="' + esc(dd + '/daily-summary.html') + '" rel="noopener noreferrer">汇总</a>');
    return links.join(' · ') || '—';
  }}

  function render(){{
    var sk = selEl.value;
    var inc = incEl.checked;
    var rowKey = function(r){{ return String(r.run_date || '') + '|' + String(r.date_dir || r.batch_id || ''); }};
    var prim = DATA.primary_rows.filter(function(r){{ return (r.selection_key || 'default') === sk; }})
      .slice().sort(function(a,b){{ return rowKey(a).localeCompare(rowKey(b)); }});
    var arch = DATA.archived_rows.filter(function(r){{ return (r.selection_key || 'default') === sk; }})
      .slice().sort(function(a,b){{ return rowKey(a).localeCompare(rowKey(b)); }});
    var chartRows = inc ? prim.concat(arch.filter(function(r){{ return typeof r.overall_mean_score_percent === 'number' && isFinite(r.overall_mean_score_percent); }})) : prim;
    chartRows = chartRows.slice().sort(function(a,b){{ return rowKey(a).localeCompare(rowKey(b)); }});

    // KPI cards
    var latestBySeries = {{}};
    prim.forEach(function(r){{
      var k = (r.subject_name || r.subject_id) + ' (' + r.config_group + ')';
      latestBySeries[k] = r;
    }});
    var cardsHtml = Object.keys(latestBySeries).map(function(k){{
      var r = latestBySeries[k];
      return '<div class="card"><div class="label">' + esc(k) + '</div>'
        + '<div class="val">' + esc(fmtPct(r.overall_mean_score_percent)) + '</div>'
        + '<div class="sub">' + esc(r.run_date) + ' · ' + deltaBadge(r.delta_mean_score_percent) + ' · <code>' + esc(r.commit || '—') + '</code></div></div>';
    }}).join('') || '<div class="card"><div class="label">当前样本集暂无完整记录</div><div class="val">—</div></div>';
    document.getElementById('kpi-cards').innerHTML = cardsHtml;

    // SVG Chart
    var svg = document.getElementById('trend-svg');
    var tip = document.getElementById('chart-tip');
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
      if (typeof r.overall_mean_score_percent !== 'number' || !isFinite(r.overall_mean_score_percent)) return;
      var s = (r.subject_name || r.subject_id) + ' (' + r.config_group + ')';
      if (!seriesMap[s]) seriesMap[s] = [];
      seriesMap[s].push(r);
      xSet[xKeyOf(r)] = true;
    }});
    var dates = Object.keys(xSet).sort();
    var seriesNames = Object.keys(seriesMap).sort();

    document.getElementById('chart-legend').innerHTML = seriesNames.map(function(name, idx){{
      var col = COLORS[idx % COLORS.length];
      var off = hiddenSeries[name] ? 'opacity:0.4;text-decoration:line-through' : '';
      return '<span class="legend-item" data-series="' + esc(name) + '" style="' + off + '"><span class="swatch" style="background:' + col + '"></span>' + esc(name) + '</span>';
    }}).join('');
    document.querySelectorAll('#chart-legend .legend-item').forEach(function(el){{
      el.onclick = function(){{ var n = el.getAttribute('data-series'); hiddenSeries[n] = !hiddenSeries[n]; render(); }};
    }});

    if (!dates.length) {{
      svg.innerHTML = '<text x="480" y="150" text-anchor="middle" fill="#4d656c" font-size="14">当前筛选下暂无可绘制的评分数据</text>';
    }} else {{
      var padL = 52, padR = 24, padT = 20, padB = 42, W = 960, H = 300;
      var plotW = W - padL - padR, plotH = H - padT - padB;
      var xOf = function(d){{
        var i = dates.indexOf(d);
        return dates.length === 1 ? padL + plotW / 2 : padL + (plotW * i) / (dates.length - 1);
      }};
      var yOf = function(pct){{ return padT + plotH * (1 - Math.max(0, Math.min(100, pct)) / 100); }};
      var parts = [];
      [0,25,50,75,100].forEach(function(g){{
        var y = yOf(g);
        parts.push('<line x1="' + padL + '" y1="' + y + '" x2="' + (W - padR) + '" y2="' + y + '" stroke="#e4ecef" stroke-width="1"/>');
        parts.push('<text x="' + (padL - 8) + '" y="' + (y + 4) + '" text-anchor="end" fill="#4d656c" font-size="11">' + g + '%</text>');
      }});
      var step = Math.max(1, Math.ceil(dates.length / 10));
      dates.forEach(function(d, idx){{
        if (idx % step === 0 || idx === dates.length - 1) {{
          parts.push('<text x="' + xOf(d) + '" y="' + (H - 14) + '" text-anchor="middle" fill="#4d656c" font-size="11">' + esc(d) + '</text>');
        }}
      }});
      seriesNames.forEach(function(name, idx){{
        if (hiddenSeries[name]) return;
        var col = COLORS[idx % COLORS.length];
        var pts = seriesMap[name];
        var dAttr = pts.map(function(r, i){{ return (i === 0 ? 'M' : 'L') + xOf(xKeyOf(r)).toFixed(1) + ',' + yOf(r.overall_mean_score_percent).toFixed(1); }}).join(' ');
        parts.push('<path d="' + dAttr + '" fill="none" stroke="' + col + '" stroke-width="2.4"/>');
        var prevCommit = null;
        pts.forEach(function(r, pIdx){{
          var xk = xKeyOf(r);
          var cx = xOf(xk), cy = yOf(r.overall_mean_score_percent);
          if (r.commit && prevCommit && r.commit !== prevCommit) {{
            parts.push('<line x1="' + cx + '" y1="' + padT + '" x2="' + cx + '" y2="' + (H - padB) + '" stroke="' + col + '" stroke-dasharray="3,3" opacity="0.45"/>');
          }}
          if (r.commit) prevCommit = r.commit;
          var batchLabel = r.date_dir || r.batch_id || r.run_date;
          var info = name + ' | ' + batchLabel + ' | 均分 ' + fmtPct(r.overall_mean_score_percent) + ' | Commit ' + (r.commit || '—') + ' | 完成 ' + fmtDone(r) + ' | Token ' + fmtNum(r.llm_total_tokens);
          var href = safeRelHref(r.report_html);
          parts.push('<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="4.5" fill="' + col + '" stroke="#fff" stroke-width="1.5" style="cursor:pointer" data-info="' + esc(info) + '" data-href="' + esc(href) + '"/>');
        }});
      }});
      svg.innerHTML = parts.join('');
      svg.querySelectorAll('circle').forEach(function(c){{
        c.addEventListener('mouseenter', function(){{ tip.textContent = c.getAttribute('data-info'); }});
        c.addEventListener('click', function(){{ var h = safeRelHref(c.getAttribute('data-href')); if (h) window.open(h, '_blank', 'noopener,noreferrer'); }});
      }});
    }}

    // Primary table
    document.getElementById('primary-tbody').innerHTML = prim.slice().reverse().map(function(r){{
      return '<tr>'
        + '<td class="col-nowrap">' + esc(r.run_date) + '</td>'
        + '<td class="col-nowrap">' + esc((r.subject_name || r.subject_id) + ' (' + r.config_group + ')') + '</td>'
        + '<td class="col-nowrap"><code>' + esc(r.commit || '—') + '</code></td>'
        + '<td class="num">' + esc(fmtDone(r)) + '</td>'
        + '<td class="num"><strong>' + esc(fmtPct(r.overall_mean_score_percent)) + '</strong></td>'
        + '<td class="num">' + deltaBadge(r.delta_mean_score_percent) + '</td>'
        + '<td class="num">' + esc(fmtPct(r.evidence_recall_at_k_percent)) + '</td>'
        + '<td class="col-nowrap">' + esc(diagText(r.failure_diagnosis_counts)) + '</td>'
        + '<td class="num">' + esc(fmtNum(r.llm_total_tokens)) + '</td>'
        + '<td class="num">' + esc(fmtNum(r.total_wall_seconds, 1)) + '</td>'
        + '<td class="num col-nowrap">' + esc(fmtCache(r)) + '</td>'
        + '<td class="col-nowrap">' + reportLinks(r) + '</td>'
        + '</tr>';
    }}).join('') || '<tr><td colspan="12" class="meta">暂无完整运行记录。</td></tr>';

    document.getElementById('archived-summary').textContent = '同日历史重跑与未完成/8h 兜底记录归档（共 ' + arch.length + ' 条）';
    document.getElementById('archived-tbody').innerHTML = arch.slice().reverse().map(function(r){{
      var reason = r.completion_reason === 'time_boxed' ? '8h 兜底截断 (time_boxed)' : (r.archive_reason || '—');
      return '<tr>'
        + '<td class="col-nowrap">' + esc(r.date_dir || r.batch_id || r.run_date) + '</td>'
        + '<td class="col-nowrap">' + esc((r.subject_name || r.subject_id) + ' (' + r.config_group + ')') + '</td>'
        + '<td class="col-nowrap"><code>' + esc(r.commit || '—') + '</code></td>'
        + '<td class="num">' + esc(fmtDone(r)) + '</td>'
        + '<td class="num">' + esc(fmtPct(r.overall_mean_score_percent)) + '</td>'
        + '<td class="col-nowrap">' + esc(reason) + '</td>'
        + '<td class="num">' + esc(fmtNum(r.llm_total_tokens)) + '</td>'
        + '<td class="col-nowrap">' + reportLinks(r) + '</td>'
        + '</tr>';
    }}).join('') || '<tr><td colspan="8" class="meta">暂无归档记录。</td></tr>';
  }}

  selEl.addEventListener('change', render);
  incEl.addEventListener('change', render);
  render();
}})();
</script>
</body></html>
"""
