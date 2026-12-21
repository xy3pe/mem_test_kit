(function () {
  var dataEl = document.getElementById('trend-data');
  var diagEl = document.getElementById('trend-diag-labels');
  if (!dataEl) return;
  var DATA = JSON.parse(dataEl.textContent || '{}');
  var DIAG_LABELS = diagEl ? JSON.parse(diagEl.textContent || '{}') : {};
  var weekly = DATA.period === 'weekly';
  var chartWidth = 0;
  var allowServerDiff =
    document.documentElement.classList.contains('is-embed') ||
    !!document.querySelector('meta[name="mem-eval-workbench"]');
  var selEl = document.getElementById('sel-filter');
  var incEl = document.getElementById('show-incomplete');
  var autoYEl = document.getElementById('auto-scale-y');
  var autoYWrap = document.getElementById('auto-scale-wrap');
  var metricTabs = document.getElementById('metric-tabs');
  var chartHeading = document.getElementById('chart-heading');
  var activeMetric = 'score';
  var METRICS = {
    score: { field: 'overall_mean_score_percent', title: '综合均分趋势', label: '综合均分', unit: '%', fixed100: true, digits: 2 },
    retrieval_p95: { field: 'retrieval_p95_ms', title: '检索 P95 时延趋势（ms，越低越好）', label: '检索 P95', unit: ' ms', fixed100: false, digits: 1 },
    retrieval_local_p95: { field: 'retrieval_local_p95_ms', title: '本地引擎检索 P95 时延趋势（ms，不含外部模型）', label: '本地检索 P95', unit: ' ms', fixed100: false, digits: 1 },
    add_turn_p50: { field: 'add_turn_p50_ms', title: '单轮写入接口返回 P50 时延趋势（ms/turn，越低越好）', label: '写入 P50', unit: ' ms', fixed100: false, digits: 1 },
    add_effective_turn: { field: 'add_effective_turn_ms', title: '写入端到端均摊时延趋势（含异步排空，ms/turn，越低越好）', label: '写入均摊', unit: ' ms', fixed100: false, digits: 1 },
    user_e2e_p50: { field: 'user_e2e_p50_s', title: '用户侧 E2E P50 时延趋势（秒，不含判分）', label: '用户 E2E P50', unit: ' s', fixed100: false, digits: 2 },
  };
  var hiddenSeries = {};

  function fmtMetric(v, cfg) {
    return typeof v === 'number' && isFinite(v) ? v.toFixed(cfg.digits) + cfg.unit : '—';
  }
  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function fmtPct(v, signed) {
    return typeof v === 'number' && isFinite(v) ? (signed && v > 0 ? '+' : '') + v.toFixed(2) + '%' : '—';
  }
  function fmtNum(v, d) {
    if (typeof v !== 'number' || !isFinite(v)) return '—';
    return d ? v.toFixed(d) : Math.round(v).toLocaleString();
  }
  function fmtBatch(v) {
    return String(v == null ? '' : v).replace(/^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})$/, '$1 $2:$3:$4');
  }
  function isoWeekStartDate(v) {
    var m = /^(\d{4})-W(\d{2})$/.exec(v);
    if (!m) return '';
    var jan4 = new Date(Date.UTC(Number(m[1]), 0, 4));
    var dow = jan4.getUTCDay() || 7;
    jan4.setUTCDate(jan4.getUTCDate() - dow + 1 + (Number(m[2]) - 1) * 7);
    return jan4.toISOString().slice(0, 10);
  }
  function fmtXAxis(v, dateByKey) {
    var s = String(v == null ? '' : v);
    var m = /^\d{4}-(\d{2}-\d{2})_(\d{2})-(\d{2})-\d{2}$/.exec(s);
    if (m) return m[1] + ' ' + m[2] + ':' + m[3];
    if (/^\d{4}-W\d{2}$/.test(s)) return (dateByKey && dateByKey[s]) || isoWeekStartDate(s) || s;
    var d = /^\d{4}-(\d{2}-\d{2})$/.exec(s);
    return d ? d[1] : s;
  }
  function runDirNameOf(r) {
    var rd = String(r.run_dir || '').trim();
    if (rd) return rd.indexOf('/') !== -1 ? rd.split('/').pop() : rd;
    var parts = String(r.report_html || '').trim().split('/').filter(Boolean);
    return parts.length >= 2 ? parts[parts.length - 2] : '';
  }
  function deltaBadge(v) {
    if (typeof v !== 'number' || !isFinite(v)) return '<span class="badge flat">—</span>';
    var cls = v > 1e-6 ? 'up' : v < -1e-6 ? 'down' : 'flat';
    return '<span class="badge ' + cls + '">' + esc(fmtPct(v, true)) + '</span>';
  }
  function scoreBar(v) {
    if (typeof v !== 'number' || !isFinite(v)) return '<span class="muted">—</span>';
    var w = Math.max(0, Math.min(100, v));
    var cls = v >= 75 ? 'hi' : v >= 45 ? 'mid' : 'lo';
    return '<span class="score-cell"><strong>' + esc(fmtPct(v)) + '</strong><span class="score-track"><span class="score-fill ' + cls + '" style="width:' + w.toFixed(1) + '%"></span></span></span>';
  }
  function diagText(d) {
    if (!d || typeof d !== 'object') return '—';
    var parts = Object.keys(d)
      .filter(function (k) { return k !== 'passed' && d[k] > 0; })
      .sort(function (a, b) { return d[b] - d[a]; })
      .slice(0, 3)
      .map(function (k) { return (DIAG_LABELS[k] || k) + ':' + d[k]; });
    return parts.length ? parts.join(' · ') : '无错题';
  }
  function safeRelHref(raw) {
    if (typeof raw !== 'string') return '';
    var s = raw.trim();
    if (!s || s.charAt(0) === '/' || s.indexOf(':') !== -1 || s.indexOf('//') !== -1 || s.indexOf('\\') !== -1 || /(?:^|\/)\.\.(?:\/|$)/.test(s) || /[?#]/.test(s) || /[\u0000-\u001f\u007f]/.test(s)) return '';
    return s;
  }
  function fmtDone(r) {
    return typeof r.succeeded_questions === 'number' && typeof r.planned_questions === 'number' ? r.succeeded_questions + '/' + r.planned_questions : '—';
  }
  function fmtCache(r) { return fmtPct(r.llm_cache_hit_rate_percent) + ' / ' + fmtPct(r.embedding_cache_hit_rate_percent); }
  function reportLinks(r) {
    var links = [], rh = safeRelHref(r.report_html), dd = safeRelHref(r.date_dir || r.batch_id || '');
    if (rh) links.push('<a href="' + esc(rh) + '" target="_blank" rel="noopener noreferrer">报告 ↗</a>');
    if (dd && r.has_summary !== false) links.push('<a href="' + esc(dd + '/daily-summary.html') + '" target="_blank" rel="noopener noreferrer">汇总 ↗</a>');
    return links.join(' · ') || '—';
  }
  function subjectCell(r, bold) {
    var label = (r.subject_name || r.subject_id) + ' (' + r.config_group + ')';
    var inner = bold ? '<strong>' + esc(label) + '</strong>' : esc(label);
    var rh = safeRelHref(r.report_html);
    return rh ? '<a class="subj-link" href="' + esc(rh) + '" target="_blank" rel="noopener noreferrer">' + inner + '</a>' : inner;
  }

  function notifyEmbedHeight() {
    if (!document.documentElement.classList.contains('is-embed')) return;
    try {
      var mainEl = document.querySelector('main');
      if (!mainEl) return;
      var h = Math.ceil(mainEl.offsetTop + mainEl.offsetHeight + 16);
      if (h > 0 && window.parent && window.parent !== window) {
        var targetOrigin = location.origin && location.origin !== 'null' ? location.origin : '*';
        window.parent.postMessage({ type: 'mem-eval-daily-trend-height', height: h }, targetOrigin);
      }
    } catch (e) {}
  }

  function render() {
    var sk = selEl.value;
    var inc = incEl.checked;
    const matches = row => (row.selection_key || 'default') === sk;
    const prim = DATA.primary_rows.filter(matches);
    const arch = DATA.archived_rows.filter(matches);
    var cfg = METRICS[activeMetric] || METRICS.score;
    var valOf = function (r) { var v = r[cfg.field]; return typeof v === 'number' && isFinite(v) ? v : null; };
    var chartRows = inc
      ? prim.concat(arch.filter(function (r) { return (weekly || !r.is_custom_branch) && !r.is_smoke && !r.is_complete && valOf(r) != null; }))
      : prim;

    const seriesStyles = trendChart.seriesStyles(prim.concat(arch), DATA.config_labels);
    const order = [...seriesStyles.keys()];
    const latestBySeries = new Map(), prevBySeries = new Map();
    // Display rows are newest first. Reruns must not change configuration order.
    for (const row of prim) {
      const key = trendChart.seriesName(row);
      if (!latestBySeries.has(key)) latestBySeries.set(key, row);
      else if (!prevBySeries.has(key)) prevBySeries.set(key, row);
    }
    document.getElementById('kpi-cards').innerHTML =
      order.filter(k => latestBySeries.has(k)).map(function (k) {
        var r = latestBySeries.get(k);
        var prev = prevBySeries.get(k);
        var pct = typeof r.overall_mean_score_percent === 'number' && isFinite(r.overall_mean_score_percent) ? r.overall_mean_score_percent : null;
        var keyStyle = seriesStyles.get(k);
        var cardActs = [];
        var rh = safeRelHref(r.report_html);
        if (rh) cardActs.push('<a href="' + esc(rh) + '" target="_blank" rel="noopener noreferrer">查看报告 ↗</a>');
        var dd = safeRelHref(r.date_dir || r.batch_id || '');
        if (dd && r.has_summary !== false) cardActs.push('<a href="' + esc(dd + '/daily-summary.html') + '" target="_blank" rel="noopener noreferrer">批次汇总 ↗</a>');
        if (prev && allowServerDiff) {
          var prevDate = safeRelHref(prev.date_dir || prev.batch_id || '');
          var prevRun = safeRelHref(runDirNameOf(prev));
          var curRun = safeRelHref(runDirNameOf(r));
          if (prevDate && prevRun && dd && curRun) {
            var diffHref = '/daily-diffs/' + encodeURIComponent(prevDate) + '/' + encodeURIComponent(prevRun) + '/' + encodeURIComponent(dd) + '/' + encodeURIComponent(curRun);
            cardActs.push('<a href="' + esc(diffHref) + '" target="_blank" rel="noopener noreferrer" title="与上期 ' + esc(prev.run_date || prevDate) + ' 逐题对比">对比上期 Diff ↗</a>');
          }
        }
        return '<div class="card trend-result"><div class="result-meta">'
          + '<div class="label">' + trendChart.icon(keyStyle) + '<span>' + esc(keyStyle.label) + '</span></div>'
          + '<div class="sub config-id">' + esc(r.config_group) + '</div>'
          + '<time class="sub">' + esc(r.run_date) + '</time></div>'
          + '<div class="result-score"><div class="val">' + esc(fmtPct(pct)) + '</div>'
          + (r.delta_mean_score_percent == null ? '' : '<div class="sub result-change">较上期 ' + deltaBadge(r.delta_mean_score_percent) + '</div>')
          + '</div>' + (cardActs.length ? '<div class="card-actions">' + cardActs.join('') + '</div>' : '') + '</div>';
      }).join('') || '<div class="card"><div class="label">当前样本集暂无完整记录</div><div class="val">—</div></div>';

    var svg = document.getElementById('trend-svg');
    var pop = document.getElementById('chart-popover');
    var wrap = document.getElementById('chart-wrap');
    pop.style.display = 'none';
    var seriesMap = {};
    var xSet = {};
    var useBatchAxis = chartRows.length > prim.length;
    if (!useBatchAxis) {
      var seenSeriesDate = {};
      chartRows.forEach(function (r) {
        var sd = trendChart.seriesName(r) + '|' + (r.week || r.run_date);
        if (seenSeriesDate[sd]) useBatchAxis = true;
        seenSeriesDate[sd] = true;
      });
    }
    var xKeyOf = function (r) { return useBatchAxis ? String(r.date_dir || r.batch_id || r.run_date || '') : String(r.week || r.run_date || ''); };
    var xDateByKey = {};
    chartRows.forEach(function (r) {
      if (valOf(r) == null) return;
      var s = trendChart.seriesName(r);
      if (!seriesMap[s]) seriesMap[s] = [];
      seriesMap[s].push(r);
      var xk = xKeyOf(r);
      xSet[xk] = true;
      var rd = String(r.run_date || '').slice(0, 10);
      if (/^\d{4}-\d{2}-\d{2}$/.test(rd) && (!xDateByKey[xk] || rd > xDateByKey[xk])) xDateByKey[xk] = rd;
    });
    var dates = Object.keys(xSet).sort();
    var seriesNames = order.filter(name => seriesMap[name]);
    seriesNames.forEach(function (name) {
      seriesMap[name].sort(function (a, b) { return xKeyOf(a).localeCompare(xKeyOf(b)); });
    });

    var styles = seriesNames.map(function (name) {
      var last = seriesMap[name].at(-1);
      return {name: name, line: seriesMap[name].length > 1, ...seriesStyles.get(name), value: fmtMetric(valOf(last), cfg)};
    });
    trendChart.legend(wrap, styles, hiddenSeries, render, esc);
    chartWidth = svg.clientWidth;
    var W = Math.max(300, chartWidth), compact = W < 680;
    var visible = seriesNames.filter(name => !hiddenSeries[name]);
    var single = dates.length === 1;
    chartHeading.textContent = cfg.title;
    if (autoYWrap) autoYWrap.style.display = cfg.fixed100 ? 'inline-flex' : 'none';
    var H = Math.max(320, 78 + visible.length * 26);
    svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
    svg.style.height = H + 'px';
    var changes = [], labels = [];
    if (!dates.length || !visible.length) {
      svg.innerHTML = '<text x="50%" y="50%" text-anchor="middle" fill="var(--muted)" font-size="14">' +
        (dates.length ? '点击图例重新显示曲线' : '当前筛选下暂无可绘制的数据') + '</text>';
    } else {
      var padL = compact ? 54 : 78, padR = single ? 8 : compact ? 95 : Math.min(390, Math.round(W * 0.40));
      var padT = single ? 32 : 22, padB = single ? 16 : 42;
      var plotW = W - padL - padR, plotH = H - padT - padB;
      // One period is a comparison across configurations. Only multiple periods have a time axis.
      var slot = plotW / visible.length;
      var positions = new Map((single ? visible : dates).map((key, i) =>
        [key, padL + (single ? slot * (i + 0.5) : plotW * i / (dates.length - 1))]));
      var xOf = (date, name) => positions.get(single ? name : date);
      var minY = 0, maxY = 100, yTicks = [0, 25, 50, 75, 100], obsMin = Infinity, obsMax = -Infinity;
      seriesNames.forEach(function (name) {
        if (hiddenSeries[name]) return;
        seriesMap[name].forEach(function (r) {
          var v = valOf(r);
          if (v != null) { if (v < obsMin) obsMin = v; if (v > obsMax) obsMax = v; }
        });
      });
      if (cfg.fixed100) {
        if (autoYEl && autoYEl.checked && isFinite(obsMin) && isFinite(obsMax)) {
          var rawSpan = Math.max(4, obsMax - obsMin);
          var stepY = [2, 5, 10, 20, 25].find(function (s) { return rawSpan / s <= 4; }) || 25;
          minY = Math.max(0, Math.floor((obsMin - stepY * 0.6) / stepY) * stepY);
          maxY = Math.min(100, Math.ceil((obsMax + stepY * 0.6) / stepY) * stepY);
          if (maxY - minY < stepY * 2) { minY = Math.max(0, minY - stepY); maxY = Math.min(100, maxY + stepY); }
          yTicks = [];
          for (var tv = minY; tv <= maxY + 1e-6; tv += stepY) yTicks.push(Math.round(tv));
        }
      } else {
        maxY = isFinite(obsMax) && obsMax > 0 ? obsMax * 1.15 : 100;
        yTicks = [0, 0.25, 0.5, 0.75, 1.0].map(function (ratio) { return maxY * ratio; });
      }
      var ySpan = Math.max(1e-6, maxY - minY);
      var yOf = function (v) { return padT + plotH * (1 - Math.max(0, Math.min(ySpan, v - minY)) / ySpan); };
      var parts = [];
      yTicks.forEach(function (gv, tIdx) {
        var y = yOf(gv);
        var tickTxt = cfg.fixed100 ? Math.round(gv) + '%' : (gv >= 100 ? Math.round(gv) : gv.toFixed(1)) + cfg.unit;
        parts.push('<line x1="' + padL + '" y1="' + y + '" x2="' + (W - padR) + '" y2="' + y + '" stroke="var(--line)" stroke-width="1" stroke-dasharray="' + (tIdx === 0 ? '' : '3,3') + '"/>');
        parts.push('<text x="' + (padL - 8) + '" y="' + (y + 4) + '" text-anchor="end" fill="var(--muted)" font-size="11">' + esc(tickTxt) + '</text>');
      });
      var tickGap = useBatchAxis ? 100 : weekly ? 90 : 58;
      var step = Math.max(1, Math.ceil((dates.length - 1) / Math.max(1, Math.floor(plotW / tickGap))));
      if (!single) dates.forEach(function (d, idx) {
        if (idx === 0 || idx === dates.length - 1 || (idx % step === 0 && dates.length - 1 - idx >= step)) {
          var tx = xOf(d);
          var anchor = tx > W - padR - 24 ? 'end' : tx < padL + 24 ? 'start' : 'middle';
          parts.push('<text x="' + tx + '" y="' + (H - 14) + '" text-anchor="' + anchor + '" fill="var(--muted)" font-size="11">' + esc(fmtXAxis(d, xDateByKey)) + '</text>');
        }
      });
      seriesNames.forEach(function (name, idx) {
        if (hiddenSeries[name]) return;
        var {color: col, label} = styles[idx];
        parts.push('<g class="trend-series" data-series="' + esc(name) + '">');
        var pts = seriesMap[name];
        var last = pts.at(-1);
        labels.push({...styles[idx], href: safeRelHref(last.report_html), x: xOf(xKeyOf(last), name), y: yOf(valOf(last))});
        if (styles[idx].line) {
          var dAttr = pts.map(function (r, i) { return (i === 0 ? 'M' : 'L') + xOf(xKeyOf(r)).toFixed(1) + ',' + yOf(valOf(r)).toFixed(1); }).join(' ');
          parts.push('<path d="' + dAttr + '" fill="none" stroke="' + col +
            '" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>');
        }
        var prevCommit = null, prevCfgFp = null, prevModel = null, prevJudge = null;
        pts.forEach(function (r) {
          var xk = xKeyOf(r), mVal = valOf(r), cx = xOf(xk, name), cy = yOf(mVal), changeTags = [];
          if (r.commit && prevCommit && r.commit !== prevCommit) changeTags.push('提交 ' + String(r.commit).slice(0, 7));
          if (r.config_fingerprint && prevCfgFp && r.config_fingerprint !== prevCfgFp) changeTags.push('配置:' + String(r.config_fingerprint).slice(0, 6));
          if (r.sut_model && prevModel && r.sut_model !== prevModel) changeTags.push('模型:' + String(r.sut_model).slice(0, 12));
          if (r.judge_model && prevJudge && r.judge_model !== prevJudge) changeTags.push('Judge:' + String(r.judge_model).slice(0, 10));
          if (changeTags.length) {
            changes.push({date: fmtBatch(r.date_dir || r.run_date), name: label, tags: changeTags});
          }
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
          var attrs = 'aria-label="' + esc(info) + '" data-href="' + esc(safeRelHref(r.report_html)) + '"'
            + ' data-period="' + esc(xk) + '" data-label="' + esc(label) + '" data-series="' + esc(name) + '" data-batch="' + esc(batchLabel) + '"'
            + ' data-metric-label="' + esc(cfg.label) + '" data-metric-val="' + esc(mDisp) + '"'
            + ' data-fingerprint="' + esc(r.config_fingerprint || '') + '" data-score="' + esc(fmtPct(r.overall_mean_score_percent)) + '" data-commit="' + esc(r.commit || '—') + '"'
            + ' data-done="' + esc(fmtDone(r)) + '" data-tokens="' + esc(fmtNum(r.llm_total_tokens)) + '"';
          parts.push(trendChart.marker(styles[idx], cx.toFixed(1), cy.toFixed(1), 'class="trend-point" ' + attrs));
        });
        parts.push('</g>');
      });
      const labelSpace = single ? slot : padR;
      parts.push(trendChart.endLabels(labels, W, padT, H - padB, labelSpace, esc, single));
      svg.innerHTML = parts.join('');
      trendChart.bindChart(wrap, labelSpace);
      svg.querySelectorAll('[data-metric-val]').forEach(function (c) {
        c.addEventListener('mouseenter', function (ev) {
          pop.innerHTML = '<div class="pop-title">' + esc(c.dataset.label) + '</div>'
            + '<div class="pop-row"><span>批次</span><strong>' + esc(c.getAttribute('data-batch')) + '</strong></div>'
            + '<div class="pop-row"><span>' + esc(c.getAttribute('data-metric-label')) + '</span><strong>' + esc(c.getAttribute('data-metric-val')) + '</strong></div>'
            + (activeMetric === 'score' ? '' : '<div class="pop-row"><span>综合均分</span><strong>' + esc(c.getAttribute('data-score')) + '</strong></div>')
            + '<div class="pop-row"><span>完成题数</span><strong>' + esc(c.getAttribute('data-done')) + '</strong></div>'
            + '<div class="pop-row"><span>代码版本</span><strong>' + esc(c.getAttribute('data-commit')) + '</strong></div>'
            + (c.dataset.fingerprint ? '<div class="pop-row"><span>配置指纹</span><strong>' + esc(c.dataset.fingerprint) + '</strong></div>' : '')
            + '<div class="pop-row"><span>LLM Token</span><strong>' + esc(c.getAttribute('data-tokens')) + '</strong></div>'
            + trendChart.compareAt(svg, c, esc);
          pop.style.display = 'block';
          var rect = wrap.getBoundingClientRect();
          var popW = pop.offsetWidth || 250, popH = pop.offsetHeight || 170;
          var x = ev.clientX - rect.left + 14, y = ev.clientY - rect.top - 12;
          if (x + popW > rect.width - 8) x = Math.max(8, ev.clientX - rect.left - popW - 14);
          if (y + popH > rect.height - 8) y = Math.max(8, ev.clientY - rect.top - popH - 12);
          pop.style.left = x + 'px';
          pop.style.top = Math.max(8, y) + 'px';
        });
        c.addEventListener('mouseleave', function () { pop.style.display = 'none'; });
        c.addEventListener('click', function () {
          var h = safeRelHref(c.getAttribute('data-href'));
          if (h) window.open(h, '_blank', 'noopener,noreferrer');
        });
      });
    }

    trendChart.changes(changes, esc);
    if (!document.documentElement.classList.contains('is-embed')) renderDetails(prim, arch);
    if (typeof requestAnimationFrame === 'function') requestAnimationFrame(notifyEmbedHeight);
    else notifyEmbedHeight();
  }

  function renderDetails(prim, arch) {
    document.getElementById('primary-tbody').innerHTML =
      prim.map(function (r) {
        var retPair = typeof r.retrieval_p50_ms === 'number' || typeof r.retrieval_p95_ms === 'number'
          ? fmtNum(r.retrieval_p50_ms, 1) + ' / ' + fmtNum(r.retrieval_p95_ms, 1)
          : '—';
        var writeTxt = '—';
        if (typeof r.add_turn_p50_ms === 'number') {
          writeTxt = fmtNum(r.add_turn_p50_ms, 1);
          if (r.write_mode === 'async') writeTxt += ' / 均摊 ' + fmtNum(r.add_effective_turn_ms, 1) + ' (异步)';
        } else if (typeof r.add_effective_turn_ms === 'number') {
          writeTxt = '均摊 ' + fmtNum(r.add_effective_turn_ms, 1);
        }
        return '<tr><td class="col-nowrap">' + esc(r.run_date) + '</td>'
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
          + '<td class="col-nowrap col-sticky-r">' + reportLinks(r) + '</td></tr>';
      }).join('') || '<tr><td colspan="14" class="meta">暂无完整运行记录。</td></tr>';

    document.getElementById('archived-summary').textContent = '重跑与未完成记录归档（共 ' + arch.length + ' 条）';
    document.getElementById('archived-tbody').innerHTML =
      arch.map(function (r) {
        var reason = r.completion_reason === 'time_boxed' ? '8h 兜底截断 (time_boxed)' : r.archive_reason || '—';
        return '<tr><td class="col-nowrap">' + esc(fmtBatch(r.date_dir || r.batch_id || r.run_date)) + '</td>'
          + '<td class="col-nowrap">' + subjectCell(r, false) + '</td>'
          + '<td class="col-nowrap"><code>' + esc(r.commit || '—') + '</code></td>'
          + '<td class="num">' + esc(fmtDone(r)) + '</td>'
          + '<td class="num">' + scoreBar(r.overall_mean_score_percent) + '</td>'
          + '<td class="col-nowrap">' + esc(reason) + '</td>'
          + '<td class="num">' + esc(fmtNum(r.llm_total_tokens)) + '</td>'
          + '<td class="col-nowrap col-sticky-r">' + reportLinks(r) + '</td></tr>';
      }).join('') || '<tr><td colspan="8" class="meta">暂无归档记录。</td></tr>';
  }

  selEl.addEventListener('change', render);
  incEl.addEventListener('change', render);
  if (autoYEl) autoYEl.addEventListener('change', render);
  if (metricTabs) {
    metricTabs.querySelectorAll('[data-metric]').forEach(b => b.setAttribute('aria-pressed', String(b.classList.contains('active'))));
    metricTabs.addEventListener('click', function (ev) {
      var btn = ev.target.closest('button[data-metric]');
      if (!btn) return;
      activeMetric = btn.getAttribute('data-metric') || 'score';
      metricTabs.querySelectorAll('button[data-metric]').forEach(function (b) {
        b.classList.toggle('active', b === btn);
        b.setAttribute('aria-pressed', String(b === btn));
      });
      render();
    });
  }
  var archBox = document.getElementById('archived-box');
  if (archBox) archBox.addEventListener('toggle', notifyEmbedHeight);
  window.addEventListener('resize', notifyEmbedHeight);
  if (typeof ResizeObserver === 'function') {
    var chart = document.getElementById('trend-svg');
    new ResizeObserver(function () {
      if (chart.clientWidth && chart.clientWidth !== chartWidth) render();
    }).observe(chart);
    var mainNode = document.querySelector('main');
    if (mainNode) new ResizeObserver(notifyEmbedHeight).observe(mainNode);
  }
  render();
})();
