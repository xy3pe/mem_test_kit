// Execution logs streaming and live backend diagnostics (ES Search / Redis / ES / Milvus) for Memory Inspector.
import { extractErrorMessage } from "../core/api.js";
import { el, escapeHTML } from "../core/dom.js";
import { BACKEND_LABELS, BACKEND_NAMES, RECORD_PAGE_SIZE } from "./inspector-helpers.js";
import { renderUnitRecordInto } from "./inspector-render.js";

export function renderModeAndDiagnostics(ctx) {
  const { dom, st, switchTab } = ctx;
  const { modePill, diagSlot } = dom;
  const cfg = st.backendConfig;
  if (cfg?.pending || cfg?.unavailable) {
    modePill.className = "mi-mode-pill is-snapshot";
    modePill.textContent = "记忆快照";
    modePill.title = diagSlot.textContent = cfg.pending ? "正在检查后端…" : "无法获取后端状态";
    return;
  }
  if (!cfg) {
    const entry = ctx.entryById?.get(dom.taskSel.value);
    if (entry?.status === "running" || entry?.status === "queued") {
      modePill.className = "mi-mode-pill is-live";
      modePill.textContent = "● 运行中";
      modePill.title = "任务运行中：对话样本完成历史构建后自动出现，题目答完后自动刷新（约 15 秒）";
      diagSlot.innerHTML = `<span class="mi-diag-offline" title="选择已完成构建的对话样本后可查看在线 Redis / ES / Milvus">○ 等待历史构建</span>`;
      return;
    }
    modePill.className = "mi-mode-pill is-snapshot";
    modePill.textContent = "○ 离线快照";
    modePill.title = "仅可查看离线记忆快照、关联题目与执行日志";
    diagSlot.innerHTML = `<span class="mi-diag-offline" title="当前任务无在线存储后端">○ 底层离线</span>`;
    return;
  }
  const isLive = cfg.mode === "live";
  const offlineList = cfg.backends_offline || [];
  if (isLive) {
    modePill.className = "mi-mode-pill is-live";
    modePill.textContent = "● 实时模式";
    modePill.title =
      "外部后端在线，可查离线快照、关联题目、执行日志及在线 Redis / ES / Milvus" +
      (offlineList.length ? `（离线：${offlineList.join(" / ")}）` : "");
  } else if (cfg.ephemeral_recycled) {
    modePill.className = "mi-mode-pill is-snapshot";
    modePill.textContent = "○ 离线快照";
    modePill.title = "临时容器已回收，可完整检索离线记忆快照、关联题目与执行日志";
  } else {
    modePill.className = "mi-mode-pill is-snapshot";
    modePill.textContent = "○ 离线快照";
    modePill.title = "当前任务后端端口未在线，可完整检索离线记忆快照、关联题目与执行日志";
  }

  const liveItems = [];
  if (cfg.elasticsearch) liveItems.push(["search", "ES 全文试查"]);
  for (const b of ["redis", "elasticsearch", "milvus"]) {
    if (cfg[b]) liveItems.push([b, BACKEND_NAMES[b]]);
  }
  if (!liveItems.length) {
    const reason = cfg.ephemeral_recycled
      ? "临时容器已回收，Redis / ES / Milvus 探针已关闭"
      : "当前任务后端端口未在线，仅支持离线检视";
    diagSlot.innerHTML = `<span class="mi-diag-offline" title="${escapeHTML(reason)}">○ 底层离线${cfg.ephemeral_recycled ? "（容器已回收）" : ""}</span>`;
    return;
  }
  const inDiag = ["search", "redis", "elasticsearch", "milvus"].includes(st.activeTab);
  const curLabel = inDiag ? liveItems.find(([k]) => k === st.activeTab)?.[1] || "底层诊断" : "底层诊断";
  diagSlot.innerHTML = `
    <details class="mi-diag-menu${inDiag ? " is-active" : ""}" id="mi-diag-menu">
      <summary><i class="mi-dot-live" aria-hidden="true"></i>${escapeHTML(curLabel)} ▾</summary>
      <div class="mi-diag-pop">
        ${liveItems
          .map(([k, label]) => `<button type="button" data-mi-diag="${k}" aria-pressed="${String(st.activeTab === k)}">${escapeHTML(label)}</button>`)
          .join("")}
      </div>
    </details>`;
  diagSlot.querySelectorAll("[data-mi-diag]").forEach((b) => {
    b.onclick = () => {
      const menu = diagSlot.querySelector("#mi-diag-menu");
      if (menu) menu.open = false;
      switchTab(b.dataset.miDiag);
    };
  });
}

export async function readLogs(ctx, direction) {
  const { dom, st, isCurrent, stopLogs } = ctx;
  const { taskSel, logOutput, logRange, logEarlier, logFollowBtn } = dom;
  stopLogs();
  st.logCtrl = new AbortController();
  const signal = st.logCtrl.signal;
  const qp = new URLSearchParams();
  if (direction === "before" && st.logPageData) qp.set("before", st.logPageData.start);
  if (direction === "after" && st.logPageData) qp.set("after", st.logPageData.end);
  if (direction && st.logPageData) qp.set("file", st.logPageData.file_id);
  logEarlier.disabled = true;
  let delay = 2000;
  let retry = true;
  const storePart = st.activeStoreId || "logs-only";
  try {
    const res = await fetch(
      `/api/explorer/${encodeURIComponent(taskSel.value)}/${encodeURIComponent(storePart)}/logs?${qp}`,
      { signal, credentials: "same-origin", headers: { "X-Requested-With": "XMLHttpRequest" } },
    );
    if (res.status === 404 || res.status === 405) {
      retry = false;
      throw new Error("当前任务尚无可读取的执行日志。");
    }
    const rawText = await res.text();
    let data = null;
    try { data = rawText ? JSON.parse(rawText) : null; } catch { data = null; }
    if (!res.ok) throw new Error(extractErrorMessage(data, `读取日志失败 (${res.status})`));
    if (!data) throw new Error("日志接口返回了非 JSON 内容");
    if (signal.aborted || !isCurrent()) return;

    const MAX_LOG_CHARS = 262144;
    const sameFile = st.logPageData?.file_id === data.file_id;
    const progressed = data.end > data.start;
    if (sameFile && direction === "before" && data.end === st.logPageData.start) {
      const prevH = logOutput.scrollHeight;
      const prevTop = logOutput.scrollTop;
      if (data.text) logOutput.prepend(document.createTextNode(data.text));
      if (logOutput.textContent.length > MAX_LOG_CHARS) {
        logOutput.textContent = logOutput.textContent.slice(0, MAX_LOG_CHARS);
      }
      st.logPageData.start = data.start;
      logOutput.scrollTop = prevTop + logOutput.scrollHeight - prevH;
    } else if (sameFile && direction === "after" && data.start === st.logPageData.end) {
      const atBottom = logOutput.scrollHeight - logOutput.scrollTop - logOutput.clientHeight < 24;
      if (data.text) logOutput.append(document.createTextNode(data.text));
      if (logOutput.textContent.length > MAX_LOG_CHARS) {
        logOutput.textContent = logOutput.textContent.slice(-MAX_LOG_CHARS);
      }
      st.logPageData.end = data.end;
      if (atBottom) logOutput.scrollTop = logOutput.scrollHeight;
    } else {
      const txt = data.text || "";
      logOutput.textContent = txt.length > MAX_LOG_CHARS ? txt.slice(-MAX_LOG_CHARS) : txt;
      st.logPageData = { ...data };
      logOutput.scrollTop = logOutput.scrollHeight;
    }
    const finished = data.task_active === false && st.logPageData.end >= data.size;
    logRange.textContent = data.size
      ? `${st.logPageData.start === 0 ? "从文件开头 · " : "可加载更早日志 · "}${(st.logPageData.end - st.logPageData.start).toLocaleString()} / ${data.size.toLocaleString()} 字节${finished ? "（任务已结束）" : ""}`
      : "日志为空。";
    if (st.logPageData.end < data.size && progressed) delay = 0;
    if (finished) {
      retry = false;
      st.followLogs = false;
      logFollowBtn.setAttribute("aria-pressed", "false");
    }
  } catch (err) {
    if (!signal.aborted && isCurrent()) logRange.textContent = err.message;
  } finally {
    if (!signal.aborted && isCurrent()) {
      logEarlier.disabled = !st.logPageData?.start;
      if (st.followLogs && retry) st.logTimer = setTimeout(() => readLogs(ctx, "after"), delay);
    }
  }
}

export function renderDiagnosticView(ctx, mode) {
  const { dom, st, isCurrent, callExplorer } = ctx;
  const { diagPane } = dom;
  diagPane.replaceChildren();
  if (!st.backendConfig || !st.activeScope) {
    diagPane.append(el("div", "当前存储后端未在线，无法使用底层实时诊断。", "mi-empty-col"));
    return;
  }
  if (mode === "search") {
    diagPane.innerHTML = `
      <div class="mi-diag-split">
        <div class="mi-list-col">
          <div class="mi-col-head">
            <div class="mi-col-head-row"><strong>ES 全文试查</strong><span class="muted">仅查在线 Elasticsearch L2 索引</span></div>
            <form id="mi-es-form" class="mi-rec-search-form">
              <input id="mi-es-q" type="search" required placeholder="输入要试查的关键词…">
              <input id="mi-es-k" type="number" min="1" max="50" value="10" class="mi-topk-inp" aria-label="Top K">
              <button type="submit" class="btn-sm primary">试查</button>
            </form>
          </div>
          <div id="mi-es-hits" class="mi-col-scroll"><div class="mi-empty-col">输入关键词后点击试查。</div></div>
        </div>
        <div id="mi-es-detail" class="mi-inspector-col"><div class="mi-empty-col">点击左侧命中项查看详情。</div></div>
      </div>`;
    const form = diagPane.querySelector("#mi-es-form");
    const hitsEl = diagPane.querySelector("#mi-es-hits");
    const detEl = diagPane.querySelector("#mi-es-detail");
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      const q = diagPane.querySelector("#mi-es-q").value.trim();
      const top_k = Number(diagPane.querySelector("#mi-es-k").value) || 10;
      if (!q) return;
      st.diagCtrl?.abort();
      st.diagDetCtrl?.abort();
      st.diagCtrl = new AbortController();
      const signal = st.diagCtrl.signal;
      hitsEl.replaceChildren(el("div", "正在试查…", "mi-empty-col"));
      try {
        const data = await callExplorer("search", { context: { scope: st.activeScope }, query: q, top_k, with_trajectory: true }, signal);
        if (signal.aborted || !isCurrent()) return;
        hitsEl.replaceChildren();
        if (!data.items?.length) {
          hitsEl.append(el("div", "无匹配结果。", "mi-empty-col"));
          return;
        }
        for (const h of data.items) {
          const b = el("button", "", "mi-rec-card");
          b.type = "button";
          b.append(
            el("div", h.abstract || h.overview || h.content || "（空内容）", "mi-rec-preview"),
            el("div", `${h.unit_id}${typeof h.score === "number" ? ` · 得分 ${h.score.toFixed(3)}` : ""}`, "muted"),
          );
          b.onclick = async () => {
            st.diagDetCtrl?.abort();
            st.diagDetCtrl = new AbortController();
            const dSignal = st.diagDetCtrl.signal;
            detEl.replaceChildren(el("div", "正在读取记忆…", "mi-empty-col"));
            try {
              const rec = await callExplorer("get", { scope: st.activeScope, unit_id: h.unit_id }, dSignal);
              if (dSignal.aborted || !isCurrent()) return;
              renderUnitRecordInto(detEl, rec);
            } catch (e) {
              if (!dSignal.aborted && isCurrent()) detEl.replaceChildren(el("div", e.message, "mi-empty-col is-error"));
            }
          };
          hitsEl.append(b);
        }
      } catch (err) {
        if (!signal.aborted && isCurrent()) hitsEl.replaceChildren(el("div", err.message, "mi-empty-col is-error"));
      }
    };
    return;
  }

  const [title, , placeholder, action] = BACKEND_LABELS[mode];
  const scopeStr = `${st.activeScope.org}/${st.activeScope.user}`;
  diagPane.innerHTML = `
    <div class="mi-diag-split">
      <div class="mi-list-col">
        <div class="mi-col-head">
          <div class="mi-col-head-row">
            <strong>${escapeHTML(title)}</strong>
            ${mode !== "redis" ? `<select id="mi-bk-layer" class="mi-tier-select" aria-label="索引层级"><option value="0">L0 摘要</option><option value="1">L1 概览</option><option value="2" selected>L2 正文</option></select>` : ""}
          </div>
          <form id="mi-bk-form" class="mi-rec-search-form">
            <input id="mi-bk-q" type="search" placeholder="${escapeHTML(placeholder)}">
            <button type="submit" class="btn-sm primary">${escapeHTML(action)}</button>
          </form>
        </div>
        <div id="mi-bk-rows" class="mi-col-scroll"></div>
        <div id="mi-bk-pager" class="mi-pager"></div>
      </div>
      <div id="mi-bk-detail" class="mi-inspector-col"><div class="mi-empty-col">点击左侧记录 ID 查看原始存储内容。</div></div>
    </div>`;
  const rowsEl = diagPane.querySelector("#mi-bk-rows");
  const pagerEl = diagPane.querySelector("#mi-bk-pager");
  const detEl = diagPane.querySelector("#mi-bk-detail");
  const layerSel = diagPane.querySelector("#mi-bk-layer");

  async function loadBk(page) {
    st.diagCtrl?.abort();
    st.diagDetCtrl?.abort();
    st.diagCtrl = new AbortController();
    const signal = st.diagCtrl.signal;
    rowsEl.replaceChildren(el("div", `正在读取 ${BACKEND_NAMES[mode]}…`, "mi-empty-col"));
    const payload = {
      offset: page * RECORD_PAGE_SIZE,
      query: diagPane.querySelector("#mi-bk-q").value.trim(),
      scope: scopeStr,
    };
    if (layerSel) payload.layer = Number(layerSel.value);
    try {
      const data = await callExplorer(mode, payload, signal);
      if (signal.aborted || !isCurrent()) return;
      rowsEl.replaceChildren();
      if (!data.items?.length) {
        rowsEl.append(el("div", "没有匹配的存储记录。", "mi-empty-col"));
      } else {
        for (const item of data.items) {
          const b = el("button", "", "mi-rec-card");
          b.type = "button";
          b.append(el("code", item.id), item.score != null ? el("span", `得分 ${item.score.toFixed(3)}`, "muted") : "");
          b.onclick = async () => {
            st.diagDetCtrl?.abort();
            st.diagDetCtrl = new AbortController();
            const dSignal = st.diagDetCtrl.signal;
            detEl.replaceChildren(el("div", `正在读取 ${item.id}…`, "mi-empty-col"));
            try {
              const p = { id: item.id, scope: scopeStr };
              if (layerSel) p.layer = Number(layerSel.value);
              const rec = await callExplorer(mode, p, dSignal);
              if (dSignal.aborted || !isCurrent()) return;
              let val = rec.text || "";
              if (!rec.truncated) {
                try { val = JSON.stringify(JSON.parse(val), null, 2); } catch { /* plain text */ }
              }
              detEl.replaceChildren(
                el("div", `${rec.key}${rec.truncated ? " · 前 64 KiB" : ""}`, "mi-diag-det-head"),
                el("pre", val, "mi-pre mi-pre-pad"),
              );
            } catch (e) {
              if (!dSignal.aborted && isCurrent()) detEl.replaceChildren(el("div", e.message, "mi-empty-col is-error"));
            }
          };
          rowsEl.append(b);
        }
      }
      pagerEl.replaceChildren(el("span", mode === "milvus" ? `第 ${page + 1} 页` : `共 ${data.count} 条 · 第 ${page + 1} 页`, "muted"));
      const btns = el("div", "", "mi-pager-btns");
      const prev = el("button", "‹");
      prev.type = "button";
      prev.disabled = page === 0;
      prev.onclick = () => loadBk(page - 1);
      const next = el("button", "›");
      next.type = "button";
      next.disabled = data.next === null;
      next.onclick = () => loadBk(page + 1);
      btns.append(prev, next);
      pagerEl.append(btns);
    } catch (err) {
      if (!signal.aborted && isCurrent()) rowsEl.replaceChildren(el("div", err.message, "mi-empty-col is-error"));
    }
  }
  diagPane.querySelector("#mi-bk-form").onsubmit = (ev) => { ev.preventDefault(); loadBk(0); };
  if (layerSel) layerSel.onchange = () => loadBk(0);
  loadBk(0);
}
