// Right inspector column renderers: Question Diagnosis and Missing Snapshot.
import { el } from "../core/dom.js";
import {
  diagTone, extractKeywords, RECALLED_PAGE_SIZE, shortId, shortTime,
} from "./inspector-helpers.js";

function normWs(raw) {
  return String(raw || "").replace(/\s+/g, " ").trim();
}

function pageNumbers(curPage, totalPages) {
  if (totalPages <= 7) return Array.from({ length: totalPages }, (_, i) => i);
  const out = [0];
  const lo = Math.max(1, curPage - 1);
  const hi = Math.min(totalPages - 2, curPage + 1);
  if (lo > 1) out.push(-1);
  for (let i = lo; i <= hi; i++) out.push(i);
  if (hi < totalPages - 2) out.push(-1);
  out.push(totalPages - 1);
  return out;
}

function buildRecalledSection(q, onOpenRecalledUnit) {
  const ctxs = q.retrieved_contexts || [];
  const retSec = el("section", "", "mi-sec");
  const retHead = el("div", "", "mi-sec-head");
  const headLeft = el("div", "", "mi-ret-head-left");
  headLeft.append(el("h3", `Top-K 召回记忆（共 ${ctxs.length} 条）`));
  const headRight = el("div", "", "mi-ret-head-right");
  const rangeEl = el("span", "", "mi-ret-range");
  headRight.append(rangeEl, el("span", "点击任意条查看完整落库记忆", "muted"));
  retHead.append(headLeft, headRight);
  retSec.append(retHead);
  if (!ctxs.length) {
    retSec.append(el("p", "本题无召回记录。", "muted"));
    return retSec;
  }

  let pageSize = RECALLED_PAGE_SIZE;
  let curPage = 0;
  const list = el("ul", "", "mi-ret-list");
  const pager = el("div", "", "mi-ret-pager");

  const goldEntries = ctxs
    .map((c, i) => ({ c, i }))
    .filter(({ c }) => Boolean(c.is_gold));
  if (goldEntries.length) {
    const goldWrap = el("div", "", "mi-inline-tags");
    for (const { c, i } of goldEntries.slice(0, 5)) {
      const gBtn = el("button", `★ 金标 #${c.rank ?? i + 1}`, "mi-gold-jump");
      gBtn.type = "button";
      gBtn.title = "跳转到该金标所在页";
      gBtn.onclick = () => {
        curPage = Math.floor(i / pageSize);
        renderPage(true);
      };
      goldWrap.append(gBtn);
    }
    headLeft.append(goldWrap);
  }

  function renderPage(scrollHead) {
    const totalPages = Math.max(1, Math.ceil(ctxs.length / pageSize));
    if (curPage >= totalPages) curPage = totalPages - 1;
    const start = curPage * pageSize;
    const end = Math.min(ctxs.length, start + pageSize);
    rangeEl.textContent = ctxs.length > pageSize ? `第 ${start + 1}–${end} 条` : "";
    list.replaceChildren();
    for (let idx = start; idx < end; idx++) {
      const ctx = ctxs[idx];
      const canOpen = Boolean(ctx.unit_id && ctx.exists_in_snapshot);
      const li = el("li", "", "mi-ret-item" + (ctx.is_gold ? " is-gold" : "") + (canOpen ? " is-clickable" : ""));
      const top = el("div", "", "mi-ret-top");
      const tags = el("div", "", "mi-inline-tags");
      tags.append(el("span", `#${ctx.rank ?? idx + 1}`, "mi-badge"));
      if (ctx.is_gold) tags.append(el("span", "金标命中", "mi-badge is-pass"));
      if (ctx.speaker) tags.append(el("span", ctx.speaker, "mi-badge"));
      if (typeof ctx.score === "number") tags.append(el("span", `相关度 ${ctx.score.toFixed(3)}`, "muted"));
      if (ctx.timestamp) tags.append(el("span", shortTime(ctx.timestamp), "muted"));
      top.append(tags);
      if (ctx.unit_id) {
        const openBtn = el("button", canOpen ? "查看落库记忆 →" : `不在快照 (${shortId(ctx.unit_id)})`, "mi-mini-link");
        openBtn.type = "button";
        openBtn.disabled = !canOpen;
        openBtn.title = ctx.unit_id;
        if (canOpen) {
          const openUnit = (evClick) => {
            evClick?.stopPropagation();
            onOpenRecalledUnit({ unitId: ctx.unit_id, fromQuestionId: q.query_id, fromQuestionIndex: q.index, ctx, ctxs });
          };
          openBtn.onclick = openUnit;
          li.onclick = openUnit;
        }
        top.append(openBtn);
      }
      li.append(top, el("div", ctx.content || "（无内容预览）", "mi-ret-snippet"));
      list.append(li);
    }

    pager.hidden = ctxs.length <= RECALLED_PAGE_SIZE;
    if (!pager.hidden) {
      pager.replaceChildren();
      pager.append(el("span", `显示第 ${start + 1}–${end} 条 / 共 ${ctxs.length} 条`, "mi-ret-pager-info"));
      const ctrl = el("div", "", "mi-ret-pager-ctrl");
      const sizeSel = el("select", "", "mi-ret-size-sel");
      sizeSel.setAttribute("aria-label", "每页显示条数");
      for (const sz of [10, 20, 50]) {
        const opt = new Option(`${sz} 条/页`, String(sz));
        if (sz === pageSize) opt.selected = true;
        sizeSel.add(opt);
      }
      sizeSel.onchange = () => {
        pageSize = Number(sizeSel.value) || RECALLED_PAGE_SIZE;
        curPage = Math.floor(start / pageSize);
        renderPage(true);
      };
      ctrl.append(sizeSel);

      if (totalPages > 1) {
        const nav = el("div", "", "mi-ret-pages");
        const prevBtn = el("button", "‹ 上一页", "mi-page-btn");
        prevBtn.type = "button";
        prevBtn.disabled = curPage === 0;
        prevBtn.onclick = () => { curPage -= 1; renderPage(true); };
        nav.append(prevBtn);

        const goldPages = new Set(goldEntries.map(({ i }) => Math.floor(i / pageSize)));
        for (const p of pageNumbers(curPage, totalPages)) {
          if (p < 0) {
            nav.append(el("span", "…", "mi-page-ellipsis"));
            continue;
          }
          const pb = el("button", String(p + 1), "mi-page-btn is-num" + (goldPages.has(p) ? " has-gold" : ""));
          pb.type = "button";
          pb.setAttribute("aria-current", p === curPage ? "page" : "false");
          if (goldPages.has(p)) pb.title = `第 ${p + 1} 页包含金标命中`;
          pb.onclick = () => { if (p !== curPage) { curPage = p; renderPage(true); } };
          nav.append(pb);
        }

        const nextBtn = el("button", "下一页 ›", "mi-page-btn");
        nextBtn.type = "button";
        nextBtn.disabled = curPage >= totalPages - 1;
        nextBtn.onclick = () => { curPage += 1; renderPage(true); };
        nav.append(nextBtn);
        ctrl.append(nav);
      }
      pager.append(ctrl);
    }
    if (scrollHead) retHead.scrollIntoView({ block: "nearest" });
  }

  renderPage(false);
  retSec.append(list, pager);
  return retSec;
}

export function renderQuestionDiagnosisInto(container, q, { onJumpVerify, onOpenRecalledUnit, onJumpWriteTrace }) {
  container.replaceChildren();
  if (!q) {
    container.append(el("div", "当前样本没有关联评测题目，可切换到「记忆快照」浏览全部落库记忆。", "mi-empty-col"));
    return;
  }

  const head = el("div", "", "mi-insp-head");
  const meta = el("div", "", "mi-insp-tags");
  if (q.index) meta.append(el("span", `报告第 ${q.index} 题`, "mi-badge is-accent"));
  const scoreTxt = q.score != null ? `${Math.round(Number(q.score) * 100)}%` : q.result_label || "—";
  meta.append(el("span", (q.passed ? "通过 " : "未通过 ") + scoreTxt, "mi-badge is-" + (q.passed ? "pass" : "fail")));
  if (q.failed && q.diagnosis?.label) meta.append(el("span", q.diagnosis.label, "mi-badge is-" + diagTone(q.diagnosis.code, true)));
  if (q.dataset_name) meta.append(el("span", q.dataset_name, "mi-badge"));
  meta.append(el("code", q.query_id));
  head.append(meta, el("h2", q.question || "（无题干）", "mi-insp-question"));
  container.append(head);

  const scroll = el("div", "", "mi-insp-scroll");
  const diagReason = q.diagnosis?.reason || q.diagnosis?.label || "";
  const rationaleRaw = String(q.judge_rationale || "").trim();
  const longRationale = rationaleRaw.length > 160;
  if (diagReason || (rationaleRaw && !longRationale) || q.error) {
    const box = el("div", "", "mi-diag-callout is-" + diagTone(q.diagnosis?.code, q.failed));
    if (diagReason) { const r = el("div", "", "mi-diag-line"); r.append(el("span", "错因结论", "mi-diag-k"), el("span", diagReason, "mi-diag-v")); box.append(r); }
    if (rationaleRaw && !longRationale) { const r = el("div", "", "mi-diag-line"); r.append(el("span", "判分理由", "mi-diag-k"), el("span", rationaleRaw, "mi-diag-v")); box.append(r); }
    if (q.error) { const r = el("div", "", "mi-diag-line"); r.append(el("span", "运行报错", "mi-diag-k"), el("span", q.error, "mi-diag-v")); box.append(r); }
    scroll.append(box);
  }
  if (longRationale) {
    const parts = rationaleRaw.split(/\s*\|\s*/).map((s) => s.trim()).filter(Boolean);
    const det = el("details", "", "mi-fold");
    det.append(el("summary", parts.length > 1 ? `查看判分理由（${parts.length} 条评判要点 · ${rationaleRaw.length} 字）` : `查看判分理由（${rationaleRaw.length} 字）`));
    if (parts.length > 1) {
      const ul = el("ul", "", "mi-rationale-list");
      for (const part of parts) ul.append(el("li", part));
      det.append(ul);
    } else {
      det.append(el("div", rationaleRaw, "mi-rationale-body"));
    }
    scroll.append(det);
  }

  const cmp = el("div", "", "mi-compare-grid");
  const refBox = el("div", "", "mi-ans-card is-ref");
  refBox.append(el("div", "标准答案", "mi-ans-label"), el("div", (q.reference_answers || []).filter(Boolean).join(" / ") || "（无标准答案）", "mi-ans-text"));
  const modelBox = el("div", "", "mi-ans-card " + (q.passed ? "is-pass" : "is-fail"));
  modelBox.append(el("div", "模型作答", "mi-ans-label"), el("div", q.model_answer || "（无作答文本）", "mi-ans-text"));
  cmp.append(refBox, modelBox);
  scroll.append(cmp);

  if (q.model_thinking) {
    const det = el("details", "", "mi-fold");
    det.append(el("summary", `查看作答思考过程（${q.model_thinking.length} 字）`), el("pre", q.model_thinking, "mi-pre"));
    scroll.append(det);
  }

  const ev = q.evidence_check || {};
  const goldItems = ev.gold_items || [];
  const evSec = el("section", "", "mi-sec");
  const evHead = el("div", "", "mi-sec-head");
  evHead.append(
    el("h3", goldItems.length ? `标准证据核查（${ev.persisted_hits ?? "—"}/${ev.gold_total || goldItems.length} 入库 · ${ev.retrieved_hits ?? "—"}/${ev.gold_total || goldItems.length} 召回）` : "记忆落库核查"),
  );
  const verifyAllBtn = el("button", "在记忆快照中核查 →", "btn-sm primary");
  verifyAllBtn.type = "button";
  verifyAllBtn.onclick = () => onJumpVerify(q);
  evHead.append(verifyAllBtn);
  evSec.append(evHead);

  if (goldItems.length) {
    const gList = el("ul", "", "mi-gold-list");
    for (const gi of goldItems) {
      const li = el("li", "", "mi-gold-item" + (gi.persisted_in_store === false ? " is-missing" : ""));
      const top = el("div", "", "mi-gold-top");
      const leftTags = el("div", "", "mi-inline-tags");
      if (gi.persisted_in_store === true) leftTags.append(el("span", "✓ 已入库", "mi-badge is-pass"));
      else if (gi.persisted_in_store === false) leftTags.append(el("span", "✗ 未入库", "mi-badge is-fail"));
      if (gi.retrieved_in_top_k === true) leftTags.append(el("span", `✓ 召回 #${gi.retrieved_rank ?? "—"}`, "mi-badge is-pass"));
      else if (gi.retrieved_in_top_k === false) leftTags.append(el("span", "✗ 未召回", "mi-badge is-warn"));
      if (gi.speaker) leftTags.append(el("span", gi.speaker, "mi-badge"));
      if (gi.timestamp) leftTags.append(el("span", shortTime(gi.timestamp), "muted"));
      if (gi.event_id || gi.session_id) leftTags.append(el("code", gi.event_id || gi.session_id));
      const actWrap = el("div", "", "mi-gold-actions");
      if (gi.persisted_in_store === false && onJumpWriteTrace) {
        const traceBtn = el("button", "去写入明细排查 →", "mi-mini-link");
        traceBtn.type = "button";
        traceBtn.onclick = () => onJumpWriteTrace(q, gi);
        actWrap.append(traceBtn);
      }
      const searchBtn = el("button", "搜快照 →", "mi-mini-link");
      searchBtn.type = "button";
      searchBtn.onclick = () => onJumpVerify(q, extractKeywords([gi.text, ...(q.reference_answers || []), q.question]));
      actWrap.append(searchBtn);
      top.append(leftTags, actWrap);
      li.append(top);
      if (gi.text) li.append(el("div", gi.text, "mi-gold-text"));
      const snippets = Array.isArray(gi.persisted_snippets) ? gi.persisted_snippets : [];
      for (const sn of snippets) {
        const snContent = String(sn.content || "").trim();
        const isSame = Boolean(gi.text && snContent && normWs(snContent) === normWs(gi.text));
        const canOpen = Boolean(sn.unit_id && sn.exists_in_snapshot !== false);
        const box = el("div", "", "mi-gold-persisted" + (isSame ? " is-same" : ""));
        const pHead = el("div", "", "mi-gold-persisted-head");
        const pMeta = el("div", "", "mi-inline-tags");
        pMeta.append(el("span", isSame ? "落库记忆与原始对话一致" : "落库记忆", "mi-gold-persisted-label"));
        if (sn.timestamp) pMeta.append(el("span", shortTime(sn.timestamp), "muted"));
        pHead.append(pMeta);
        if (sn.unit_id) {
          const openBtn = el("button", canOpen ? "查看落库记忆 →" : `不在快照 (${shortId(sn.unit_id)})`, "mi-mini-link");
          openBtn.type = "button";
          openBtn.disabled = !canOpen;
          openBtn.title = sn.unit_id;
          if (canOpen) {
            openBtn.onclick = () => onOpenRecalledUnit({
              unitId: sn.unit_id,
              fromQuestionId: q.query_id,
              fromQuestionIndex: q.index,
              sourceLabel: "标准证据落库",
              evidenceId: gi.event_id || gi.session_id || "",
              ctx: null,
              ctxs: [],
            });
          }
          pHead.append(openBtn);
        }
        box.append(pHead);
        if (!isSame && snContent) box.append(el("div", snContent, "mi-gold-persisted-body"));
        li.append(box);
      }
      gList.append(li);
    }
    evSec.append(gList);
  } else {
    evSec.append(el("p", "该数据集未提供逐条金标原文，可点击右侧按钮在离线记忆快照中按关键词核查。", "muted"));
  }
  scroll.append(evSec);

  scroll.append(buildRecalledSection(q, onOpenRecalledUnit));
  container.append(scroll);
}

export function renderMissingSnapshotDetail(container, missingQ) {
  container.replaceChildren();
  const head = el("div", "", "mi-insp-head");
  const tags = el("div", "", "mi-insp-tags");
  if (missingQ.index) tags.append(el("span", `报告第 ${missingQ.index} 题`, "mi-badge is-accent"));
  tags.append(el("span", "无记忆快照", "mi-badge is-fail"));
  if (missingQ.dataset_label) tags.append(el("span", missingQ.dataset_label, "mi-badge"));
  if (missingQ.query_id) tags.append(el("code", missingQ.query_id));
  head.append(tags, el("h2", missingQ.question || "（无题干）", "mi-insp-question"));
  const body = el("div", "", "mi-insp-scroll");
  const box = el("div", "", "mi-diag-callout is-fail");
  const r1 = el("div", "", "mi-diag-line");
  r1.append(el("span", "错因结论", "mi-diag-k"), el("span", missingQ.diagnosis_reason || missingQ.diagnosis_label || "所属样本建库失败，未产出记忆快照", "mi-diag-v"));
  box.append(r1);
  if (missingQ.history_id) {
    const r2 = el("div", "", "mi-diag-line");
    r2.append(el("span", "历史样本", "mi-diag-k"), el("code", missingQ.history_id, "mi-diag-v"));
    box.append(r2);
  }
  body.append(box);
  container.append(head, body);
}
