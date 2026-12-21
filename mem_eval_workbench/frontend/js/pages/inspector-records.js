// Memory Snapshot (Records) middle column shell, list rendering, and pagination loader for Memory Inspector.
import { el } from "../core/dom.js";
import {
  appendHighlighted,
  RECALLED_PAGE_SIZE,
  RECORD_PAGE_SIZE,
  shortId,
  shortTime,
  TIER_LABELS,
  TIER_SHORT,
} from "./inspector-helpers.js";

export function renderRecordsMiddleShell(ctx) {
  const { dom, st, switchTab, renderRecordListItems, loadRecords } = ctx;
  const { listCol } = dom;
  listCol.replaceChildren();

  if (st.verifyCtx) {
    const banner = el("div", "", "mi-verify-banner");
    const top = el("div", "", "mi-verify-top");
    const backBtn = el("button", "← 返回题目", "btn-sm mi-back-btn");
    backBtn.type = "button";
    backBtn.onclick = () => {
      st.activeQueryId = st.verifyCtx.queryId;
      st.rightUnitContext = null;
      switchTab("questions");
    };
    const ctxSpan = el("div", "", "mi-verify-ctx");
    ctxSpan.append(el("span", "核查 "), el("code", st.verifyCtx.queryId));
    if (st.verifyCtx.refText) {
      const shortRef = st.verifyCtx.refText.length > 42 ? st.verifyCtx.refText.slice(0, 41) + "…" : st.verifyCtx.refText;
      ctxSpan.append(el("span", " · ", "muted"), el("strong", shortRef));
    }
    const closeBtn = el("button", "×", "mi-icon-close");
    closeBtn.type = "button";
    closeBtn.title = "关闭核查条";
    closeBtn.onclick = () => {
      st.verifyCtx = null;
      renderRecordsMiddleShell(ctx);
      renderRecordListItems();
    };
    top.append(backBtn, ctxSpan, closeBtn);
    banner.append(top);

    if (st.verifyCtx.keywords?.length) {
      const chips = el("div", "", "mi-verify-chips");
      for (const kw of st.verifyCtx.keywords) {
        const c = el("button", kw, "mi-chip-btn");
        c.type = "button";
        c.setAttribute("aria-pressed", String(st.recordQuery.toLowerCase() === kw.toLowerCase()));
        c.onclick = () => {
          st.recordQuery = kw;
          st.recordOffset = 0;
          st.recordScopeMode = "all";
          renderRecordsMiddleShell(ctx);
          loadRecords(0, { autoSelectFirst: true });
        };
        chips.append(c);
      }
      const allC = el("button", "全部快照", "mi-chip-btn");
      allC.type = "button";
      allC.setAttribute("aria-pressed", String(!st.recordQuery));
      allC.onclick = () => {
        st.recordQuery = "";
        st.recordOffset = 0;
        st.recordScopeMode = "all";
        renderRecordsMiddleShell(ctx);
        loadRecords(0, { autoSelectFirst: true });
      };
      chips.append(allC);
      banner.append(chips);
    }
    listCol.append(banner);
  }

  const head = el("div", "", "mi-col-head");
  const form = el("form", "", "mi-rec-search-form");
  const qInp = el("input");
  qInp.type = "search";
  qInp.id = "mi-rec-query";
  qInp.placeholder = "离线搜 L0 / L1 / 全文 / 标签 / 时间 / ID…";
  qInp.value = st.recordQuery;
  const goBtn = el("button", "搜索", "btn-sm primary");
  goBtn.type = "submit";
  form.append(qInp, goBtn);
  if (st.recordQuery) {
    const clr = el("button", "清空", "btn-sm");
    clr.type = "button";
    clr.onclick = () => {
      st.recordQuery = "";
      st.recordOffset = 0;
      renderRecordsMiddleShell(ctx);
      if (st.recordScopeMode === "recalled") renderRecordListItems();
      else loadRecords(0, { autoSelectFirst: true });
    };
    form.append(clr);
  }
  form.onsubmit = (ev) => {
    ev.preventDefault();
    st.recordQuery = qInp.value.trim();
    st.recordOffset = 0;
    renderRecordsMiddleShell(ctx);
    if (st.recordScopeMode === "recalled") renderRecordListItems();
    else loadRecords(0, { autoSelectFirst: true });
  };

  const focusedQ = (st.sampleQuestions?.items || []).find((q) => q.query_id === st.activeQueryId) || null;
  const recalledList = focusedQ?.retrieved_contexts || [];
  if (st.recordScopeMode === "recalled" && (!focusedQ || !recalledList.length)) {
    st.recordScopeMode = "all";
  }

  const tierSel = el("select", "", "mi-tier-select");
  tierSel.id = "mi-rec-tier";
  tierSel.setAttribute("aria-label", "按记忆层级过滤");
  tierSel.hidden = st.recordScopeMode === "recalled";
  for (const [val, label] of TIER_LABELS) {
    const cnt = st.recordData?.tier_counts?.[val];
    const text = typeof cnt === "number" ? `${label} (${cnt})` : label;
    const o = new Option(text, val);
    if (val === st.recordTier) o.selected = true;
    tierSel.add(o);
  }
  tierSel.onchange = () => {
    st.recordTier = tierSel.value;
    st.recordOffset = 0;
    if (st.recordScopeMode !== "all") {
      st.recordScopeMode = "all";
      renderRecordsMiddleShell(ctx);
    }
    loadRecords(0, { autoSelectFirst: true });
  };
  form.append(tierSel);
  head.append(form);

  const subRow = el("div", "", "mi-col-head-row");
  const countEl = el("span", "正在读取快照…", "muted");
  countEl.id = "mi-rec-count";
  if (focusedQ && recalledList.length > 0) {
    const modePills = el("div", "", "mi-seg-pills");
    const allCount = typeof st.recordData?.total_count === "number" ? st.recordData.total_count : (st.sampleQuestions?.snapshot_unit_count ?? "");
    for (const [k, label] of [
      ["recalled", `本题召回 (${recalledList.length})`],
      ["all", `全部记忆${allCount !== "" ? ` (${allCount})` : ""}`],
    ]) {
      const b = el("button", label);
      b.type = "button";
      b.setAttribute("aria-pressed", String(st.recordScopeMode === k));
      b.onclick = () => {
        st.recordScopeMode = k;
        renderRecordsMiddleShell(ctx);
        if (k === "all") loadRecords(0, { preserveRight: true });
        else renderRecordListItems();
      };
      modePills.append(b);
    }
    subRow.append(modePills, countEl);
  } else {
    subRow.append(countEl);
  }
  head.append(subRow);
  const qCount = st.sampleQuestions?.count || 0;
  if (st.recordScopeMode === "all" && qCount > 1) {
    head.append(el("div", `当前样本共关联 ${qCount} 道题，「全部记忆」展示该对话样本共享的落库快照。`, "mi-shared-hint"));
  }
  listCol.append(head);

  const listBody = el("div", "", "mi-col-scroll");
  listBody.id = "mi-rec-list";
  const pager = el("div", "", "mi-pager");
  pager.id = "mi-rec-pager";
  pager.hidden = true;
  listCol.append(listBody, pager);
}

export function renderRecordListItems(ctx) {
  const { dom, st, syncUrl, loadAndRenderUnitDetail, loadRecords } = ctx;
  const { listCol } = dom;
  const listBody = listCol.querySelector("#mi-rec-list");
  const countEl = listCol.querySelector("#mi-rec-count");
  const pager = listCol.querySelector("#mi-rec-pager");
  const tierSel = listCol.querySelector("#mi-rec-tier");
  if (!listBody) return;

  const focusedQ = (st.sampleQuestions?.items || []).find((q) => q.query_id === st.activeQueryId) || null;
  if (st.recordScopeMode === "recalled" && (!focusedQ || !(focusedQ.retrieved_contexts || []).length)) {
    st.recordScopeMode = "all";
  }
  if (st.recordScopeMode === "recalled" && focusedQ) {
    const ctxs = focusedQ.retrieved_contexts || [];
    const tokens = st.recordQuery.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const filteredCtxs = tokens.length
      ? ctxs.filter((c) => {
          const hay = `${c.unit_id || ""} ${c.content || ""} ${c.speaker || ""} ${c.timestamp || ""}`.toLowerCase();
          return tokens.every((tok) => hay.includes(tok));
        })
      : ctxs;
    if (countEl) countEl.textContent = `本题召回 ${filteredCtxs.length} / ${ctxs.length} 条`;
    listBody.replaceChildren();
    if (!filteredCtxs.length) {
      pager.hidden = true;
      listBody.append(el("div", "当前关键词未命中本题召回列表。", "mi-empty-col"));
      return;
    }
    const pageKey = `${focusedQ.query_id}|${st.recordQuery}`;
    if (st.recalledPageKey !== pageKey) {
      st.recalledPageKey = pageKey;
      st.recalledPage = 0;
    }
    const totalPages = Math.max(1, Math.ceil(filteredCtxs.length / RECALLED_PAGE_SIZE));
    const curPage = Math.max(0, Math.min(st.recalledPage || 0, totalPages - 1));
    st.recalledPage = curPage;
    const start = curPage * RECALLED_PAGE_SIZE;
    const pageItems = filteredCtxs.slice(start, start + RECALLED_PAGE_SIZE);
    for (const c of pageItems) {
      const canOpen = Boolean(c.unit_id && c.exists_in_snapshot);
      const active = c.unit_id && c.unit_id === st.selectedRecordId;
      const card = el("button", "", "mi-rec-card is-recalled" + (active ? " is-active" : ""));
      card.type = "button";
      card.disabled = !canOpen;
      const prevEl = el("div", "", "mi-rec-preview");
      appendHighlighted(prevEl, c.content || "（无内容预览）", st.recordQuery);
      const meta = el("div", "", "mi-rec-meta");
      meta.append(el("span", `#${focusedQ.index || "?"} 召回 #${c.rank ?? "—"}${c.is_gold ? " ★" : ""}`, "mi-badge " + (c.is_gold ? "is-pass" : "is-accent")));
      if (typeof c.score === "number") meta.append(el("span", c.score.toFixed(3), "muted"));
      if (c.timestamp) meta.append(el("span", shortTime(c.timestamp), "muted"));
      if (c.unit_id) meta.append(el("code", shortId(c.unit_id), "mi-rec-id"));
      card.append(prevEl, meta);
      if (canOpen) {
        card.onclick = () => {
          st.selectedRecordId = c.unit_id;
          syncUrl();
          renderRecordListItems(ctx);
          loadAndRenderUnitDetail(c.unit_id, {
            fromQuestion: { unitId: c.unit_id, fromQuestionId: focusedQ.query_id, fromQuestionIndex: focusedQ.index, ctx: c, ctxs },
          });
        };
      }
      listBody.append(card);
    }
    pager.hidden = filteredCtxs.length <= RECALLED_PAGE_SIZE;
    if (!pager.hidden) {
      pager.replaceChildren(el("span", `${start + 1}–${start + pageItems.length} / ${filteredCtxs.length}`, "muted"));
      const btns = el("div", "", "mi-pager-btns");
      const pBtn = el("button", "‹");
      pBtn.type = "button";
      pBtn.disabled = curPage === 0;
      pBtn.onclick = () => { st.recalledPage = curPage - 1; renderRecordListItems(ctx); listBody.scrollTop = 0; };
      const nBtn = el("button", "›");
      nBtn.type = "button";
      nBtn.disabled = curPage >= totalPages - 1;
      nBtn.onclick = () => { st.recalledPage = curPage + 1; renderRecordListItems(ctx); listBody.scrollTop = 0; };
      btns.append(pBtn, el("span", `${curPage + 1}/${totalPages}`), nBtn);
      pager.append(btns);
    }
    return;
  }

  if (!st.recordData) return;

  if (tierSel && st.recordData.tier_counts) {
    for (const o of tierSel.options) {
      const base = TIER_LABELS.find(([k]) => k === o.value)?.[1] || o.value;
      const cnt = st.recordData.tier_counts[o.value] ?? 0;
      o.textContent = `${base} (${cnt})`;
    }
  }
  if (countEl) {
    countEl.textContent = st.recordQuery
      ? `命中 ${st.recordData.count} / ${st.recordData.total_count} 条`
      : `共 ${st.recordData.count} 条记忆`;
  }
  listBody.replaceChildren();
  const items = st.recordData.items || [];
  if (!items.length) {
    listBody.append(
      el("div", st.recordQuery ? `未命中「${st.recordQuery}」——可点击上方其它快捷词或缩短关键词。` : "当前层级下没有记忆记录。", "mi-empty-col"),
    );
    pager.hidden = true;
    return;
  }

  const recalledByUnit = new Map();
  if (focusedQ) {
    for (const c of focusedQ.retrieved_contexts || []) {
      if (c.unit_id && !recalledByUnit.has(c.unit_id)) {
        recalledByUnit.set(c.unit_id, { qIndex: focusedQ.index, rank: c.rank, isGold: Boolean(c.is_gold) });
      }
    }
  }

  for (const rec of items) {
    const active = rec.id === st.selectedRecordId;
    const hitInfo = recalledByUnit.get(rec.id) || null;
    const card = el("button", "", "mi-rec-card" + (active ? " is-active" : "") + (hitInfo ? " is-recalled" : ""));
    card.type = "button";
    const preview = rec.layers?.l0 || rec.layers?.l1 || rec.segments?.map((p) => p.content).join(" ") || "（空内容）";
    const prevEl = el("div", "", "mi-rec-preview");
    appendHighlighted(prevEl, preview, st.recordQuery);

    const meta = el("div", "", "mi-rec-meta");
    meta.append(el("span", TIER_SHORT[rec.tier] || rec.tier || "—", "mi-badge"));
    if (hitInfo) {
      const tagTxt = `${hitInfo.qIndex ? `#${hitInfo.qIndex} ` : ""}召回 #${hitInfo.rank ?? "—"}${hitInfo.isGold ? " ★" : ""}`;
      meta.append(el("span", tagTxt, "mi-badge " + (hitInfo.isGold ? "is-pass" : "is-accent")));
    }
    const temp = rec.temporal && typeof rec.temporal === "object" ? rec.temporal : {};
    const tVal = temp.t_event || temp.event_time || temp.occurred_at || temp.t_ingest || temp.created_at;
    if (tVal) meta.append(el("span", shortTime(tVal), "muted"));
    meta.append(el("code", shortId(rec.id), "mi-rec-id"));

    card.append(prevEl, meta);
    card.onclick = () => {
      st.selectedRecordId = rec.id;
      syncUrl();
      renderRecordListItems(ctx);
      const backQ = focusedQ
        ? { unitId: rec.id, fromQuestionId: focusedQ.query_id, fromQuestionIndex: focusedQ.index, ctx: hitInfo ? { rank: hitInfo.rank, is_gold: hitInfo.isGold } : null, ctxs: [] }
        : null;
      loadAndRenderUnitDetail(rec.id, { fromQuestion: backQ });
    };
    listBody.append(card);
  }

  const totalPages = Math.max(1, Math.ceil(st.recordData.count / RECORD_PAGE_SIZE));
  const curPage = Math.floor(st.recordOffset / RECORD_PAGE_SIZE);
  pager.hidden = st.recordData.count <= RECORD_PAGE_SIZE;
  pager.replaceChildren(
    el("span", `${st.recordOffset + 1}–${st.recordOffset + items.length} / ${st.recordData.count}`, "muted"),
  );
  const btns = el("div", "", "mi-pager-btns");
  const pBtn = el("button", "‹");
  pBtn.type = "button";
  pBtn.disabled = st.recordOffset === 0;
  pBtn.onclick = () => loadRecords(Math.max(0, st.recordOffset - RECORD_PAGE_SIZE), { autoSelectFirst: true });
  const nBtn = el("button", "›");
  nBtn.type = "button";
  nBtn.disabled = st.recordOffset + items.length >= st.recordData.count;
  nBtn.onclick = () => loadRecords(st.recordOffset + RECORD_PAGE_SIZE, { autoSelectFirst: true });
  btns.append(pBtn, el("span", `${curPage + 1}/${totalPages}`), nBtn);
  pager.append(btns);
}

export async function loadRecords(ctx, targetOffset, { autoSelectFirst = false, preferredUnitId = "", preserveRight = false, firstPage = null } = {}) {
  const { dom, st, isCurrent, callExplorer, syncUrl, loadAndRenderUnitDetail } = ctx;
  if (!st.activeScope) return;
  st.listCtrl?.abort();
  st.listCtrl = new AbortController();
  const signal = st.listCtrl.signal;
  const countEl = dom.listCol.querySelector("#mi-rec-count");
  if (countEl) countEl.textContent = "正在读取快照…";
  const payload = { scope: st.activeScope, offset: targetOffset, limit: RECORD_PAGE_SIZE };
  if (st.recordTier) payload.filters = { field: "tier", op: "eq", value: st.recordTier };
  if (st.recordQuery) payload.query = st.recordQuery;
  try {
    const data = await (firstPage || callExplorer("list", payload, signal));
    if (signal.aborted || !isCurrent()) return;
    if (targetOffset > 0 && data.items.length === 0 && data.count > 0) {
      await loadRecords(ctx, Math.max(0, Math.floor((data.count - 1) / RECORD_PAGE_SIZE) * RECORD_PAGE_SIZE), { autoSelectFirst, preserveRight });
      return;
    }
    st.recordOffset = targetOffset;
    st.recordData = data;
    if (typeof data.total_count === "number") {
      dom.badgeR.textContent = String(data.total_count);
      dom.badgeR.hidden = false;
    }
    if (preferredUnitId) {
      st.selectedRecordId = preferredUnitId;
      syncUrl();
      renderRecordListItems(ctx);
      await loadAndRenderUnitDetail(preferredUnitId);
    } else if (preserveRight) {
      st.selectedRecordId = "";
      renderRecordListItems(ctx);
    } else if (autoSelectFirst || !st.selectedRecordId || !data.items.some((i) => i.id === st.selectedRecordId)) {
      if (data.items.length) {
        st.selectedRecordId = data.items[0].id;
        renderRecordListItems(ctx);
        await loadAndRenderUnitDetail(st.selectedRecordId);
      } else {
        st.selectedRecordId = "";
        renderRecordListItems(ctx);
        dom.inspectorCol.replaceChildren(el("div", "左侧无匹配记忆记录，可更换关键词或清空筛选。", "mi-empty-col"));
      }
    } else {
      renderRecordListItems(ctx);
    }
  } catch (err) {
    if (!signal.aborted && isCurrent() && countEl) {
      countEl.textContent = `读取失败：${err.message}`;
    }
  }
}
