"""Unified zero-CDN design system and micro-visualization helpers for daily HTML reports.

Shared by:
  - daily_report.py       (single-subject evaluation report)
  - daily_summary.py      (same-day multi-subject comparison)
  - daily_trend_html.py   (cross-day trend dashboard)
  - daily_diff.py         (paired two-run diff & regression gate)
"""

from __future__ import annotations

import math
import re
from html import escape
from typing import Any, Mapping, Sequence

_SAFE_CSS_COLOR_RE = re.compile(r"^[#a-zA-Z0-9(),.%_\s-]+$")

# Embedded in standalone subject reports and in the console response for archived reports.
DAILY_QUESTION_LAYOUT = """<style id="daily-question-layout">
@media screen {
  main, .topbar-inner {max-width:1536px;padding-inline:clamp(12px,1vw,20px)}
  :is(#s4,#s5) .wide-table :is(th,td) {
    white-space:normal;overflow-wrap:anywhere;padding-inline:clamp(4px,.5vw,8px)
  }
  :is(#s4,#s5) .wide-table .col-sticky {width:20%;position:static}
  :is(#s4,#s5) .hotspot-qid {max-width:100%;overflow-wrap:anywhere;text-align:left}
  #s5 table:not(.wide-table) th:first-child {width:18%}
  .q-toolbar .toolbar-actions {flex-wrap:wrap}
  #q-detail-table {width:100%;table-layout:fixed}
  #q-detail-table thead th, #q-detail-table .q-row > td {
    position:static;min-width:0;padding:7px clamp(4px,.4vw,9px);
    white-space:normal;overflow-wrap:anywhere;line-height:1.45;box-shadow:none
  }
  #q-detail-table .col-sticky-idx {width:4.5ch;max-width:none}
  #q-detail-table th.col-sticky {width:14%}
  #q-detail-table[data-view="all"] th.col-sticky {width:8%}
  #q-detail-table thead th:nth-child(5) {width:7ch;white-space:nowrap}
  #q-detail-table thead th:nth-child(7) {width:5.5ch}
  #q-detail-table .badge {max-width:100%;white-space:normal;padding-inline:5px}
  #q-detail-table .err-clip {display:block;max-width:100%;white-space:normal;overflow-wrap:anywhere}
  #q-detail-table .only-ov {display:block}
  #q-detail-table:not([data-view="overview"]) .only-ov {display:none}
  #q-detail-table .diag-body {position:static;max-width:none;overflow-wrap:anywhere}
  #q-detail-table .q-perf-strip span {max-width:100%;white-space:normal;flex-wrap:wrap}

  /* When the visible columns cannot be read side by side, keep each question
     together and label its values with the same headings as the table. */
  #q-detail-table.q-fields, #q-detail-table.q-fields > tbody {display:block}
  #q-detail-table.q-fields > thead {position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
  #q-detail-table.q-fields .q-row:not([hidden]) {
    display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,8.5rem),1fr));
    gap:6px 12px;padding:10px 12px;border-bottom:1px solid var(--line)
  }
  #q-detail-table.q-fields .q-row > td {
    width:auto;max-width:none;text-align:left;border:0;padding:0;background:transparent
  }
  #q-detail-table.q-fields .q-row > td::before {
    content:attr(data-heading);display:block;color:var(--muted);font-size:11.5px;font-weight:600
  }
  #q-detail-table.q-fields .diag-row:not([hidden]), #q-detail-table.q-fields .empty-filter-row:not([hidden]),
  #q-detail-table.q-fields .diag-row > td, #q-detail-table.q-fields .empty-filter-row > td {display:block}
}
</style>
<script>
document.addEventListener('DOMContentLoaded', () => {
  const table = document.getElementById('q-detail-table');
  if (!table?.tHead) return;
  const panel = table.parentElement;
  let labelled = false;
  function fitQuestions() {
    const width = panel.clientWidth;
    const grouped = width < 920 || (width < 1440 && table.dataset.view === 'all');
    if (grouped && !labelled) {
      const headings = Array.from(table.tHead.rows[0].cells, th => th.textContent.trim());
      table.querySelectorAll('tr.q-row').forEach(row => {
        Array.from(row.cells).forEach((cell, i) => { cell.dataset.heading = headings[i]; });
      });
      labelled = true;
    }
    table.classList.toggle('q-fields', grouped);
  }
  new MutationObserver(fitQuestions).observe(table, {attributes:true, attributeFilter:['data-view']});
  new ResizeObserver(fitQuestions).observe(panel);
  fitQuestions();
});
</script>"""

# Synchronous head script prevents dark-mode flash of unstyled content (FOUC).
THEME_INIT_SCRIPT = (
    "<script>"
    "(function(){"
    "var t=null;"
    "try{t=localStorage.getItem('mem2-report-theme');}catch(e){}"
    "try{"
    "if(t!=='dark'&&t!=='light'){t=window.matchMedia&&window.matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light';}"
    "document.documentElement.setAttribute('data-theme',t);"
    "}catch(e){}})();"
    "</script>"
)

# Theme toggle handler wired to #theme-toggle in the topbar.
THEME_TOGGLE_SCRIPT = (
    "<script>"
    "(function(){"
    "var btn=document.getElementById('theme-toggle');"
    "if(!btn)return;"
    "function sync(){"
    "var cur=document.documentElement.getAttribute('data-theme')==='dark'?'dark':'light';"
    "btn.textContent=cur==='dark'?'浅色模式':'深色模式';"
    "btn.setAttribute('aria-pressed',cur==='dark'?'true':'false');"
    "}"
    "btn.addEventListener('click',function(){"
    "var next=document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark';"
    "document.documentElement.setAttribute('data-theme',next);"
    "try{localStorage.setItem('mem2-report-theme',next);}catch(e){}"
    "sync();"
    "});"
    "sync();"
    "})();"
    "</script>"
)

# Light-mode design tokens (Anthropic Warm White Research palette, shared with console.css).
_LIGHT_THEME_VARS = """
  --bg:#faf9f5;
  --surface:#ffffff;
  --surface-2:#f4f2ec;
  --surface-hover:#eeece4;
  --surface-open:#fff5ee;
  --ink:#18181b;
  --ink-2:#3f3f46;
  --muted:#71717a;
  --line:#e6e4dd;
  --line-strong:#d4d1c7;
  --accent:#c2410c;
  --accent-hover:#9a3412;
  --accent-soft:#fff5ee;
  --accent-border:#f2cbb0;
  --pass-bg:#ecfdf5;
  --pass-ink:#047857;
  --pass-border:#a7f3d0;
  --pass-bar:#10b981;
  --fail-bg:#fef2f2;
  --fail-ink:#b91c1c;
  --fail-border:#fecaca;
  --fail-bar:#ef4444;
  --warn-bg:#fffbeb;
  --warn-ink:#b45309;
  --warn-border:#fde68a;
  --warn-bar:#f59e0b;
  --info-bg:#f4f2ec;
  --info-ink:#3f3f46;
  --info-border:#d4d1c7;
  --neutral-bg:#f4f2ec;
  --neutral-ink:#52525b;
  --code-bg:#f4f2ec;
  --code-ink:#18181b;
  --gold-bg:#ecfdf5;
  --shadow-sm:0 1px 2px rgba(24,24,27,.04);
  --shadow-md:0 6px 20px rgba(24,24,27,.08);
  --topbar-bg:rgba(255,255,255,.94);
  --btn-primary-bg:#18181b;
  --btn-primary-ink:#ffffff;
  --radius:8px;
  --radius-sm:6px;
""".strip("\n")

# Single unified stylesheet (Light + Dark CSS variables, zero external CDN).
REPORT_THEME_CSS = (
    ":root{\n"
    + _LIGHT_THEME_VARS
    + "\n}\n"
    + """
:root[data-theme="dark"]{
  --bg:#141413;
  --surface:#1c1b19;
  --surface-2:#242320;
  --surface-hover:#2d2b27;
  --surface-open:#2a1e16;
  --ink:#f4f3ef;
  --ink-2:#d4d2c9;
  --muted:#a19f96;
  --line:#2e2c28;
  --line-strong:#3f3d37;
  --accent:#ea580c;
  --accent-hover:#fb923c;
  --accent-soft:rgba(234,88,12,.16);
  --accent-border:rgba(251,146,60,.36);
  --pass-bg:rgba(16,185,129,.16);
  --pass-ink:#34d399;
  --pass-border:rgba(52,211,153,.32);
  --pass-bar:#10b981;
  --fail-bg:rgba(239,68,68,.16);
  --fail-ink:#f87171;
  --fail-border:rgba(248,113,113,.32);
  --fail-bar:#ef4444;
  --warn-bg:rgba(245,158,11,.16);
  --warn-ink:#fbbf24;
  --warn-border:rgba(251,191,36,.32);
  --warn-bar:#f59e0b;
  --info-bg:rgba(255,255,255,.07);
  --info-ink:#d4d2c9;
  --info-border:#3f3d37;
  --neutral-bg:#242320;
  --neutral-ink:#a19f96;
  --code-bg:#242320;
  --code-ink:#f4f3ef;
  --gold-bg:rgba(16,185,129,.14);
  --shadow-sm:0 1px 2px rgba(0,0,0,.35);
  --shadow-md:0 10px 28px rgba(0,0,0,.45);
  --topbar-bg:rgba(28,27,25,.9);
  --btn-primary-bg:#f4f3ef;
  --btn-primary-ink:#141413;
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.6 ui-sans-serif,-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}
a:hover{color:var(--accent-hover);text-decoration:underline}

/* Sticky frosted topbar */
.topbar{position:sticky;top:0;z-index:40;background:var(--topbar-bg);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);border-bottom:1px solid var(--line)}
.topbar-inner{max-width:1380px;margin:0 auto;padding:10px clamp(16px,3vw,36px);display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px}
.breadcrumbs{display:flex;flex-wrap:wrap;align-items:center;gap:6px;font-size:13px;color:var(--muted)}
.breadcrumbs a{color:var(--ink-2);font-weight:500}
.breadcrumbs a:hover{color:var(--accent)}
.breadcrumbs .sep{color:var(--line-strong);user-select:none}
.breadcrumbs .crumb-cur{color:var(--ink);font-weight:600}
.topbar-right{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.theme-btn{border:1px solid var(--line-strong);background:var(--surface);color:var(--ink-2);border-radius:var(--radius-sm);padding:4px 10px;font-size:12px;font-weight:600;cursor:pointer;font-family:inherit;transition:background .15s ease,border-color .15s ease}
.theme-btn:hover{background:var(--surface-hover);border-color:var(--accent);color:var(--ink)}

/* Main container */
main{max-width:1380px;margin:0 auto;padding:24px clamp(16px,3vw,36px) 60px}
header.page-head,header{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);padding:20px 24px;margin-bottom:18px;box-shadow:var(--shadow-sm)}
.eyebrow{display:inline-flex;align-items:center;gap:6px;font-size:12px;font-weight:600;color:var(--accent);letter-spacing:.03em;text-transform:uppercase}
h1,h2,h3,[id]{scroll-margin-top:64px}
h1{margin:6px 0 8px;font-size:clamp(20px,2.5vw,27px);line-height:1.25;letter-spacing:-0.02em;color:var(--ink)}
h2{margin:28px 0 12px;font-size:17px;font-weight:700;letter-spacing:-0.01em;color:var(--ink);display:flex;align-items:center;gap:8px}
h2::before{content:"";width:4px;height:16px;border-radius:99px;background:var(--accent);display:inline-block;flex-shrink:0}
h3{margin:18px 0 8px;font-size:14.5px;font-weight:600;color:var(--ink-2)}
h4{margin:12px 0 6px;font-size:13.5px;font-weight:600;color:var(--ink)}
.meta{margin:0 0 8px;color:var(--muted);font-size:13px}
p.note{color:var(--muted);font-size:13px;margin:6px 0 12px}
nav{display:flex;flex-wrap:wrap;gap:6px 8px;font-size:12.5px;margin-top:12px}
nav a{text-decoration:none;padding:4px 10px;border-radius:var(--radius-sm);background:var(--surface-2);border:1px solid var(--line);color:var(--ink-2);font-weight:500;transition:all .15s ease}
nav a:hover{background:var(--accent-soft);border-color:var(--accent-border);color:var(--accent);text-decoration:none}

/* Banners */
.banner{padding:12px 16px;border-radius:var(--radius-sm);margin:14px 0;font-size:13.5px;border:1px solid var(--line);display:flex;flex-direction:column;gap:4px}
.banner.pass{background:var(--pass-bg);border-color:var(--pass-border);color:var(--pass-ink)}
.banner.fail{background:var(--fail-bg);border-color:var(--fail-border);color:var(--fail-ink)}
.warn-banner{background:var(--warn-bg);border:1px solid var(--warn-border);color:var(--warn-ink);padding:11px 15px;border-radius:var(--radius-sm);margin:14px 0;font-size:13.5px}

/* KPI Cards */
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(215px,1fr));gap:12px;margin:16px 0}
.card{min-width:0;background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);padding:15px 17px;box-shadow:var(--shadow-sm);display:flex;flex-direction:column;justify-content:space-between}
.card .label{font-size:12px;font-weight:500;color:var(--muted)}
.card .val{font-size:clamp(18px,1.8vw,24px);font-weight:700;line-height:1.25;letter-spacing:-0.02em;color:var(--ink);margin:5px 0 4px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere;word-break:break-word}
.card .val.val-pass{color:var(--pass-ink)}
.card .val.val-fail{color:var(--fail-ink)}
.card .val.val-accent{color:var(--ink)}
.card .sub{font-size:12px;color:var(--muted);overflow-wrap:anywhere;word-break:break-word}

/* Panel & Charts */
.panel{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);padding:16px 18px;margin:12px 0 18px;box-shadow:var(--shadow-sm)}
.chart-wrap{position:relative;border:1px solid var(--line);border-radius:var(--radius);background:var(--surface);padding:16px 18px;margin:12px 0 18px;box-shadow:var(--shadow-sm)}
.legend{display:flex;flex-wrap:wrap;gap:10px 14px;margin-bottom:12px;font-size:12.5px}
.legend-item{display:inline-flex;align-items:center;gap:6px;cursor:pointer;padding:3px 9px;border-radius:999px;background:var(--surface-2);border:1px solid var(--line);color:var(--ink-2);user-select:none;transition:opacity .15s ease,border-color .15s ease}
.legend-item:hover{border-color:var(--accent)}
.swatch{width:10px;height:10px;border-radius:99px;display:inline-block}
svg.trend-svg{width:100%;height:320px;display:block}
.tooltip{font-size:12.5px;color:var(--muted);margin-top:10px;min-height:20px}
.chart-popover{position:absolute;pointer-events:none;z-index:20;background:var(--surface);border:1px solid var(--line-strong);border-radius:var(--radius-sm);padding:10px 12px;box-shadow:var(--shadow-md);font-size:12px;color:var(--ink);min-width:210px;max-width:300px;display:none}
.chart-popover .pop-title{font-weight:700;margin-bottom:4px;color:var(--ink)}
.chart-popover .pop-row{display:flex;justify-content:space-between;gap:12px;color:var(--muted);line-height:1.5}
.chart-popover .pop-row strong{color:var(--ink);font-variant-numeric:tabular-nums}

/* Tables */
.scroll{overflow-x:auto;margin:8px 0 16px;background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow-sm)}
table{border-collapse:collapse;width:100%;font-size:13px;font-variant-numeric:tabular-nums}
th,td{border-bottom:1px solid var(--line);padding:9px 11px;text-align:left;vertical-align:middle}
tbody tr:last-child td{border-bottom:none}
th{background:var(--surface-2);color:var(--muted);white-space:nowrap;font-weight:600;font-size:12px;letter-spacing:.01em;line-height:1.35}
th.num,td.num{text-align:right;white-space:nowrap}
th.col-nowrap,td.col-nowrap{white-space:nowrap}
th.col-err,td.col-err{white-space:nowrap}
th.col-subj{white-space:nowrap;line-height:1.3;min-width:140px}
.th-main{font-weight:600;color:var(--ink);white-space:nowrap}
.th-sub{font-size:11.5px;font-weight:500;color:var(--muted);white-space:nowrap;margin-top:2px}
.err-clip{display:inline-block;max-width:260px;overflow:hidden;text-overflow:ellipsis;vertical-align:bottom;white-space:nowrap}
table.kv-table th:first-child,table.kv-table td:first-child{width:210px;white-space:nowrap}
table.kv-table td:first-child{color:var(--muted);font-weight:500}
table.wide-table th{white-space:nowrap}
table.wide-table th.col-sticky-idx,table.wide-table td.col-sticky-idx{position:sticky;left:0;z-index:2;width:56px;min-width:56px;max-width:56px;white-space:nowrap}
table.wide-table th.col-sticky-idx{background:var(--surface-2);z-index:3}
table.wide-table tbody tr td.col-sticky-idx{background:var(--surface)}
table.wide-table th.col-sticky,table.wide-table td.col-sticky{position:sticky;left:0;z-index:2;white-space:nowrap;box-shadow:1px 0 0 var(--line)}
table.wide-table th.col-sticky-idx+th.col-sticky,table.wide-table td.col-sticky-idx+td.col-sticky{left:56px}
table.wide-table th.col-sticky{background:var(--surface-2);z-index:3}
table.wide-table tbody tr td.col-sticky{background:var(--surface)}
table.wide-table tbody tr:not(.q-row):not(.diff-row):nth-child(even) td.col-sticky{background:var(--surface-2)}
table.wide-table tbody tr.q-row:nth-child(4n+3) td,table.wide-table tbody tr.q-row:nth-child(4n+3) td.col-sticky,table.wide-table tbody tr.q-row:nth-child(4n+3) td.col-sticky-idx{background:var(--surface-2)}
table.wide-table tbody tr:hover td.col-sticky,table.wide-table tbody tr:hover td.col-sticky-idx{background:var(--surface-hover)}
table.wide-table tbody tr.q-row.is-open td.col-sticky,table.wide-table tbody tr.q-row.is-open td.col-sticky-idx,table.wide-table tbody tr.diff-row.is-open td.col-sticky{background:var(--surface-open)}
tbody tr:nth-child(even){background:var(--surface-2)}
tbody tr.q-row:nth-child(even),tbody tr.diff-row:nth-child(even){background:var(--surface)}
tbody tr.q-row:nth-child(4n+3),tbody tr.diff-row:nth-child(4n+3){background:var(--surface-2)}
tbody tr:hover{background:var(--surface-hover)}
tr.empty-filter-row td{text-align:center;padding:24px 12px;color:var(--muted);background:var(--surface)!important}

/* Badges & Code */
code{font-family:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace;font-size:12px;background:var(--code-bg);color:var(--code-ink);padding:2px 5px;border-radius:5px;border:1px solid var(--line)}
.badge{display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:999px;font-size:11.5px;font-weight:600;white-space:nowrap;line-height:1.4}
.badge.pass,.badge.up{background:var(--pass-bg);color:var(--pass-ink)}
.badge.fail,.badge.down{background:var(--fail-bg);color:var(--fail-ink)}
.badge.warn{background:var(--warn-bg);color:var(--warn-ink)}
.badge.neutral,.badge.flat{background:var(--neutral-bg);color:var(--neutral-ink)}
.badge.base,.badge.info{background:var(--info-bg);color:var(--info-ink)}
.muted{color:var(--muted);font-size:12.5px}

/* Micro Visualizations: Score Bars, Diverging Delta Bars, Stacked Bars */
.score-cell{display:inline-flex;align-items:center;justify-content:flex-end;gap:8px;white-space:nowrap}
.score-track{width:56px;height:6px;border-radius:99px;background:var(--line);overflow:hidden;display:inline-block;flex-shrink:0}
.score-fill{height:100%;border-radius:99px;display:block}
.score-fill.hi{background:var(--pass-bar)}
.score-fill.mid{background:var(--warn-bar)}
.score-fill.lo{background:var(--fail-bar)}
.delta-cell{display:inline-flex;align-items:center;justify-content:flex-end;gap:8px;white-space:nowrap}
.delta-track{position:relative;width:64px;height:7px;border-radius:99px;background:var(--neutral-bg);overflow:hidden;display:inline-block;flex-shrink:0}
.delta-track::after{content:"";position:absolute;left:50%;top:0;bottom:0;width:1px;background:var(--line-strong)}
.delta-fill{position:absolute;top:0;bottom:0;border-radius:99px}
.delta-fill.pos{left:50%;background:var(--pass-bar)}
.delta-fill.neg{right:50%;background:var(--fail-bar)}
.stacked-wrap{margin:10px 0 14px;background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);padding:12px 15px;box-shadow:var(--shadow-sm)}
.stacked-head{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px;font-size:12.5px;color:var(--muted)}
.stacked-bar{display:flex;width:100%;height:10px;border-radius:99px;overflow:hidden;background:var(--neutral-bg);gap:1px}
.stacked-seg{height:100%;transition:opacity .15s ease}
.stacked-seg:hover{opacity:.82}
.stacked-legend{display:flex;flex-wrap:wrap;gap:8px 14px;margin-top:9px;font-size:12px;color:var(--ink-2)}
.stacked-item{display:inline-flex;align-items:center;gap:5px}
.stacked-dot{width:8px;height:8px;border-radius:99px;display:inline-block}

/* Toolbars & Filters */
.toolbar,.q-toolbar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:12px 0 10px}
.chip-group{display:flex;flex-wrap:wrap;gap:6px}
.chip{border:1px solid var(--line-strong);background:var(--surface);color:var(--ink-2);border-radius:var(--radius-sm);padding:4px 11px;font-size:12.5px;font-weight:500;cursor:pointer;font-family:inherit;transition:all .15s ease}
.chip:hover{background:var(--surface-hover);border-color:var(--line-strong);color:var(--ink)}
.chip.active{background:var(--btn-primary-bg);color:var(--btn-primary-ink);border-color:var(--btn-primary-bg);font-weight:600}
.chip.ghost{background:var(--surface-2);color:var(--muted)}
.toolbar-actions{margin-left:auto;display:flex;gap:6px}
select,.filter-select,.filter-input{border:1px solid var(--line-strong);border-radius:var(--radius-sm);padding:5px 10px;font-size:12.5px;background:var(--surface);color:var(--ink);font-family:inherit}
.filter-input{flex:1 1 220px;max-width:320px}
select:focus,.filter-select:focus,.filter-input:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}

/* Interactive Rows & Split Diff Details */
.cell-outcome{display:inline-flex;align-items:center;gap:5px;flex-wrap:nowrap;white-space:nowrap}
td.col-cat,th.col-cat{white-space:nowrap;width:1%}
th.col-qinfo,td.col-qinfo{min-width:260px}
.q-meta-line{display:flex;flex-wrap:wrap;align-items:center;gap:5px;margin-bottom:3px;font-size:12px}
.q-tag{display:inline-block;padding:1px 6px;border-radius:5px;background:var(--surface-2);border:1px solid var(--line);color:var(--muted);font-size:11.5px;white-space:nowrap}
.q-text-preview{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;line-height:1.4;color:var(--ink)}
td.col-subj-cell{min-width:130px}
tr.diag-sum-row,tr.q-failed,tr.diff-row,tr.q-row[data-target]{cursor:pointer}
tr.q-row.is-open,tr.diff-row.is-open{background:var(--surface-open) !important}
button.diag-toggle{border:none;cursor:pointer;font-family:inherit;display:inline-flex;align-items:center;gap:4px}
button.diag-toggle:hover{filter:brightness(.96)}
button.diag-toggle[aria-expanded="true"] .caret{transform:rotate(180deg)}
.caret{display:inline-block;transition:transform .15s ease}
tr.diag-row>td,tr.detail-row>td{padding:0;background:var(--surface-2);border-bottom:2px solid var(--accent);vertical-align:top}
.diag-body,.detail-box{padding:16px 20px;font-size:13px}
table.wide-table .diag-body{position:sticky;left:0;max-width:min(1280px,calc(100vw - 64px));box-sizing:border-box}
.q-perf-strip{display:flex;flex-direction:column;gap:5px;background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-sm);padding:8px 12px;margin-bottom:10px;font-size:12px;color:var(--ink-2)}
.q-perf-row{display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px}
.q-perf-label{display:inline-block;padding:1px 6px;border-radius:4px;background:var(--surface-2);border:1px solid var(--line);color:var(--muted);font-size:11px;font-weight:700;letter-spacing:.02em}
.q-perf-strip span{display:inline-flex;align-items:center;gap:4px;white-space:nowrap}
.q-perf-strip strong{color:var(--ink);font-variant-numeric:tabular-nums}
.q-pager{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin:10px 0 18px;padding:8px 12px;background:var(--surface);border:1px solid var(--line);border-radius:var(--radius-sm);font-size:12.5px;color:var(--muted)}
.q-pager-controls{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.q-pager button.chip:disabled{opacity:.45;cursor:not-allowed}
.view-tabs{display:inline-flex;flex-wrap:wrap;align-items:center;background:var(--surface-2);border:1px solid var(--line);border-radius:var(--radius-sm);padding:2px;gap:2px}
.view-tab{border:none;background:transparent;color:var(--ink-2);border-radius:5px;padding:4px 11px;font-size:12.5px;font-weight:600;cursor:pointer;font-family:inherit;transition:all .15s ease;white-space:nowrap}
.view-tab:hover{color:var(--ink);background:var(--surface-hover)}
.view-tab.active{background:var(--btn-primary-bg);color:var(--btn-primary-ink)}
table.wide-table[data-view="overview"] .v-col:not(.v-ov),
table.wide-table[data-view="latency"] .v-col:not(.v-lat),
table.wide-table[data-view="token"] .v-col:not(.v-tok){display:none}
table.wide-table:not([data-view="overview"]) .only-ov{display:none}
.jump-btn{border:1px solid var(--accent-border);background:var(--accent-soft);color:var(--accent);border-radius:var(--radius-sm);padding:3px 10px;font-size:12px;font-weight:600;cursor:pointer;font-family:inherit;margin-left:8px;vertical-align:middle}
.jump-btn:hover{background:var(--btn-primary-bg);border-color:var(--btn-primary-bg);color:var(--btn-primary-ink)}
.hotspot-qid{background:none;border:none;padding:0;font:inherit;cursor:pointer;color:var(--accent);text-decoration:underline;text-underline-offset:2px}
.hotspot-qid:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:3px}
.diag-reason,.sub-reason{background:var(--warn-bg);border-left:3px solid var(--warn-bar);color:var(--warn-ink);padding:8px 12px;border-radius:6px;margin-bottom:10px;font-size:13px}
.kv-grid{display:flex;flex-direction:column;gap:7px;margin-bottom:12px}
.kv-row{display:grid;grid-template-columns:86px 1fr;gap:10px;font-size:13px}
.kv-k{color:var(--muted);font-weight:600}
.kv-v{min-width:0;overflow-wrap:anywhere}
ul.compact-list,.compact-list{margin:0;padding-left:18px}
.cmp-grid,.cmp-cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px;margin-top:10px}
.cmp-card{border:1px solid var(--line);border-radius:var(--radius-sm);padding:12px 14px;background:var(--surface);min-width:0;box-shadow:var(--shadow-sm)}
.cmp-card.side-base{border-left:3px solid var(--muted)}
.cmp-card.side-improved{border-left:3px solid var(--pass-bar)}
.cmp-card.side-regressed{border-left:3px solid var(--fail-bar)}
.cmp-card h4{margin:0 0 6px;font-size:13px;color:var(--ink)}
.cmp-head{display:flex;flex-direction:column;gap:5px;margin-bottom:8px;padding-bottom:7px;border-bottom:1px solid var(--line)}
.cmp-title{display:flex;flex-wrap:wrap;align-items:center;gap:6px;font-size:13px;line-height:1.3}
.cmp-status{display:flex;flex-wrap:wrap;align-items:center;gap:6px;font-size:12px}
.sub-meta{font-size:12px;color:var(--muted);margin-bottom:6px;overflow-wrap:anywhere}
.final-ans{font-size:13px;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:8px 10px;margin-bottom:6px;overflow-wrap:anywhere}
pre,pre.ans{margin:6px 0 0;padding:10px 12px;background:var(--surface-2);color:var(--ink);border:1px solid var(--line);border-radius:var(--radius-sm);white-space:pre-wrap;word-break:break-word;font:12.5px/1.55 ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace;max-height:320px;overflow:auto}
.snippet{margin-top:5px;padding:5px 8px;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;font-size:12px;color:var(--ink-2)}
.snippet-same{color:var(--muted);font-style:italic}
details,details.history-details{margin-top:16px;border:1px solid var(--line);border-radius:var(--radius);padding:11px 15px;background:var(--surface);box-shadow:var(--shadow-sm)}
details>summary,details.history-details>summary{cursor:pointer;font-size:13px;font-weight:600;color:var(--ink-2)}
details[open]>summary{margin-bottom:10px;color:var(--ink)}
details.sub-details{margin-top:8px;border:1px dashed var(--line-strong);border-radius:var(--radius-sm);padding:7px 10px;background:var(--surface-2);box-shadow:none}
details.sub-details>summary{font-size:12.5px;color:var(--accent)}
tr.gold-hit{background:var(--gold-bg) !important}
.ctx-list{margin:6px 0 0;padding-left:16px;font-size:12.5px}
.ctx-list li{margin:4px 0;overflow-wrap:anywhere}
.ctx-list li.gold-item{background:var(--gold-bg);padding:3px 6px;border-radius:4px}
footer{margin-top:32px;padding-top:14px;border-top:1px solid var(--line);color:var(--muted);font-size:12.5px;display:flex;flex-wrap:wrap;gap:6px 12px;align-items:center}
@media (max-width:720px){
  .kv-row{grid-template-columns:1fr;gap:2px}
  .topbar-inner{padding:8px 14px}
  header.page-head,header{padding:16px}
}
@media print{
  :root,:root[data-theme="dark"]{
"""
    + _LIGHT_THEME_VARS
    + """
  --bg:#ffffff;
  --ink:#0f172a;
  }
  .topbar,.theme-btn,nav,.toolbar,.q-toolbar,.q-pager,.jump-btn{display:none !important}
  body{background:#fff;color:var(--ink)}
  main{padding:0;max-width:none}
  .card,.panel,header{box-shadow:none;break-inside:avoid}
  .scroll,details{box-shadow:none;overflow:visible}
  table.wide-table th.col-sticky,table.wide-table td.col-sticky,table.wide-table th.col-sticky-idx,table.wide-table td.col-sticky-idx,table.wide-table th.col-sticky-r,table.wide-table td.col-sticky-r{position:static;box-shadow:none}
}
""".strip()
)


def render_topbar_html(
    *,
    breadcrumbs: Sequence[tuple[str, str | None]],
    badges: Sequence[tuple[str, str]] = (),
) -> str:
    """Render the unified sticky topbar with breadcrumbs, status pills, and Light/Dark toggle."""
    crumb_parts: list[str] = []
    for idx, (label, href) in enumerate(breadcrumbs):
        if idx > 0:
            crumb_parts.append('<span class="sep">/</span>')
        if href:
            crumb_parts.append(f'<a href="{escape(href)}">{escape(label)}</a>')
        else:
            crumb_parts.append(f'<span class="crumb-cur">{escape(label)}</span>')

    badge_parts = [
        f'<span class="badge {escape(tone)}">{escape(text)}</span>'
        for text, tone in badges
        if text
    ]
    badge_parts.append(
        '<button type="button" id="theme-toggle" class="theme-btn" aria-label="切换深浅色主题">深色模式</button>'
    )
    return (
        '<div class="topbar"><div class="topbar-inner">'
        f'<div class="breadcrumbs">{"".join(crumb_parts)}</div>'
        f'<div class="topbar-right">{"".join(badge_parts)}</div>'
        "</div></div>"
    )


def render_score_bar_html(
    pct: Any,
    *,
    text: str | None = None,
) -> str:
    """Render a compact percentage value paired with a semantic inline progress bar."""
    if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not math.isfinite(float(pct)):
        return f'<span class="muted">{escape(text or "—")}</span>'
    val = float(pct)
    clamped = max(0.0, min(100.0, val))
    cls = "hi" if val >= 75.0 else ("mid" if val >= 45.0 else "lo")
    label = text if text is not None else f"{val:.2f}%"
    return (
        '<span class="score-cell">'
        f'<span>{escape(label)}</span>'
        f'<span class="score-track" aria-hidden="true">'
        f'<span class="score-fill {cls}" style="width:{clamped:.1f}%"></span>'
        "</span>"
        "</span>"
    )


def render_delta_bar_html(
    delta_pct: Any,
    *,
    max_abs: float = 25.0,
    lower_is_better: bool = False,
    unit: str = "%",
    digits: int = 2,
) -> str:
    """Render a centered diverging delta bar paired with a signed semantic badge.

    When `lower_is_better=True` (e.g., latency metrics), negative delta is styled as
    improvement (green) and positive delta as regression (red).
    """
    if (
        isinstance(delta_pct, bool)
        or not isinstance(delta_pct, (int, float))
        or not math.isfinite(float(delta_pct))
    ):
        return '<span class="badge neutral">—</span>'
    val = float(delta_pct)
    fmt = f"{{:.{digits}f}}{unit}"
    if abs(val) <= 1e-6:
        return (
            '<span class="delta-cell">'
            '<span class="delta-track" aria-hidden="true"></span>'
            f'<span class="badge neutral">{escape(fmt.format(0.0))}</span>'
            "</span>"
        )
    span = min(50.0, (abs(val) / max(1.0, float(max_abs))) * 50.0)
    span = max(3.0, span)
    improved = (val < 0) if lower_is_better else (val > 0)
    sign_str = f"+{fmt.format(val)}" if val > 0 else fmt.format(val)
    if improved:
        bar_cls = "neg" if val < 0 else "pos"
        bar_html = f'<span class="delta-fill {bar_cls}" style="width:{span:.1f}%;background:var(--pass-bar)"></span>'
        badge = f'<span class="badge pass">{escape(sign_str)}</span>'
    else:
        bar_cls = "pos" if val > 0 else "neg"
        bar_html = f'<span class="delta-fill {bar_cls}" style="width:{span:.1f}%;background:var(--fail-bar)"></span>'
        badge = f'<span class="badge fail">{escape(sign_str)}</span>'
    return (
        '<span class="delta-cell">'
        f'<span class="delta-track" aria-hidden="true">{bar_html}</span>'
        f"{badge}"
        "</span>"
    )


def render_stacked_bar_html(
    segments: Sequence[Mapping[str, Any]],
    *,
    title: str = "",
    subtitle: str = "",
) -> str:
    """Render a sleek 100% stacked proportion bar with legend."""
    valid_segments: list[tuple[Mapping[str, Any], float]] = []
    for seg in segments:
        raw = seg.get("value")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            continue
        valid_segments.append((seg, val))
    total = sum(val for _, val in valid_segments)
    if total <= 0:
        return ""
    bar_parts: list[str] = []
    legend_parts: list[str] = []
    for seg, val in valid_segments:
        pct = val * 100.0 / total
        raw_color = str(seg.get("color") or "").strip()
        color = raw_color if raw_color and _SAFE_CSS_COLOR_RE.fullmatch(raw_color) else "var(--accent)"
        label = str(seg.get("label") or "")
        display = seg.get("display")
        if display is not None and str(display) != "":
            count_txt = str(display)
        else:
            count_txt = f"{int(val)}" if val.is_integer() else f"{val:.1f}"
        tip = f"{label}: {count_txt} ({pct:.1f}%)"
        bar_parts.append(
            f'<span class="stacked-seg" style="width:{pct:.2f}%;background:{escape(color)}" '
            f'title="{escape(tip)}"></span>'
        )
        legend_parts.append(
            '<span class="stacked-item">'
            f'<span class="stacked-dot" style="background:{escape(color)}"></span>'
            f'<span>{escape(label)}</span>'
            f'<strong>{escape(count_txt)}</strong>'
            f'<span class="muted">({pct:.1f}%)</span>'
            "</span>"
        )
    head_html = (
        f'<div class="stacked-head"><strong>{escape(title)}</strong>'
        f'<span>{escape(subtitle)}</span></div>'
        if (title or subtitle)
        else ""
    )
    return (
        '<div class="stacked-wrap">'
        f"{head_html}"
        f'<div class="stacked-bar">{"".join(bar_parts)}</div>'
        f'<div class="stacked-legend">{"".join(legend_parts)}</div>'
        "</div>"
    )


# Canonical shared dataset & task-family label tables across all report generators.
DATASET_LABELS: dict[str, str] = {
    "beam": "BEAM",
    "locomo_refined": "LoCoMo Refined",
    "longmemeval": "LongMemEval",
    "personamem": "PersonaMem",
    "evermembench": "EverMemBench",
    "halumem": "HaluMem",
    "perltqa_zh": "PerLTQA 中文",
    "timlmembench_zh": "TimlMemBench 中文",
    "lifebench_zh": "LifeBench 中文",
    "groupmembench": "GroupMemBench",
}

TASK_FAMILY_LABELS: dict[str, str] = {
    "single_fact_recall": "单事实召回",
    "multi_fact_synthesis": "多事实综合",
    "multi_hop_synthesis": "多事实综合",
    "inferential_reasoning": "推理判断",
    "temporal_reasoning": "时序推理",
    "knowledge_update": "知识更新",
    "preference_personalization": "偏好与个性化",
    "ownership_attribution": "归属辨别",
    "abstention": "拒答（信息不足）",
    "contradiction_resolution": "矛盾消解",
    "forget_compliance": "遗忘指令遵循",
    "sensitive_protection": "敏感信息保护",
    "instruction_compliance": "指令遵循",
    "instruction_following": "指令遵循",
    "event_ordering": "事件排序",
    "summarization": "摘要总结",
}


def sanitize_json_value(value: Any) -> Any:
    """Recursively replace non-finite float values (NaN/Inf) with None for strict JSON."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {k: sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json_value(v) for v in value]
    return value
