// Questions middle list column renderer for Memory Inspector.
import { el } from "../core/dom.js";
import { diagTone, QUESTION_PAGE_SIZE } from "./inspector-helpers.js";

export function filteredSampleQuestions(st) {
  const items = st.sampleQuestions?.items || [];
  const kw = st.qSearch.trim().toLowerCase();
  return items.filter((q) => {
    if (st.qFilter === "failed" && !q.failed) return false;
    if (kw) {
      const hay = [q.query_id, q.question, q.diagnosis?.label, q.diagnosis?.reason, ...(q.reference_answers || [])]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });
}

export function renderQuestionsMiddleShell(ctx) {
  const { dom, st, renderQuestionsListItems, renderQuestionsRight } = ctx;
  const data = st.sampleQuestions;
  dom.listCol.replaceChildren();

  const head = el("div", "", "mi-col-head");
  const meta = el("div", "", "mi-col-head-row");
  const titleWrap = el("div");
  titleWrap.append(
    el("strong", "本样本题目"),
    el("span", data ? ` · ${data.count} 题（${data.failed_count} 错）` : "", "muted"),
  );
  const filterPills = el("div", "", "mi-seg-pills");
  filterPills.id = "mi-q-filter-pills";
  for (const [k, label] of [["all", "全部"], ["failed", "仅错题"]]) {
    const b = el("button", label);
    b.type = "button";
    b.dataset.qf = k;
    b.setAttribute("aria-pressed", String(st.qFilter === k));
    b.onclick = () => {
      st.qFilter = k;
      st.qPage = 0;
      filterPills.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", String(x.dataset.qf === st.qFilter)));
      renderQuestionsListItems();
      renderQuestionsRight();
    };
    filterPills.append(b);
  }
  meta.append(titleWrap, filterPills);

  const searchBox = el("input", "", "mi-col-search");
  searchBox.type = "search";
  searchBox.id = "mi-q-search";
  searchBox.placeholder = data?.count ? `在当前样本的 ${data.count} 道题内搜索…` : "在当前样本题目内搜索…";
  searchBox.value = st.qSearch;
  searchBox.oninput = () => {
    st.qSearch = searchBox.value;
    st.qPage = 0;
    const prevQid = st.activeQueryId;
    renderQuestionsListItems();
    if (st.activeQueryId !== prevQid) renderQuestionsRight();
  };
  head.append(meta, searchBox);

  const listBody = el("div", "", "mi-col-scroll");
  listBody.id = "mi-q-list";
  const pager = el("div", "", "mi-pager");
  pager.id = "mi-q-pager";
  pager.hidden = true;
  dom.listCol.append(head, listBody, pager);
}

export function renderQuestionsListItems(ctx) {
  const { dom, st, syncUrl, renderQuestionsRight, renderContextStrip, renderRail } = ctx;
  const data = st.sampleQuestions;
  const listBody = dom.listCol.querySelector("#mi-q-list");
  const pager = dom.listCol.querySelector("#mi-q-pager");
  if (!listBody || !pager) return;
  listBody.replaceChildren();

  if (!data || !data.items?.length) {
    listBody.append(el("div", data?.has_report ? "该样本在评测报告中无关联题目。" : "任务尚未生成评测报告，暂无关联题目。", "mi-empty-col"));
    pager.hidden = true;
    return;
  }

  const visible = filteredSampleQuestions(st);
  if (!visible.length) {
    listBody.append(el("div", st.qFilter === "failed" ? "该样本所有题目均已通过，无错题。" : "本样本内无匹配题目（如需跨全任务查找请用左侧搜索框）。", "mi-empty-col"));
    pager.hidden = true;
    return;
  }

  if (!st.activeQueryId || !visible.some((q) => q.query_id === st.activeQueryId)) {
    const firstFailed = visible.find((q) => q.failed);
    st.activeQueryId = (firstFailed || visible[0]).query_id;
    st.rightUnitContext = null;
  }

  const totalPages = Math.max(1, Math.ceil(visible.length / QUESTION_PAGE_SIZE));
  if (st.qPage >= totalPages) st.qPage = totalPages - 1;
  const start = st.qPage * QUESTION_PAGE_SIZE;
  const slice = visible.slice(start, start + QUESTION_PAGE_SIZE);

  for (const q of slice) {
    const isSel = q.query_id === st.activeQueryId;
    const row = el("button", "", "mi-q-row" + (isSel ? " is-active" : ""));
    row.type = "button";
    const top = el("div", "", "mi-q-row-top");
    if (q.index) top.append(el("strong", `#${q.index}`, "mi-qidx"));
    const scoreTxt = q.score != null ? `${Math.round(Number(q.score) * 100)}%` : q.result_label || "—";
    top.append(el("span", (q.passed ? "通过 " : "未通过 ") + scoreTxt, "mi-badge is-" + (q.passed ? "pass" : "fail")));
    if (q.failed && q.diagnosis?.label) top.append(el("span", q.diagnosis.label, "mi-badge is-" + diagTone(q.diagnosis.code, true)));
    const ev = q.evidence_check || {};
    if (ev.gold_total > 0 && ev.persisted_hits != null) top.append(el("span", `入库 ${ev.persisted_hits}/${ev.gold_total}`, "mi-badge"));
    row.append(top, el("div", q.question || "（无题干）", "mi-q-row-text"), el("code", q.query_id, "mi-q-row-id"));
    row.onclick = () => {
      st.activeQueryId = q.query_id;
      st.rightUnitContext = null;
      syncUrl();
      renderQuestionsListItems(ctx);
      renderQuestionsRight();
      renderContextStrip();
      if (st.railMode === "questions") renderRail();
    };
    listBody.append(row);
  }

  pager.hidden = visible.length <= QUESTION_PAGE_SIZE;
  if (!pager.hidden) {
    pager.replaceChildren(el("span", `${start + 1}–${start + slice.length} / ${visible.length}`, "muted"));
    const btns = el("div", "", "mi-pager-btns");
    const pBtn = el("button", "‹");
    pBtn.type = "button";
    pBtn.disabled = st.qPage === 0;
    pBtn.onclick = () => { st.qPage -= 1; listBody.scrollTop = 0; renderQuestionsListItems(ctx); };
    const nBtn = el("button", "›");
    nBtn.type = "button";
    nBtn.disabled = st.qPage + 1 >= totalPages;
    nBtn.onclick = () => { st.qPage += 1; listBody.scrollTop = 0; renderQuestionsListItems(ctx); };
    btns.append(pBtn, el("span", `${st.qPage + 1}/${totalPages}`), nBtn);
    pager.append(btns);
  }
}
