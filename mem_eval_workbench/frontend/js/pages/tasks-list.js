// Tasks & Daily Suites management page (#/tasks).
import { api, getDefaults } from "../core/api.js";
import { readViewCache, writeViewCache } from "../core/cache.js";
import { applyProgressWidths, btn, empty, header, metric, notify, openUnifiedDiff } from "../core/dom.js";
import { escapeHTML, opt, statusLabels } from "../core/format.js";
import {
  clearScheduledPoll, getMain, scheduleVisiblePoll,
  startLiveClockTicker, state, stopLiveClockTicker, triggerRoute,
} from "../core/state.js";
import { parseBatchOrIsoMs, renderStandaloneRow, renderSuiteRows } from "./tasks-list-render.js";
import { renderSchedulePanel, wireSchedulePanel } from "./tasks-schedule.js";

export async function listPage(gen, query, defaultsP, opts = {}) {
  const main = getMain();
  const fetchFresh = async () => {
    const [, items, dailyRunsResp, schedStatus] = await Promise.all([
      defaultsP || getDefaults(),
      api("/api/tasks"),
      api("/api/daily/runs").catch((err) => {
        if (err?.name === "AbortError") throw err;
        return { runs: [], active: null };
      }),
      api("/api/daily/schedule").catch((err) => {
        if (err?.name === "AbortError") throw err;
        return null;
      }),
    ]);
    return { items, dailyRunsResp, schedStatus };
  };
  let bundle = opts.prefetched || null;
  let usedCacheSig = null;
  if (!bundle && !opts.fresh && state.settings) {
    const cached = readViewCache("tasks");
    if (cached) { bundle = cached.value; usedCacheSig = cached.sig; }
  }
  if (!bundle) {
    bundle = await fetchFresh();
    if (gen !== state.generation) return;
    writeViewCache("tasks", bundle);
  }
  const { items, dailyRunsResp, schedStatus } = bundle;
  if (gen !== state.generation) return;
  const dailyRuns = dailyRunsResp?.runs || [];
  const liveStatus = dailyRunsResp?.active || null;
  const batchIdSet = new Set(dailyRuns.map((r) => r.batch_id));
  const standaloneTasks = items.filter((t) => !(t.daily_batch_id && batchIdSet.has(t.daily_batch_id)) && !t.daily_routine);

  const availableDiffKeys = new Set();
  for (const t of standaloneTasks) if (t.has_report) availableDiffKeys.add(`task:${t.id}`);
  for (const b of dailyRuns) {
    for (const sub of [...(b.targets || []), ...(b.archived_runs || [])]) if (sub.has_report) availableDiffKeys.add(`daily:${sub.run_dir}`);
  }
  for (const key of state.selectedReports) if (!availableDiffKeys.has(key)) state.selectedReports.delete(key);

  const availTargets = liveStatus?.available_targets || schedStatus?.available_targets || [];
  const samplingPresets = liveStatus?.sampling_presets || schedStatus?.sampling_presets || [
    { id: "daily_1152", label: "1152 题正式日评" },
    { id: "daily_862", label: "862 题旧版日评" },
    { id: "daily_422", label: "422 题旧版日评" },
    { id: "smoke_8", label: "8 题快速冒烟" },
  ];
  const recentSources = liveStatus?.recent_sources || schedStatus?.recent_sources || [];
  const defaultRepo = liveStatus?.default_repo_url || schedStatus?.default_repo_url || "https://gitcode.com/openJiuwen/agent-memory.git";
  const defaultRef = liveStatus?.default_ref || schedStatus?.default_ref || "mem2.0";
  const defaultDeadline = liveStatus?.default_deadline_at || schedStatus?.default_deadline_at || "08:00";

  const params = new URLSearchParams(query || "");
  const openInitially = params.get("schedule") === "1" || params.get("trigger") === "1";
  const sched = schedStatus || {
    enabled: false, trigger_at: "00:00", deadline_at: defaultDeadline,
    targets: availTargets.filter((t) => t.enabled).map((t) => t.id),
    sampling_preset: "daily_1152", sut_mode: "branch", sut_repo: defaultRepo, sut_ref: defaultRef,
    update_kit: true, update_competitors: true,
  };

  const schedulePanelHtml = renderSchedulePanel({
    sched, availTargets, samplingPresets, recentSources,
    defaultRepo, defaultRef, defaultDeadline, liveStatus, openInitially,
  });
  const schedBtnLabel = sched.enabled
    ? `<i class="sched-dot on" aria-hidden="true"></i>每日定时 · ${escapeHTML(sched.trigger_at || "00:00")}`
    : `<i class="sched-dot" aria-hidden="true"></i>每日定时 · 未开启`;

  const totalExecCount = dailyRuns.length + standaloneTasks.length;
  const runningExecCount =
    dailyRuns.filter((b) => b.active || b.status === "running").length +
    standaloneTasks.filter((t) => t.status === "running" || t.status === "queued").length;
  const completedExecCount =
    dailyRuns.filter((b) => b.status === "succeeded").length +
    standaloneTasks.filter((t) => t.status === "succeeded").length;

  main.innerHTML =
    header(
      "任务管理",
      "统一管理每日例行、对比实验、单任务评测与跨报告配对 Diff。",
      `<button type="button" id="daily-schedule-toggle">${schedBtnLabel}</button>` + btn("#/launch", "+ 发起评测", true),
    ) +
    schedulePanelHtml +
    `<div class="metrics">${metric("执行记录", totalExecCount)}${metric("运行中", runningExecCount)}${metric("已完成", completedExecCount)}${metric("可对比报告", availableDiffKeys.size)}</div>
     <section class="panel"><div class="tasks-panel-head">
       <div class="kind-pills" role="group" aria-label="按类型筛选">
         <button type="button" data-kind="all" aria-pressed="${state.taskFilter.kind === "all"}">全部</button>
         <button type="button" data-kind="daily_routine" aria-pressed="${state.taskFilter.kind === "daily_routine"}">每日例行</button>
         <button type="button" data-kind="comparison" aria-pressed="${state.taskFilter.kind === "comparison"}">对比实验</button>
         <button type="button" data-kind="single" aria-pressed="${state.taskFilter.kind === "single"}">单任务</button>
       </div>
       <div class="toolbar">
         <input type="search" aria-label="搜索任务或批次" placeholder="搜索批次、名称、分支或模型" value="${escapeHTML(state.taskFilter.q)}">
         <select id="filter-status" aria-label="筛选状态">${opt("", "全部状态", state.taskFilter.s)}${Object.entries(statusLabels).map(([k, v]) => opt(k, v, state.taskFilter.s)).join("")}</select>
         <div class="compare-bar" id="compare-bar" hidden>
           <span class="compare-count" aria-live="polite"></span>
           <button type="button" id="compare-clear" class="btn-sm">清空</button>
           <button type="button" id="compare-diff" class="primary" disabled title="勾选任意 2 份报告（单任务或批次子报告）发起同题配对 Diff">配对 Diff ↗</button>
         </div>
       </div>
     </div><div id="rows"></div></section>`;

  const rows = main.querySelector("#rows");
  const compareBar = main.querySelector("#compare-bar");
  const compareClear = main.querySelector("#compare-clear");
  const compareDiff = main.querySelector("#compare-diff");
  const search = main.querySelector('input[type="search"]');
  const statusSel = main.querySelector("#filter-status");
  const { schedPanel } = wireSchedulePanel(main, { sched, availTargets, defaultRepo, defaultRef });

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
    compareBar.hidden = keys.length === 0;
    compareDiff.disabled = keys.length !== 2;
    main.querySelector(".compare-count").textContent =
      keys.length === 1 ? "已选 1/2（先选为基线，再选 1 份）" : `已选 ${keys.length}/2 · 可发起对比`;
  }

  function renderRows() {
    const q = state.taskFilter.q.trim().toLowerCase();
    const combined = [];
    for (const b of dailyRuns) {
      if (state.taskFilter.kind === "single") continue;
      if (state.taskFilter.kind === "daily_routine" && b.trigger_source === "profile_suite") continue;
      if (state.taskFilter.kind === "comparison" && b.trigger_source !== "profile_suite") continue;
      if (state.taskFilter.s && b.status !== state.taskFilter.s) continue;
      if (q) {
        const hay = [b.batch_id, b.sut_source?.repo_label, b.sut_source?.ref, b.sut_source?.commit, ...(b.targets || []).map((t) => `${t.subject_name} ${t.config_group} ${t.commit}`)].filter(Boolean).join(" ").toLowerCase();
        if (!hay.includes(q)) continue;
      }
      combined.push({ type: "suite", sortMs: b.active ? Number.MAX_SAFE_INTEGER : parseBatchOrIsoMs(b.started_at || b.batch_id), data: b });
    }
    for (const t of standaloneTasks) {
      if (state.taskFilter.kind === "daily_routine" || state.taskFilter.kind === "comparison") continue;
      if (state.taskFilter.s && t.status !== state.taskFilter.s) continue;
      if (q && !`${t.id} ${t.config.name} ${t.config.model} ${t.config.sut_source?.ref || ""}`.toLowerCase().includes(q)) continue;
      combined.push({ type: "single", sortMs: t.status === "running" ? Number.MAX_SAFE_INTEGER - 1 : parseBatchOrIsoMs(t.started || t.created), data: t });
    }
    combined.sort((a, b) => b.sortMs - a.sortMs);
    const bodyHtml = combined.map((entry) => (entry.type === "suite" ? renderSuiteRows(entry.data, availTargets) : renderStandaloneRow(entry.data))).join("");
    rows.innerHTML = bodyHtml
      ? `<div class="tablewrap"><table class="task-table"><thead><tr><th>任务 / 批次</th><th class="col-fit">状态</th><th class="col-fit">开始时间（上海）</th><th class="col-fit num">执行耗时</th><th class="col-fit">执行进度</th><th class="col-fit col-center">评测均分</th><th class="col-fit col-actions">操作</th></tr></thead><tbody>${bodyHtml}</tbody></table></div>`
      : totalExecCount ? empty("没有匹配的任务或批次", "调整类型、状态或搜索条件后即可查看。") : empty("还没有评测记录", btn("#/launch", "+ 发起评测", true));
    applyProgressWidths(rows);
    syncSelection();
    startLiveClockTicker();
  }

  main.querySelectorAll("[data-kind]").forEach((btnEl) => {
    btnEl.onclick = () => {
      state.taskFilter.kind = btnEl.dataset.kind;
      main.querySelectorAll("[data-kind]").forEach((b) => b.setAttribute("aria-pressed", String(b === btnEl)));
      renderRows();
    };
  });
  rows.onclick = async (ev) => {
    const toggleBtn = ev.target.closest("[data-toggle-suite]");
    if (toggleBtn) { const bid = toggleBtn.dataset.toggleSuite; if (state.expandedSuites.has(bid)) state.expandedSuites.delete(bid); else state.expandedSuites.add(bid); renderRows(); return; }
    const archBtn = ev.target.closest("[data-toggle-archived]");
    if (archBtn) { const bid = archBtn.dataset.toggleArchived; if (state.expandedArchived.has(bid)) state.expandedArchived.delete(bid); else state.expandedArchived.add(bid); renderRows(); return; }
    const stopBtn = ev.target.closest("[data-stop-suite]");
    if (stopBtn) {
      if (!window.confirm(`确认优雅停止当前运行中的${stopBtn.dataset.suiteKind || "评测批次"}？停止后将产出阶段报告并回收临时容器。`)) return;
      stopBtn.disabled = true;
      try { await api("/api/daily/runs/stop", {}); notify("已发送优雅停止信号，正在生成阶段报告并清理临时容器"); triggerRoute(); }
      catch (err) { notify(`停止失败：${err.message}`); stopBtn.disabled = false; }
      return;
    }
    const delSuiteBtn = ev.target.closest("[data-delete-suite]");
    if (delSuiteBtn) {
      const bid = delSuiteBtn.dataset.deleteSuite;
      if (!window.confirm(`确认删除批次「${delSuiteBtn.dataset.suiteLabel || bid}」及其报告目录？不会影响共享缓存和记忆方案。`)) return;
      delSuiteBtn.disabled = true;
      try {
        await api(`/api/daily/runs/${encodeURIComponent(bid)}/delete`, {});
        state.expandedSuites.delete(bid); state.expandedArchived.delete(bid);
        for (const k of [...state.selectedReports]) if (k.startsWith(`daily:${bid}/`)) state.selectedReports.delete(k);
        notify(`已删除批次 ${bid}`); triggerRoute({ preserveScroll: window.scrollY });
      } catch (err) { notify(`删除失败：${err.message}`); delSuiteBtn.disabled = false; }
      return;
    }
    const delTaskBtn = ev.target.closest("[data-delete-task]");
    if (delTaskBtn) {
      const tid = delTaskBtn.dataset.deleteTask; const tname = delTaskBtn.dataset.taskName || tid;
      if (!window.confirm(`确认删除任务「${tname}」及其报告与执行日志？不会影响共享缓存和记忆方案。`)) return;
      delTaskBtn.disabled = true;
      try {
        await api(`/api/tasks/${encodeURIComponent(tid)}/delete`, {});
        state.selectedReports.delete(`task:${tid}`); notify(`已删除任务「${tname}」`); triggerRoute({ preserveScroll: window.scrollY });
      } catch (err) { notify(`删除失败：${err.message}`); delTaskBtn.disabled = false; }
    }
  };
  rows.onchange = ({ target }) => {
    if (!target.matches("[data-compare]")) return;
    const key = target.dataset.compare;
    if (target.checked && state.selectedReports.size < 2) state.selectedReports.add(key);
    else state.selectedReports.delete(key);
    syncSelection();
  };
  compareClear.onclick = () => { state.selectedReports.clear(); syncSelection(); };
  compareDiff.onclick = () => { const keys = [...state.selectedReports]; if (keys.length === 2) openUnifiedDiff(keys[0], keys[1]); };
  search.oninput = () => { state.taskFilter.q = search.value; renderRows(); };
  statusSel.onchange = () => { state.taskFilter.s = statusSel.value; renderRows(); };
  renderRows();

  if (usedCacheSig !== null) {
    fetchFresh().then((freshBundle) => {
      if (gen !== state.generation) return;
      const nextEntry = writeViewCache("tasks", freshBundle);
      if (nextEntry.sig === usedCacheSig) return;
      const focused = document.activeElement;
      if (!schedPanel.hidden || (focused && main.contains(focused) && focused.matches("input, select, textarea"))) return;
      const y = window.scrollY;
      clearScheduledPoll(); stopLiveClockTicker();
      listPage(gen, query, defaultsP, { prefetched: freshBundle, fresh: true }).then(() => { if (gen === state.generation) window.scrollTo(0, y); });
    }).catch(() => {});
  }
  if (runningExecCount > 0) {
    const refresh = () => {
      const focused = document.activeElement;
      if (!schedPanel.hidden || (focused && main.contains(focused) && focused.matches("input, select, textarea"))) scheduleVisiblePoll(refresh, 5000);
      else triggerRoute({ preserveScroll: window.scrollY, fresh: true, silent: true });
    };
    scheduleVisiblePoll(refresh, 5000);
  }
}
