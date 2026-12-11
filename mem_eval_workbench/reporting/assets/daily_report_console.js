(function () {
  var table = document.getElementById('q-detail-table');
  if (!table) return;
  var isConsole = !!document.querySelector('meta[name="mem-eval-workbench"]');
  var consoleTaskMeta = document.querySelector('meta[name="mem-eval-console-task"]');
  var consoleRouteMeta = document.querySelector('meta[name="mem-eval-console-route"]');
  var consoleTaskId = consoleTaskMeta ? (consoleTaskMeta.getAttribute('content') || '').trim() : '';

  if (isConsole && consoleRouteMeta && consoleRouteMeta.getAttribute('content') === 'task') {
    var crumbEl = document.querySelector('.topbar .breadcrumbs');
    if (crumbEl) {
      var curNode = crumbEl.querySelector('.crumb-cur');
      var curTxt = curNode ? curNode.textContent : '';
      crumbEl.innerHTML = '';
      var aTasks = document.createElement('a');
      aTasks.href = '/#/tasks';
      aTasks.textContent = '任务管理';
      crumbEl.appendChild(aTasks);
      if (consoleTaskId) {
        var sep1 = document.createElement('span');
        sep1.className = 'sep';
        sep1.textContent = '/';
        var aDetail = document.createElement('a');
        aDetail.href = '/#/task/' + encodeURIComponent(consoleTaskId);
        aDetail.textContent = '任务详情';
        crumbEl.appendChild(sep1);
        crumbEl.appendChild(aDetail);
      }
      if (curTxt) {
        var sep2 = document.createElement('span');
        sep2.className = 'sep';
        sep2.textContent = '/';
        var curSpan = document.createElement('span');
        curSpan.className = 'crumb-cur';
        curSpan.textContent = curTxt;
        crumbEl.appendChild(sep2);
        crumbEl.appendChild(curSpan);
      }
    }
  }

  var reevalBtn = document.getElementById('q-reeval-targeted');
  if (reevalBtn && isConsole) {
    reevalBtn.hidden = false;
    reevalBtn.addEventListener('click', function () {
      var helper = window.__memEvalReportSync;
      var qids = reevalBtn.dataset.qids || (helper ? helper.collectMatchedUniqueQids().slice(0, 100).join(',') : '');
      if (qids) window.open('/#/launch?query_ids=' + encodeURIComponent(qids), '_blank', 'noopener,noreferrer');
    });
    if (window.__memEvalReportSync) window.__memEvalReportSync.syncReevalButton();
  }

  if (isConsole && table.getAttribute('data-subject-type') === 'agent_memory') {
    var directMatch = /^\/reports\/([0-9a-f]{32})(?:\/|$)/.exec(location.pathname);
    var resolvedTaskId = consoleTaskId || (directMatch ? directMatch[1] : '');
    if (resolvedTaskId) {
      var slots = table.querySelectorAll('.q-mem-links[data-hid]');
      var histSeenQids = {};
      var histCounts = {};
      slots.forEach(function (s) {
        var h = s.getAttribute('data-hid') || '';
        var q = s.getAttribute('data-qid') || '';
        if (!h) return;
        if (!histSeenQids[h]) histSeenQids[h] = {};
        var qk = q || '_slot_' + Object.keys(histSeenQids[h]).length;
        if (!histSeenQids[h][qk]) {
          histSeenQids[h][qk] = true;
          histCounts[h] = (histCounts[h] || 0) + 1;
        }
      });
      slots.forEach(function (slot) {
        var hid = slot.getAttribute('data-hid') || '';
        var qid = slot.getAttribute('data-qid') || '';
        if (!hid) return;
        var a = document.createElement('a');
        a.className = 'chip';
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.href = '/#/storage?task=' + encodeURIComponent(resolvedTaskId) + '&history=' + encodeURIComponent(hid) + (qid ? '&query=' + encodeURIComponent(qid) : '');
        a.textContent = '查看该样本记忆 ↗';
        a.style.textDecoration = 'none';
        var note = document.createElement('span');
        note.style.marginLeft = '8px';
        note.style.fontSize = '0.78rem';
        note.style.color = 'var(--muted, #71717a)';
        var cnt = histCounts[hid] || 1;
        note.textContent = cnt > 1 ? '对话样本 ' + hid + '（共 ' + cnt + ' 题共用同一记忆库）' : '对话样本 ' + hid + '（独立记忆库 · 1 对 1）';
        slot.innerHTML = '';
        slot.style.margin = '6px 0';
        slot.appendChild(a);
        slot.appendChild(note);
        slot.hidden = false;
      });
    }
  }

  if (/^\/reports\/[a-f0-9]{32}$/.test(location.pathname || '')) {
    document.querySelectorAll('footer a[href]').forEach(function (a) {
      var h = a.getAttribute('href') || '';
      if (/^daily_eval_report\.(json|md|html)$/.test(h)) {
        a.setAttribute('href', location.pathname + '/' + h);
      }
    });
  }
})();
