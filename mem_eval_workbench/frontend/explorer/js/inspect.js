// Data loading and inspection views for Explorer: records, unit detail, ES search, backend browser, logs.
import {
  API_BASE,
  BACKEND_NAMES,
  byId,
  call,
  extractErrorMessage,
  formatShortTime,
  IS_MCP,
  LIFECYCLE_SHORT_MAP,
  node,
  PAGE_SIZE,
  parseJsonSafe,
  printable,
  shortId,
  st,
  startResults,
  status,
  TIER_SHORT_MAP,
  tierFullLabel,
  TIME_LABELS,
} from "./api.js";
import {
  recordButton,
  renderDetailOrigin,
  renderVerifyBanner,
  resetDetail,
  updateDetailHeadingForView,
  updateTierOptions,
} from "./render.js";

function fieldGroup(title, fields) {
  const section = node("section", "", "field-group");
  const list = node("dl", "", "field-grid");
  for (const [label, value] of Object.entries(fields)) {
    list.append(node("dt", label), node("dd", printable(value)));
  }
  section.append(node("h3", title), list);
  return section;
}

export async function loadRecord(id, row) {
  resetDetail(loadRecord);
  st.detailRequest = new AbortController();
  const signal = st.detailRequest.signal;
  const subtitle = byId("detail-subtitle");
  const body = byId("detail-body");
  row?.classList.add("selected");
  subtitle.textContent = "正在读取 " + shortId(id) + "…";
  try {
    const record = await call("get", { scope: st.scope, unit_id: id }, signal);
    if (signal.aborted) return;
    updateDetailHeadingForView();
    subtitle.textContent = "记忆 ID：" + record.id;
    renderDetailOrigin(record.id, loadRecord);

    const chipsBar = node("div", "", "detail-chips");
    chipsBar.append(node("span", tierFullLabel(record.tier), "badge accent"));
    const lcTxt = LIFECYCLE_SHORT_MAP[record.lifecycle] || record.lifecycle;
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
    if (!l0 && !l1 && !fullText) body.append(node("p", "该条记忆记录没有可读正文内容。", "muted"));

    const metaFields = {};
    for (const [k, v] of Object.entries(temp)) if (v) metaFields[TIME_LABELS[k] || k] = formatShortTime(v);
    if (record.provenance && typeof record.provenance === "object") {
      const provParts = Object.entries(record.provenance)
        .filter(([, v]) => v !== null && v !== undefined && v !== "")
        .map(([k, v]) => k + "=" + (typeof v === "object" ? JSON.stringify(v) : String(v)));
      if (provParts.length) metaFields["溯源"] = provParts.join(" · ");
    } else if (record.provenance) metaFields["溯源"] = String(record.provenance);
    if (record.source_ref && (typeof record.source_ref !== "object" || Object.keys(record.source_ref).length)) metaFields["来源引用"] = printable(record.source_ref);
    if (record.supersedes && (!Array.isArray(record.supersedes) || record.supersedes.length)) metaFields["替代记录"] = printable(record.supersedes);
    if (Object.keys(metaFields).length) body.append(fieldGroup("时间与溯源", metaFields));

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
    if (window.matchMedia("(max-width: 850px)").matches) byId("detail-title").scrollIntoView({ block: "start" });
  } catch (error) {
    if (!signal.aborted) subtitle.textContent = "读取失败 " + id + ". " + error.message;
  }
}

export async function loadRecords(targetOffset) {
  const signal = startResults("正在读取记忆快照…");
  const rows = byId("record-rows");
  const previous = byId("previous");
  const next = byId("next");
  rows.replaceChildren();
  byId("records-empty").hidden = true;
  byId("page-range").textContent = "";
  byId("count").textContent = "正在读取…";
  previous.disabled = next.disabled = true;
  const payload = { scope: st.scope, offset: targetOffset, limit: PAGE_SIZE };
  const tier = byId("tier").value;
  if (tier) payload.filters = { field: "tier", op: "eq", value: tier };
  if (!IS_MCP && st.recordQuery) payload.query = st.recordQuery;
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
      await loadRecords(Math.max(0, Math.floor((data.count - 1) / PAGE_SIZE) * PAGE_SIZE));
      return;
    }
    st.offset = targetOffset;
    let firstRow = null;
    for (const record of data.items) {
      const row = node("tr");
      const cell = node("td");
      const preview = record.layers?.l0 || record.layers?.l1 || record.segments?.map((part) => part.content).join("\n");
      cell.append(recordButton(record.id, preview, "", row, loadRecord, !IS_MCP ? st.recordQuery : ""));
      const tierCell = node("td", "", "col-tag");
      tierCell.append(node("span", TIER_SHORT_MAP[record.tier] || record.tier || "—", "badge"));
      const lifecycleCell = node("td", "", "col-tag");
      lifecycleCell.append(node("span", LIFECYCLE_SHORT_MAP[record.lifecycle] || record.lifecycle || "—", "badge"));
      row.append(cell, tierCell, lifecycleCell);
      rows.append(row);
      if (!firstRow) firstRow = { id: record.id, row };
    }
    byId("records-empty").hidden = data.items.length !== 0;
    byId("records-empty").textContent = st.recordQuery
      ? "离线快照中未命中「" + st.recordQuery + "」——可尝试点击上方其它快捷词或缩短关键词。"
      : "当前范围与层级下没有记忆记录。";
    byId("count").textContent =
      typeof data.total_count === "number" && st.recordQuery
        ? "命中 " + data.count + " / " + data.total_count + " 条记忆"
        : "共 " + data.count + " 条记忆";
    byId("page-range").textContent = data.items.length ? (st.offset + 1) + "–" + (st.offset + data.items.length) + " / " + data.count : "";
    previous.disabled = st.offset === 0;
    next.disabled = st.offset + data.items.length >= data.count;
    renderVerifyBanner(loadRecords);
    if (st.autoSelectNextRecord) {
      st.autoSelectNextRecord = false;
      if (firstRow) loadRecord(firstRow.id, firstRow.row);
    }
    status();
  } catch (error) {
    if (signal.aborted) return;
    byId("count").textContent = "读取记忆失败";
    status(error.message, true);
  }
}

export async function runSearch(event) {
  event.preventDefault();
  const searchForm = byId("search-form");
  const query = searchForm.elements.query.value.trim();
  if (!query) { status("请输入查询内容。", true); return; }
  const signal = startResults("正在试查…");
  byId("search-output").hidden = true;
  const pipeline = searchForm.elements.pipeline.value.trim();
  const context = { scope: st.scope };
  if (pipeline) context.extensions = { retrieval_pipeline: pipeline };
  try {
    const data = await call("search", { context, query, top_k: Number(searchForm.elements["top-k"].value), with_trajectory: true }, signal);
    if (signal.aborted) return;
    const hits = byId("hit-list");
    hits.replaceChildren();
    byId("hit-count").textContent = data.items.length + " 条结果";
    for (const hit of data.items) {
      const item = node("li");
      const score = typeof hit.score === "number" ? " · 得分 " + hit.score.toFixed(3) : "";
      item.append(recordButton(hit.unit_id, hit.abstract || hit.overview || hit.content, hit.unit_id + score, item, loadRecord));
      hits.append(item);
    }
    const errors = byId("channel-errors");
    errors.hidden = !data.errors?.length;
    errors.textContent = (data.errors || []).map((e) => [e.channel, e.source, e.error_type, e.message].filter(Boolean).join(" · ")).join("\n");
    const trace = byId("trace-list");
    trace.replaceChildren();
    for (const [index, step] of (data.trajectory || []).entries()) {
      const item = node("li");
      item.append(
        node("span", (index + 1) + ". " + [step.stage, step.channel].filter(Boolean).join(" · "), "step-name"),
        node("span", step.candidate_count + " 个候选 · " + Number(step.cost_ms).toFixed(2) + " ms", "step-info"),
      );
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

export function resetBackend() {
  const layer = Number(byId("backend-layer").value);
  const dataset = {
    elasticsearch: st.backendConfig.indexes?.[layer] ?? st.backendConfig.index,
    milvus: st.backendConfig.collections?.[layer] ?? st.backendConfig.milvus_collection,
  }[st.view];
  byId("backend-scope").textContent = st.backendScope.replace("/", " / ") + (dataset ? " · " + dataset : "");
  st.backendQuery = byId("backend-filter").elements.query.value.trim();
  loadBackendPage(0);
}

export async function loadBackendRecord(src, id, row) {
  resetDetail(loadRecord);
  st.detailRequest = new AbortController();
  const signal = st.detailRequest.signal;
  const label = byId("backend-detail-label");
  const detail = byId("backend-detail");
  detail.hidden = true;
  row.classList.add("selected");
  label.textContent = "正在读取 " + id + "…";
  try {
    const data = await call(src, { id, scope: st.backendScope }, signal);
    if (signal.aborted) return;
    let value = data.text;
    if (!data.truncated) {
      try { value = JSON.stringify(JSON.parse(value), null, 2); } catch { /* plain text */ }
    }
    label.textContent = data.key + (data.truncated ? " · 前 64 KiB" : "");
    detail.querySelector("pre").textContent = value;
    detail.hidden = false;
  } catch (error) {
    if (!signal.aborted) label.textContent = "读取记录失败。" + error.message;
  }
}

export async function loadBackendPage(page) {
  const src = st.view;
  const signal = startResults("正在读取 " + BACKEND_NAMES[src] + "…");
  st.detailRequest?.abort();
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
  try {
    const data = await call(src, { offset: page * PAGE_SIZE, query: st.backendQuery, scope: st.backendScope }, signal);
    if (signal.aborted) return;
    st.backendPage = page;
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
        data.count + (src === "redis" ? " 条记录" : " 份文档") + " · 页码 " + (page + 1) + " / " + Math.max(1, Math.ceil(pageableCount / PAGE_SIZE));
    }
    previous.disabled = page === 0;
    next.disabled = data.next === null;
    status();
  } catch (error) {
    if (!signal.aborted) status(error.message, true);
  }
}

export function stopLogReads() {
  st.logRequest?.abort();
  clearTimeout(st.logTimer);
}

export async function readLogs(direction) {
  stopLogReads();
  st.logRequest = new AbortController();
  const signal = st.logRequest.signal;
  const params = new URLSearchParams();
  if (direction === "before" && st.logPage) params.set("before", st.logPage.start);
  if (direction === "after" && st.logPage) params.set("after", st.logPage.end);
  if (direction && st.logPage) params.set("file", st.logPage.file_id);
  const output = byId("log-output");
  const earlier = byId("log-earlier");
  earlier.disabled = true;
  let delay = 2000;
  let retry = true;
  try {
    const headers = { "X-Requested-With": "XMLHttpRequest" };
    if (IS_MCP && st.apiKey) headers.Authorization = "Bearer " + st.apiKey;
    const response = await fetch(API_BASE + "logs?" + params, { signal, credentials: "same-origin", headers });
    if (response.status === 404 || response.status === 405) { retry = false; throw new Error("当前来源尚无可读取的日志。"); }
    const data = await parseJsonSafe(response);
    if (!response.ok) throw new Error(extractErrorMessage(data, "读取日志失败 (" + response.status + ")。"));
    if (data === null) throw new Error("日志接口返回了非 JSON 内容。");
    if (signal.aborted) return;
    const MAX_LOG_CHARS = 512000;
    const utf8ByteLen = (str) => new TextEncoder().encode(str).length;
    const scrollTop = output.scrollTop;
    const scrollHeight = output.scrollHeight;
    const atBottom = scrollHeight - scrollTop - output.clientHeight < 24;
    const sameFile = st.logPage?.file_id === data.file_id;
    const progressed = data.end > data.start;
    if (sameFile && direction === "before" && data.end === st.logPage.start) {
      if (data.text) {
        output.prepend(document.createTextNode(data.text));
        st.logPage.start = data.start;
        if (output.textContent.length > MAX_LOG_CHARS) {
          const dropped = output.textContent.slice(MAX_LOG_CHARS);
          output.textContent = output.textContent.slice(0, MAX_LOG_CHARS);
          st.logPage.end = Math.max(st.logPage.start, st.logPage.end - utf8ByteLen(dropped));
        }
      } else st.logPage.start = data.start;
      output.scrollTop = scrollTop + output.scrollHeight - scrollHeight;
    } else if (sameFile && direction === "after" && data.start === st.logPage.end) {
      if (data.text) {
        output.append(document.createTextNode(data.text));
        st.logPage.end = data.end;
        if (output.textContent.length > MAX_LOG_CHARS) {
          const cutIdx = output.textContent.length - MAX_LOG_CHARS;
          const dropped = output.textContent.slice(0, cutIdx);
          output.textContent = output.textContent.slice(cutIdx);
          st.logPage.start = Math.min(st.logPage.end, st.logPage.start + utf8ByteLen(dropped));
        }
      } else st.logPage.end = data.end;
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
      st.logPage = { ...data, start: startByte };
      output.scrollTop = output.scrollHeight;
    }
    const finished = data.task_active === false && st.logPage.end >= data.size;
    byId("log-range").textContent = data.size
      ? (st.logPage.start === 0 ? "从文件开头 · " : "可加载更早日志 · ") +
        (st.logPage.end - st.logPage.start).toLocaleString() + " / " + data.size.toLocaleString() + " 字节" + (finished ? "（任务已结束）" : "")
      : "日志为空。";
    if (st.logPage.end < data.size && progressed) delay = 0;
    if (finished) { retry = false; st.followLogs = false; byId("log-follow")?.setAttribute("aria-pressed", "false"); }
    status();
  } catch (error) {
    if (!signal.aborted) status(error.message, true);
  } finally {
    if (!signal.aborted) {
      earlier.disabled = !st.logPage?.start;
      if (st.followLogs && retry) st.logTimer = setTimeout(() => readLogs("after"), delay);
    }
  }
}
