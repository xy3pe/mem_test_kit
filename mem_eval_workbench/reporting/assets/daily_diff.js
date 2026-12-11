(function () {
  var tbl = document.getElementById('diff-table');
  if (!tbl) return;
  var tbody = tbl.querySelector('tbody');
  var pager = document.getElementById('diff-pager');
  var pInfo = document.getElementById('diff-pager-info');
  var pSel = document.getElementById('diff-page-size');
  var pPrev = document.getElementById('diff-prev-page');
  var pNext = document.getElementById('diff-next-page');
  var mode = 'changed';
  var ds = '';
  var q = '';
  var page = 1;
  var pageSize = 25;

  var navQ = document.querySelector('nav a[href="#sec-q"]');
  if (navQ) {
    navQ.addEventListener('click', function () {
      var box = document.getElementById('sec-q-box');
      if (box) box.open = true;
    });
  }

  function apply() {
    var matched = [];
    tbl.querySelectorAll('tr.q-row').forEach(function (r) {
      var ch = r.getAttribute('data-change');
      var ok = mode === 'all' || (mode === 'changed' && ch !== 'unchanged') || mode === ch;
      if (ok && ds && r.getAttribute('data-ds') !== ds) ok = false;
      if (ok && q && (r.getAttribute('data-search') || '').indexOf(q) === -1) ok = false;
      if (ok) {
        matched.push(r);
      } else {
        r.hidden = true;
        var d = document.getElementById(r.getAttribute('data-target'));
        if (d) {
          d.hidden = true;
          r.classList.remove('is-open');
        }
      }
    });
    var total = matched.length;
    var pages = pageSize > 0 ? Math.max(1, Math.ceil(total / pageSize)) : 1;
    if (page > pages) page = pages;
    if (page < 1) page = 1;
    var start = pageSize > 0 ? (page - 1) * pageSize : 0;
    var end = pageSize > 0 ? start + pageSize : total;
    matched.forEach(function (r, idx) {
      var inPage = idx >= start && idx < end;
      r.hidden = !inPage;
      if (!inPage) {
        var d = document.getElementById(r.getAttribute('data-target'));
        if (d) {
          d.hidden = true;
          r.classList.remove('is-open');
        }
      }
    });
    var emptyRow = tbody.querySelector('tr.empty-filter-row');
    if (!emptyRow) {
      emptyRow = document.createElement('tr');
      emptyRow.className = 'empty-filter-row';
      emptyRow.innerHTML = '<td colspan="7"></td>';
      tbody.appendChild(emptyRow);
    }
    if (total === 0) {
      emptyRow.querySelector('td').textContent =
        mode === 'changed' && !ds && !q
          ? '两轮配对题目分数无变化，可切换「全部配对题」查看全部明细。'
          : '当前筛选条件下无匹配题目，请调整筛选条件。';
      emptyRow.hidden = false;
    } else {
      emptyRow.hidden = true;
    }
    if (pager) {
      pager.style.display = tbl.querySelectorAll('tr.q-row').length <= 25 && total <= 25 ? 'none' : 'flex';
    }
    if (pInfo) {
      var lo = total ? start + 1 : 0;
      var hi = Math.min(total, end);
      pInfo.textContent =
        '显示第 ' + lo + '–' + hi + ' 条 / 共 ' + total + ' 条匹配（第 ' + page + ' / ' + pages + ' 页）';
    }
    if (pPrev) pPrev.disabled = page <= 1;
    if (pNext) pNext.disabled = page >= pages;
    var reBtn = document.getElementById('diff-reeval-btn');
    if (reBtn) {
      var seenQ = {};
      var uniqQ = [];
      matched.forEach(function (r) {
        var qid = (r.getAttribute('data-qid') || '').trim();
        if (qid && !seenQ[qid]) {
          seenQ[qid] = true;
          uniqQ.push(qid);
        }
      });
      reBtn.disabled = uniqQ.length === 0;
      reBtn.textContent =
        uniqQ.length > 100
          ? '用当前筛选的前 100 / ' + uniqQ.length + ' 题发起定向复测 →'
          : '用当前筛选的 ' + uniqQ.length + ' 题发起定向复测 →';
      reBtn.dataset.qids = uniqQ.slice(0, 100).join(',');
    }
  }

  tbl.addEventListener('click', function (e) {
    var r = e.target.closest('tr.q-row');
    if (!r) return;
    var d = document.getElementById(r.getAttribute('data-target'));
    if (d) {
      d.hidden = !d.hidden;
      r.classList.toggle('is-open', !d.hidden);
    }
  });
  var toolbar = document.getElementById('diff-toolbar');
  if (toolbar) {
    toolbar.addEventListener('click', function (e) {
      var c = e.target.closest('button.chip');
      if (!c) return;
      if (c.id === 'diff-reeval-btn') {
        var qids = c.dataset.qids || '';
        if (qids) window.open('/#/launch?query_ids=' + encodeURIComponent(qids), '_blank', 'noopener,noreferrer');
        return;
      }
      mode = c.getAttribute('data-filter');
      page = 1;
      document.querySelectorAll('#diff-toolbar .chip').forEach(function (x) {
        x.classList.toggle('active', x === c);
      });
      apply();
    });
  }
  var dsEl = document.getElementById('diff-ds');
  if (dsEl) dsEl.addEventListener('change', function () { ds = this.value; page = 1; apply(); });
  var searchEl = document.getElementById('diff-search');
  if (searchEl) searchEl.addEventListener('input', function () { q = this.value.trim().toLowerCase(); page = 1; apply(); });
  if (pSel) pSel.addEventListener('change', function () { pageSize = parseInt(pSel.value, 10) || 0; page = 1; apply(); });
  if (pPrev) pPrev.addEventListener('click', function () { if (page > 1) { page -= 1; apply(); } });
  if (pNext) pNext.addEventListener('click', function () { page += 1; apply(); });
  apply();
})();
