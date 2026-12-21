// HTML shell template, DOM binding map, and store/task loaders for Memory Inspector.
import { questionIndex } from "../components/page-data.js";
import { readViewCache, writeViewCache } from "../core/cache.js";
import { el, escapeHTML, notify } from "../core/dom.js";
import { renderModeAndDiagnostics } from "./inspector-diag.js";
import { QUESTION_PAGE_SIZE, RECORD_PAGE_SIZE, SAMPLE_PAGE_SIZE } from "./inspector-helpers.js";
import { renderContextStrip, renderRail, renderRailDatasetOptions } from "./inspector-rail.js";
import { loadRecords, renderRecordsMiddleShell } from "./inspector-records.js";

export function inspectorShellHtml(initialTask, taskCount) {
  return `
    <div class="mi-workbench" id="mi-workbench">
      <header class="mi-topbar">
        <div class="mi-topbar-left">
          <h1 class="mi-title">记忆检视</h1>
          <div class="mi-task-picker" id="mi-task-picker">
            <input type="hidden" id="mi-task" value="${escapeHTML(initialTask)}" />
            <button type="button" id="mi-task-trigger" class="mi-task-trigger" aria-haspopup="listbox" aria-expanded="false" aria-label="选择评测任务或数据来源"></button>
            <div id="mi-task-popover" class="mi-task-popover" hidden>
              <div class="mi-task-pop-head">
                <input type="search" id="mi-task-search" placeholder="搜索方案名、批次时间、分支、commit 或 #ID…" aria-label="筛选任务" />
                <div class="mi-seg-pills mi-task-filters" id="mi-task-filters" role="group" aria-label="快捷筛选">
                  <button type="button" data-tf="all" aria-pressed="true">全部 (${taskCount})</button>
                  <button type="button" data-tf="running" aria-pressed="false">运行中</button>
                  <button type="button" data-tf="report" aria-pressed="false">有报告</button>
                  <button type="button" data-tf="single" aria-pressed="false">单任务</button>
                </div>
              </div>
              <div id="mi-task-list" class="mi-task-list" role="listbox" aria-label="可选评测任务"></div>
            </div>
          </div>
        </div>
        <div class="mi-topbar-right">
          <span id="mi-mode-pill" class="mi-mode-pill is-snapshot" title="正在检测存储后端状态">○ 加载中…</span>
          <details class="mi-export-menu" id="mi-export-menu" hidden>
            <summary class="btn btn-sm">导出数据 ▾</summary>
            <div class="mi-export-drop" role="menu">
              <a id="mi-export-sample" class="mi-export-opt" role="menuitem" download>导出当前样本 JSON</a>
              <a id="mi-export-task" class="mi-export-opt" role="menuitem" download>导出整次任务 JSON</a>
            </div>
          </details>
          <a id="mi-report-link" class="btn btn-sm" target="_blank" rel="noopener noreferrer" hidden>打开完整报告 ↗</a>
        </div>
      </header>
      <div id="mi-mcp-host" class="mi-mcp-host" hidden></div>
      <div id="mi-body" class="mi-body">
        <aside class="mi-rail" aria-label="全部题目与对话样本导航">
          <div class="mi-rail-head">
            <div class="mi-rail-title-row">
              <div class="mi-seg-pills mi-rail-mode" id="mi-rail-mode" role="tablist" aria-label="导航维度">
                <button type="button" role="tab" data-rail-mode="questions" aria-selected="true">全部题目 <span id="mi-rail-q-total">0</span></button>
                <button type="button" role="tab" data-rail-mode="stores" aria-selected="false">对话样本 <span id="mi-rail-total">0</span></button>
              </div>
            </div>
            <div class="mi-rail-filters">
              <input type="search" id="mi-rail-search" placeholder="搜 #题号 / query_id / 题干 / 样本…" aria-label="筛选题目或对话样本" />
              <select id="mi-rail-dataset" aria-label="按数据集筛选"><option value="">全部数据集</option></select>
              <div class="mi-rail-subrow">
                <label class="switch-inline mi-rail-switch" title="仅显示错题或含错题的样本">
                  <span class="memory-switch"><input type="checkbox" role="switch" id="mi-rail-failed-only" /><span aria-hidden="true"></span></span>
                  <span>仅错题</span>
                  <span id="mi-rail-failed-badge" class="explorer-failed-badge is-zero">0</span>
                </label>
                <button type="button" id="mi-rail-clear" class="mi-rail-clear" hidden>清空筛选</button>
              </div>
            </div>
          </div>
          <div id="mi-rail-list" class="mi-rail-list"></div>
          <div id="mi-rail-pager" class="mi-pager" hidden></div>
        </aside>
        <section class="mi-workspace" aria-label="检视主工作区">
          <div id="mi-context-strip" class="mi-context-strip" hidden></div>
          <div class="mi-tabs-bar">
            <div class="mi-tabs-primary" role="tablist" aria-label="检视视图">
              <button type="button" role="tab" id="mi-tab-questions" data-mi-tab="questions" aria-selected="true">关联题目 <span id="mi-badge-questions" class="mi-tab-badge" hidden></span></button>
              <button type="button" role="tab" id="mi-tab-records" data-mi-tab="records" aria-selected="false">记忆快照 <span id="mi-badge-records" class="mi-tab-badge" hidden></span></button>
              <button type="button" role="tab" id="mi-tab-writes" data-mi-tab="writes" aria-selected="false">写入明细 <span id="mi-badge-writes" class="mi-tab-badge" hidden></span></button>
              <button type="button" role="tab" id="mi-tab-logs" data-mi-tab="logs" aria-selected="false">执行日志</button>
            </div>
            <div id="mi-diag-slot" class="mi-diag-slot"></div>
          </div>
          <div id="mi-split" class="mi-split">
            <div id="mi-list-col" class="mi-list-col"></div>
            <div id="mi-inspector-col" class="mi-inspector-col"></div>
          </div>
          <div id="mi-logs-pane" class="mi-full-pane" hidden>
            <div class="mi-pane-head">
              <div><h2>任务执行日志</h2><p id="mi-log-range" class="muted">正在读取日志…</p></div>
              <div class="mi-pane-actions">
                <button type="button" id="mi-log-earlier" class="btn-sm" disabled>加载更早日志</button>
                <button type="button" id="mi-log-follow" class="btn-sm" aria-pressed="true">实时跟随</button>
              </div>
            </div>
            <pre id="mi-log-output" class="mi-log-pre" tabindex="0"></pre>
          </div>
          <div id="mi-diag-pane" class="mi-full-pane" hidden></div>
        </section>
      </div>
    </div>`;
}

export function queryInspectorDom(main) {
  const q = (sel) => main.querySelector(sel);
  return {
    taskSel: q("#mi-task"), taskPicker: q("#mi-task-picker"), taskTrigger: q("#mi-task-trigger"),
    taskPopover: q("#mi-task-popover"), taskSearch: q("#mi-task-search"), taskFilters: q("#mi-task-filters"),
    taskList: q("#mi-task-list"), modePill: q("#mi-mode-pill"), reportLink: q("#mi-report-link"),
    exportMenu: q("#mi-export-menu"), exportSample: q("#mi-export-sample"), exportTask: q("#mi-export-task"),
    contextStrip: q("#mi-context-strip"), mcpHost: q("#mi-mcp-host"), bodyEl: q("#mi-body"),
    railModeEl: q("#mi-rail-mode"), railTotal: q("#mi-rail-total"), railQTotal: q("#mi-rail-q-total"),
    railFailedOnly: q("#mi-rail-failed-only"), railFailedBadge: q("#mi-rail-failed-badge"),
    railSearch: q("#mi-rail-search"), railDataset: q("#mi-rail-dataset"), railClear: q("#mi-rail-clear"), railList: q("#mi-rail-list"),
    railPager: q("#mi-rail-pager"), badgeQ: q("#mi-badge-questions"), badgeR: q("#mi-badge-records"), badgeW: q("#mi-badge-writes"),
    diagSlot: q("#mi-diag-slot"), splitEl: q("#mi-split"), listCol: q("#mi-list-col"),
    inspectorCol: q("#mi-inspector-col"), logsPane: q("#mi-logs-pane"), diagPane: q("#mi-diag-pane"),
    logOutput: q("#mi-log-output"), logRange: q("#mi-log-range"), logEarlier: q("#mi-log-earlier"),
    logFollowBtn: q("#mi-log-follow"),
  };
}

export function syncExportMenu(ctx) {
  const { dom, st } = ctx;
  if (!dom.exportMenu) return;
  const source = dom.taskSel.value;
  if (!source || source === "mcp") {
    dom.exportMenu.hidden = true;
    dom.exportMenu.open = false;
    return;
  }
  dom.exportMenu.hidden = false;
  const encTask = encodeURIComponent(source);
  dom.exportTask.href = `/api/explorer/${encTask}/export.json`;
  if (st.activeStoreId) {
    dom.exportSample.href = `/api/explorer/${encTask}/stores/${encodeURIComponent(st.activeStoreId)}/export.json`;
    dom.exportSample.removeAttribute("aria-disabled");
    dom.exportSample.classList.remove("is-disabled");
  } else {
    dom.exportSample.removeAttribute("href");
    dom.exportSample.setAttribute("aria-disabled", "true");
    dom.exportSample.classList.add("is-disabled");
  }
}

export async function selectStore(ctx, storeId, { wantedQuery = "", wantedUnit = "", wantedTab = "" } = {}) {
  const { dom, st, isCurrent, resetTaskState, callExplorer, syncUrl, updateTabButtons, switchTab } = ctx;
  resetTaskState();
  st.sampleCtrl = new AbortController();
  const signal = st.sampleCtrl.signal;
  Object.assign(st, {
    activeStoreId: storeId || "", activeScope: null, backendConfig: null, sampleQuestions: null,
    recordData: null, recordQuery: "", recordTier: "", recordOffset: 0, recordScopeMode: "all",
    selectedRecordId: wantedUnit || "", verifyCtx: null, rightUnitContext: null,
    writeStatus: "all", writeQuery: "", writeOffset: 0, writeData: null, selectedWriteEventId: "", rightWriteUnitId: "",
    qFilter: "all", qSearch: "", qPage: 0, activeQueryId: wantedQuery || "", logPageData: null, followLogs: true,
  });
  dom.logFollowBtn.setAttribute("aria-pressed", "true");
  if (dom.badgeW) dom.badgeW.hidden = true;
  syncExportMenu(ctx);
  renderRail(ctx);
  renderContextStrip(ctx);
  syncUrl();
  if (!st.activeStoreId) {
    dom.badgeQ.hidden = true;
    dom.badgeR.hidden = true;
    renderModeAndDiagnostics(ctx);
    switchTab("logs");
    return;
  }
  dom.listCol.replaceChildren(el("div", "正在加载样本数据…", "mi-empty-col"));
  dom.inspectorCol.replaceChildren(el("div", "正在读取详情…", "mi-empty-col"));
  try {
    // Snapshot reads are scope-checked by the server and need not wait for live backend probes.
    const scope = st.allStores.find(store => store.id === storeId)?.scope;
    const backends = callExplorer("backends", {}, signal);
    if (scope) {
      st.activeScope = scope;
      st.backendConfig = { pending: true };
      backends.then(info => {
        if (signal.aborted || !isCurrent()) return;
        st.backendConfig = info;
        renderModeAndDiagnostics(ctx);
      }, () => {
        if (signal.aborted || !isCurrent()) return;
        st.backendConfig = { unavailable: true };
        renderModeAndDiagnostics(ctx);
      });
    } else {
      const info = await backends;
      if (signal.aborted || !isCurrent()) return;
      st.backendConfig = info;
      st.activeScope = info.scope;
    }
    renderModeAndDiagnostics(ctx);
    // The initial records view always reads the same first page, independent of the diagnosis.
    const questions = callExplorer("questions", { scope: st.activeScope }, signal);
    const firstPage = !wantedTab && st.railMode === "questions"
      ? callExplorer("list", { scope: st.activeScope, offset: 0, limit: RECORD_PAGE_SIZE }, signal)
      : null;
    firstPage?.catch(() => {}); // loadRecords handles failures after the questions arrive.
    const qdata = await questions;
    if (signal.aborted || !isCurrent()) return;
    st.sampleQuestions = qdata;
    dom.badgeQ.textContent = qdata.failed_count > 0 ? `${qdata.failed_count} 错 / ${qdata.count}` : String(qdata.count);
    dom.badgeQ.hidden = false;
    if (typeof qdata.snapshot_unit_count === "number") {
      dom.badgeR.textContent = String(qdata.snapshot_unit_count);
      dom.badgeR.hidden = false;
    }
    if (wantedQuery && qdata.items?.some((x) => x.query_id === wantedQuery)) {
      st.activeQueryId = wantedQuery;
      const idx = qdata.items.findIndex((x) => x.query_id === wantedQuery);
      st.qPage = idx >= 0 ? Math.floor(idx / QUESTION_PAGE_SIZE) : 0;
    } else if (qdata.items?.length) {
      st.activeQueryId = (qdata.items.find((x) => x.failed) || qdata.items[0]).query_id;
    }
    renderContextStrip(ctx);
    if (st.railMode === "questions") renderRail(ctx);
    if (wantedTab === "logs") switchTab("logs");
    else if (wantedTab === "writes") switchTab("writes", { resetOffset: true, autoSelectFirst: true });
    else if (wantedUnit) {
      st.activeTab = "records";
      updateTabButtons();
      renderRecordsMiddleShell(ctx);
      await loadRecords(ctx, 0, { preferredUnitId: wantedUnit, firstPage });
    } else if (wantedTab === "records" || (!wantedQuery && !(qdata.items?.length))) {
      switchTab("records", { resetOffset: true, autoSelectFirst: true, firstPage });
    } else if (st.railMode === "questions" || (qdata.items && qdata.items.length <= 1)) {
      const activeQObj = (qdata.items || []).find((x) => x.query_id === st.activeQueryId) || null;
      st.recordScopeMode = (activeQObj?.retrieved_contexts?.length || 0) > 0 ? "recalled" : "all";
      switchTab("records", { resetOffset: true, keepQuestionOnRight: true, firstPage });
    } else {
      switchTab("questions");
    }
  } catch (err) {
    if (!signal.aborted && isCurrent()) {
      dom.listCol.replaceChildren(el("div", `加载样本失败：${err.message}`, "mi-empty-col is-error"));
      dom.inspectorCol.replaceChildren(el("div", "请重试或选择其他对话样本。", "mi-empty-col"));
    }
  }
}

export async function loadTask(ctx, wantedStore, wantedHistory, wantedQuery, wantedUnit, wantedTab) {
  const { dom, st, isCurrent, resetTaskState, syncUrl, entryById } = ctx;
  resetTaskState();
  st.followLogs = true;
  dom.logFollowBtn.setAttribute("aria-pressed", "true");
  const source = dom.taskSel.value;
  const isMcp = source === "mcp";
  dom.mcpHost.hidden = !isMcp;
  dom.bodyEl.hidden = isMcp;
  if (isMcp) {
    dom.modePill.className = "mi-mode-pill is-live";
    dom.modePill.textContent = "● MCP 实时模式";
    dom.modePill.title = "已连接本机 MCP 运行时";
    dom.reportLink.hidden = true;
    syncExportMenu(ctx);
    dom.mcpHost.innerHTML = `<iframe class="mi-mcp-frame" title="本机 MCP 记忆检视器" src="/explorer?task=mcp"></iframe>`;
    syncUrl();
    return;
  }
  dom.mcpHost.replaceChildren();
  Object.assign(st, {
    allStores: [], allQuestionsIndex: [], allDatasets: [], railPage: 0,
    activeStoreId: "", activeScope: null,
  });
  syncExportMenu(ctx);
  dom.railSearch.value = "";
  dom.railFailedOnly.checked = false;
  if (dom.railClear) dom.railClear.hidden = true;
  dom.reportLink.hidden = true;
  dom.contextStrip.hidden = true;
  dom.railDataset.innerHTML = `<option value="">全部数据集</option>`;
  dom.railList.innerHTML = `<div class="mi-empty-rail">正在加载全部题目与对话样本…</div>`;
  dom.railPager.hidden = true;
  dom.listCol.replaceChildren(el("div", "正在加载任务样本索引…", "mi-empty-col"));
  dom.inspectorCol.replaceChildren(el("div", "请选择题目或对话样本查看详情。", "mi-empty-col"));
  try {
    const qCacheKey = `explorer-q:${source}`;
    const entry = entryById.get(source);
    const isRunning = entry?.status === "running" || entry?.status === "queued";
    const cached = !isRunning ? readViewCache(qCacheKey) : null;
    const data = cached ? cached.value : await questionIndex(source);
    if (!isCurrent() || dom.taskSel.value !== source) return;
    if (!cached && !isRunning) writeViewCache(qCacheKey, data);
    applyQuestionsCatalog(ctx, source, data);
    st.railMode = st.allQuestionsIndex.length > 0 ? "questions" : "stores";
    renderRailDatasetOptions(ctx);
    let targetStore = "";
    let targetQuery = wantedQuery || "";
    let targetUnit = wantedUnit || "";
    let deepMissed = false;
    if (targetQuery) targetStore = st.allQuestionsIndex.find((x) => x.query_id === targetQuery)?.store_id || "";
    if (!targetStore && wantedStore && st.allStores.some((s) => s.id === wantedStore)) targetStore = wantedStore;
    else if (!targetStore && wantedHistory) targetStore = st.allStores.find((s) => s.name === wantedHistory)?.id || "";
    if (!targetStore && (wantedStore || wantedHistory || wantedQuery)) { deepMissed = true; targetQuery = ""; targetUnit = ""; }
    if (!targetStore) {
      const pick = st.allQuestionsIndex.find((x) => x.has_snapshot && x.failed) || st.allQuestionsIndex.find((x) => x.has_snapshot);
      if (pick) { targetStore = pick.store_id; targetQuery = pick.query_id; }
      else if (st.allStores.length) targetStore = st.allStores[0].id;
    }
    const idx = st.railMode === "questions"
      ? st.allQuestionsIndex.findIndex((x) => x.query_id === targetQuery && (!targetStore || x.store_id === targetStore))
      : st.allStores.findIndex((s) => s.id === targetStore);
    st.railPage = idx >= 0 ? Math.floor(idx / SAMPLE_PAGE_SIZE) : 0;
    renderRail(ctx);
    if (deepMissed) notify(`未在当前任务中找到指定历史快照（${wantedHistory || wantedQuery || wantedStore}），已切换至可用样本`);
    await selectStore(ctx, targetStore, { wantedQuery: targetQuery, wantedUnit: targetUnit, wantedTab });
  } catch (err) {
    if (isCurrent() && dom.taskSel.value === source) {
      dom.railList.innerHTML = `<div class="mi-empty-rail">${escapeHTML(err.message)}</div>`;
      dom.listCol.replaceChildren(el("div", err.message, "mi-empty-col is-error"));
    }
  }
}

function applyQuestionsCatalog(ctx, source, data) {
  const { dom, st } = ctx;
  if (data.has_report_html || data.has_report) {
    dom.reportLink.href = ctx.entryById?.get(source)?.report_url || `/reports/${encodeURIComponent(source)}/daily_eval_report.html`;
    dom.reportLink.hidden = false;
  }
  st.allStores = (data.stores || []).slice().sort((a, b) => (a.report_indices?.[0] ?? 999999) - (b.report_indices?.[0] ?? 999999) || (a.sample ?? 0) - (b.sample ?? 0));
  st.allQuestionsIndex = data.items || [];
  st.storeQuestionsBlob = new Map();
  for (const item of st.allQuestionsIndex) {
    if (!item.store_id) continue;
    st.storeQuestionsBlob.set(item.store_id, `${st.storeQuestionsBlob.get(item.store_id) || ""} #${item.index} ${item.query_id} ${item.question} ${item.diagnosis_label}`);
  }
  st.allDatasets = data.datasets || [];
}

// Running tasks: merge newly built samples and answered questions without resetting the current selection.
export async function refreshLiveIndex(ctx, source) {
  const { dom, st, isCurrent } = ctx;
  const data = await questionIndex(source);
  if (!isCurrent() || dom.taskSel.value !== source) return;
  const hadQuestions = st.allQuestionsIndex.length > 0;
  applyQuestionsCatalog(ctx, source, data);
  if (!hadQuestions && st.allQuestionsIndex.length > 0 && !st.activeStoreId) st.railMode = "questions";
  renderRailDatasetOptions(ctx);
  renderRail(ctx);
  if (!st.activeStoreId && st.allStores.length) {
    const pick = st.allQuestionsIndex.find((x) => x.has_snapshot);
    await selectStore(ctx, pick?.store_id || st.allStores[0].id, { wantedQuery: pick?.query_id || "" });
  }
}
