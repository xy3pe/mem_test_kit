// Adapted from agent-memory 951df80b for the evaluation console.
const source = new URLSearchParams(location.search);
const isMcp = source.get("task") === "mcp";
const store = source.get("store");
const apiBase = "/api/explorer/" + (isMcp ? "mcp" : encodeURIComponent(source.get("task")) + "/" + encodeURIComponent(store)) + "/";
const byId = (id) => document.getElementById(id);
const pageSize = 20;
const scopeFields = ["org", "space", "user", "agent", "session"];
const scopeForm = byId("scope-form");
const searchForm = byId("search-form");
const backendFilter = byId("backend-filter");
const backendNames = { redis: "Redis", elasticsearch: "Elasticsearch", milvus: "Milvus" };
const backendLabels = {
  redis: ["Redis 记忆键", "记录 ID 或文本", "搜索 Redis 记录", "查询记录"],
  elasticsearch: ["Elasticsearch 文档", "关键词", "输入要查询的索引文本", "查询文档"],
  milvus: ["Milvus 向量", "逻辑记录 ID", "输入完整 ID", "筛选向量"],
};

let scope = {};
let apiKey = "";
let offset = 0;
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

function node(tag, text = "", className = "") {
  const element = document.createElement(tag);
  element.textContent = text;
  element.className = className;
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

function resetDetail() {
  detailRequest?.abort();
  byId("detail-body").hidden = true;
  byId("detail-body").replaceChildren();
  byId("detail-subtitle").textContent = "选择左侧记忆查看详情。";
  document.querySelectorAll("tr.selected, li.selected").forEach((row) => row.classList.remove("selected"));
}

function changeView(nextView) {
  if (view === nextView) return;
  resultsRequest?.abort();
  stopLogReads();
  if (Object.hasOwn(backendNames, view) || Object.hasOwn(backendNames, nextView)) resetDetail();
  status();
  view = nextView;
  const memoryView = view === "records" || view === "search";
  scopeForm.hidden = !isMcp || !memoryView;
  byId("workspace").hidden = !memoryView;
  byId("records").hidden = view !== "records";
  byId("search").hidden = view !== "search";
  byId("logs").hidden = view !== "logs";
  byId("backend").hidden = !Object.hasOwn(backendNames, view);
  for (const tab of ["records", "search", "logs", ...Object.keys(backendNames)]) {
    byId("tab-" + tab).setAttribute("aria-pressed", String(view === tab));
  }
  if (view === "records") loadRecords(offset);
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

async function discoverBackends() {
  try {
    backendConfig = await call("backends", {});
    if (backendConfig.scope) {
      if (!isMcp) scope = backendConfig.scope;
      const { org, user } = backendConfig.scope;
      backendScope = org + "/" + user;
      const scopes = backendConfig.scopes ?? [backendScope];
      const select = byId("backend-scope-select");
      select.replaceChildren(...scopes.map((scope) => new Option(scope, scope)));
      select.value = backendScope;
      byId("backend-scope-choice").hidden = scopes.length < 2;
    }
    for (const name of Object.keys(backendNames)) {
      byId("tab-" + name).hidden = !backendConfig[name];
    }
    const searchTab = byId("tab-search");
    const searchDisabled = !isMcp && !backendConfig.elasticsearch;
    if (searchTab) {
      searchTab.disabled = searchDisabled;
      searchTab.title = searchDisabled
        ? (backendConfig.ephemeral_recycled
            ? "临时容器已回收，当前仅浏览持久化记忆快照与运行日志"
            : "当前任务 Elasticsearch 端口未在线，暂不支持检索轨迹")
        : "";
    }
    const noticeEl = byId("explorer-notice");
    if (noticeEl) {
      if (backendConfig.ephemeral_recycled) {
        noticeEl.textContent = "临时容器已回收，当前仅浏览持久化记忆快照与运行日志。";
        noticeEl.hidden = false;
      } else if (Array.isArray(backendConfig.backends_offline) && backendConfig.backends_offline.length) {
        noticeEl.textContent = "部分外部后端端口未在线（" + backendConfig.backends_offline.join(" / ") + "），已自动隐藏对应实时视图。";
        noticeEl.hidden = false;
      } else {
        noticeEl.hidden = true;
      }
    }
    if (searchDisabled && view === "search") changeView("records");
    const initial = window.location.hash.slice(1);
    if (Object.hasOwn(backendNames, initial) && backendConfig[initial]) changeView(initial);
    else if (!isMcp && view === "records") await loadRecords(0);
  } catch (error) {
    if (!isMcp) status(error.message, true);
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
  const source = view;
  const signal = startResults("正在读取 " + backendNames[source] + "…");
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
    const data = await call(source, payload, signal);
    if (signal.aborted) return;
    backendPage = page;
    for (const item of data.items) {
      const row = node("tr");
      const cell = node("td");
      const button = node("button", item.id, "record-link record-id");
      button.type = "button";
      button.addEventListener("click", () => loadBackendRecord(source, item.id, row));
      cell.append(button);
      row.append(cell);
      if (source === "elasticsearch") row.append(node("td", item.score?.toFixed(3) ?? "—"));
      rows.append(row);
    }
    empty.hidden = data.items.length > 0;
    empty.textContent = page === 0 ? "没有匹配的记录。" : "这一页没有记录。";
    if (source === "milvus") {
      byId("backend-page").textContent = "页码 " + (page + 1);
    } else {
      const pageableCount = source === "redis" ? data.count : Math.min(data.count, 10000);
      byId("backend-page").textContent =
        data.count + (source === "redis" ? " 条记录" : " 份文档") +
        " · 页码 " + (page + 1) + " / " + Math.max(1, Math.ceil(pageableCount / pageSize));
    }
    previous.disabled = page === 0;
    next.disabled = data.next === null;
    status();
  } catch (error) {
    if (!signal.aborted) status(error.message, true);
  }
}

async function loadBackendRecord(source, id, row) {
  resetDetail();
  detailRequest = new AbortController();
  const signal = detailRequest.signal;
  const label = byId("backend-detail-label");
  const detail = byId("backend-detail");
  detail.hidden = true;
  row.classList.add("selected");
  label.textContent = "正在读取 " + id + "…";
  try {
    const data = await call(source, { id, scope: backendScope }, signal);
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

function recordButton(id, preview, info, row) {
  const button = node("button", "", "record-link");
  button.type = "button";
  button.append(node("span", preview || "（空内容）", "record-preview"),
    node("span", info || id, "record-id"));
  button.addEventListener("click", () => loadRecord(id, row));
  return button;
}

async function loadRecords(targetOffset) {
  const signal = startResults("正在读取记忆…");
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
  try {
    const data = await call("list", payload, signal);
    if (signal.aborted) return;
    if (targetOffset > 0 && data.items.length === 0) {
      await loadRecords(Math.max(0, Math.floor((data.count - 1) / pageSize) * pageSize));
      return;
    }
    offset = targetOffset;
    for (const record of data.items) {
      const row = node("tr");
      const cell = node("td");
      const preview = record.layers?.l0 || record.segments?.map((part) => part.content).join("\n");
      cell.append(recordButton(record.id, preview, "", row));
      const tierCell = node("td");
      tierCell.append(node("span", record.tier, "badge"));
      const lifecycleCell = node("td");
      lifecycleCell.append(node("span", record.lifecycle, "badge"));
      row.append(cell, tierCell, lifecycleCell);
      rows.append(row);
    }
    byId("records-empty").hidden = data.items.length !== 0;
    byId("count").textContent = data.count + " 条记忆";
    byId("page-range").textContent = data.items.length
      ? (offset + 1) + "–" + (offset + data.items.length) + " / " + data.count
      : "";
    previous.disabled = offset === 0;
    next.disabled = offset + data.items.length >= data.count;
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
  subtitle.textContent = "正在读取 " + id + "…";
  try {
    const record = await call("get", { scope, unit_id: id }, signal);
    if (signal.aborted) return;
    subtitle.textContent = record.id;
    const raw = node("details");
    raw.append(node("summary", "原始记录 JSON"), node("pre", JSON.stringify(record, null, 2)));
    body.append(
      fieldGroup("标识", {
        "层级": record.tier, "生命周期": record.lifecycle, "范围": record.scope, "标签": record.tags,
      }),
      fieldGroup("内容", {
        "L0 摘要": record.layers?.l0,
        "L1 概览": record.layers?.l1,
        "全文": record.segments?.map((part) => part.content).join("\n"),
      }),
      fieldGroup("时间与来源", {
        ...record.temporal, "来源引用": record.source_ref,
        "溯源": record.provenance, "替代记录": record.supersedes,
      }),
      fieldGroup("元数据", { "用户元数据": record.user_metadata, "系统元数据": record.system_metadata }),
      raw,
    );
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
  const signal = startResults("正在检索…");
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
byId("tab-records").addEventListener("click", () => changeView("records"));
byId("tab-search").addEventListener("click", () => changeView("search"));
byId("tab-logs").addEventListener("click", () => changeView("logs"));
for (const name of Object.keys(backendNames)) {
  byId("tab-" + name).addEventListener("click", () => changeView(name));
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
  activateScope();
} else {
  byId("pipeline-option").hidden = true;
  byId("records-title").textContent = "任务记忆快照";
  byId("search-help").textContent = "查询所选任务的 L2 全文索引，查看此次 Elasticsearch 查询的命中数与耗时。";
  byId("logs-title").textContent = "任务执行日志";
}
if (!isMcp && store === "logs-only") {
  document.querySelectorAll(".tabs button:not(#tab-logs)").forEach(tab => { tab.hidden = true; });
  changeView("logs");
} else if (isMcp || (store && source.get("task"))) {
  if (window.location.hash === "#logs") changeView("logs");
  discoverBackends();
} else {
  location.replace("/#/storage");
}
