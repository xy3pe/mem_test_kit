// Tasks & Daily Suites management page (#/tasks).
import { refreshMarkup } from "../core/refresh.js";
import { api, getDefaults } from "../core/api.js";
import { readViewCache, writeViewCache } from "../core/cache.js";
import { applyProgressWidths, btn, confirmModal, empty, header, metric, notify, openUnifiedDiff } from "../core/dom.js";
import { escapeHTML, opt } from "../core/format.js";
import {
  clearScheduledPoll, getMain, scheduleVisiblePoll,
  startLiveClockTicker, state, stopLiveClockTicker, triggerRoute,
} from "../core/state.js";
import {
  filterStandaloneTasks,
  paginateItems,
  parseBatchOrIsoMs,
  renderPaginationBar,
  renderStandaloneRow,
  renderSuiteRows,
  TASK_STATUS_FILTER_OPTIONS,
} from "./tasks-list-render.js";
import { fetchActive, fetchPlans, updateRunStatus } from "../components/routine-plans.js";
import { renderRoutinePanel, routineToggleLabel, wireRoutinePanel } from "./tasks-routines.js";

export async function listPage(gen, query, defaultsP, opts = {}) {
  const main = getMain();
  const fetchFresh = async () => {
    const [, items, dailyRunsResp, plansResp] = await Promise.all([
      defaultsP || getDefaults(),
      api("/api/tasks?standalone=true"),
      api("/api/daily/runs").catch((err) => {
        if (err?.name === "AbortError") throw err;
        return { runs: [], active: null };
      }),
      fetchPlans(),
    ]);
    return { items, dailyRunsResp, plansResp };
  };
  let bundle = opts.prefetched || null;
  let usedCacheSig = null;
  if (!bundle && !query && !opts.fresh && state.settings) {
    const cached = readViewCache("tasks");
    if (cached) { bundle = cached.value; usedCacheSig = cached.sig; }
  }
  if (!bundle) {
    bundle = await fetchFresh();
    if (gen !== state.generation) return;
    writeViewCache("tasks", bundle);
  }
  const { items, dailyRunsResp, plansResp } = bundle;
  if (gen !== state.generation) return;
  const dailyRuns = dailyRunsResp?.runs || [];
  const liveStatus = dailyRunsResp?.active || null;
  const standaloneTasks = filterStandaloneTasks(items);

  const availableDiffKeys = new Set();
  for (const t of standaloneTasks) if (t.has_report) availableDiffKeys.add(`task:${t.id}`);
  for (const b of dailyRuns) {
    for (const sub of [...(b.targets || []), ...(b.archived_runs || [])]) if (sub.has_report) availableDiffKeys.add(`daily:${sub.run_dir}`);
  }
  for (const key of state.selectedReports) if (!availableDiffKeys.has(key)) state.selectedReports.delete(key);
  if (availableDiffKeys.size < 2 && state.compareMode) {
    state.compareMode = false;
    state.selectedReports.clear();
  }

  const availTargets = liveStatus?.available_targets || plansResp?.available_targets || [];
  const params = new URLSearchParams(query || "");
  const openInitially = params.get("schedule") === "1" || params.get("trigger") === "1";
  const routinePanelHtml = renderRoutinePanel({ plansResp, availTargets, liveStatus, openInitially });

  const kindCounts = { daily_routine: 0, weekly_routine: 0, custom_suite: 0, comparison: 0 };
  for (const b of dailyRuns) kindCounts[b.kind] = (kindCounts[b.kind] || 0) + 1;
  const singleCount = standaloneTasks.length;
  const totalExecCount = dailyRuns.length + singleCount;
  const runningExecCount =
    dailyRuns.filter((b) => b.active || b.status === "running").length +
    standaloneTasks.filter((t) => ["running", "queued", "stopping"].includes(t.status)).length;
  const completedExecCount =
    dailyRuns.filter((b) => b.status === "succeeded").length +
    standaloneTasks.filter((t) => t.status === "succeeded").length;

  const statusOpts = TASK_STATUS_FILTER_OPTIONS
    .map(([k, v]) => opt(k, v, state.taskFilter.s))
    .join("");

  const kindPill = (kind, label, count) =>
    `<button type="button" data-kind="${kind}" aria-pressed="${state.taskFilter.kind === kind}">${label}<span class="pill-count">${count}</span></button>`;

  main.innerHTML =
    header(
      "任务管理",
      "管理日评、周评和自定义任务，选择两份报告可对比结果。",
      `<button type="button" id="routine-panel-toggle" aria-controls="routine-panel" aria-expanded="${openInitially}">${routineToggleLabel(plansResp)}</button>` + btn("#/launch", "+ 发起评测", true),
    ) +
    routinePanelHtml +
    `<div class="metrics">${metric("执行记录", totalExecCount)}${metric("运行中", runningExecCount)}${metric("已完成", completedExecCount)}${metric("可对比报告", availableDiffKeys.size)}</div>
     <section class="panel"><div class="tasks-panel-head">
       <div class="kind-pills" role="group" aria-label="按类型筛选">
         ${kindPill("all", "全部", totalExecCount)}
         ${kindPill("daily_routine", "日评", kindCounts.daily_routine)}
         ${kindPill("weekly_routine", "周评", kindCounts.weekly_routine)}
         ${kindPill("custom_suite", "手动批次", kindCounts.custom_suite)}
         ${kindPill("comparison", "对比实验", kindCounts.comparison)}
         ${kindPill("single", "单任务", singleCount)}
       </div>
       <div class="toolbar">
         <input type="search" aria-label="搜索任务或批次" placeholder="搜索批次、名称、分支或模型" value="${escapeHTML(state.taskFilter.q)}">
         <select id="filter-status" aria-label="筛选状态">${opt("", "全部状态", state.taskFilter.s)}${statusOpts}</select>
         <button type="button" id="toggle-hide-failed" class="tasks-filter-chip" aria-pressed="${Boolean(state.taskFilter.hideFailed)}">隐藏失败</button>
         <button type="button" id="compare-mode-toggle" class="tasks-filter-chip" aria-pressed="${Boolean(state.compareMode)}" ${availableDiffKeys.size < 2 ? "disabled" : ""} title="进入报告对比模式，勾选任意 2 份报告发起同题配对 Diff">配对 Diff</button>
       </div>
     </div>
     <div class="compare-mode-banner" id="compare-bar" ${state.compareMode ? "" : "hidden"}>
       <span class="compare-count" aria-live="polite"></span>
       <div class="compare-banner-actions">
         <button type="button" id="compare-clear" class="btn-sm">清空已选</button>
         <button type="button" id="compare-diff" class="btn-sm primary" disabled>发起配对 Diff ↗</button>
         <button type="button" id="compare-exit" class="btn-sm">退出对比</button>
       </div>
     </div>
     <small role="status" id="refresh-state"></small><div id="rows"></div></section>`;

  const rows = main.querySelector("#rows");
  const compareBar = main.querySelector("#compare-bar");
  const compareClear = main.querySelector("#compare-clear");
  const compareDiff = main.querySelector("#compare-diff");
  const compareExit = main.querySelector("#compare-exit");
  const compareToggle = main.querySelector("#compare-mode-toggle");
  const hideFailedBtn = main.querySelector("#toggle-hide-failed");
  const search = main.querySelector('input[type="search"]');
  const statusSel = main.querySelector("#filter-status");
  const { panel: schedPanel } = wireRoutinePanel(main, {
    plansResp, availTargets,
    onToggle: () => scheduleVisiblePoll(refresh, 0),
  });

  function syncSelection() {
    const keys = [...state.selectedReports];
    for (const box of rows.querySelectorAll("[data-compare]")) {
      const key = box.dataset.compare;
      box.checked = state.selectedReports.has(key);
      box.disabled = !availableDiffKeys.has(key) || (!box.checked && keys.length === 2);
      box.closest("tr").classList.toggle("selected-task", box.checked);
      box.parentElement.title = !availableDiffKeys.has(key)
        ? "该项尚无报告"
        : "勾选任意 2 份报告发起同题配对 Diff（先选为基线）";
    }
    compareToggle.setAttribute("aria-pressed", String(Boolean(state.compareMode)));
    compareBar.hidden = !state.compareMode;
    compareDiff.disabled = keys.length !== 2;
    compareClear.disabled = keys.length === 0;
    const msg = keys.length === 0
      ? "对比模式：勾选任意 2 份有报告的单任务或展开批次后的子报告（先选为基线）"
      : keys.length === 1
        ? "已选 1/2（已设为基线，请再选 1 份报告）"
        : "已选 2/2 · 可发起同题配对 Diff";
    main.querySelector(".compare-count").textContent = msg;
  }

  function renderRows() {
    const q = state.taskFilter.q.trim().toLowerCase();
    const hideFailed = Boolean(state.taskFilter.hideFailed);
    const combined = [];
    const kindFilter = state.taskFilter.kind;
    for (const b of dailyRuns) {
      if (kindFilter !== "all" && b.kind !== kindFilter) continue;
      if (state.taskFilter.s && b.status !== state.taskFilter.s) continue;
      if (hideFailed && b.status === "failed") continue;
      if (q) {
        const hay = [b.batch_id, b.sut_source?.repo_label, b.sut_source?.ref, b.sut_source?.commit, ...(b.targets || []).map((t) => `${t.subject_name} ${t.config_group} ${t.commit}`)].filter(Boolean).join(" ").toLowerCase();
        if (!hay.includes(q)) continue;
      }
      combined.push({ type: "suite", sortMs: b.active ? Number.MAX_SAFE_INTEGER : parseBatchOrIsoMs(b.started_at || b.batch_id), data: b });
    }
    for (const t of standaloneTasks) {
      if (kindFilter !== "all" && kindFilter !== "single") continue;
      if (state.taskFilter.s && t.status !== state.taskFilter.s) continue;
      if (hideFailed && t.status === "failed") continue;
      if (q && !`${t.id} ${t.config.name} ${t.config.model} ${t.config.sut_source?.ref || ""}`.toLowerCase().includes(q)) continue;
      combined.push({ type: "single", sortMs: t.status === "running" ? Number.MAX_SAFE_INTEGER - 1 : parseBatchOrIsoMs(t.started || t.created), data: t });
    }
    combined.sort((a, b) => b.sortMs - a.sortMs);

    const paged = paginateItems(combined, state.taskFilter.page, state.taskFilter.pageSize);
    state.taskFilter.page = paged.page;
    state.taskFilter.pageSize = paged.pageSize;

    const renderOpts = { compareMode: Boolean(state.compareMode) };
    const bodyHtml = paged.slice
      .map((entry) => (entry.type === "suite" ? renderSuiteRows(entry.data, availTargets, renderOpts) : renderStandaloneRow(entry.data, renderOpts)))
      .join("");
    refreshMarkup(rows, bodyHtml
      ? `<div class="tablewrap"><table class="task-table"><thead><tr><th>任务 / 批次</th><th class="col-fit">状态</th><th class="col-fit">开始时间（上海）</th><th class="col-fit num">执行耗时</th><th class="col-fit">执行进度</th><th class="col-fit col-center">评测均分</th><th class="col-fit col-actions">操作</th></tr></thead><tbody>${bodyHtml}</tbody></table></div>${renderPaginationBar(paged)}`
      : totalExecCount ? empty("没有匹配的任务或批次", "调整类型、状态或搜索条件后即可查看。") : empty("还没有评测记录", btn("#/launch", "+ 发起评测", true)));
    applyProgressWidths(rows);
    syncSelection();
    startLiveClockTicker();
  }

  main.querySelectorAll("[data-kind]").forEach((btnEl) => {
    btnEl.onclick = () => {
      state.taskFilter.kind = btnEl.dataset.kind;
      state.taskFilter.page = 1;
      main.querySelectorAll("[data-kind]").forEach((b) => b.setAttribute("aria-pressed", String(b === btnEl)));
      renderRows();
    };
  });
  hideFailedBtn.onclick = () => {
    state.taskFilter.hideFailed = !state.taskFilter.hideFailed;
    if (state.taskFilter.hideFailed && state.taskFilter.s === "failed") {
      state.taskFilter.s = "";
      statusSel.value = "";
    }
    state.taskFilter.page = 1;
    hideFailedBtn.setAttribute("aria-pressed", String(state.taskFilter.hideFailed));
    renderRows();
  };
  compareToggle.onclick = () => {
    state.compareMode = !state.compareMode;
    if (!state.compareMode) state.selectedReports.clear();
    renderRows();
  };
  compareExit.onclick = () => {
    state.compareMode = false;
    state.selectedReports.clear();
    renderRows();
  };
  rows.onclick = async (ev) => {
    const pageBtn = ev.target.closest("[data-page]");
    if (pageBtn && !pageBtn.disabled) {
      state.taskFilter.page = Number(pageBtn.dataset.page) || 1;
      renderRows();
      return;
    }
    const toggleBtn = ev.target.closest("[data-toggle-suite]");
    if (toggleBtn) { const bid = toggleBtn.dataset.toggleSuite; if (state.expandedSuites.has(bid)) state.expandedSuites.delete(bid); else state.expandedSuites.add(bid); renderRows(); return; }
    const archBtn = ev.target.closest("[data-toggle-archived]");
    if (archBtn) { const bid = archBtn.dataset.toggleArchived; if (state.expandedArchived.has(bid)) state.expandedArchived.delete(bid); else state.expandedArchived.add(bid); renderRows(); return; }
    const stopBtn = ev.target.closest("[data-stop-suite]");
    if (stopBtn) {
      const { stopSuite, instanceId } = stopBtn.dataset;
      const ok = await confirmModal({
        title: `优雅停止${stopBtn.dataset.suiteKind || "评测批次"}`,
        message: "停止后将产出阶段报告并回收临时容器，不会影响共享缓存。",
        confirmText: "确认停止",
        danger: true,
      });
      if (!ok) return;
      stopBtn.disabled = true;
      try { await api("/api/daily/runs/stop", { batch_id: stopSuite, instance_id: instanceId }); notify("已发送优雅停止信号，正在生成阶段报告并清理临时容器"); triggerRoute(); }
      catch (err) { notify(`停止失败：${err.message}`); stopBtn.disabled = false; }
      return;
    }
    const delSuiteBtn = ev.target.closest("[data-delete-suite]");
    if (delSuiteBtn) {
      const bid = delSuiteBtn.dataset.deleteSuite;
      const isProtected = delSuiteBtn.dataset.protectedFormal === "1";
      const ok = isProtected
        ? await confirmModal({
            title: "删除正式每日例行批次",
            message: `该批次已产出 ${delSuiteBtn.dataset.completedTargets || "0"}/${delSuiteBtn.dataset.totalTargets || "0"} 份正式每日例行报告，删除后会从日评趋势中移除并重建趋势图。`,
            note: "仅清理本批次报告目录，不会影响共享模型缓存和记忆方案配置。",
            confirmText: "确认删除",
            danger: true,
            requireText: bid,
            requireLabel: "为防误删，请输入或复制下方完整批次 ID：",
          })
        : await confirmModal({
            title: "删除评测批次",
            message: `确认删除批次「${delSuiteBtn.dataset.suiteLabel || bid}」及其报告目录？`,
            note: "不会影响共享缓存和记忆方案配置。",
            confirmText: "确认删除",
            danger: true,
          });
      if (!ok) return;
      delSuiteBtn.disabled = true;
      try {
        await api(`/api/daily/runs/${encodeURIComponent(bid)}/delete`, { confirm_batch_id: bid });
        state.expandedSuites.delete(bid); state.expandedArchived.delete(bid);
        for (const k of [...state.selectedReports]) if (k.startsWith(`daily:${bid}/`)) state.selectedReports.delete(k);
        notify(`已删除批次 ${bid}`); triggerRoute({ preserveScroll: window.scrollY, fresh: true });
      } catch (err) { notify(`删除失败：${err.message}`); delSuiteBtn.disabled = false; }
      return;
    }
    const delTaskBtn = ev.target.closest("[data-delete-task]");
    if (delTaskBtn) {
      const tid = delTaskBtn.dataset.deleteTask; const tname = delTaskBtn.dataset.taskName || tid;
      const ok = await confirmModal({
        title: "删除单任务记录",
        message: `确认删除任务「${tname}」及其报告与执行日志？`,
        note: "不会影响共享缓存和记忆方案配置。",
        confirmText: "确认删除",
        danger: true,
      });
      if (!ok) return;
      delTaskBtn.disabled = true;
      try {
        await api(`/api/tasks/${encodeURIComponent(tid)}/delete`, {});
        state.selectedReports.delete(`task:${tid}`); notify(`已删除任务「${tname}」`); triggerRoute({ preserveScroll: window.scrollY, fresh: true });
      } catch (err) { notify(`删除失败：${err.message}`); delTaskBtn.disabled = false; }
    }
  };
  rows.onchange = ({ target }) => {
    if (target.id === "tasks-page-size") {
      state.taskFilter.pageSize = Number(target.value) || 10;
      state.taskFilter.page = 1;
      renderRows();
      return;
    }
    if (!target.matches("[data-compare]")) return;
    const key = target.dataset.compare;
    if (target.checked && state.selectedReports.size < 2) state.selectedReports.add(key);
    else state.selectedReports.delete(key);
    syncSelection();
  };
  compareClear.onclick = () => { state.selectedReports.clear(); syncSelection(); };
  compareDiff.onclick = () => { const keys = [...state.selectedReports]; if (keys.length === 2) openUnifiedDiff(keys[0], keys[1]); };
  search.oninput = () => { state.taskFilter.q = search.value; state.taskFilter.page = 1; renderRows(); };
  statusSel.onchange = () => {
    state.taskFilter.s = statusSel.value;
    if (state.taskFilter.s === "failed" && state.taskFilter.hideFailed) {
      state.taskFilter.hideFailed = false;
      hideFailedBtn.setAttribute("aria-pressed", "false");
    }
    state.taskFilter.page = 1;
    renderRows();
  };
  renderRows();

  if (usedCacheSig !== null) {
    fetchFresh().then((freshBundle) => {
      if (gen !== state.generation) return;
      const nextEntry = writeViewCache("tasks", freshBundle);
      if (nextEntry.sig === usedCacheSig) return;
      const focused = document.activeElement;
      const editingPlan = !schedPanel.hidden && schedPanel.querySelector("form:not([hidden])");
      if (editingPlan || (focused && main.contains(focused) && focused.matches("input, select, textarea"))) return;
      const y = window.scrollY;
      clearScheduledPoll(); stopLiveClockTicker();
      listPage(gen, schedPanel.hidden ? "" : "schedule=1", defaultsP, { prefetched: freshBundle, fresh: true }).then(() => { if (gen === state.generation) window.scrollTo(0, y); });
    }).catch(() => {});
  }
  // Keep the editor mounted during polling, including when a batch finishes.
  function scheduleRefresh() {
    if (!schedPanel.hidden || runningExecCount || liveStatus?.active) scheduleVisiblePoll(refresh, 5000);
  }
  async function refresh() {
    if (gen !== state.generation || !schedPanel.isConnected) return;
    const status = await fetchActive().catch(() => null);
    if (gen !== state.generation || !schedPanel.isConnected) return;
    const feedback = main.querySelector("#refresh-state");
    if (!status) {
      feedback.textContent = "进度刷新失败，保留上次结果，稍后重试";
      return scheduleRefresh();
    }
    feedback.textContent = "";
    updateRunStatus(main, status);
    const same = status.active === liveStatus?.active && status.batch_id === liveStatus?.batch_id &&
      status.instance_id === liveStatus?.instance_id;
    const activeRow = dailyRuns.find(b => b.batch_id === status.batch_id);
    const singles = standaloneTasks.filter(t => ["running", "queued", "stopping"].includes(t.status));
    let changed = !same;
    if (same && activeRow && status.active) {
      const existing = new Map((activeRow.targets || []).map(t => [t.run_dir, t]));
      const targets = (status.targets || []).map(t => ({ ...existing.get(t.run_dir), ...t }));
      const newReport = targets.some(t => t.has_report && !existing.get(t.run_dir)?.has_report);
      changed ||= newReport;
      Object.assign(activeRow, {
        targets, cache: status.cache, elapsed_seconds: status.elapsed_seconds,
        status: status.phase === "stopping" ? "stopping" : "running",
        remaining_seconds: status.remaining_seconds, can_stop: status.can_stop, phase: status.phase,
        completed_targets: targets.filter(t => t.status === "succeeded").length,
        report_count: targets.filter(t => t.has_report).length,
      });
      dailyRunsResp.active = status;
    }
    if (singles.length) {
      const latest = await api("/api/tasks?standalone=true").catch(() => null);
      if (gen !== state.generation || !schedPanel.isConnected) return;
      if (!latest) feedback.textContent = "单任务刷新失败，稍后重试";
      else for (const task of singles) {
        const update = latest.find(x => x.id === task.id);
        if (!update || task.status !== update.status) changed = true;
        if (update) Object.assign(task, update);
      }
    }
    if (same && (status.active || singles.length)) renderRows();
    if (!changed || schedPanel.querySelector("form:not([hidden])")) return scheduleRefresh();
    const focused = document.activeElement;
    if (main.contains(focused) && focused?.matches("input, select, textarea")) return scheduleRefresh();
    triggerRoute({ preserveScroll: window.scrollY, fresh: true, silent: true });
  }
  scheduleRefresh();
}
