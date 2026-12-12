(function () {
  function revealSection() {
    var section = document.getElementById(location.hash.slice(1));
    if (section && section.tagName === 'DETAILS') section.open = true;
  }
  window.addEventListener('hashchange', revealSection);
  revealSection();
  var table = document.getElementById('q-detail-table');
  if (!table) return;
  var tbody = table.querySelector('tbody');
  var topkEl = document.getElementById('q-topk-filter');
  var state = {
    view: 'overview',
    mode: 'all',
    diag: '',
    ds: '',
    topk: topkEl ? topkEl.value : '',
    q: '',
    sort: 'default',
    page: 1,
    pageSize: 25,
  };
  var lastMatched = [];
  var pairs = [];
  var visibleColumns = 0;
  tbody.querySelectorAll('tr.q-row').forEach(function (row) {
    var attrs = Object.fromEntries(Array.from(row.attributes)
      .filter(a => a.name.startsWith('data-')).map(a => [a.name.slice(5), a.value]));
    var detail = document.getElementById(attrs.target);
    pairs.push({attrs: attrs, row: row.outerHTML, detail: detail ? detail.outerHTML : ''});
  });
  var remaining = document.getElementById('q-remaining');
  if (remaining) {
    pairs = pairs.concat(deferredRows(remaining));
  }
  var byTarget = new Map(pairs.map(p => [p.attrs.target, p]));

  function numAttr(pair, attr) {
    var v = parseFloat(pair.attrs[attr]);
    return isNaN(v) ? -1 : v;
  }

  function materialize(p) {
    var holder = document.createElement('tbody');
    holder.innerHTML = p.row;
    var row = holder.firstElementChild;
    for (var key of ['target', 'qid', 'ds', 'topk']) row.setAttribute('data-' + key, p.attrs[key]);
    return row;
  }

  function setView(v) {
    if (!v) return;
    state.view = v;
    table.setAttribute('data-view', v);
    document.querySelectorAll('#q-view-tabs .view-tab').forEach(function (b) {
      var on = b.getAttribute('data-view-set') === v;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    var visCols = 0;
    table.querySelectorAll('thead th').forEach(function (th) {
      if (
        !th.classList.contains('v-col') ||
        v === 'all' ||
        (v === 'overview' && th.classList.contains('v-ov')) ||
        (v === 'latency' && th.classList.contains('v-lat')) ||
        (v === 'token' && th.classList.contains('v-tok'))
      ) {
        visCols += 1;
      }
    });
    visibleColumns = visCols;
    tbody.querySelectorAll('tr.diag-row td:first-child').forEach(cell => { cell.colSpan = visCols; });
  }

  function toggleRow(row, forceOpen) {
    var tid = row.getAttribute('data-target');
    if (!tid) return;
    var detail = document.getElementById(tid);
    if (!detail && forceOpen !== false) {
      row.insertAdjacentHTML('afterend', byTarget.get(tid).detail);
      detail = document.getElementById(tid);
      if (detail && visibleColumns) detail.firstElementChild.colSpan = visibleColumns;
    }
    if (!detail) return;
    var open = forceOpen !== undefined ? forceOpen : detail.hidden;
    detail.hidden = !open;
    row.classList.toggle('is-open', open);
    var btn = row.querySelector('.diag-toggle');
    if (btn) btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  }

  function sortPairs() {
    var mode = state.sort;
    pairs.sort(function (a, b) {
      if (mode === 'ret_desc') return numAttr(b, 'ret-ms') - numAttr(a, 'ret-ms');
      if (mode === 'local_ret_desc') return numAttr(b, 'local-ret-ms') - numAttr(a, 'local-ret-ms');
      if (mode === 'e2e_desc') return numAttr(b, 'e2e-s') - numAttr(a, 'e2e-s');
      if (mode === 'tok_logical_desc') {
        return (
          numAttr(b, 'q-tok-logical') - numAttr(a, 'q-tok-logical') ||
          numAttr(b, 'q-tok') - numAttr(a, 'q-tok') ||
          numAttr(b, 'alloc-tok-logical') - numAttr(a, 'alloc-tok-logical') ||
          numAttr(b, 'alloc-tok') - numAttr(a, 'alloc-tok')
        );
      }
      if (mode === 'tok_desc') {
        return numAttr(b, 'q-tok') - numAttr(a, 'q-tok') ||
          numAttr(b, 'q-tok-logical') - numAttr(a, 'q-tok-logical');
      }
      if (mode === 'alloc_tok_logical_desc') {
        return numAttr(b, 'alloc-tok-logical') - numAttr(a, 'alloc-tok-logical') ||
          numAttr(b, 'alloc-tok') - numAttr(a, 'alloc-tok');
      }
      if (mode === 'alloc_tok_desc') {
        return numAttr(b, 'alloc-tok') - numAttr(a, 'alloc-tok') ||
          numAttr(b, 'alloc-tok-logical') - numAttr(a, 'alloc-tok-logical');
      }
      if (mode === 'score_asc') return numAttr(a, 'score') - numAttr(b, 'score');
      return numAttr(a, 'orig-idx') - numAttr(b, 'orig-idx');
    });
  }

  function collectMatchedUniqueQids() {
    var seen = Object.create(null);
    var uniq = [];
    lastMatched.forEach(function (p) {
      var qid = p.attrs.qid.trim();
      if (qid && !seen[qid]) {
        seen[qid] = true;
        uniq.push(qid);
      }
    });
    return uniq;
  }

  function syncReevalButton() {
    var btn = document.getElementById('q-reeval-targeted');
    if (!btn || btn.hidden) return;
    var uniq = collectMatchedUniqueQids();
    btn.disabled = uniq.length === 0;
    btn.textContent =
      uniq.length > 100
        ? '用当前筛选的前 100 / ' + uniq.length + ' 题发起定向复测 →'
        : '用当前筛选的 ' + uniq.length + ' 题发起定向复测 →';
    btn.dataset.qids = uniq.slice(0, 100).join(',');
  }

  function applyFilters() {
    var matched = pairs.filter(function (p) {
      var attrs = p.attrs;
      return (state.mode !== 'failed' || attrs.failed === '1') &&
        (state.mode !== 'slow' || attrs.slow === '1') &&
        (!state.diag || attrs.diag === state.diag) &&
        (!state.ds || attrs.ds === state.ds) &&
        (!state.topk || attrs.topk === state.topk) &&
        (!state.q || attrs.search.includes(state.q));
    });
    lastMatched = matched;
    var total = matched.length;
    var ps = state.pageSize;
    var pages = ps > 0 ? Math.max(1, Math.ceil(total / ps)) : 1;
    if (state.page > pages) state.page = pages;
    if (state.page < 1) state.page = 1;
    var start = ps > 0 ? (state.page - 1) * ps : 0;
    var end = ps > 0 ? start + ps : total;
    tbody.replaceChildren(...matched.slice(start, end).map(materialize));
    table.dispatchEvent(new Event('questionsrendered'));
    var emptyRow = tbody.querySelector('tr.empty-filter-row');
    if (!emptyRow) {
      emptyRow = document.createElement('tr');
      emptyRow.className = 'empty-filter-row';
      emptyRow.innerHTML = '<td colspan="' + (table.querySelectorAll('thead th').length || 10) + '">没有匹配的题目，请调整筛选条件。</td>';
      tbody.appendChild(emptyRow);
    }
    emptyRow.hidden = total > 0;
    var pager = document.getElementById('q-pager');
    var info = document.getElementById('q-pager-info');
    var prevBtn = document.getElementById('q-prev-page');
    var nextBtn = document.getElementById('q-next-page');
    if (pager) pager.style.display = pairs.length <= 25 && total <= 25 ? 'none' : 'flex';
    if (info) {
      var shownLo = total ? start + 1 : 0;
      var shownHi = Math.min(total, end);
      info.textContent = '显示第 ' + shownLo + '–' + shownHi + ' 条 / 共 ' + total + ' 条匹配（第 ' + state.page + ' / ' + pages + ' 页）';
    }
    if (prevBtn) prevBtn.disabled = state.page <= 1;
    if (nextBtn) nextBtn.disabled = state.page >= pages;
    syncReevalButton();
  }

  function csvCell(val) {
    var s = String(val == null ? '' : val).replace(/\s+/g, ' ').trim();
    if (/^[=+\-@]/.test(s) && !/^[-+]?\d+(?:[.,]\d+)?$/.test(s)) s = "'" + s;
    if (/[",\r\n]/.test(s)) return '"' + s.replace(/"/g, '""') + '"';
    return s;
  }

  function exportCsv() {
    var headers = [];
    table.querySelectorAll('thead th').forEach(function (th) { headers.push(csvCell(th.textContent)); });
    var lines = [headers.join(',')];
    lastMatched.forEach(function (p) {
      var cells = [];
      var row = materialize(p);
      for (var i = 0; i < row.children.length; i++) {
        var td = row.children[i];
        cells.push(csvCell(td.hasAttribute('data-csv') ? td.getAttribute('data-csv') : td.textContent));
      }
      lines.push(cells.join(','));
    });
    var blob = new Blob(['\uFEFF' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8;' });
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = 'daily_eval_questions_' + (table.getAttribute('data-run-id') || 'report') + '.csv';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }

  function setActiveChip(el) {
    document.querySelectorAll('#q-toolbar .chip-group .chip').forEach(function (c) {
      c.classList.toggle('active', c === el);
    });
  }

  if (topkEl) topkEl.addEventListener('change', function () { state.topk = topkEl.value || ''; state.page = 1; applyFilters(); });
  table.addEventListener('click', function (e) {
    if (e.target.closest('tr.diag-row')) return;
    var row = e.target.closest('tr.q-row[data-target]');
    if (row) toggleRow(row);
  });
  var vt = document.getElementById('q-view-tabs');
  if (vt) vt.addEventListener('click', function (e) {
    var btn = e.target.closest('button.view-tab[data-view-set]');
    if (btn) setView(btn.getAttribute('data-view-set'));
  });
  var expBtn = document.getElementById('q-export-csv');
  if (expBtn) expBtn.addEventListener('click', exportCsv);

  var tb = document.getElementById('q-toolbar');
  if (tb) {
    tb.addEventListener('click', function (e) {
      var chip = e.target.closest('button.chip');
      if (!chip || chip.id === 'q-export-csv' || chip.id === 'q-reeval-targeted') return;
      var bulk = chip.getAttribute('data-bulk');
      if (bulk) {
        var open = bulk === 'expand';
        table.querySelectorAll(open ? 'tr.q-failed' : 'tr.q-row[data-target]').forEach(function (r) {
          if (!r.hidden) toggleRow(r, open);
        });
        return;
      }
      var mode = chip.getAttribute('data-filter-mode');
      var diag = chip.getAttribute('data-filter-diag');
      if (mode) { state.mode = mode; state.diag = ''; state.page = 1; setActiveChip(chip); applyFilters(); }
      else if (diag) { state.mode = 'all'; state.diag = diag; state.page = 1; setActiveChip(chip); applyFilters(); }
    });
    var sel = document.getElementById('q-ds-filter');
    if (sel) sel.addEventListener('change', function () { state.ds = sel.value; state.page = 1; applyFilters(); });
    var sortEl = document.getElementById('q-sort');
    if (sortEl) sortEl.addEventListener('change', function () { state.sort = sortEl.value; state.page = 1; sortPairs(); applyFilters(); });
    var inp = document.getElementById('q-search');
    if (inp) inp.addEventListener('input', function () { state.q = inp.value.trim().toLowerCase(); state.page = 1; applyFilters(); });
  }
  var psEl = document.getElementById('q-page-size');
  if (psEl) psEl.addEventListener('change', function () { state.pageSize = parseInt(psEl.value, 10) || 0; state.page = 1; applyFilters(); });
  var prevEl = document.getElementById('q-prev-page');
  if (prevEl) prevEl.addEventListener('click', function () { if (state.page > 1) { state.page -= 1; applyFilters(); } });
  var nextEl = document.getElementById('q-next-page');
  if (nextEl) nextEl.addEventListener('click', function () { state.page += 1; applyFilters(); });

  document.querySelectorAll('tr.diag-sum-row').forEach(function (r) {
    r.addEventListener('click', function () {
      var code = r.getAttribute('data-jump-diag');
      state.ds = ''; state.q = ''; state.page = 1;
      var dsEl = document.getElementById('q-ds-filter'); if (dsEl) dsEl.value = '';
      var qEl = document.getElementById('q-search'); if (qEl) qEl.value = '';
      var chip = null;
      document.querySelectorAll('#q-toolbar .chip[data-filter-diag]').forEach(function (c) {
        if (!chip && c.getAttribute('data-filter-diag') === code) chip = c;
      });
      if (chip) chip.click();
      (document.getElementById('q-toolbar') || table).scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  });
  document.querySelectorAll('button[data-jump-sort]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var targetSort = btn.getAttribute('data-jump-sort') || 'default';
      var targetView = btn.getAttribute('data-jump-view') || '';
      if (targetView) setView(targetView);
      var allChip = document.querySelector('#q-toolbar .chip[data-filter-mode="all"]');
      if (allChip) setActiveChip(allChip);
      state.mode = 'all'; state.diag = ''; state.ds = ''; state.q = ''; state.sort = targetSort; state.page = 1;
      var dsEl = document.getElementById('q-ds-filter'); if (dsEl) dsEl.value = '';
      var qEl = document.getElementById('q-search'); if (qEl) qEl.value = '';
      var sEl = document.getElementById('q-sort'); if (sEl) sEl.value = targetSort;
      sortPairs(); applyFilters();
      (document.getElementById('q-toolbar') || table).scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  });
  document.querySelectorAll('.hotspot-qid[data-jump-qid]').forEach(function (el) {
    el.addEventListener('click', function () {
      var ds = el.getAttribute('data-jump-ds') || '';
      var qid = el.getAttribute('data-jump-qid') || '';
      var topk = el.getAttribute('data-jump-topk') || '';
      var targetView = el.getAttribute('data-jump-view') || '';
      if (targetView && state.view !== 'all') setView(targetView);
      var allChip = document.querySelector('#q-toolbar .chip[data-filter-mode="all"]');
      if (allChip) setActiveChip(allChip);
      state.mode = 'all'; state.diag = ''; state.ds = ''; state.q = '';
      var dsEl = document.getElementById('q-ds-filter'); if (dsEl) dsEl.value = '';
      var qEl = document.getElementById('q-search'); if (qEl) qEl.value = '';
      var item = pairs.find(p => p.attrs.qid === qid && (!ds || p.attrs.ds === ds) &&
        (!topk || p.attrs.topk === topk)) || pairs.find(p => p.attrs.qid === qid);
      if (item && topkEl) {
        state.topk = item.attrs.topk;
        topkEl.value = state.topk;
      }
      var filtered = pairs.filter(p => !state.topk || p.attrs.topk === state.topk);
      var matchIdx = filtered.indexOf(item);
      state.page = matchIdx >= 0 && state.pageSize > 0 ? Math.floor(matchIdx / state.pageSize) + 1 : 1;
      applyFilters();
      var targetRow = item && tbody.querySelector('tr.q-row[data-target="' + item.attrs.target + '"]');
      if (targetRow) {
        toggleRow(targetRow, true);
        targetRow.scrollIntoView({ behavior: 'smooth', block: 'center' });
      } else {
        (document.getElementById('q-toolbar') || table).scrollIntoView({ behavior: 'smooth', block: 'start' });
      }
    });
  });

  window.__memEvalReportSync = { collectMatchedUniqueQids: collectMatchedUniqueQids, syncReevalButton: syncReevalButton };
  setView('overview');
  applyFilters();
})();
