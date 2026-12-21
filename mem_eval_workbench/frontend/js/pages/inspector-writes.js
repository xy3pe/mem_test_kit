// Write Trace ("写入明细") tab: raw conversation turns vs persisted memory units & observer logs.
import { copyText, el } from "../core/dom.js";
import {
  appendHighlighted, LIFECYCLE_SHORT, printable, RECORD_PAGE_SIZE, shortId, shortTime, TIER_SHORT,
} from "./inspector-helpers.js";

const WRITE_STATUS_PILLS = [
  ["all", "全部"],
  ["persisted", "已落库"],
  ["unmapped", "未产出"],
  ["rejected", "写入拒收"],
  ["gold", "本题金标"],
];

function activeQuestionGoldFilters(st) {
  const qObj = (st.sampleQuestions?.items || []).find((x) => x.query_id === st.activeQueryId) || null;
  const goldItems = qObj?.evidence_check?.gold_items || [];
  const eids = [];
  const sids = [];
  for (const gi of goldItems) {
    if (gi.event_id) {
      if (!eids.includes(gi.event_id)) eids.push(gi.event_id);
    } else if ((gi.kind === "session" || !gi.event_id) && gi.session_id && !sids.includes(gi.session_id)) {
      sids.push(gi.session_id);
    }
  }
  return { gold_event_ids: eids, gold_session_ids: sids };
}

function writeStatusBadge(item) {
  if (item.status === "rejected") return el("span", "写入拒收", "mi-badge is-fail");
  if (item.status === "persisted") {
    const cnt = item.persisted_units?.length || item.unit_ids?.length || 0;
    return el("span", `产出 ${cnt} 条`, "mi-badge is-pass");
  }
  return el("span", "未产出", "mi-badge is-warn");
}

function itemKey(item) {
  return item?.event_id || (item?.seq != null ? `#${item.seq}` : "");
}

export function renderWritesMiddleShell(ctx) {
  const { dom, st } = ctx;
  const { listCol } = dom;
  listCol.replaceChildren();

  const head = el("div", "", "mi-col-head");
  const form = el("form", "", "mi-rec-search-form");
  const qInp = el("input");
  qInp.type = "search";
  qInp.id = "mi-write-query";
  qInp.placeholder = "搜原文 / event_id / session_id / 落库摘要…";
  qInp.value = st.writeQuery;
  const goBtn = el("button", "搜索", "btn-sm primary");
  goBtn.type = "submit";
  form.append(qInp, goBtn);
  if (st.writeQuery) {
    const clr = el("button", "清空", "btn-sm");
    clr.type = "button";
    clr.onclick = () => {
      st.writeQuery = "";
      st.writeOffset = 0;
      renderWritesMiddleShell(ctx);
      void loadWrites(ctx, 0, { autoSelectFirst: true });
    };
    form.append(clr);
  }
  form.onsubmit = (ev) => {
    ev.preventDefault();
    st.writeQuery = qInp.value.trim();
    st.writeOffset = 0;
    renderWritesMiddleShell(ctx);
    void loadWrites(ctx, 0, { autoSelectFirst: true });
  };
  head.append(form);

  const pills = el("div", "", "mi-seg-pills mi-write-pills");
  pills.id = "mi-write-status";
  pills.setAttribute("role", "group");
  pills.setAttribute("aria-label", "按写入状态筛选");
  const counts = st.writeData?.counts || {};
  for (const [k, label] of WRITE_STATUS_PILLS) {
    const cnt = typeof counts[k] === "number" ? ` (${counts[k]})` : "";
    const b = el("button", `${label}${cnt}`);
    b.type = "button";
    b.dataset.writeStatus = k;
    b.setAttribute("aria-pressed", String(st.writeStatus === k));
    b.onclick = () => {
      if (st.writeStatus === k) return;
      st.writeStatus = k;
      st.writeOffset = 0;
      renderWritesMiddleShell(ctx);
      void loadWrites(ctx, 0, { autoSelectFirst: true });
    };
    pills.append(b);
  }
  head.append(pills);

  const subRow = el("div", "", "mi-col-head-row");
  const countEl = el("span", "正在读取写入明细…", "muted");
  countEl.id = "mi-write-count";
  subRow.append(countEl);
  head.append(subRow);
  listCol.append(head);

  const warnBanner = el("div", "", "mi-write-banner");
  warnBanner.id = "mi-write-fallback-banner";
  warnBanner.hidden = true;
  warnBanner.textContent = "旧归档缺少原始对话文件，当前仅展示建库索引骨架。";
  listCol.append(warnBanner);

  const listBody = el("div", "", "mi-col-scroll");
  listBody.id = "mi-write-list";
  const pager = el("div", "", "mi-pager");
  pager.id = "mi-write-pager";
  pager.hidden = true;
  listCol.append(listBody, pager);
}

export function renderWriteTurnDetail(ctx, item) {
  const { dom, st, loadAndRenderUnitDetail } = ctx;
  const container = dom.inspectorCol;
  container.replaceChildren();
  if (!item) {
    container.append(el("div", "请选择左侧写入轮次查看原始输入与落库记忆对照。", "mi-empty-col"));
    return;
  }

  const head = el("div", "", "mi-insp-head");
  const tags = el("div", "", "mi-insp-tags");
  tags.append(el("span", `第 ${item.seq} 轮`, "mi-badge is-accent"));
  tags.append(writeStatusBadge(item));
  if (item.is_gold) tags.append(el("span", "★ 本题金标", "mi-badge is-pass"));
  if (item.role) tags.append(el("span", item.role, "mi-badge"));
  if (item.timestamp) tags.append(el("span", shortTime(item.timestamp), "mi-badge"));
  if (item.event_id) tags.append(el("code", item.event_id));
  if (item.session_id) tags.append(el("span", `session: ${item.session_id}`, "muted"));
  if (item.turn_id && item.turn_id !== item.event_id) tags.append(el("span", `turn: ${item.turn_id}`, "muted"));
  head.append(tags);
  container.append(head);

  const scroll = el("div", "", "mi-insp-scroll");
  const rawCard = el("section", "", "mi-content-card");
  rawCard.append(el("div", "原始输入对话", "mi-card-k"));
  const rawBody = item.content
    ? el("div", item.content, "mi-card-v is-body")
    : el("div", st.writeData?.has_raw_history === false ? "（旧归档未保存原始对话正文）" : "（本轮无正文内容）", "muted");
  rawCard.append(rawBody);
  scroll.append(rawCard);

  if (item.rejection) {
    const box = el("div", "", "mi-diag-callout is-fail");
    const errCls = item.rejection.error_type || item.rejection.error_class || item.rejection.code || "";
    const reason = item.rejection.reason || item.rejection.error || item.rejection.message || printable(item.rejection);
    if (errCls) {
      const r1 = el("div", "", "mi-diag-line");
      r1.append(el("span", "拒收类型", "mi-diag-k"), el("code", String(errCls), "mi-diag-v"));
      box.append(r1);
    }
    const r2 = el("div", "", "mi-diag-line");
    r2.append(el("span", "拒收原因", "mi-diag-k"), el("span", String(reason), "mi-diag-v"));
    box.append(r2);
    scroll.append(box);
  }

  const units = item.persisted_units || [];
  const uSec = el("section", "", "mi-sec");
  const uHead = el("div", "", "mi-sec-head");
  const totalUids = item.unit_ids?.length || units.length;
  uHead.append(el("h3", `本轮产出落库记忆（共 ${totalUids} 条）`));
  if (typeof st.writeData?.add_infer === "boolean") {
    uHead.append(el("span", st.writeData.add_infer ? "写入推理：开启" : "写入推理：关闭", "mi-badge"));
  }
  uSec.append(uHead);

  if (units.length) {
    const uList = el("ul", "", "mi-write-units");
    for (const u of units) {
      const li = el("li", "", "mi-write-unit-card");
      const top = el("div", "", "mi-ret-top");
      const left = el("div", "", "mi-inline-tags");
      left.append(el("span", TIER_SHORT[u.tier] || u.tier || "未分级", "mi-badge is-accent"));
      const lc = LIFECYCLE_SHORT[u.lifecycle] || u.lifecycle;
      if (lc) left.append(el("span", lc, "mi-badge" + (u.lifecycle === "active" ? " is-pass" : "")));
      const temp = u.temporal && typeof u.temporal === "object" ? u.temporal : {};
      const tVal = temp.t_event || temp.event_time || temp.t_ingest || temp.created_at;
      if (tVal) left.append(el("span", shortTime(tVal), "muted"));
      left.append(el("code", shortId(u.id)));
      const openBtn = el("button", "查看落库记忆 →", "mi-mini-link");
      openBtn.type = "button";
      openBtn.title = u.id;
      const openDetail = (evClick) => {
        evClick?.stopPropagation();
        st.rightWriteUnitId = u.id;
        loadAndRenderUnitDetail(u.id, {
          fromWriteTurn: { seq: item.seq, event_id: item.event_id, session_id: item.session_id, item },
        });
      };
      openBtn.onclick = openDetail;
      li.onclick = openDetail;
      top.append(left, openBtn);
      li.append(top, el("div", u.preview || "（无摘要预览）", "mi-ret-snippet"));
      uList.append(li);
    }
    uSec.append(uList);
  } else if (item.unit_ids?.length) {
    uSec.append(el("p", `key2ids 记录了 ${item.unit_ids.length} 条 ID，但不在当前快照中（可能已被合并、替代或删除）。`, "muted"));
  } else {
    uSec.append(
      el("p", item.status === "rejected" ? "该轮写入被记忆系统拒收，未产出落库记忆。" : "该轮对话未触发落库记忆产出。", "muted"),
    );
  }
  scroll.append(uSec);

  const obs = item.observer_events || [];
  if (obs.length) {
    const det = el("details", "", "mi-fold");
    const rawTxt = JSON.stringify(obs, null, 2);
    const copyBtn = el("button", "复制轨迹 JSON", "btn-sm mi-raw-copy");
    copyBtn.type = "button";
    copyBtn.onclick = (ev) => { ev.preventDefault(); copyText(rawTxt, "抽取轨迹"); };
    const rawHead = el("div", "", "mi-raw-head");
    rawHead.append(copyBtn);
    det.append(el("summary", `查看抽取 / 去重观测轨迹（${obs.length} 条记录）`), rawHead, el("pre", rawTxt, "mi-pre"));
    scroll.append(det);
  }
  container.append(scroll);
}

export function renderWriteListItems(ctx) {
  const { dom, st } = ctx;
  const { listCol } = dom;
  const listBody = listCol.querySelector("#mi-write-list");
  const countEl = listCol.querySelector("#mi-write-count");
  const pager = listCol.querySelector("#mi-write-pager");
  const banner = listCol.querySelector("#mi-write-fallback-banner");
  const statusEl = listCol.querySelector("#mi-write-status");
  if (!listBody || !st.writeData) return;

  if (banner) banner.hidden = st.writeData.has_raw_history !== false;
  if (statusEl && st.writeData.counts) {
    for (const [k, label] of WRITE_STATUS_PILLS) {
      const b = statusEl.querySelector(`[data-write-status="${k}"]`);
      const cnt = st.writeData.counts[k];
      if (b && typeof cnt === "number") b.textContent = `${label} (${cnt})`;
    }
  }
  if (countEl) {
    countEl.textContent = st.writeQuery || st.writeStatus !== "all"
      ? `匹配 ${st.writeData.count} / ${st.writeData.total_count} 轮`
      : `共 ${st.writeData.total_count} 轮原始输入`;
  }

  listBody.replaceChildren();
  const items = st.writeData.items || [];
  if (!items.length) {
    listBody.append(el("div", "当前筛选条件下没有写入轮次，可切换状态或清空搜索词。", "mi-empty-col"));
    pager.hidden = true;
    return;
  }

  for (const item of items) {
    const key = itemKey(item);
    const active = key && key === st.selectedWriteEventId;
    const card = el("button", "", "mi-write-card" + (active ? " is-active" : "") + (item.is_gold ? " is-gold" : ""));
    card.type = "button";
    const top = el("div", "", "mi-q-row-top");
    top.append(el("span", `#${item.seq}`, "mi-badge"));
    top.append(writeStatusBadge(item));
    if (item.is_gold) top.append(el("span", "★ 本题金标", "mi-badge is-pass"));
    if (item.role) top.append(el("span", item.role, "mi-badge"));
    if (item.timestamp) top.append(el("span", shortTime(item.timestamp), "muted"));

    const prev = el("div", "", "mi-rec-preview");
    appendHighlighted(prev, item.content || (item.persisted_units?.[0]?.preview ? `[落库] ${item.persisted_units[0].preview}` : "（无原文预览）"), st.writeQuery);

    const meta = el("div", "", "mi-rec-meta");
    if (item.session_id) meta.append(el("span", item.session_id, "muted"));
    if (item.event_id) meta.append(el("code", item.event_id, "mi-rec-id"));

    card.append(top, prev, meta);
    card.onclick = () => {
      st.selectedWriteEventId = key;
      st.rightWriteUnitId = "";
      renderWriteListItems(ctx);
      renderWriteTurnDetail(ctx, item);
    };
    listBody.append(card);
  }

  const totalPages = Math.max(1, Math.ceil(st.writeData.count / RECORD_PAGE_SIZE));
  const curPage = Math.floor(st.writeOffset / RECORD_PAGE_SIZE);
  pager.hidden = st.writeData.count <= RECORD_PAGE_SIZE;
  pager.replaceChildren(
    el("span", `${st.writeOffset + 1}–${st.writeOffset + items.length} / ${st.writeData.count}`, "muted"),
  );
  const btns = el("div", "", "mi-pager-btns");
  const pBtn = el("button", "‹");
  pBtn.type = "button";
  pBtn.disabled = st.writeOffset === 0;
  pBtn.onclick = () => void loadWrites(ctx, Math.max(0, st.writeOffset - RECORD_PAGE_SIZE), { autoSelectFirst: true });
  const nBtn = el("button", "›");
  nBtn.type = "button";
  nBtn.disabled = st.writeOffset + items.length >= st.writeData.count;
  nBtn.onclick = () => void loadWrites(ctx, st.writeOffset + RECORD_PAGE_SIZE, { autoSelectFirst: true });
  btns.append(pBtn, el("span", `${curPage + 1}/${totalPages}`), nBtn);
  pager.append(btns);
}

export async function loadWrites(ctx, targetOffset, { autoSelectFirst = false, preferredEventId = "" } = {}) {
  const { dom, st, isCurrent, callExplorer } = ctx;
  if (!st.activeScope) return;
  st.listCtrl?.abort();
  st.listCtrl = new AbortController();
  const signal = st.listCtrl.signal;
  const countEl = dom.listCol.querySelector("#mi-write-count");
  if (countEl) countEl.textContent = "正在读取写入明细…";
  const gold = activeQuestionGoldFilters(st);
  const payload = {
    scope: st.activeScope,
    offset: targetOffset,
    limit: RECORD_PAGE_SIZE,
    status: st.writeStatus || "all",
    query: st.writeQuery || "",
    ...gold,
  };
  try {
    const data = await callExplorer("writes", payload, signal);
    if (signal.aborted || !isCurrent()) return;
    if (targetOffset > 0 && data.items.length === 0 && data.count > 0) {
      await loadWrites(ctx, Math.max(0, Math.floor((data.count - 1) / RECORD_PAGE_SIZE) * RECORD_PAGE_SIZE), { autoSelectFirst });
      return;
    }
    st.writeOffset = targetOffset;
    st.writeData = data;
    if (dom.badgeW && typeof data.total_count === "number") {
      dom.badgeW.textContent = String(data.total_count);
      dom.badgeW.hidden = false;
    }
    const items = data.items || [];
    let selected = null;
    if (preferredEventId) selected = items.find((x) => x.event_id === preferredEventId || x.session_id === preferredEventId) || null;
    if (!selected && st.selectedWriteEventId) selected = items.find((x) => itemKey(x) === st.selectedWriteEventId) || null;
    if (!selected && (autoSelectFirst || !st.selectedWriteEventId) && items.length) selected = items[0];
    st.selectedWriteEventId = selected ? itemKey(selected) : "";
    st.rightWriteUnitId = "";
    renderWriteListItems(ctx);
    renderWriteTurnDetail(ctx, selected);
  } catch (err) {
    if (!signal.aborted && isCurrent()) {
      if (countEl) countEl.textContent = `读取失败：${err.message}`;
      dom.inspectorCol.replaceChildren(el("div", `读取写入明细失败：${err.message}`, "mi-empty-col is-error"));
    }
  }
}

export function jumpToWriteEvent(ctx, qObj, gi) {
  const { st, switchTab } = ctx;
  if (qObj?.query_id) st.activeQueryId = qObj.query_id;
  const targetId = String(gi?.event_id || gi?.session_id || "").trim();
  st.writeStatus = "all";
  st.writeQuery = targetId;
  st.writeOffset = 0;
  st.selectedWriteEventId = targetId;
  st.rightWriteUnitId = "";
  switchTab("writes", { resetOffset: true, autoSelectFirst: true, preferredEventId: targetId });
}
