(function () {
  function toggleRow(row, forceOpen) {
    var tid = row.getAttribute('data-target');
    if (!tid) return;
    var detail = document.getElementById(tid);
    if (!detail) return;
    var open = forceOpen !== undefined ? forceOpen : detail.hidden;
    detail.hidden = !open;
    row.classList.toggle('is-open', open);
    var btn = row.querySelector('.diag-toggle');
    if (btn) btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  }

  document.querySelectorAll('nav a[href$="-s5"]').forEach(function (a) {
    a.addEventListener('click', function () {
      var id = (a.getAttribute('href') || '').replace(/^#/, '') + '-box';
      var box = document.getElementById(id);
      if (box) box.open = true;
    });
  });

  document.querySelectorAll('table.diff-table').forEach(function (table) {
    var tb = document.querySelector('[data-diff-toolbar="' + table.id + '"]');
    var state = { cat: '', q: '', page: 1, pageSize: 25 };
    var scrollWrap = table.closest('.scroll');
    var pager = document.createElement('div');
    pager.className = 'q-pager';
    pager.innerHTML =
      '<span class="diff-pager-info"></span><div class="q-pager-controls"><label>每页</label>' +
      '<select class="filter-select diff-page-size" aria-label="每页显示条数">' +
      '<option value="25" selected>25 条</option><option value="50">50 条</option>' +
      '<option value="100">100 条</option><option value="0">全部</option></select>' +
      '<button type="button" class="chip diff-prev-page">上一页</button>' +
      '<button type="button" class="chip diff-next-page">下一页</button></div>';
    if (scrollWrap && scrollWrap.parentNode) {
      scrollWrap.parentNode.insertBefore(pager, scrollWrap.nextSibling);
    }
    var pInfo = pager.querySelector('.diff-pager-info');
    var pSel = pager.querySelector('.diff-page-size');
    var pPrev = pager.querySelector('.diff-prev-page');
    var pNext = pager.querySelector('.diff-next-page');

    function apply() {
      var matched = [];
      table.querySelectorAll('tr.diff-row').forEach(function (row) {
        var show = true;
        if (state.cat && row.getAttribute('data-cat') !== state.cat) show = false;
        if (state.q && (row.getAttribute('data-search') || '').indexOf(state.q) === -1) show = false;
        if (show) {
          matched.push(row);
        } else {
          row.hidden = true;
          toggleRow(row, false);
        }
      });
      var total = matched.length;
      var ps = state.pageSize;
      var pages = ps > 0 ? Math.max(1, Math.ceil(total / ps)) : 1;
      if (state.page > pages) state.page = pages;
      if (state.page < 1) state.page = 1;
      var start = ps > 0 ? (state.page - 1) * ps : 0;
      var end = ps > 0 ? start + ps : total;
      matched.forEach(function (row, idx) {
        var inPage = idx >= start && idx < end;
        row.hidden = !inPage;
        if (!inPage) toggleRow(row, false);
      });
      var emptyRow = table.querySelector('tr.empty-filter-row');
      if (!emptyRow && table.tBodies[0]) {
        emptyRow = document.createElement('tr');
        emptyRow.className = 'empty-filter-row';
        var colCount = table.querySelectorAll('thead th').length || 6;
        emptyRow.innerHTML = '<td colspan="' + colCount + '">没有匹配的差异题目，请调整筛选条件。</td>';
        table.tBodies[0].appendChild(emptyRow);
      }
      if (emptyRow) emptyRow.hidden = total > 0;
      var totalAll = table.querySelectorAll('tr.diff-row').length;
      pager.style.display = totalAll <= 25 && total <= 25 ? 'none' : 'flex';
      if (pInfo) {
        var lo = total ? start + 1 : 0;
        var hi = Math.min(total, end);
        pInfo.textContent =
          '显示第 ' + lo + '–' + hi + ' 条 / 共 ' + total + ' 条匹配（第 ' + state.page + ' / ' + pages + ' 页）';
      }
      if (pPrev) pPrev.disabled = state.page <= 1;
      if (pNext) pNext.disabled = state.page >= pages;
    }

    if (pSel) pSel.addEventListener('change', function () { state.pageSize = parseInt(pSel.value, 10) || 0; state.page = 1; apply(); });
    if (pPrev) pPrev.addEventListener('click', function () { if (state.page > 1) { state.page -= 1; apply(); } });
    if (pNext) pNext.addEventListener('click', function () { state.page += 1; apply(); });
    table.addEventListener('click', function (e) {
      if (e.target.closest('tr.diag-row')) return;
      var row = e.target.closest('tr.diff-row');
      if (row) toggleRow(row);
    });
    if (tb) {
      tb.addEventListener('click', function (e) {
        var chip = e.target.closest('button.chip');
        if (!chip) return;
        var bulk = chip.getAttribute('data-diff-bulk');
        if (bulk) {
          var open = bulk === 'expand';
          table.querySelectorAll('tr.diff-row').forEach(function (r) {
            if (!r.hidden) toggleRow(r, open);
          });
          return;
        }
        if (chip.hasAttribute('data-diff-cat')) {
          state.cat = chip.getAttribute('data-diff-cat') || '';
          state.page = 1;
          tb.querySelectorAll('.chip-group .chip').forEach(function (c) {
            c.classList.toggle('active', c === chip);
          });
          apply();
        }
      });
      var inp = tb.querySelector('[data-diff-search]');
      if (inp) {
        inp.addEventListener('input', function () {
          state.q = inp.value.trim().toLowerCase();
          state.page = 1;
          apply();
        });
      }
    }
    apply();
  });
})();
