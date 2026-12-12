// Memory Inspector page controller: orchestrates rail, tabs, unit detail, and events.
import { api, extractErrorMessage } from "../core/api.js";
import { readViewCache, writeViewCache } from "../core/cache.js";
import { btn, el, empty, notify } from "../core/dom.js";
import { getMain, state } from "../core/state.js";
import { readLogs, renderDiagnosticView, renderModeAndDiagnostics } from "./inspector-diag.js";
import { buildTaskEntries, extractKeywords, QUESTION_PAGE_SIZE, shortId } from "./inspector-helpers.js";
import { filteredSampleQuestions, renderQuestionsListItems, renderQuestionsMiddleShell } from "./inspector-questions.js";
import { initTaskPicker, renderContextStrip, renderRail, renderRailDatasetOptions } from "./inspector-rail.js";
import { loadRecords, renderRecordListItems, renderRecordsMiddleShell } from "./inspector-records.js";
import { renderMissingSnapshotDetail, renderQuestionDiagnosisInto, renderUnitRecordInto } from "./inspector-render.js";
import { inspectorShellHtml, loadTask, queryInspectorDom, refreshLiveIndex, selectStore } from "./inspector-shell.js";

const LIVE_POLL_MS = 15000;
const isActiveTask = (entry) => entry?.status === "running" || entry?.status === "queued";

export async function storagePage(gen, query) {
  const main = getMain();
  const isCurrent = () => gen === state.generation;
  const requested = new URLSearchParams(query).get("task");
  const cached = readViewCache("explorer-catalog");
  const entries = cached ? buildTaskEntries(cached.value) : [];
  const cachedCat = entries.length && (!requested || entries.some(t => t.id === requested)) ? cached : null;
  const catalog = cachedCat ? cachedCat.value : await api("/api/explorer");
  if (!isCurrent()) return;
  if (!cachedCat) writeViewCache("explorer-catalog", catalog);
  else {
    api("/api/explorer")
      .then((fresh) => writeViewCache("explorer-catalog", fresh))
      .catch(() => {});
  }

  const taskEntries = buildTaskEntries(catalog);
  const entryById = new Map(taskEntries.map((x) => [x.id, x]));
  const params = new URLSearchParams(String(query || "").split("#")[0]);
  const initialTask = params.get("task") || taskEntries[0]?.id;

  if (initialTask && !entryById.has(initialTask)) {
    main.innerHTML = `<div class="head"><div><h1>记忆检视</h1><small>指定任务没有可检视的记忆快照。</small></div><div class="actions">${btn("#/tasks", "返回任务管理")}</div></div>`;
    return;
  }
  if (!taskEntries.length) {
    main.innerHTML =
      `<div class="head"><div><h1>记忆检视</h1><small>查看被测 Agent Memory 写入记忆库的快照、关联错题与底层索引。</small></div></div>` +
      empty("尚无可检视的任务", "启动 Agent Memory 评测任务后，这里会显示离线记忆快照、关联题目与执行日志。");
    return;
  }

  main.innerHTML = inspectorShellHtml(initialTask, taskEntries.length);
  const dom = queryInspectorDom(main);
  const st = {
    allStores: [], allQuestionsIndex: [], storeQuestionsBlob: new Map(), allDatasets: [],
    railMode: "questions", railPage: 0, activeStoreId: "", activeScope: null, backendConfig: null,
    activeTab: "questions", sampleQuestions: null, qFilter: "all", qSearch: "", qPage: 0,
    activeQueryId: "", rightUnitContext: null, recordQuery: "", recordTier: "", recordOffset: 0,
    recordScopeMode: "all", recordData: null, selectedRecordId: "", verifyCtx: null,
    logTimer: null, logCtrl: null, logPageData: null, followLogs: true,
    sampleCtrl: null, listCtrl: null, unitCtrl: null, diagCtrl: null, diagDetCtrl: null,
  };

  const stopLogs = () => { st.logCtrl?.abort(); clearTimeout(st.logTimer); st.logTimer = null; };
  const resetTaskState = () => {
    stopLogs();
    st.sampleCtrl?.abort(); st.listCtrl?.abort(); st.unitCtrl?.abort(); st.diagCtrl?.abort(); st.diagDetCtrl?.abort();
  };

  function syncUrl() {
    if (!isCurrent()) return;
    const args = new URLSearchParams({ task: dom.taskSel.value });
    if (dom.taskSel.value !== "mcp") {
      if (st.activeStoreId) args.set("store", st.activeStoreId);
      const store = st.allStores.find((s) => s.id === st.activeStoreId);
      if (store?.name) args.set("history", store.name);
      if (st.activeQueryId) args.set("query", st.activeQueryId);
      if (st.activeTab === "records" && st.selectedRecordId) args.set("unit", st.selectedRecordId);
      if (st.activeTab === "logs") args.set("tab", "logs");
    }
    history.replaceState(null, "", "#/storage?" + args);
  }

  async function callExplorer(op, payload, signal) {
    const taskId = dom.taskSel.value;
    const entry = entryById.get(taskId);
    const isRunning = entry?.status === "running" || entry?.status === "queued";
    const cacheable = taskId !== "mcp" && !isRunning && ["backends", "questions", "list", "get"].includes(op);
    const cacheKey = cacheable ? `explorer-op:${taskId}:${st.activeStoreId}:${op}:${JSON.stringify(payload || {})}` : "";
    if (cacheable) {
      const cached = readViewCache(cacheKey);
      if (cached) return cached.value;
    }
    const res = await fetch(`/api/explorer/${encodeURIComponent(taskId)}/${encodeURIComponent(st.activeStoreId)}/${op}`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest" },
      signal,
      body: JSON.stringify(payload || {}),
    });
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = null; }
    if (!res.ok) throw new Error(extractErrorMessage(data, `请求失败 (${res.status})`));
    if (data === null) throw new Error("服务返回了非 JSON 内容");
    if (cacheable) writeViewCache(cacheKey, data);
    return data;
  }

  const ctx = { dom, st, entryById, isCurrent, stopLogs, resetTaskState, syncUrl, callExplorer };

  function updateTabButtons() {
    main.querySelectorAll("[data-mi-tab]").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.miTab === st.activeTab)));
    renderModeAndDiagnostics(ctx);
    const isSplit = st.activeTab === "questions" || st.activeTab === "records";
    dom.splitEl.hidden = !isSplit;
    dom.logsPane.hidden = st.activeTab !== "logs";
    dom.diagPane.hidden = !["search", "redis", "elasticsearch", "milvus"].includes(st.activeTab);
  }

  async function loadAndRenderUnitDetail(unitId, { fromQuestion = null } = {}) {
    if (!st.activeScope || !unitId) return;
    st.unitCtrl?.abort();
    st.unitCtrl = new AbortController();
    const signal = st.unitCtrl.signal;
    dom.inspectorCol.replaceChildren(el("div", `正在加载记忆 ${shortId(unitId)}…`, "mi-empty-col"));
    try {
      const record = await callExplorer("get", { scope: st.activeScope, unit_id: unitId }, signal);
      if (signal.aborted || !isCurrent()) return;
      renderUnitRecordInto(dom.inspectorCol, record, {
        fromQuestion,
        onBackToQuestion: () => {
          st.rightUnitContext = null;
          if (fromQuestion?.fromQuestionId) st.activeQueryId = fromQuestion.fromQuestionId;
          if (st.activeTab === "records") { st.selectedRecordId = ""; renderRecordListItems(ctx); }
          renderQuestionsRight();
        },
        onSwitchRecalled: (nextCtx) => {
          if (st.activeTab === "records") {
            st.selectedRecordId = nextCtx.unitId;
            syncUrl();
            renderRecordListItems(ctx);
            loadAndRenderUnitDetail(nextCtx.unitId, { fromQuestion: nextCtx });
          } else {
            st.rightUnitContext = nextCtx;
            renderQuestionsRight();
          }
        },
      });
    } catch (err) {
      if (!signal.aborted && isCurrent()) dom.inspectorCol.replaceChildren(el("div", `读取记忆详情失败：${err.message}`, "mi-empty-col is-error"));
    }
  }

  function jumpToVerifyInSnapshot(qObj, customKeywords) {
    const keywords = customKeywords?.length
      ? customKeywords
      : extractKeywords([...(qObj.reference_answers || []), ...((qObj.evidence_check?.gold_items || []).map((g) => g.text)), qObj.question]);
    st.verifyCtx = { queryId: qObj.query_id || "", refText: (qObj.reference_answers || []).filter(Boolean).join(" / "), keywords };
    st.recordQuery = keywords[0] || "";
    st.recordTier = "";
    st.recordOffset = 0;
    st.recordScopeMode = "all";
    switchTab("records", { resetOffset: true, autoSelectFirst: true });
  }

  function renderQuestionsRight() {
    if (st.rightUnitContext) {
      loadAndRenderUnitDetail(st.rightUnitContext.unitId, { fromQuestion: st.rightUnitContext });
      return;
    }
    const items = st.sampleQuestions?.items || [];
    const qObj = items.find((item) => item.query_id === st.activeQueryId) || items[0] || null;
    renderQuestionDiagnosisInto(dom.inspectorCol, qObj, {
      onJumpVerify: jumpToVerifyInSnapshot,
      onOpenRecalledUnit: (unitCtx) => { st.rightUnitContext = unitCtx; renderQuestionsRight(); },
    });
  }

  function switchTab(nextTab, optsTab = {}) {
    stopLogs();
    st.listCtrl?.abort(); st.unitCtrl?.abort(); st.diagCtrl?.abort(); st.diagDetCtrl?.abort();
    st.activeTab = nextTab;
    updateTabButtons();
    syncUrl();
    if ((st.activeTab === "questions" || st.activeTab === "records") && !st.activeStoreId) {
      dom.listCol.replaceChildren(el("div", "当前题目所属对话样本建库失败，无持久化记忆快照。", "mi-empty-col"));
      if (!st.activeQueryId) dom.inspectorCol.replaceChildren(el("div", "请选择其他有记忆快照的题目或对话样本。", "mi-empty-col"));
      return;
    }
    if (st.activeTab === "questions") {
      if (!optsTab.keepRightUnit) st.rightUnitContext = null;
      renderQuestionsMiddleShell(ctx);
      renderQuestionsListItems(ctx);
      renderQuestionsRight();
    } else if (st.activeTab === "records") {
      renderRecordsMiddleShell(ctx);
      if (optsTab.keepQuestionOnRight && st.sampleQuestions?.items?.length) {
        st.rightUnitContext = null;
        renderQuestionsRight();
        loadRecords(ctx, optsTab.resetOffset ? 0 : st.recordOffset, { autoSelectFirst: false, preserveRight: true });
      } else {
        loadRecords(ctx, optsTab.resetOffset ? 0 : st.recordOffset, { autoSelectFirst: Boolean(optsTab.autoSelectFirst) });
      }
    } else if (st.activeTab === "logs") {
      readLogs(ctx, st.logPageData ? "after" : undefined);
    } else if (["search", "redis", "elasticsearch", "milvus"].includes(st.activeTab)) {
      renderDiagnosticView(ctx, st.activeTab);
    }
  }

  function focusQuestionInCurrentStore(qid) {
    st.activeQueryId = qid;
    st.rightUnitContext = null;
    st.selectedRecordId = "";
    const focusedObj = (st.sampleQuestions?.items || []).find((x) => x.query_id === qid) || null;
    const fellBack = st.recordScopeMode === "recalled" && !(focusedObj?.retrieved_contexts?.length);
    if (fellBack) st.recordScopeMode = "all";
    const visible = filteredSampleQuestions(st);
    const qIdx = visible.findIndex((x) => x.query_id === qid);
    if (qIdx >= 0) {
      st.qPage = Math.floor(qIdx / QUESTION_PAGE_SIZE);
    } else if (st.qFilter !== "all" || st.qSearch) {
      st.qFilter = "all";
      st.qSearch = "";
      const rawIdx = (st.sampleQuestions?.items || []).findIndex((x) => x.query_id === qid);
      st.qPage = rawIdx >= 0 ? Math.floor(rawIdx / QUESTION_PAGE_SIZE) : 0;
      if (st.activeTab === "questions") renderQuestionsMiddleShell(ctx);
    }
    if (st.activeTab === "questions") { renderQuestionsListItems(ctx); renderQuestionsRight(); }
    else if (st.activeTab === "records") {
      renderRecordsMiddleShell(ctx);
      if (fellBack && (!st.recordData || st.recordQuery)) loadRecords(ctx, 0, { preserveRight: true });
      else renderRecordListItems(ctx);
      renderQuestionsRight();
    } else switchTab("records", { keepQuestionOnRight: true });
    renderContextStrip(ctx);
    renderRail(ctx);
    syncUrl();
  }

  Object.assign(ctx, {
    updateTabButtons, switchTab,
    renderQuestionsListItems: () => renderQuestionsListItems(ctx),
    renderQuestionsRight,
    renderRecordListItems: () => renderRecordListItems(ctx),
    loadRecords: (offset, opts) => loadRecords(ctx, offset, opts),
    loadAndRenderUnitDetail,
    renderContextStrip: (missingQ) => renderContextStrip(ctx, missingQ),
    renderRail: () => renderRail(ctx),
    focusQuestionInCurrentStore,
  });

  const { setTaskPopoverOpen, renderTaskTrigger } = initTaskPicker({ dom, taskEntries, entryById, onSelectTask: () => loadTask(ctx, null, null, "", "", "") });

  // Running tasks: refresh catalog progress and the live question/sample index on a visible-only timer.
  let liveTimer = null;
  async function pollLive() {
    liveTimer = null;
    if (!isCurrent()) return;
    const taskId = dom.taskSel.value;
    const entry = entryById.get(taskId);
    if (!document.hidden && isActiveTask(entry)) {
      try {
        const fresh = await api("/api/explorer");
        if (!isCurrent()) return;
        writeViewCache("explorer-catalog", fresh);
        for (const next of buildTaskEntries(fresh)) {
          const cur = entryById.get(next.id);
          if (cur) Object.assign(cur, next);
        }
        renderTaskTrigger();
        if (dom.taskSel.value === taskId) {
          if (isActiveTask(entryById.get(taskId))) await refreshLiveIndex(ctx, taskId);
          else await loadTask(ctx, st.activeStoreId, null, st.activeQueryId, "", st.activeTab === "logs" ? "logs" : "");
        }
      } catch { /* transient: retry on next tick */ }
    }
    if (isCurrent()) liveTimer = setTimeout(pollLive, LIVE_POLL_MS);
  }
  liveTimer = setTimeout(pollLive, cachedCat ? 1500 : LIVE_POLL_MS);
  const onDocumentClick = (ev) => {
    const menu = dom.diagSlot.querySelector("#mi-diag-menu");
    if (menu && menu.open && !menu.contains(ev.target)) menu.open = false;
    if (!dom.taskPopover.hidden && !dom.taskPicker.contains(ev.target)) setTaskPopoverOpen(false);
  };
  document.addEventListener("click", onDocumentClick);

  dom.railSearch.oninput = () => { st.railPage = 0; renderRail(ctx); };
  dom.railDataset.onchange = () => { st.railPage = 0; renderRail(ctx); };
  dom.railFailedOnly.onchange = () => { st.railPage = 0; renderRail(ctx); };
  dom.railModeEl.onclick = (ev) => {
    const b = ev.target.closest("[data-rail-mode]");
    if (!b || b.disabled) return;
    st.railMode = b.dataset.railMode;
    st.railPage = 0;
    dom.railList.scrollTop = 0;
    renderRailDatasetOptions(ctx);
    renderRail(ctx);
  };
  dom.railList.onclick = (ev) => {
    const item = ev.target.closest("[data-store-id]");
    if (!item) return;
    const sid = item.dataset.storeId;
    const qid = item.dataset.queryId || "";
    if (!sid && qid) {
      resetTaskState();
      const missingQ = st.allQuestionsIndex.find((x) => x.query_id === qid) || { index: item.dataset.qIndex || "?", query_id: qid, history_id: "" };
      Object.assign(st, { activeStoreId: "", activeScope: null, backendConfig: null, sampleQuestions: null, recordData: null, verifyCtx: null, selectedRecordId: "", rightUnitContext: null, activeQueryId: qid, activeTab: "records" });
      dom.badgeQ.hidden = true; dom.badgeR.hidden = true;
      renderModeAndDiagnostics(ctx); updateTabButtons(); renderRail(ctx); renderContextStrip(ctx, missingQ);
      dom.listCol.replaceChildren(el("div", "该题目所属对话样本建库失败，无持久化记忆快照。", "mi-empty-col"));
      renderMissingSnapshotDetail(dom.inspectorCol, missingQ);
      syncUrl();
      notify(`报告 #${missingQ.index || "?"} 所属样本建库失败，无记忆快照`);
      return;
    }
    if (sid && sid !== st.activeStoreId) selectStore(ctx, sid, { wantedQuery: qid });
    else if (qid) focusQuestionInCurrentStore(qid);
  };
  dom.railPager.onclick = (ev) => {
    const b = ev.target.closest("[data-rail-page]");
    if (!b || b.disabled) return;
    st.railPage = Number(b.dataset.railPage) || 0;
    dom.railList.scrollTop = 0;
    renderRail(ctx);
  };
  main.querySelectorAll("[data-mi-tab]").forEach((b) => {
    b.onclick = () => { if (b.dataset.miTab !== st.activeTab) switchTab(b.dataset.miTab, { autoSelectFirst: b.dataset.miTab === "records" }); };
  });
  dom.logEarlier.onclick = () => readLogs(ctx, "before");
  dom.logFollowBtn.onclick = () => {
    st.followLogs = !st.followLogs;
    dom.logFollowBtn.setAttribute("aria-pressed", String(st.followLogs));
    if (st.followLogs) readLogs(ctx, "after");
    else clearTimeout(st.logTimer);
  };

  state.activeInspectorCleanup = () => {
    clearTimeout(liveTimer);
    liveTimer = null;
    resetTaskState();
    dom.mcpHost.replaceChildren();
    document.removeEventListener("click", onDocumentClick);
  };

  const initialTab = params.get("tab") || (location.hash.endsWith("#logs") ? "logs" : "");
  void loadTask(ctx, params.get("store"), params.get("history"), params.get("query"), params.get("unit"), initialTab);
}
