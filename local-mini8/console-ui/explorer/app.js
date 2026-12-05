// Memory Inspector & Storage Diagnostics (compatible with offline snapshots, live backends, and MCP runtime).
const source = new URLSearchParams(location.search);
const isMcp = source.get("task") === "mcp";
const store = source.get("store");
const deepQueryId = source.get("query") || "";
const deepUnitId = source.get("unit") || "";
const apiBase = "/api/explorer/" + (isMcp ? "mcp" : encodeURIComponent(source.get("task")) + "/" + encodeURIComponent(store)) + "/";
const byId = (id) => document.getElementById(id);
const pageSize = 20;
const scopeFields = ["org", "space", "user", "agent", "session"];
const scopeForm = byId("scope-form");
const searchForm = byId("search-form");
const recordSearchForm = byId("record-search-form");
const recordQueryInput = byId("record-query");
const recordQueryClear = byId("record-query-clear");
const backendFilter = byId("backend-filter");
const backendNames = { redis: "Redis", elasticsearch: "Elasticsearch", milvus: "Milvus" };
const backendLabels = {
  redis: ["Redis 记忆键", "记录 ID 或文本", "搜索 Redis 记录", "查询记录"],
  elasticsearch: ["Elasticsearch 文档", "关键词", "输入要查询的索引文本", "查询文档"],
  milvus: ["Milvus 向量", "逻辑记录 ID", "输入完整 ID", "筛选向量"],
};
const tierLabels = [
  ["", "全部层级"],
  ["working", "工作记忆"],
  ["core", "核心记忆"],
  ["episodic", "情景记忆"],
  ["semantic", "语义记忆"],
  ["procedural", "程序记忆"],
  ["archival", "归档记忆"],
];
const tierShortMap = {
  working: "工作",
  core: "核心",
  episodic: "情景",
  semantic: "语义",
  procedural: "程序",
  archival: "归档",
};
const lifecycleShortMap = {
  active: "活跃",
  archived: "归档",
  superseded: "已替代",
  deleted: "已删除",
  expired: "已过期",
};
const verifyStopwords = new Set([
  "the", "and", "for", "with", "that", "this", "these", "those", "from", "into", "about",
  "have", "has", "had", "was", "were", "are", "been", "being", "will", "would", "could",
  "should", "can", "may", "might", "did", "does", "not", "yes", "no", "you", "your", "yours",
  "our", "their", "his", "her", "its", "who", "what", "when", "where", "which", "why", "how",
  "user", "assistant", "based", "conversation", "mentioned", "worked", "using", "used",
  "during", "after", "before", "between", "under", "over", "also", "just", "very", "more",
  "most", "some", "any", "all", "both", "each", "other", "than", "then", "there", "here",
]);

let scope = {};
let apiKey = "";
let offset = 0;
let recordQuery = "";
let view = "records";
let resultsRequest;
let detailRequest;
let logRequest;
let logTimer;
let logPage;
let followLogs = true;
let backendConfig;
let backendScope = "";
let backendQuery = "";
let backendPage = 0;
let questionsData = null;
let questionsFilter = "all";
let questionsSearch = "";
let openQuestionId = deepQueryId || "";
let deepHandled = false;
let userSwitchedView = false;
let verifyContext = null;
let autoSelectNextRecord = false;
let activeQuestionContexts = null;
let detailOriginMeta = null;

function node(tag, text = "", className = "") {
  const element = document.createElement(tag);
  element.textContent = text;
  if (className) element.className = className;
  return element;
}

function status(message = "", error = false) {
  const target = byId("status");
  target.textContent = message;
  target.classList.toggle("error", error);
}

async function parseJsonSafe(response) {
  const raw = await response.text();
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

async function call(operation, payload, signal) {
  const headers = { "Content-Type": "application/json" };
  if (apiKey) headers.Authorization = "Bearer " + apiKey;
  const response = await fetch(apiBase + operation, {
    method: "POST",
    headers,
    signal,
    body: JSON.stringify(!isMcp && ["elasticsearch", "milvus"].includes(operation)
      ? { ...payload, layer: Number(byId("backend-layer").value) } : payload),
  });
  const data = await parseJsonSafe(response);
  if (!response.ok) {
    const hint = response.status === 401 ? " 请在更多范围选项中设置 API Key。" : "";
    throw new Error((data?.error || data?.message || "请求失败 (" + response.status + ").") + hint);
  }
  if (data === null) throw new Error("服务返回了非 JSON 内容，请稍后刷新重试。");
  return data;
}

function startResults(message) {
  resultsRequest?.abort();
  resultsRequest = new AbortController();
  status(message);
  return resultsRequest.signal;
}

function updateDetailHeadingForView() {
  const titleEl = byId("detail-title");
  if (!titleEl) return;
  if (view === "questions") titleEl.textContent = "召回记忆详情";
  else if (view === "records") titleEl.textContent = "落库记忆详情";
  else if (view === "search") titleEl.textContent = isMcp ? "检索命中详情" : "试查命中详情";
  else titleEl.textContent = "记忆详情";
}

function renderDetailOrigin(selectedUnitId = "") {
  const originEl = byId("detail-origin");
  if (!originEl) return;
  originEl.replaceChildren();
  if (view === "questions" && activeQuestionContexts) {
    const { queryId, entries } = activeQuestionContexts;
    originEl.hidden = false;
    const desc = node("div", "", "detail-origin-line");
    const cur =
      (detailOriginMeta?.kind === "question" && detailOriginMeta.queryId === queryId
        ? entries.find((e) => e.ctx === detailOriginMeta.ctx)
        : null) ||
      entries.find((e) => e.ctx.unit_id === selectedUnitId) ||
      null;
    desc.append(node("span", "关联说明：", "detail-origin-k"));
    if (cur) {
      desc.append(
        node("span", "当前展示左侧题目 "),
        node("code", queryId),
        node("span", " 召回的第 "),
        node("strong", "#" + (cur.ctx.rank ?? "—")),
        node("span", " 条落库记忆"),
      );
      if (cur.ctx.is_gold) desc.append(node("span", "标准证据命中", "badge pass"));
      if (typeof cur.ctx.score === "number") {
        desc.append(node("span", "相关度 " + cur.ctx.score.toFixed(3), "muted"));
      }
    } else if (entries.length) {
      desc.append(
        node("span", "选择下方或左侧题目 "),
        node("code", queryId),
        node("span", " 的召回记忆，即可查看其落库全文"),
      );
    } else {
      desc.append(node("span", "左侧题目 "), node("code", queryId), node("span", " 未召回任何记忆。"));
    }
    originEl.append(desc);

    if (entries.length) {
      const strip = node("div", "", "detail-rank-strip");
      strip.append(node("span", "快捷切换召回项：", "detail-origin-k"));
      const maxPills = 12;
      const shown = entries.slice(0, maxPills);
      for (const entry of shown) {
        const { ctx, li } = entry;
        const canOpen = Boolean(ctx.unit_id && ctx.exists_in_snapshot);
        const label = "#" + (ctx.rank ?? "—") + (ctx.is_gold ? " ★" : "");
        const btn = node("button", label, "detail-rank-pill" + (ctx.is_gold ? " is-gold" : ""));
        btn.type = "button";
        btn.disabled = !canOpen;
        btn.setAttribute("aria-pressed", String(Boolean(selectedUnitId && cur && cur.ctx === ctx)));
        btn.title = canOpen
          ? "查看召回 #" + (ctx.rank ?? "—") + (ctx.is_gold ? "（标准证据命中）" : "") + " · " + ctx.unit_id
          : "该条召回不在当前持久化快照中";
        if (canOpen) {
          btn.addEventListener("click", () => {
            detailOriginMeta = { kind: "question", queryId, ctx };
            loadRecord(ctx.unit_id, li);
          });
        }
        strip.append(btn);
      }
      if (entries.length > maxPills) {
        strip.append(node("span", "等共 " + entries.length + " 条（可在左侧展开全部）", "muted"));
      }
      originEl.append(strip);
    }
    return;
  }
  if (view === "records" && selectedUnitId) {
    originEl.hidden = false;
    const desc = node("div", "", "detail-origin-line");
    desc.append(
      node("span", "关联说明：", "detail-origin-k"),
      node("span", recordQuery ? "来自当前对话样本记忆快照中命中「" + recordQuery + "」的记录" : "来自当前对话样本写入记忆库的离线快照"),
    );
    originEl.append(desc);
    return;
  }
  originEl.hidden = true;
}

function resetDetail() {
  detailRequest?.abort();
  byId("detail-body").hidden = true;
  byId("detail-body").replaceChildren();
  updateDetailHeadingForView();
  byId("detail-subtitle").textContent =
    view === "questions"
      ? "选择左侧题目下方的召回记忆（或上方快捷序号），查看其完整落库内容。"
      : "点击左侧任意记忆记录查看其完整落库内容。";
  renderDetailOrigin("");
  document.querySelectorAll("tr.selected, li.selected, .q-retrieved-item.selected").forEach((row) => row.classList.remove("selected"));
}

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

function changeView(nextView) {
  if (view === nextView) return;
  resultsRequest?.abort();
  stopLogReads();
  if (Object.hasOwn(backendNames, view) || Object.hasOwn(backendNames, nextView)) resetDetail();
  status();
  view = nextView;
  const memoryView = view === "questions" || view === "records" || view === "search";
  scopeForm.hidden = !isMcp || !memoryView;
  byId("workspace").hidden = !memoryView;
  byId("questions").hidden = view !== "questions";
  byId("records").hidden = view !== "records";
  byId("search").hidden = view !== "search";
  byId("logs").hidden = view !== "logs";
  byId("backend").hidden = !Object.hasOwn(backendNames, view);
  for (const tab of ["questions", "records", "search", "logs", ...Object.keys(backendNames)]) {
    const el = byId("tab-" + tab);
    if (el) el.setAttribute("aria-pressed", String(view === tab));
  }
  if (view === "questions") {
    updateDetailHeadingForView();
    renderQuestions();
  }
  if (view === "records") {
    updateDetailHeadingForView();
    renderDetailOrigin("");
    loadRecords(offset);
  }
  if (view === "search") {
    updateDetailHeadingForView();
    renderDetailOrigin("");
  }
  if (view === "logs") readLogs(logPage ? "after" : undefined);
  if (Object.hasOwn(backendNames, view)) {
    const [title, label, placeholder, action] = backendLabels[view];
    byId("backend-title").textContent = title;
    backendFilter.hidden = false;
    byId("backend-query-label").textContent = label;
    backendFilter.elements.query.placeholder = placeholder;
    byId("backend-search").textContent = action;
    byId("backend-score-heading").hidden = view !== "elasticsearch";
    backendFilter.reset();
    byId("layer-choice").hidden = isMcp || view === "redis";
    byId("backend-scope-select").value = backendScope;
    resetBackend();
  }
}

function offlineReason(name) {
  if (backendConfig?.ephemeral_recycled) {
    return "临时容器已回收，当前仅可浏览离线记忆快照、关联题目与执行日志";
  }
  const label = backendNames[name] || "Elasticsearch";
  return "当前任务 " + label + " 端口未在线，暂不可使用实时诊断视图";
}

async function discoverBackends() {
  try {
    backendConfig = await call("backends", {});
    if (backendConfig.scope) {
      if (!isMcp) scope = backendConfig.scope;
      const { org, user } = backendConfig.scope;
      backendScope = org + "/" + user;
      const scopes = backendConfig.scopes ?? [backendScope];
      const select = byId("backend-scope-select");
      select.replaceChildren(...scopes.map((sc) => new Option(sc, sc)));
      select.value = backendScope;
      byId("backend-scope-choice").hidden = scopes.length < 2;
    }

    for (const name of Object.keys(backendNames)) {
      const tab = byId("tab-" + name);
      if (!tab) continue;
      if (isMcp) {
        tab.hidden = !backendConfig[name];
        tab.disabled = false;
        tab.title = "";
      } else {
        tab.hidden = false;
        const available = Boolean(backendConfig[name]);
        tab.disabled = !available;
        tab.title = available ? "实时查看 " + backendNames[name] + " 存储内容" : offlineReason(name);
      }
    }

    const searchTab = byId("tab-search");
    const searchDisabled = !isMcp && !backendConfig.elasticsearch;
    if (searchTab) {
      searchTab.disabled = searchDisabled;
      searchTab.title = searchDisabled ? offlineReason("elasticsearch") : (isMcp ? "" : "对在线 Elasticsearch L2 全文索引进行诊断试查");
    }

    if (isMcp) {
      updateModeBar("live", "MCP 实时模式", "已连接本机 MCP 运行时，可实时浏览记忆记录、检索轨迹与底层后端。");
    } else if (backendConfig.mode === "live") {
      const offline = backendConfig.backends_offline || [];
      const extra = offline.length ? "（离线：" + offline.join(" / ") + "）" : "";
      updateModeBar("live", "实时模式", "外部后端在线，可检视离线记忆快照、关联题目、执行日志及在线 Redis / ES / Milvus" + extra + "。");
    } else if (backendConfig.ephemeral_recycled) {
      updateModeBar("snapshot", "快照模式", "临时容器已回收，可完整检索离线记忆快照、关联题目与执行日志（底层实时探针已置灰）。");
    } else {
      updateModeBar("snapshot", "快照模式", "当前任务后端端口未在线，可完整检索离线记忆快照、关联题目与执行日志（底层实时探针已置灰）。");
    }

    const noticeEl = byId("explorer-notice");
    if (noticeEl) noticeEl.hidden = true;

    if (searchDisabled && view === "search") changeView("records");

    if (!isMcp) {
      await loadQuestions();
    }

    const initialHash = window.location.hash.slice(1);
    if (userSwitchedView || initialHash === "logs") {
      // Respect #logs anchor and any manual tab switch made while backend probes were in flight.
    } else if (Object.hasOwn(backendNames, initialHash) && backendConfig[initialHash]) {
      changeView(initialHash);
    } else if (!isMcp) {
      if (deepUnitId) {
        if (view !== "records") {
          changeView("records");
        } else {
          await loadRecords(0);
        }
        if (!deepHandled) {
          deepHandled = true;
          await loadRecord(deepUnitId, null);
        }
      } else if (deepQueryId || (questionsData && questionsData.count > 0 && initialHash !== "records")) {
        changeView("questions");
      } else {
        await loadRecords(0);
      }
    }
  } catch (error) {
    if (!isMcp) status(error.message, true);
  }
}

async function loadQuestions() {
  const qTab = byId("tab-questions");
  const qCountEl = byId("tab-questions-count");
  if (!qTab) return;
  qTab.hidden = false;
  try {
    const data = await call("questions", { scope });
    questionsData = data;
    if (qCountEl) {
      qCountEl.textContent = data.failed_count > 0 ? data.failed_count + " 错 / " + data.count : String(data.count);
      qCountEl.hidden = false;
    }
    const recCountEl = byId("tab-records-count");
    if (recCountEl && typeof data.snapshot_unit_count === "number") {
      recCountEl.textContent = String(data.snapshot_unit_count);
      recCountEl.hidden = false;
    }
    if (!openQuestionId && data.items?.length) {
      const firstFailed = data.items.find((q) => q.failed);
      openQuestionId = (firstFailed || data.items[0]).query_id;
    }
    if (view === "questions") renderQuestions();
  } catch {
    questionsData = { count: 0, failed_count: 0, passed_count: 0, has_report: false, items: [] };
    if (qCountEl) {
      qCountEl.textContent = "0";
      qCountEl.hidden = false;
    }
  }
}

function extractVerificationKeywords(q) {
  const candidates = [];
  const seen = new Set();
  const add = (raw) => {
    const clean = String(raw || "").trim();
    if (!clean || clean.length < 2) return;
    const key = clean.toLowerCase();
    if (seen.has(key) || verifyStopwords.has(key)) return;
    seen.add(key);
    candidates.push(clean);
  };
  const extractTokens = (text) => {
    const str = String(text || "");
    const matches = str.match(/[\u4e00-\u9fff]{2,8}|[A-Za-z0-9][A-Za-z0-9_.:-]{1,28}/g) || [];
    for (const rawTok of matches) {
      const tok = rawTok.replace(/^[:._-]+|[:._-]+$/g, "");
      if (tok.length < 2) continue;
      const low = tok.toLowerCase();
      if (/^[a-z]+$/.test(low) && (low.length < 3 || verifyStopwords.has(low))) continue;
      add(tok);
      if (candidates.length >= 6) return;
    }
  };
  const refs = (q.reference_answers || []).map((x) => String(x || "").trim()).filter(Boolean);
  for (const ref of refs) {
    const stripped = ref.replace(/[.,!?;:"'()（）《》【】]/g, " ").replace(/\s+/g, " ").trim();
    if (stripped.length >= 2 && stripped.length <= 22 && stripped.split(" ").length <= 2) {
      add(stripped);
    }
    extractTokens(stripped);
    if (candidates.length >= 6) break;
  }
  if (candidates.length < 6) {
    for (const gi of q.evidence_check?.gold_items || []) {
      extractTokens(gi.text);
      if (candidates.length >= 6) break;
    }
  }
  if (candidates.length < 6) extractTokens(q.question);
  return candidates.slice(0, 6);
}

function renderVerifyBanner() {
  const banner = byId("verify-banner");
  const ctxEl = byId("verify-context");
  const chipsEl = byId("verify-chips");
  if (!banner || !ctxEl || !chipsEl) return;
  if (!verifyContext || isMcp) {
    banner.hidden = true;
    return;
  }
  banner.hidden = false;
  ctxEl.replaceChildren();
  ctxEl.append(
    node("span", "正在核查 "),
    node("code", verifyContext.queryId),
  );
  if (verifyContext.refText) {
    const refShort = verifyContext.refText.length > 64
      ? verifyContext.refText.slice(0, 63) + "…"
      : verifyContext.refText;
    const refSpan = node("span", " · 标准答案：", "muted");
    const refVal = node("strong", refShort);
    refVal.title = verifyContext.refText;
    ctxEl.append(refSpan, refVal);
  }
  chipsEl.replaceChildren();
  const keywords = verifyContext.keywords || [];
  if (keywords.length) {
    chipsEl.hidden = false;
    chipsEl.append(node("span", "快捷词：", "verify-chips-label"));
    for (const kw of keywords) {
      const btn = node("button", kw, "verify-chip");
      btn.type = "button";
      btn.setAttribute("aria-pressed", String(recordQuery.toLowerCase() === kw.toLowerCase()));
      btn.addEventListener("click", () => {
        recordQuery = kw;
        if (recordQueryInput) recordQueryInput.value = kw;
        if (recordQueryClear) recordQueryClear.hidden = false;
        autoSelectNextRecord = true;
        renderVerifyBanner();
        loadRecords(0);
      });
      chipsEl.append(btn);
    }
    const allBtn = node("button", "全部快照", "verify-chip");
    allBtn.type = "button";
    allBtn.setAttribute("aria-pressed", String(!recordQuery));
    allBtn.addEventListener("click", () => {
      recordQuery = "";
      if (recordQueryInput) recordQueryInput.value = "";
      if (recordQueryClear) recordQueryClear.hidden = true;
      autoSelectNextRecord = false;
      renderVerifyBanner();
      loadRecords(0);
    });
    chipsEl.append(allBtn);
  } else {
    chipsEl.hidden = true;
  }
}

function jumpToOfflineSnapshotSearch(q) {
  const keywords = extractVerificationKeywords(q);
  const initialKw = keywords[0] || "";
  verifyContext = {
    queryId: q.query_id || "",
    question: q.question || "",
    refText: (q.reference_answers || []).filter(Boolean).join(" / "),
    keywords,
  };
  recordQuery = initialKw;
  if (recordQueryInput) recordQueryInput.value = recordQuery;
  if (recordQueryClear) recordQueryClear.hidden = !recordQuery;
  const tierEl = byId("tier");
  if (tierEl) tierEl.value = "";
  offset = 0;
  autoSelectNextRecord = true;
  resetDetail();
  renderVerifyBanner();
  userSwitchedView = true;
  if (view === "records") {
    loadRecords(0);
  } else {
    changeView("records");
  }
}

function diagBadgeClass(code, failed) {
  if (!failed || code === "passed") return "badge pass";
  if (code && (code.includes("write") || code.includes("extract") || code.includes("error"))) return "badge fail";
  return "badge warn";
}

function formatShortTime(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  const m = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/.exec(s);
  if (m) return m[1] + " " + m[2];
  return s;
}

function shortId(id) {
  const s = String(id || "");
  return s.length > 12 ? s.slice(0, 8) + "…" : s;
}

function tierFullLabel(tier) {
  const found = tierLabels.find(([v]) => v === tier);
  return found ? found[1] : (tier || "未分级");
}

function renderQuestions() {
  const host = byId("questions-list");
  const emptyEl = byId("questions-empty");
  const summaryEl = byId("questions-summary");
  host.replaceChildren();
  const data = questionsData;
  if (!data || !data.items?.length) {
    summaryEl.textContent = data?.has_report ? "该对话样本在评测报告中没有关联题目。" : "任务尚未生成评测报告，暂无关联题目。";
    emptyEl.hidden = false;
    return;
  }
  summaryEl.textContent = (data.dataset_label ? data.dataset_label + " · " : "") +
    data.count + " 道题 · " + data.passed_count + " 通过 · " + data.failed_count + " 错题";

  const kw = questionsSearch.trim().toLowerCase();
  const visible = data.items.filter((q) => {
    if (questionsFilter === "failed" && !q.failed) return false;
    if (kw) {
      const hay = [q.query_id, q.question, q.diagnosis?.label, q.diagnosis?.reason, ...(q.reference_answers || [])]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });

  if (!visible.length) {
    emptyEl.textContent = questionsFilter === "failed" ? "该样本下所有题目均已通过，无错题。" : "当前筛选条件下无匹配题目。";
    emptyEl.hidden = false;
    return;
  }
  emptyEl.hidden = true;

  let deepScrollTarget = null;
  for (const q of visible) {
    const isOpen = openQuestionId === q.query_id;
    const card = node("article", "", "q-card" + (isOpen ? " is-selected" : ""));
    const headBtn = node("button", "", "q-card-head");
    headBtn.type = "button";
    headBtn.setAttribute("aria-expanded", String(isOpen));

    const metaRow = node("div", "", "q-card-meta");
    metaRow.append(node("code", q.query_id));
    const scoreTxt = q.score != null ? (Number(q.score) * 100).toFixed(0) + "%" : (q.result_label || "—");
    metaRow.append(node("span", (q.passed ? "通过 " : "未通过 ") + scoreTxt, "badge " + (q.passed ? "pass" : "fail")));
    if (q.diagnosis?.label && q.failed) {
      metaRow.append(node("span", q.diagnosis.label, diagBadgeClass(q.diagnosis.code, q.failed)));
    }
    const ev = q.evidence_check || {};
    if (ev.gold_total > 0) {
      const pHit = ev.persisted_hits != null ? "落库 " + ev.persisted_hits + "/" + ev.gold_total : "";
      const rHit = ev.retrieved_hits != null ? "召回 " + ev.retrieved_hits + "/" + ev.gold_total : "";
      const evTxt = [pHit, rHit].filter(Boolean).join(" · ");
      if (evTxt) metaRow.append(node("span", evTxt, "badge"));
    }
    headBtn.append(metaRow, node("div", q.question || "（无题干）", "q-card-text"));
    headBtn.addEventListener("click", () => {
      const nextId = openQuestionId === q.query_id ? "" : q.query_id;
      openQuestionId = nextId;
      if (nextId && window.parent && window.parent !== window) {
        try {
          window.parent.postMessage({ type: "mem2-inspector-question", queryId: nextId }, location.origin);
        } catch { /* Ignore cross-origin parent */ }
      }
      resetDetail();
      renderQuestions();
    });
    card.append(headBtn);

    if (isOpen) {
      const body = node("div", "", "q-card-body");

      // 1) Side-by-side Answer Comparison (Reference vs Model Answer)
      const cmp = node("div", "", "q-compare-grid");
      const refCard = node("div", "", "q-ans-box is-ref");
      refCard.append(
        node("div", "标准答案", "q-ans-label"),
        node("div", (q.reference_answers || []).filter(Boolean).join(" / ") || "（无标准答案）", "q-ans-text"),
      );
      const modelCard = node("div", "", "q-ans-box " + (q.passed ? "is-pass" : "is-fail"));
      modelCard.append(
        node("div", "模型作答", "q-ans-label"),
        node("div", q.model_answer || "（无作答文本）", "q-ans-text"),
      );
      cmp.append(refCard, modelCard);
      body.append(cmp);

      // 2) Diagnosis & Judge Rationale Callout
      const diagReason = q.diagnosis?.reason || q.diagnosis?.label || "";
      if (diagReason || q.judge_rationale || q.error) {
        const diagBox = node("div", "", "q-diag-box " + (q.passed ? "is-pass" : (q.diagnosis?.code?.includes("write") || q.diagnosis?.code?.includes("extract") || q.diagnosis?.code?.includes("error") ? "is-fail" : "is-warn")));
        if (diagReason) {
          const r1 = node("div", "", "q-diag-row");
          r1.append(node("span", "错因诊断", "q-diag-k"), node("span", diagReason, "q-diag-v"));
          diagBox.append(r1);
        }
        if (q.judge_rationale) {
          const r2 = node("div", "", "q-diag-row");
          r2.append(node("span", "判分理由", "q-diag-k"), node("span", q.judge_rationale, "q-diag-v"));
          diagBox.append(r2);
        }
        if (q.error) {
          const r3 = node("div", "", "q-diag-row");
          r3.append(node("span", "运行报错", "q-diag-k"), node("span", q.error, "q-diag-v"));
          diagBox.append(r3);
        }
        body.append(diagBox);
      }

      // 3) Gold evidence check (if available)
      const goldItems = q.evidence_check?.gold_items || [];
      if (goldItems.length) {
        const evWrap = node("div", "", "q-gold-wrap");
        evWrap.append(node("div", "标准证据核对（" + goldItems.length + " 条）", "q-section-label"));
        const evList = node("ul", "", "q-gold-list");
        for (const gi of goldItems) {
          const li = node("li", "", "q-gold-item");
          const top = node("div", "", "q-gold-top");
          if (gi.persisted_in_store === true) top.append(node("span", "已落库", "badge pass"));
          else if (gi.persisted_in_store === false) top.append(node("span", "未落库", "badge fail"));
          if (gi.retrieved_in_top_k === true) {
            top.append(node("span", "已召回" + (gi.retrieved_rank ? " #" + gi.retrieved_rank : ""), "badge pass"));
          } else if (gi.retrieved_in_top_k === false) {
            top.append(node("span", "未召回", "badge warn"));
          }
          if (gi.speaker) top.append(node("span", gi.speaker, "badge"));
          if (gi.timestamp) top.append(node("span", formatShortTime(gi.timestamp), "muted"));
          if (gi.event_id || gi.session_id) top.append(node("code", gi.event_id || gi.session_id));
          li.append(top);
          if (gi.text) li.append(node("div", gi.text, "q-gold-text"));
          evList.append(li);
        }
        evWrap.append(evList);
        body.append(evWrap);
      }

      if (q.model_thinking) {
        const thinkEl = node("details", "", "q-thinking");
        thinkEl.append(
          node("summary", "查看作答思考过程（" + q.model_thinking.length + " 字）"),
          node("pre", q.model_thinking),
        );
        body.append(thinkEl);
      }

      const actions = node("div", "", "q-body-actions");
      const verifyBtn = node("button", "在记忆快照中核查落库 →", "primary");
      verifyBtn.type = "button";
      verifyBtn.addEventListener("click", () => jumpToOfflineSnapshotSearch(q));
      actions.append(verifyBtn);
      body.append(actions);

      const ctxs = q.retrieved_contexts || [];
      body.append(node("div", "召回记忆（共 " + ctxs.length + " 条 · 点击任意卡片可在右侧「召回记忆详情」查看完整落库内容）", "q-section-label"));
      const qEntries = [];
      if (ctxs.length) {
        const list = node("ul", "", "q-retrieved-list");
        const initialCap = 6;
        let autoLoadTarget = null;
        const hiddenItems = [];
        ctxs.forEach((ctx, idx) => {
          const canOpen = Boolean(ctx.unit_id && ctx.exists_in_snapshot);
          const li = node("li", "", "q-retrieved-item" + (ctx.is_gold ? " is-gold" : "") + (canOpen ? " is-clickable" : ""));
          const top = node("div", "", "q-retrieved-top");
          const tags = node("div", "", "q-retrieved-tags");
          tags.append(node("span", "#" + (ctx.rank ?? "—"), "badge"));
          if (ctx.is_gold) tags.append(node("span", "标准证据命中", "badge pass"));
          if (ctx.speaker) tags.append(node("span", ctx.speaker, "badge"));
          if (typeof ctx.score === "number") {
            tags.append(node("span", "相关度 " + ctx.score.toFixed(3), "muted"));
          }
          if (ctx.timestamp) tags.append(node("span", formatShortTime(ctx.timestamp), "muted"));
          top.append(tags);

          if (ctx.unit_id) {
            const uBtn = node("button", canOpen ? "查看详情 · " + shortId(ctx.unit_id) : "不在快照 · " + shortId(ctx.unit_id), "q-unit-btn");
            uBtn.type = "button";
            if (!canOpen) {
              uBtn.disabled = true;
              uBtn.title = "unit_id: " + ctx.unit_id + "（不在当前持久化快照中）";
            } else {
              uBtn.title = "点击查看落库记忆 " + ctx.unit_id;
              const openIt = (ev) => {
                ev?.stopPropagation();
                detailOriginMeta = { kind: "question", queryId: q.query_id, ctx };
                loadRecord(ctx.unit_id, li);
              };
              uBtn.addEventListener("click", openIt);
              li.addEventListener("click", openIt);
              if (!autoLoadTarget || (ctx.is_gold && !autoLoadTarget.isGold)) {
                autoLoadTarget = { unitId: ctx.unit_id, li, ctx, isGold: Boolean(ctx.is_gold) };
              }
            }
            top.append(uBtn);
          }
          li.append(top, node("div", ctx.content || "（无内容预览）", "q-retrieved-snippet"));
          if (idx >= initialCap && !ctx.is_gold) {
            li.hidden = true;
            hiddenItems.push(li);
          }
          list.append(li);
          qEntries.push({ ctx, li });
        });
        body.append(list);
        if (hiddenItems.length) {
          const moreBtn = node("button", "展开其余 " + hiddenItems.length + " 条召回记忆 ▾", "q-more-btn");
          moreBtn.type = "button";
          moreBtn.addEventListener("click", () => {
            hiddenItems.forEach((el) => { el.hidden = false; });
            moreBtn.remove();
          });
          body.append(moreBtn);
        }
        activeQuestionContexts = { queryId: q.query_id, entries: qEntries };
        renderDetailOrigin("");
        if (autoLoadTarget && byId("detail-body").hidden) {
          detailOriginMeta = { kind: "question", queryId: q.query_id, ctx: autoLoadTarget.ctx };
          loadRecord(autoLoadTarget.unitId, autoLoadTarget.li);
        }
      } else {
        activeQuestionContexts = { queryId: q.query_id, entries: [] };
        renderDetailOrigin("");
        body.append(node("p", "本题无召回记录。", "muted"));
      }
      card.append(body);
      if (deepQueryId && q.query_id === deepQueryId && !deepHandled) {
        deepScrollTarget = card;
      }
    }
    host.append(card);
  }
  if (deepScrollTarget) {
    deepHandled = true;
    const targetTop = deepScrollTarget.getBoundingClientRect().top + window.scrollY;
    if (targetTop > 260) {
      window.scrollTo({ top: Math.max(0, targetTop - 16), behavior: "smooth" });
    }
  }
}

function resetBackend() {
  const layer = Number(byId("backend-layer").value);
  const dataset = { elasticsearch: backendConfig.indexes?.[layer] ?? backendConfig.index,
    milvus: backendConfig.collections?.[layer] ?? backendConfig.milvus_collection }[view];
  byId("backend-scope").textContent = backendScope.replace("/", " / ") + (dataset ? " · " + dataset : "");
  backendQuery = backendFilter.elements.query.value.trim();
  loadBackendPage(0);
}

async function loadBackendPage(page) {
  const src = view;
  const signal = startResults("正在读取 " + backendNames[src] + "…");
  detailRequest?.abort();
  byId("backend-detail").hidden = true;
  byId("backend-detail-label").textContent = "选择记录查看存储内容。";
  const rows = byId("backend-rows");
  const previous = byId("backend-previous");
  const next = byId("backend-next");
  const empty = byId("backend-empty");
  rows.replaceChildren();
  empty.hidden = true;
  previous.disabled = next.disabled = true;
  byId("backend-page").textContent = "";
  const payload = { offset: page * pageSize, query: backendQuery, scope: backendScope };
  try {
    const data = await call(src, payload, signal);
    if (signal.aborted) return;
    backendPage = page;
    for (const item of data.items) {
      const row = node("tr");
      const cell = node("td");
      const button = node("button", item.id, "record-link record-id");
      button.type = "button";
      button.addEventListener("click", () => loadBackendRecord(src, item.id, row));
      cell.append(button);
      row.append(cell);
      if (src === "elasticsearch") row.append(node("td", item.score?.toFixed(3) ?? "—"));
      rows.append(row);
    }
    empty.hidden = data.items.length > 0;
    empty.textContent = page === 0 ? "没有匹配的记录。" : "这一页没有记录。";
    if (src === "milvus") {
      byId("backend-page").textContent = "页码 " + (page + 1);
    } else {
      const pageableCount = src === "redis" ? data.count : Math.min(data.count, 10000);
      byId("backend-page").textContent =
        data.count + (src === "redis" ? " 条记录" : " 份文档") +
        " · 页码 " + (page + 1) + " / " + Math.max(1, Math.ceil(pageableCount / pageSize));
    }
    previous.disabled = page === 0;
    next.disabled = data.next === null;
    status();
  } catch (error) {
    if (!signal.aborted) status(error.message, true);
  }
}

async function loadBackendRecord(src, id, row) {
  resetDetail();
  detailRequest = new AbortController();
  const signal = detailRequest.signal;
  const label = byId("backend-detail-label");
  const detail = byId("backend-detail");
  detail.hidden = true;
  row.classList.add("selected");
  label.textContent = "正在读取 " + id + "…";
  try {
    const data = await call(src, { id, scope: backendScope }, signal);
    if (signal.aborted) return;
    let value = data.text;
    if (!data.truncated) {
      try { value = JSON.stringify(JSON.parse(value), null, 2); } catch { /* Plain text. */ }
    }
    label.textContent = data.key + (data.truncated ? " · 前 64 KiB" : "");
    detail.querySelector("pre").textContent = value;
    detail.hidden = false;
  } catch (error) {
    if (!signal.aborted) label.textContent = "读取记录失败。" + error.message;
  }
}

function stopLogReads() {
  logRequest?.abort();
  clearTimeout(logTimer);
}

async function readLogs(direction) {
  stopLogReads();
  logRequest = new AbortController();
  const signal = logRequest.signal;
  const params = new URLSearchParams();
  if (direction === "before" && logPage) params.set("before", logPage.start);
  if (direction === "after" && logPage) params.set("after", logPage.end);
  if (direction && logPage) params.set("file", logPage.file_id);
  const output = byId("log-output");
  const earlier = byId("log-earlier");
  earlier.disabled = true;
  let delay = 2000;
  let retry = true;
  try {
    const response = await fetch(apiBase + "logs?" + params, {
      signal, headers: isMcp && apiKey ? { Authorization: "Bearer " + apiKey } : {},
    });
    if (response.status === 404 || response.status === 405) {
      retry = false;
      throw new Error("当前来源尚无可读取的日志。");
    }
    const data = await parseJsonSafe(response);
    if (!response.ok) throw new Error(data?.error || data?.message || "读取日志失败 (" + response.status + ")。");
    if (data === null) throw new Error("日志接口返回了非 JSON 内容。");
    if (signal.aborted) return;
    const MAX_LOG_CHARS = 512000;
    const utf8ByteLen = (str) => new TextEncoder().encode(str).length;
    const scrollTop = output.scrollTop;
    const scrollHeight = output.scrollHeight;
    const atBottom = scrollHeight - scrollTop - output.clientHeight < 24;
    const sameFile = logPage?.file_id === data.file_id;
    const progressed = data.end > data.start;
    if (sameFile && direction === "before" && data.end === logPage.start) {
      if (data.text) {
        output.prepend(document.createTextNode(data.text));
        logPage.start = data.start;
        if (output.textContent.length > MAX_LOG_CHARS) {
          const dropped = output.textContent.slice(MAX_LOG_CHARS);
          output.textContent = output.textContent.slice(0, MAX_LOG_CHARS);
          logPage.end = Math.max(logPage.start, logPage.end - utf8ByteLen(dropped));
        }
      } else {
        logPage.start = data.start;
      }
      output.scrollTop = scrollTop + output.scrollHeight - scrollHeight;
    } else if (sameFile && direction === "after" && data.start === logPage.end) {
      if (data.text) {
        output.append(document.createTextNode(data.text));
        logPage.end = data.end;
        if (output.textContent.length > MAX_LOG_CHARS) {
          const cutIdx = output.textContent.length - MAX_LOG_CHARS;
          const dropped = output.textContent.slice(0, cutIdx);
          output.textContent = output.textContent.slice(cutIdx);
          logPage.start = Math.min(logPage.end, logPage.start + utf8ByteLen(dropped));
        }
      } else {
        logPage.end = data.end;
      }
      if (atBottom) output.scrollTop = output.scrollHeight;
    } else {
      let text = data.text;
      let startByte = data.start;
      if (text.length > MAX_LOG_CHARS) {
        const cutIdx = text.length - MAX_LOG_CHARS;
        startByte = Math.min(data.end, startByte + utf8ByteLen(text.slice(0, cutIdx)));
        text = text.slice(cutIdx);
      }
      output.textContent = text;
      logPage = { ...data, start: startByte };
      output.scrollTop = output.scrollHeight;
    }
    const finished = data.task_active === false && logPage.end >= data.size;
    byId("log-range").textContent = data.size
      ? (logPage.start === 0 ? "从文件开头 · " : "可加载更早日志 · ") +
        (logPage.end - logPage.start).toLocaleString() + " / " +
        data.size.toLocaleString() + " 字节" + (finished ? "（任务已结束）" : "")
      : "日志为空。";
    if (logPage.end < data.size && progressed) delay = 0;
    if (finished) {
      retry = false;
      followLogs = false;
      byId("log-follow")?.setAttribute("aria-pressed", "false");
    }
    status();
  } catch (error) {
    if (!signal.aborted) status(error.message, true);
  } finally {
    if (!signal.aborted) {
      earlier.disabled = !logPage?.start;
      if (followLogs && retry) logTimer = setTimeout(() => readLogs("after"), delay);
    }
  }
}

function activateScope(event) {
  event?.preventDefault();
  scope = Object.fromEntries(scopeFields.map((name) => [name, scopeForm.elements[name].value.trim()]));
  apiKey = byId("api-key").value.trim();
  if (event) discoverBackends();
  byId("scope-label").textContent = Object.entries(scope)
    .filter(([, value]) => value)
    .map(([key, value]) => key + "=" + value)
    .join(" · ") || "空范围";
  resultsRequest?.abort();
  offset = 0;
  resetDetail();
  byId("search-output").hidden = true;
  byId("search-json").open = false;
  status();
  if (view === "records") loadRecords(0);
}

function appendHighlightedText(container, text, queryStr) {
  const content = String(text || "");
  const tokens = String(queryStr || "").trim().split(/\s+/).filter((t) => t.length >= 1);
  if (!tokens.length || !content) {
    container.textContent = content || "（空内容）";
    return;
  }
  const escaped = tokens.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const re = new RegExp("(" + escaped.join("|") + ")", "gi");
  const parts = content.split(re);
  for (let i = 0; i < parts.length; i++) {
    if (!parts[i]) continue;
    if (i % 2 === 1) {
      container.append(node("mark", parts[i], "hit-mark"));
    } else {
      container.append(document.createTextNode(parts[i]));
    }
  }
}

function recordButton(id, preview, info, row, highlightQuery = "") {
  const button = node("button", "", "record-link");
  button.type = "button";
  const previewEl = node("span", "", "record-preview");
  appendHighlightedText(previewEl, preview || "（空内容）", highlightQuery);
  button.append(previewEl, node("span", info || id, "record-id"));
  button.addEventListener("click", () => loadRecord(id, row));
  return button;
}

function updateTierOptions(tierCounts) {
  if (!tierCounts || typeof tierCounts !== "object") return;
  const select = byId("tier");
  const cur = select.value;
  for (const opt of select.options) {
    const base = tierLabels.find(([v]) => v === opt.value)?.[1] || opt.value;
    const cnt = tierCounts[opt.value] ?? 0;
    opt.textContent = base + " (" + cnt + ")";
  }
  select.value = cur;
}

async function loadRecords(targetOffset) {
  const signal = startResults("正在读取记忆快照…");
  const rows = byId("record-rows");
  const previous = byId("previous");
  const next = byId("next");
  rows.replaceChildren();
  byId("records-empty").hidden = true;
  byId("page-range").textContent = "";
  byId("count").textContent = "正在读取…";
  previous.disabled = next.disabled = true;
  const payload = { scope, offset: targetOffset, limit: pageSize };
  const tier = byId("tier").value;
  if (tier) payload.filters = { field: "tier", op: "eq", value: tier };
  if (!isMcp && recordQuery) payload.query = recordQuery;
  try {
    const data = await call("list", payload, signal);
    if (signal.aborted) return;
    if (data.tier_counts) updateTierOptions(data.tier_counts);
    const recCountEl = byId("tab-records-count");
    if (recCountEl && typeof data.total_count === "number") {
      recCountEl.textContent = String(data.total_count);
      recCountEl.hidden = false;
    }
    if (targetOffset > 0 && data.items.length === 0 && data.count > 0) {
      await loadRecords(Math.max(0, Math.floor((data.count - 1) / pageSize) * pageSize));
      return;
    }
    offset = targetOffset;
    let firstRow = null;
    for (const record of data.items) {
      const row = node("tr");
      const cell = node("td");
      const preview = record.layers?.l0 || record.layers?.l1 || record.segments?.map((part) => part.content).join("\n");
      cell.append(recordButton(record.id, preview, "", row, !isMcp ? recordQuery : ""));
      const tierCell = node("td", "", "col-tag");
      const tierTxt = tierShortMap[record.tier] || record.tier || "—";
      tierCell.append(node("span", tierTxt, "badge"));
      const lifecycleCell = node("td", "", "col-tag");
      const lcTxt = lifecycleShortMap[record.lifecycle] || record.lifecycle || "—";
      lifecycleCell.append(node("span", lcTxt, "badge"));
      row.append(cell, tierCell, lifecycleCell);
      rows.append(row);
      if (!firstRow) firstRow = { id: record.id, row };
    }
    byId("records-empty").hidden = data.items.length !== 0;
    byId("records-empty").textContent = recordQuery
      ? "离线快照中未命中「" + recordQuery + "」——可尝试点击上方其它快捷词或缩短关键词。"
      : "当前范围与层级下没有记忆记录。";
    const totalTxt = typeof data.total_count === "number" && recordQuery
      ? "命中 " + data.count + " / " + data.total_count + " 条记忆"
      : "共 " + data.count + " 条记忆";
    byId("count").textContent = totalTxt;
    byId("page-range").textContent = data.items.length
      ? (offset + 1) + "–" + (offset + data.items.length) + " / " + data.count
      : "";
    previous.disabled = offset === 0;
    next.disabled = offset + data.items.length >= data.count;
    renderVerifyBanner();
    if (autoSelectNextRecord) {
      autoSelectNextRecord = false;
      if (firstRow) loadRecord(firstRow.id, firstRow.row);
    }
    status();
  } catch (error) {
    if (signal.aborted) return;
    byId("count").textContent = "读取记忆失败";
    status(error.message, true);
  }
}

function printable(value) {
  if (value === null || value === undefined || value === "") return "—";
  return typeof value === "object" ? JSON.stringify(value, null, 2) : String(value);
}

function fieldGroup(title, fields) {
  const section = node("section", "", "field-group");
  const list = node("dl", "", "field-grid");
  for (const [label, value] of Object.entries(fields)) {
    list.append(node("dt", label), node("dd", printable(value)));
  }
  section.append(node("h3", title), list);
  return section;
}

async function loadRecord(id, row) {
  resetDetail();
  detailRequest = new AbortController();
  const signal = detailRequest.signal;
  const subtitle = byId("detail-subtitle");
  const body = byId("detail-body");
  row?.classList.add("selected");
  subtitle.textContent = "正在读取 " + shortId(id) + "…";
  try {
    const record = await call("get", { scope, unit_id: id }, signal);
    if (signal.aborted) return;
    updateDetailHeadingForView();
    subtitle.textContent = "记忆 ID：" + record.id;
    renderDetailOrigin(record.id);

    // 1) Human-readable top badge bar (tier, lifecycle, time, tags)
    const chipsBar = node("div", "", "detail-chips");
    chipsBar.append(node("span", tierFullLabel(record.tier), "badge accent"));
    const lcTxt = lifecycleShortMap[record.lifecycle] || record.lifecycle;
    if (lcTxt) chipsBar.append(node("span", lcTxt, "badge " + (record.lifecycle === "active" ? "pass" : "")));
    const temp = record.temporal && typeof record.temporal === "object" ? record.temporal : {};
    const primaryTime = temp.t_event || temp.event_time || temp.occurred_at || temp.t_ingest || temp.created_at || temp.timestamp;
    if (primaryTime) chipsBar.append(node("span", formatShortTime(primaryTime), "badge"));
    if (Array.isArray(record.tags)) {
      for (const tg of record.tags.slice(0, 8)) {
        if (tg) chipsBar.append(node("span", "#" + String(tg), "badge"));
      }
    }
    body.append(chipsBar);

    // 2) Content first — L0 Summary, L1 Overview, Full text
    const l0 = String(record.layers?.l0 || "").trim();
    const l1 = String(record.layers?.l1 || "").trim();
    const fullText = (record.segments || []).map((part) => part.content).filter(Boolean).join("\n").trim();

    if (l0) {
      const box = node("section", "", "detail-card is-highlight");
      box.append(node("div", "L0 记忆摘要", "detail-card-label"), node("div", l0, "detail-card-text"));
      body.append(box);
    }
    if (l1 && l1 !== l0) {
      const box = node("section", "", "detail-card");
      box.append(node("div", "L1 概览", "detail-card-label"), node("div", l1, "detail-card-text"));
      body.append(box);
    }
    if (fullText) {
      const box = node("section", "", "detail-card");
      box.append(node("div", "完整记忆正文", "detail-card-label"), node("div", fullText, "detail-card-text is-body"));
      body.append(box);
    }
    if (!l0 && !l1 && !fullText) {
      body.append(node("p", "该条记忆记录没有可读正文内容。", "muted"));
    }

    // 3) Concise time & provenance metadata (skip empty fields)
    const metaFields = {};
    const timeLabels = {
      t_event: "事件时间",
      t_ingest: "入库时间",
      t_valid_from: "生效时间",
      t_valid_to: "失效时间",
      t_created: "创建时间",
      t_updated: "更新时间",
      event_time: "事件时间",
      occurred_at: "发生时间",
      created_at: "写入时间",
      updated_at: "更新时间",
      valid_from: "生效时间",
      valid_until: "失效时间",
    };
    for (const [k, v] of Object.entries(temp)) {
      if (v) metaFields[timeLabels[k] || k] = formatShortTime(v);
    }
    if (record.provenance && typeof record.provenance === "object") {
      const provParts = Object.entries(record.provenance)
        .filter(([, v]) => v !== null && v !== undefined && v !== "")
        .map(([k, v]) => k + "=" + (typeof v === "object" ? JSON.stringify(v) : String(v)));
      if (provParts.length) metaFields["溯源"] = provParts.join(" · ");
    } else if (record.provenance) {
      metaFields["溯源"] = String(record.provenance);
    }
    if (record.source_ref && (typeof record.source_ref !== "object" || Object.keys(record.source_ref).length)) {
      metaFields["来源引用"] = printable(record.source_ref);
    }
    if (record.supersedes && (!Array.isArray(record.supersedes) || record.supersedes.length)) {
      metaFields["替代记录"] = printable(record.supersedes);
    }
    if (Object.keys(metaFields).length) {
      body.append(fieldGroup("时间与溯源", metaFields));
    }

    // 4) Collapsible technical fields (Scope, Metadata, Raw JSON)
    const techFields = {};
    if (record.scope) techFields["Scope 范围"] = record.scope;
    if (record.user_metadata && Object.keys(record.user_metadata).length) techFields["用户元数据"] = record.user_metadata;
    if (record.system_metadata && Object.keys(record.system_metadata).length) techFields["系统元数据"] = record.system_metadata;
    if (Object.keys(techFields).length) {
      const techDetails = node("details", "", "detail-tech");
      techDetails.append(node("summary", "技术元数据与 Scope（按需展开）"));
      const inner = fieldGroup("", techFields);
      inner.querySelector("h3")?.remove();
      techDetails.append(inner);
      body.append(techDetails);
    }

    const raw = node("details", "", "detail-tech");
    raw.append(node("summary", "原始记录 JSON"), node("pre", JSON.stringify(record, null, 2)));
    body.append(raw);

    body.hidden = false;
    if (window.matchMedia("(max-width: 850px)").matches) {
      byId("detail-title").scrollIntoView({ block: "start" });
    }
  } catch (error) {
    if (!signal.aborted) subtitle.textContent = "读取失败 " + id + ". " + error.message;
  }
}

async function runSearch(event) {
  event.preventDefault();
  const query = searchForm.elements.query.value.trim();
  if (!query) {
    status("请输入查询内容。", true);
    return;
  }
  const signal = startResults("正在试查…");
  byId("search-output").hidden = true;
  const pipeline = searchForm.elements.pipeline.value.trim();
  const context = { scope };
  if (pipeline) context.extensions = { retrieval_pipeline: pipeline };
  try {
    const data = await call("search", {
      context,
      query,
      top_k: Number(searchForm.elements["top-k"].value),
      with_trajectory: true,
    }, signal);
    if (signal.aborted) return;
    const hits = byId("hit-list");
    hits.replaceChildren();
    byId("hit-count").textContent = data.items.length + " 条结果";
    for (const hit of data.items) {
      const item = node("li");
      const score = typeof hit.score === "number" ? " · 得分 " + hit.score.toFixed(3) : "";
      item.append(recordButton(hit.unit_id, hit.abstract || hit.overview || hit.content, hit.unit_id + score, item));
      hits.append(item);
    }
    const errors = byId("channel-errors");
    errors.hidden = !data.errors?.length;
    errors.textContent = (data.errors || []).map((error) =>
      [error.channel, error.source, error.error_type, error.message].filter(Boolean).join(" · ")
    ).join("\n");
    const trace = byId("trace-list");
    trace.replaceChildren();
    for (const [index, step] of (data.trajectory || []).entries()) {
      const item = node("li");
      const title = [step.stage, step.channel].filter(Boolean).join(" · ");
      const counts = step.candidate_count + " 个候选 · " + Number(step.cost_ms).toFixed(2) + " ms";
      item.append(node("span", (index + 1) + ". " + title, "step-name"), node("span", counts, "step-info"));
      if (step.detail && Object.keys(step.detail).length) {
        const detail = node("details");
        detail.append(node("summary", "阶段详情"), node("pre", JSON.stringify(step.detail, null, 2)));
        item.append(detail);
      }
      trace.append(item);
    }
    byId("search-json").querySelector("pre").textContent = JSON.stringify(data, null, 2);
    byId("search-output").hidden = false;
    status();
  } catch (error) {
    if (!signal.aborted) status(error.message, true);
  }
}

scopeForm.addEventListener("submit", activateScope);
searchForm.addEventListener("submit", runSearch);
recordSearchForm.addEventListener("submit", (event) => {
  event.preventDefault();
  recordQuery = recordQueryInput.value.trim();
  recordQueryClear.hidden = !recordQuery;
  autoSelectNextRecord = Boolean(recordQuery);
  loadRecords(0);
});
recordQueryClear.addEventListener("click", () => {
  recordQuery = "";
  recordQueryInput.value = "";
  recordQueryClear.hidden = true;
  autoSelectNextRecord = false;
  loadRecords(0);
});
byId("verify-back")?.addEventListener("click", () => {
  if (verifyContext?.queryId) {
    openQuestionId = verifyContext.queryId;
  }
  userSwitchedView = true;
  changeView("questions");
});
byId("verify-close")?.addEventListener("click", () => {
  verifyContext = null;
  renderVerifyBanner();
});
byId("questions-filter-pills").addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-qfilter]");
  if (!btn) return;
  questionsFilter = btn.dataset.qfilter;
  byId("questions-filter-pills").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
  renderQuestions();
});
byId("questions-search").addEventListener("input", (ev) => {
  questionsSearch = ev.currentTarget.value;
  renderQuestions();
});

byId("tab-questions").addEventListener("click", () => { userSwitchedView = true; changeView("questions"); });
byId("tab-records").addEventListener("click", () => { userSwitchedView = true; changeView("records"); });
byId("tab-search").addEventListener("click", () => { userSwitchedView = true; changeView("search"); });
byId("tab-logs").addEventListener("click", () => { userSwitchedView = true; changeView("logs"); });
for (const name of Object.keys(backendNames)) {
  byId("tab-" + name).addEventListener("click", () => { userSwitchedView = true; changeView(name); });
}
backendFilter.addEventListener("submit", (event) => {
  event.preventDefault();
  resetBackend();
});
byId("backend-scope-select").addEventListener("change", (event) => {
  backendScope = event.currentTarget.value;
  resetBackend();
});
byId("backend-layer").addEventListener("change", resetBackend);
byId("backend-refresh").addEventListener("click", resetBackend);
byId("backend-previous").addEventListener("click", () => loadBackendPage(backendPage - 1));
byId("backend-next").addEventListener("click", () => loadBackendPage(backendPage + 1));
byId("log-earlier").addEventListener("click", () => readLogs("before"));
byId("log-follow").addEventListener("click", (event) => {
  followLogs = !followLogs;
  event.currentTarget.setAttribute("aria-pressed", String(followLogs));
  if (followLogs) readLogs("after");
  else clearTimeout(logTimer);
});
byId("tier").addEventListener("change", () => loadRecords(0));
byId("previous").addEventListener("click", () => loadRecords(Math.max(0, offset - pageSize)));
byId("next").addEventListener("click", () => loadRecords(offset + pageSize));

if (isMcp) {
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

if (!isMcp && store === "logs-only") {
  document.querySelectorAll(".tabs button:not(#tab-logs)").forEach((tab) => { tab.hidden = true; });
  byId("tab-group-live").hidden = true;
  byId("tabs-sep").hidden = true;
  updateModeBar("snapshot", "仅日志", "该任务尚未落盘记忆快照，当前仅展示执行日志。");
  changeView("logs");
} else if (isMcp || (store && source.get("task"))) {
  if (window.location.hash === "#logs") changeView("logs");
  discoverBackends();
} else {
  location.replace("/#/storage");
}
