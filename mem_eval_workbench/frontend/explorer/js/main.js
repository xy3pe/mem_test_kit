// Explorer entrypoint: view switching, backend discovery, scope activation, and DOM event wiring.
import {
  BACKEND_LABELS,
  BACKEND_NAMES,
  byId,
  call,
  DEEP_QUERY_ID,
  DEEP_UNIT_ID,
  IS_MCP,
  PAGE_SIZE,
  SCOPE_FIELDS,
  st,
  status,
  STORE_ID,
  TASK_ID,
} from "./api.js";
import {
  loadBackendPage,
  loadRecord,
  loadRecords,
  readLogs,
  resetBackend,
  runSearch,
  stopLogReads,
} from "./inspect.js";
import { renderQuestions } from "./questions.js";
import {
  extractVerificationKeywords,
  renderDetailOrigin,
  renderVerifyBanner,
  resetDetail,
  updateDetailHeadingForView,
} from "./render.js";

function updateModeBar(mode, pillText, descText) {
  const bar = byId("mode-bar");
  const pill = byId("mode-pill");
  const desc = byId("mode-desc");
  if (!bar || !pill || !desc) return;
  pill.textContent = pillText;
  pill.className = "mode-pill " + (mode === "live" ? "is-live" : "is-snapshot");
  desc.textContent = descText;
  bar.hidden = false;
}

function jumpToOfflineSnapshotSearch(q) {
  const keywords = extractVerificationKeywords(q);
  st.verifyContext = {
    queryId: q.query_id || "",
    question: q.question || "",
    refText: (q.reference_answers || []).filter(Boolean).join(" / "),
    keywords,
  };
  st.recordQuery = keywords[0] || "";
  const recordQueryInput = byId("record-query");
  const recordQueryClear = byId("record-query-clear");
  if (recordQueryInput) recordQueryInput.value = st.recordQuery;
  if (recordQueryClear) recordQueryClear.hidden = !st.recordQuery;
  const tierEl = byId("tier");
  if (tierEl) tierEl.value = "";
  st.offset = 0;
  st.autoSelectNextRecord = true;
  resetDetail(loadRecord);
  renderVerifyBanner(loadRecords);
  st.userSwitchedView = true;
  if (st.view === "records") loadRecords(0);
  else changeView("records");
}

function renderQuestionsView() {
  renderQuestions({ onLoadRecord: loadRecord, onJumpVerify: jumpToOfflineSnapshotSearch });
}

function changeView(nextView) {
  if (st.view === nextView) return;
  st.resultsRequest?.abort();
  stopLogReads();
  if (Object.hasOwn(BACKEND_NAMES, st.view) || Object.hasOwn(BACKEND_NAMES, nextView)) resetDetail(loadRecord);
  status();
  st.view = nextView;
  const memoryView = st.view === "questions" || st.view === "records" || st.view === "search";
  byId("scope-form").hidden = !IS_MCP || !memoryView;
  byId("workspace").hidden = !memoryView;
  byId("questions").hidden = st.view !== "questions";
  byId("records").hidden = st.view !== "records";
  byId("search").hidden = st.view !== "search";
  byId("logs").hidden = st.view !== "logs";
  byId("backend").hidden = !Object.hasOwn(BACKEND_NAMES, st.view);
  for (const tab of ["questions", "records", "search", "logs", ...Object.keys(BACKEND_NAMES)]) {
    const el = byId("tab-" + tab);
    if (el) el.setAttribute("aria-pressed", String(st.view === tab));
  }
  if (st.view === "questions") {
    updateDetailHeadingForView();
    renderQuestionsView();
  }
  if (st.view === "records") {
    updateDetailHeadingForView();
    renderDetailOrigin("", loadRecord);
    loadRecords(st.offset);
  }
  if (st.view === "search") {
    updateDetailHeadingForView();
    renderDetailOrigin("", loadRecord);
  }
  if (st.view === "logs") readLogs(st.logPage ? "after" : undefined);
  if (Object.hasOwn(BACKEND_NAMES, st.view)) {
    const [title, label, placeholder, action] = BACKEND_LABELS[st.view];
    const backendFilter = byId("backend-filter");
    byId("backend-title").textContent = title;
    backendFilter.hidden = false;
    byId("backend-query-label").textContent = label;
    backendFilter.elements.query.placeholder = placeholder;
    byId("backend-search").textContent = action;
    byId("backend-score-heading").hidden = st.view !== "elasticsearch";
    backendFilter.reset();
    byId("layer-choice").hidden = IS_MCP || st.view === "redis";
    byId("backend-scope-select").value = st.backendScope;
    resetBackend();
  }
}

function offlineReason(name) {
  if (st.backendConfig?.ephemeral_recycled) {
    return "临时容器已回收，当前仅可浏览离线记忆快照、关联题目与执行日志";
  }
  return "当前任务 " + (BACKEND_NAMES[name] || "Elasticsearch") + " 端口未在线，暂不可使用实时诊断视图";
}

async function loadQuestions() {
  const qTab = byId("tab-questions");
  const qCountEl = byId("tab-questions-count");
  if (!qTab) return;
  qTab.hidden = false;
  try {
    const data = await call("questions", { scope: st.scope });
    st.questionsData = data;
    if (qCountEl) {
      qCountEl.textContent = data.failed_count > 0 ? data.failed_count + " 错 / " + data.count : String(data.count);
      qCountEl.hidden = false;
    }
    const recCountEl = byId("tab-records-count");
    if (recCountEl && typeof data.snapshot_unit_count === "number") {
      recCountEl.textContent = String(data.snapshot_unit_count);
      recCountEl.hidden = false;
    }
    if (!st.openQuestionId && data.items?.length) {
      st.openQuestionId = (data.items.find((q) => q.failed) || data.items[0]).query_id;
    }
    if (st.view === "questions") renderQuestionsView();
  } catch {
    st.questionsData = { count: 0, failed_count: 0, passed_count: 0, has_report: false, items: [] };
    if (qCountEl) { qCountEl.textContent = "0"; qCountEl.hidden = false; }
  }
}

async function discoverBackends() {
  try {
    st.backendConfig = await call("backends", {});
    if (st.backendConfig.scope) {
      if (!IS_MCP) st.scope = st.backendConfig.scope;
      const { org, user } = st.backendConfig.scope;
      st.backendScope = org + "/" + user;
      const scopes = st.backendConfig.scopes ?? [st.backendScope];
      const select = byId("backend-scope-select");
      select.replaceChildren(...scopes.map((sc) => new Option(sc, sc)));
      select.value = st.backendScope;
      byId("backend-scope-choice").hidden = scopes.length < 2;
    }

    for (const name of Object.keys(BACKEND_NAMES)) {
      const tab = byId("tab-" + name);
      if (!tab) continue;
      if (IS_MCP) {
        tab.hidden = !st.backendConfig[name];
        tab.disabled = false;
        tab.title = "";
      } else {
        tab.hidden = false;
        const available = Boolean(st.backendConfig[name]);
        tab.disabled = !available;
        tab.title = available ? "实时查看 " + BACKEND_NAMES[name] + " 存储内容" : offlineReason(name);
      }
    }

    const searchTab = byId("tab-search");
    const searchDisabled = !IS_MCP && !st.backendConfig.elasticsearch;
    if (searchTab) {
      searchTab.disabled = searchDisabled;
      searchTab.title = searchDisabled ? offlineReason("elasticsearch") : IS_MCP ? "" : "对在线 Elasticsearch L2 全文索引进行诊断试查";
    }

    if (IS_MCP) {
      updateModeBar("live", "MCP 实时模式", "已连接本机 MCP 运行时，可实时浏览记忆记录、检索轨迹与底层后端。");
    } else if (st.backendConfig.mode === "live") {
      const offline = st.backendConfig.backends_offline || [];
      const extra = offline.length ? "（离线：" + offline.join(" / ") + "）" : "";
      updateModeBar("live", "实时模式", "外部后端在线，可检视离线记忆快照、关联题目、执行日志及在线 Redis / ES / Milvus" + extra + "。");
    } else if (st.backendConfig.ephemeral_recycled) {
      updateModeBar("snapshot", "快照模式", "临时容器已回收，可完整检索离线记忆快照、关联题目与执行日志（底层实时探针已置灰）。");
    } else {
      updateModeBar("snapshot", "快照模式", "当前任务后端端口未在线，可完整检索离线记忆快照、关联题目与执行日志（底层实时探针已置灰）。");
    }

    const noticeEl = byId("explorer-notice");
    if (noticeEl) noticeEl.hidden = true;
    if (searchDisabled && st.view === "search") changeView("records");
    if (!IS_MCP) await loadQuestions();

    const initialHash = window.location.hash.slice(1);
    if (st.userSwitchedView || initialHash === "logs") {
      // Respect #logs anchor and manual switches made while probing.
    } else if (Object.hasOwn(BACKEND_NAMES, initialHash) && st.backendConfig[initialHash]) {
      changeView(initialHash);
    } else if (!IS_MCP) {
      if (DEEP_UNIT_ID) {
        if (st.view !== "records") changeView("records");
        else await loadRecords(0);
        if (!st.deepHandled) {
          st.deepHandled = true;
          await loadRecord(DEEP_UNIT_ID, null);
        }
      } else if (DEEP_QUERY_ID || (st.questionsData && st.questionsData.count > 0 && initialHash !== "records")) {
        changeView("questions");
      } else {
        await loadRecords(0);
      }
    }
  } catch (error) {
    if (!IS_MCP) status(error.message, true);
  }
}

function activateScope(event) {
  event?.preventDefault();
  const scopeForm = byId("scope-form");
  st.scope = Object.fromEntries(SCOPE_FIELDS.map((name) => [name, scopeForm.elements[name].value.trim()]));
  st.apiKey = byId("api-key").value.trim();
  if (event) discoverBackends();
  byId("scope-label").textContent =
    Object.entries(st.scope).filter(([, value]) => value).map(([k, v]) => k + "=" + v).join(" · ") || "空范围";
  st.resultsRequest?.abort();
  st.offset = 0;
  resetDetail(loadRecord);
  byId("search-output").hidden = true;
  byId("search-json").open = false;
  status();
  if (st.view === "records") loadRecords(0);
}

function bootstrap() {
  const scopeForm = byId("scope-form");
  const recordSearchForm = byId("record-search-form");
  const recordQueryInput = byId("record-query");
  const recordQueryClear = byId("record-query-clear");
  const backendFilter = byId("backend-filter");

  scopeForm.addEventListener("submit", activateScope);
  byId("search-form").addEventListener("submit", runSearch);
  recordSearchForm.addEventListener("submit", (event) => {
    event.preventDefault();
    st.recordQuery = recordQueryInput.value.trim();
    recordQueryClear.hidden = !st.recordQuery;
    st.autoSelectNextRecord = Boolean(st.recordQuery);
    loadRecords(0);
  });
  recordQueryClear.addEventListener("click", () => {
    st.recordQuery = "";
    recordQueryInput.value = "";
    recordQueryClear.hidden = true;
    st.autoSelectNextRecord = false;
    loadRecords(0);
  });
  byId("verify-back")?.addEventListener("click", () => {
    if (st.verifyContext?.queryId) st.openQuestionId = st.verifyContext.queryId;
    st.userSwitchedView = true;
    changeView("questions");
  });
  byId("verify-close")?.addEventListener("click", () => {
    st.verifyContext = null;
    renderVerifyBanner(loadRecords);
  });
  byId("questions-filter-pills").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-qfilter]");
    if (!btn) return;
    st.questionsFilter = btn.dataset.qfilter;
    byId("questions-filter-pills").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
    renderQuestionsView();
  });
  byId("questions-search").addEventListener("input", (ev) => {
    st.questionsSearch = ev.currentTarget.value;
    renderQuestionsView();
  });

  for (const name of ["questions", "records", "search", "logs", ...Object.keys(BACKEND_NAMES)]) {
    byId("tab-" + name)?.addEventListener("click", () => { st.userSwitchedView = true; changeView(name); });
  }
  backendFilter.addEventListener("submit", (event) => { event.preventDefault(); resetBackend(); });
  byId("backend-scope-select").addEventListener("change", (event) => { st.backendScope = event.currentTarget.value; resetBackend(); });
  byId("backend-layer").addEventListener("change", resetBackend);
  byId("backend-refresh").addEventListener("click", resetBackend);
  byId("backend-previous").addEventListener("click", () => loadBackendPage(st.backendPage - 1));
  byId("backend-next").addEventListener("click", () => loadBackendPage(st.backendPage + 1));
  byId("log-earlier").addEventListener("click", () => readLogs("before"));
  byId("log-follow").addEventListener("click", (event) => {
    st.followLogs = !st.followLogs;
    event.currentTarget.setAttribute("aria-pressed", String(st.followLogs));
    if (st.followLogs) readLogs("after");
    else clearTimeout(st.logTimer);
  });
  byId("tier").addEventListener("change", () => loadRecords(0));
  byId("previous").addEventListener("click", () => loadRecords(Math.max(0, st.offset - PAGE_SIZE)));
  byId("next").addEventListener("click", () => loadRecords(st.offset + PAGE_SIZE));

  if (IS_MCP) {
    scopeForm.hidden = false;
    byId("tab-records-label").textContent = "记忆记录";
    byId("records-title").textContent = "记忆记录";
    byId("tab-search").textContent = "检索轨迹";
    byId("search-title").textContent = "检索轨迹";
    byId("search-help").textContent = "调用活动 MemoryAPI，查看各检索阶段的候选数与耗时。";
    byId("tab-group-offline-label").textContent = "记忆与日志";
    byId("tab-group-live-label").textContent = "检索与存储";
    activateScope();
  } else {
    byId("pipeline-option").hidden = true;
    recordSearchForm.hidden = false;
    byId("records-title").textContent = "记忆快照（离线可搜）";
    byId("logs-title").textContent = "任务执行日志";
  }

  if (!IS_MCP && STORE_ID === "logs-only") {
    document.querySelectorAll(".tabs button:not(#tab-logs)").forEach((tab) => { tab.hidden = true; });
    byId("tab-group-live").hidden = true;
    byId("tabs-sep").hidden = true;
    updateModeBar("snapshot", "仅日志", "该任务尚未落盘记忆快照，当前仅展示执行日志。");
    changeView("logs");
  } else if (IS_MCP || (STORE_ID && TASK_ID)) {
    if (window.location.hash === "#logs") changeView("logs");
    discoverBackends();
  } else {
    location.replace("/#/storage");
  }
}

bootstrap();
