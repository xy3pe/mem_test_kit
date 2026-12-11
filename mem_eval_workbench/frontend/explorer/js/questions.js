// Associated evaluation questions accordion renderer for Explorer.
import { byId, DEEP_QUERY_ID, formatShortTime, node, shortId, st } from "./api.js";
import { renderDetailOrigin, resetDetail } from "./render.js";

function diagBadgeClass(code, failed) {
  if (!failed || code === "passed") return "badge pass";
  if (code && (code.includes("write") || code.includes("extract") || code.includes("error"))) return "badge fail";
  return "badge warn";
}

export function renderQuestions({ onLoadRecord, onJumpVerify }) {
  const host = byId("questions-list");
  const emptyEl = byId("questions-empty");
  const summaryEl = byId("questions-summary");
  host.replaceChildren();
  const data = st.questionsData;
  if (!data || !data.items?.length) {
    summaryEl.textContent = data?.has_report ? "该对话样本在评测报告中没有关联题目。" : "任务尚未生成评测报告，暂无关联题目。";
    emptyEl.hidden = false;
    return;
  }
  summaryEl.textContent =
    (data.dataset_label ? data.dataset_label + " · " : "") +
    data.count + " 道题 · " + data.passed_count + " 通过 · " + data.failed_count + " 错题";

  const kw = st.questionsSearch.trim().toLowerCase();
  const visible = data.items.filter((q) => {
    if (st.questionsFilter === "failed" && !q.failed) return false;
    if (kw) {
      const hay = [q.query_id, q.question, q.diagnosis?.label, q.diagnosis?.reason, ...(q.reference_answers || [])]
        .filter(Boolean).join(" ").toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });

  if (!visible.length) {
    emptyEl.textContent = st.questionsFilter === "failed" ? "该样本下所有题目均已通过，无错题。" : "当前筛选条件下无匹配题目。";
    emptyEl.hidden = false;
    return;
  }
  emptyEl.hidden = true;

  let deepScrollTarget = null;
  for (const q of visible) {
    const isOpen = st.openQuestionId === q.query_id;
    const card = node("article", "", "q-card" + (isOpen ? " is-selected" : ""));
    const headBtn = node("button", "", "q-card-head");
    headBtn.type = "button";
    headBtn.setAttribute("aria-expanded", String(isOpen));
    const metaRow = node("div", "", "q-card-meta");
    metaRow.append(node("code", q.query_id));
    const scoreTxt = q.score != null ? (Number(q.score) * 100).toFixed(0) + "%" : q.result_label || "—";
    metaRow.append(node("span", (q.passed ? "通过 " : "未通过 ") + scoreTxt, "badge " + (q.passed ? "pass" : "fail")));
    if (q.diagnosis?.label && q.failed) metaRow.append(node("span", q.diagnosis.label, diagBadgeClass(q.diagnosis.code, q.failed)));
    const ev = q.evidence_check || {};
    if (ev.gold_total > 0) {
      const evTxt = [ev.persisted_hits != null ? "落库 " + ev.persisted_hits + "/" + ev.gold_total : "", ev.retrieved_hits != null ? "召回 " + ev.retrieved_hits + "/" + ev.gold_total : ""].filter(Boolean).join(" · ");
      if (evTxt) metaRow.append(node("span", evTxt, "badge"));
    }
    headBtn.append(metaRow, node("div", q.question || "（无题干）", "q-card-text"));
    headBtn.addEventListener("click", () => {
      st.openQuestionId = st.openQuestionId === q.query_id ? "" : q.query_id;
      if (st.openQuestionId && window.parent && window.parent !== window) {
        try { window.parent.postMessage({ type: "mem-eval-inspector-question", queryId: st.openQuestionId }, location.origin); } catch { /* ignore */ }
      }
      resetDetail(onLoadRecord);
      renderQuestions({ onLoadRecord, onJumpVerify });
    });
    card.append(headBtn);

    if (isOpen) {
      const body = node("div", "", "q-card-body");
      const cmp = node("div", "", "q-compare-grid");
      const refCard = node("div", "", "q-ans-box is-ref");
      refCard.append(node("div", "标准答案", "q-ans-label"), node("div", (q.reference_answers || []).filter(Boolean).join(" / ") || "（无标准答案）", "q-ans-text"));
      const modelCard = node("div", "", "q-ans-box " + (q.passed ? "is-pass" : "is-fail"));
      modelCard.append(node("div", "模型作答", "q-ans-label"), node("div", q.model_answer || "（无作答文本）", "q-ans-text"));
      cmp.append(refCard, modelCard);
      body.append(cmp);

      const diagReason = q.diagnosis?.reason || q.diagnosis?.label || "";
      if (diagReason || q.judge_rationale || q.error) {
        const tone = q.passed ? "is-pass" : q.diagnosis?.code?.includes("write") || q.diagnosis?.code?.includes("extract") || q.diagnosis?.code?.includes("error") ? "is-fail" : "is-warn";
        const diagBox = node("div", "", "q-diag-box " + tone);
        if (diagReason) { const r = node("div", "", "q-diag-row"); r.append(node("span", "错因诊断", "q-diag-k"), node("span", diagReason, "q-diag-v")); diagBox.append(r); }
        if (q.judge_rationale) { const r = node("div", "", "q-diag-row"); r.append(node("span", "判分理由", "q-diag-k"), node("span", q.judge_rationale, "q-diag-v")); diagBox.append(r); }
        if (q.error) { const r = node("div", "", "q-diag-row"); r.append(node("span", "运行报错", "q-diag-k"), node("span", q.error, "q-diag-v")); diagBox.append(r); }
        body.append(diagBox);
      }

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
          if (gi.retrieved_in_top_k === true) top.append(node("span", "已召回" + (gi.retrieved_rank ? " #" + gi.retrieved_rank : ""), "badge pass"));
          else if (gi.retrieved_in_top_k === false) top.append(node("span", "未召回", "badge warn"));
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
        thinkEl.append(node("summary", "查看作答思考过程（" + q.model_thinking.length + " 字）"), node("pre", q.model_thinking));
        body.append(thinkEl);
      }

      const actions = node("div", "", "q-body-actions");
      const verifyBtn = node("button", "在记忆快照中核查落库 →", "primary");
      verifyBtn.type = "button";
      verifyBtn.addEventListener("click", () => onJumpVerify(q));
      actions.append(verifyBtn);
      body.append(actions);

      const ctxs = q.retrieved_contexts || [];
      body.append(node("div", "召回记忆（共 " + ctxs.length + " 条 · 点击任意卡片可在右侧「召回记忆详情」查看完整落库内容）", "q-section-label"));
      const qEntries = [];
      if (ctxs.length) {
        const list = node("ul", "", "q-retrieved-list");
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
          if (typeof ctx.score === "number") tags.append(node("span", "相关度 " + ctx.score.toFixed(3), "muted"));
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
              const openIt = (evClick) => {
                evClick?.stopPropagation();
                st.detailOriginMeta = { kind: "question", queryId: q.query_id, ctx };
                onLoadRecord(ctx.unit_id, li);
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
          if (idx >= 6 && !ctx.is_gold) { li.hidden = true; hiddenItems.push(li); }
          list.append(li);
          qEntries.push({ ctx, li });
        });
        body.append(list);
        if (hiddenItems.length) {
          const moreBtn = node("button", "展开其余 " + hiddenItems.length + " 条召回记忆 ▾", "q-more-btn");
          moreBtn.type = "button";
          moreBtn.addEventListener("click", () => { hiddenItems.forEach((item) => { item.hidden = false; }); moreBtn.remove(); });
          body.append(moreBtn);
        }
        st.activeQuestionContexts = { queryId: q.query_id, entries: qEntries };
        renderDetailOrigin("", onLoadRecord);
        if (autoLoadTarget && byId("detail-body").hidden) {
          st.detailOriginMeta = { kind: "question", queryId: q.query_id, ctx: autoLoadTarget.ctx };
          onLoadRecord(autoLoadTarget.unitId, autoLoadTarget.li);
        }
      } else {
        st.activeQuestionContexts = { queryId: q.query_id, entries: [] };
        renderDetailOrigin("", onLoadRecord);
        body.append(node("p", "本题无召回记录。", "muted"));
      }
      card.append(body);
      if (DEEP_QUERY_ID && q.query_id === DEEP_QUERY_ID && !st.deepHandled) deepScrollTarget = card;
    }
    host.append(card);
  }
  if (deepScrollTarget) {
    st.deepHandled = true;
    const targetTop = deepScrollTarget.getBoundingClientRect().top + window.scrollY;
    if (targetTop > 260) window.scrollTo({ top: Math.max(0, targetTop - 16), behavior: "smooth" });
  }
}
