// Right inspector column renderer for persisted Memory Unit details with return breadcrumbs.
import { copyText, el } from "../core/dom.js";
import {
  formatScopePath, LIFECYCLE_SHORT, printable, shortId, shortTime, tierFull, TIME_FIELD_LABELS,
} from "./inspector-helpers.js";

function renderQuestionBreadcrumb(fromQuestion, onBackToQuestion, onSwitchRecalled) {
  const crumb = el("div", "", "mi-unit-crumb");
  const topRow = el("div", "", "mi-unit-crumb-top");
  const qLabel = fromQuestion.fromQuestionIndex ? `报告第 ${fromQuestion.fromQuestionIndex} 题` : fromQuestion.fromQuestionId;
  const backBtn = el("button", `← 返回 ${qLabel} 诊断`, "btn-sm mi-back-btn");
  backBtn.type = "button";
  backBtn.onclick = () => onBackToQuestion?.();
  const desc = el("div", "", "mi-unit-crumb-desc");
  desc.append(el("span", "来自 "), el("code", fromQuestion.fromQuestionId));
  if (fromQuestion.sourceLabel) desc.append(el("span", fromQuestion.sourceLabel, "mi-badge is-accent"));
  if (fromQuestion.evidenceId) desc.append(el("code", fromQuestion.evidenceId));
  if (fromQuestion.ctx?.rank != null) desc.append(el("span", ` 召回 #${fromQuestion.ctx.rank}`));
  if (fromQuestion.ctx?.is_gold) desc.append(el("span", "金标命中", "mi-badge is-pass"));
  if (typeof fromQuestion.ctx?.score === "number") desc.append(el("span", `相关度 ${fromQuestion.ctx.score.toFixed(3)}`, "muted"));
  topRow.append(backBtn, desc);
  crumb.append(topRow);
  const ctxs = fromQuestion.ctxs || [];
  if (ctxs.length > 1) {
    const strip = el("div", "", "mi-rank-strip");
    const curIdx = Math.max(0, ctxs.indexOf(fromQuestion.ctx));
    strip.append(el("span", `快切召回 (${curIdx + 1}/${ctxs.length})：`, "muted"));
    const winStart = Math.max(0, Math.min(curIdx - 4, ctxs.length - 10));
    const winEnd = Math.min(ctxs.length, winStart + 10);
    if (curIdx > 0) {
      const prevC = ctxs[curIdx - 1];
      const pb = el("button", "‹ 上一条", "mi-rank-pill");
      pb.type = "button";
      pb.disabled = !Boolean(prevC.unit_id && prevC.exists_in_snapshot);
      if (!pb.disabled) pb.onclick = () => onSwitchRecalled?.({ ...fromQuestion, unitId: prevC.unit_id, ctx: prevC });
      strip.append(pb);
    }
    for (let i = winStart; i < winEnd; i++) {
      const c = ctxs[i];
      const canOpen = Boolean(c.unit_id && c.exists_in_snapshot);
      const b = el("button", `#${c.rank ?? i + 1}${c.is_gold ? " ★" : ""}`, "mi-rank-pill" + (c.is_gold ? " is-gold" : ""));
      b.type = "button";
      b.disabled = !canOpen;
      b.setAttribute("aria-pressed", String(c === fromQuestion.ctx));
      if (canOpen) b.onclick = () => onSwitchRecalled?.({ ...fromQuestion, unitId: c.unit_id, ctx: c });
      strip.append(b);
    }
    if (curIdx < ctxs.length - 1) {
      const nextC = ctxs[curIdx + 1];
      const nb = el("button", "下一条 ›", "mi-rank-pill");
      nb.type = "button";
      nb.disabled = !Boolean(nextC.unit_id && nextC.exists_in_snapshot);
      if (!nb.disabled) nb.onclick = () => onSwitchRecalled?.({ ...fromQuestion, unitId: nextC.unit_id, ctx: nextC });
      strip.append(nb);
    }
    crumb.append(strip);
  }
  return crumb;
}

function renderWriteBreadcrumb(fromWriteTurn, onBackToWriteTurn) {
  const crumb = el("div", "", "mi-unit-crumb");
  const topRow = el("div", "", "mi-unit-crumb-top");
  const label = fromWriteTurn.seq ? `写入轮次 #${fromWriteTurn.seq}` : "写入轮次";
  const backBtn = el("button", `← 返回${label}`, "btn-sm mi-back-btn");
  backBtn.type = "button";
  backBtn.onclick = () => onBackToWriteTurn?.();
  const desc = el("div", "", "mi-unit-crumb-desc");
  desc.append(el("span", "来自写入明细"));
  if (fromWriteTurn.event_id) desc.append(el("code", fromWriteTurn.event_id));
  if (fromWriteTurn.session_id) desc.append(el("span", fromWriteTurn.session_id, "mi-badge"));
  topRow.append(backBtn, desc);
  crumb.append(topRow);
  return crumb;
}

export function renderUnitRecordInto(
  container,
  record,
  { fromQuestion = null, fromWriteTurn = null, onBackToQuestion, onBackToWriteTurn, onSwitchRecalled } = {},
) {
  container.replaceChildren();
  if (fromWriteTurn) container.append(renderWriteBreadcrumb(fromWriteTurn, onBackToWriteTurn));
  else if (fromQuestion) container.append(renderQuestionBreadcrumb(fromQuestion, onBackToQuestion, onSwitchRecalled));

  const attrBar = el("div", "", "mi-unit-head");
  const attrLeft = el("div", "", "mi-inline-tags");
  attrLeft.append(el("span", tierFull(record.tier), "mi-badge is-accent"));
  const lcTxt = LIFECYCLE_SHORT[record.lifecycle] || record.lifecycle;
  if (lcTxt) attrLeft.append(el("span", lcTxt, "mi-badge" + (record.lifecycle === "active" ? " is-pass" : "")));
  const temp = record.temporal && typeof record.temporal === "object" ? record.temporal : {};
  const primaryTime = temp.t_event || temp.event_time || temp.occurred_at || temp.t_ingest || temp.created_at;
  if (primaryTime) attrLeft.append(el("span", shortTime(primaryTime), "mi-badge"));
  const copyIdBtn = el("button", `复制 ID · ${shortId(record.id)}`, "mi-mini-link");
  copyIdBtn.type = "button";
  copyIdBtn.title = record.id;
  copyIdBtn.onclick = () => copyText(record.id, "记忆 ID");
  attrBar.append(attrLeft, copyIdBtn);
  container.append(attrBar);

  const scroll = el("div", "", "mi-insp-scroll");
  const l0 = String(record.layers?.l0 || "").trim();
  const l1 = String(record.layers?.l1 || "").trim();
  const fullText = (record.segments || []).map((p) => p.content).filter(Boolean).join("\n").trim();
  if (l0) { const c = el("section", "", "mi-content-card is-l0"); c.append(el("div", "L0 记忆摘要", "mi-card-k"), el("div", l0, "mi-card-v")); scroll.append(c); }
  if (l1 && l1 !== l0) { const c = el("section", "", "mi-content-card"); c.append(el("div", "L1 概览", "mi-card-k"), el("div", l1, "mi-card-v")); scroll.append(c); }
  if (fullText) { const c = el("section", "", "mi-content-card"); c.append(el("div", "完整记忆正文（L2 / 片段）", "mi-card-k"), el("div", fullText, "mi-card-v is-body")); scroll.append(c); }
  if (!l0 && !l1 && !fullText) scroll.append(el("p", "该条记忆记录没有可读正文内容。", "muted"));

  if (Array.isArray(record.tags) && record.tags.length) {
    const tagRow = el("div", "", "mi-tag-row");
    tagRow.append(el("span", "标签", "mi-card-k"));
    for (const tg of record.tags) if (tg) tagRow.append(el("span", `#${tg}`, "mi-badge"));
    scroll.append(tagRow);
  }

  const timeMeta = [];
  for (const [k, v] of Object.entries(temp)) if (v) timeMeta.push([TIME_FIELD_LABELS[k] || k, shortTime(v)]);
  if (record.provenance && typeof record.provenance === "object") {
    const provTxt = Object.entries(record.provenance)
      .filter(([, v]) => v !== null && v !== undefined && v !== "")
      .map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`)
      .join(" · ");
    if (provTxt) timeMeta.push(["溯源信息", provTxt]);
  } else if (record.provenance) timeMeta.push(["溯源信息", String(record.provenance)]);
  if (record.source_ref && (typeof record.source_ref !== "object" || Object.keys(record.source_ref).length)) {
    timeMeta.push(["来源引用", printable(record.source_ref)]);
  }
  if (record.supersedes && (!Array.isArray(record.supersedes) || record.supersedes.length)) {
    timeMeta.push(["替代记录", printable(record.supersedes)]);
  }
  if (timeMeta.length) {
    const det = el("details", "", "mi-fold");
    det.append(el("summary", "时间与溯源"));
    const dl = el("dl", "", "mi-kv");
    for (const [k, v] of timeMeta) dl.append(el("dt", k), el("dd", v));
    det.append(dl);
    scroll.append(det);
  }

  const scopeDet = el("details", "", "mi-fold");
  scopeDet.append(el("summary", "作用域与元数据"));
  const sdl = el("dl", "", "mi-kv");
  sdl.append(el("dt", "Scope 路径"), el("dd", formatScopePath(record.scope)));
  if (record.user_metadata && Object.keys(record.user_metadata).length) sdl.append(el("dt", "用户元数据"), el("dd", printable(record.user_metadata)));
  if (record.system_metadata && Object.keys(record.system_metadata).length) sdl.append(el("dt", "系统元数据"), el("dd", printable(record.system_metadata)));
  scopeDet.append(sdl);
  scroll.append(scopeDet);

  const rawDet = el("details", "", "mi-fold");
  const rawText = JSON.stringify(record, null, 2);
  const rawCopy = el("button", "复制 JSON", "btn-sm mi-raw-copy");
  rawCopy.type = "button";
  rawCopy.onclick = (ev) => { ev.preventDefault(); copyText(rawText, "原始 JSON"); };
  const rawHead = el("div", "", "mi-raw-head");
  rawHead.append(rawCopy);
  rawDet.append(el("summary", "原始 JSON"), rawHead, el("pre", rawText, "mi-pre"));
  scroll.append(rawDet);
  container.append(scroll);
}
