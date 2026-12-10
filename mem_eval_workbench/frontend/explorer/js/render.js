// Pure rendering helpers for Explorer: verification banner, origin bar, and record buttons.
import { byId, IS_MCP, node, st, TIER_LABELS } from "./api.js";

const VERIFY_STOPWORDS = new Set([
  "the", "and", "for", "with", "that", "this", "these", "those", "from", "into", "about",
  "have", "has", "had", "was", "were", "are", "been", "being", "will", "would", "could",
  "should", "can", "may", "might", "did", "does", "not", "yes", "no", "you", "your", "yours",
  "our", "their", "his", "her", "its", "who", "what", "when", "where", "which", "why", "how",
  "user", "assistant", "based", "conversation", "mentioned", "worked", "using", "used",
  "during", "after", "before", "between", "under", "over", "also", "just", "very", "more",
  "most", "some", "any", "all", "both", "each", "other", "than", "then", "there", "here",
]);

export function extractVerificationKeywords(q) {
  const candidates = [];
  const seen = new Set();
  const add = (raw) => {
    const clean = String(raw || "").trim();
    if (!clean || clean.length < 2) return;
    const key = clean.toLowerCase();
    if (seen.has(key) || VERIFY_STOPWORDS.has(key)) return;
    seen.add(key);
    candidates.push(clean);
  };
  const extractTokens = (text) => {
    const matches = String(text || "").match(/[\u4e00-\u9fff]{2,8}|[A-Za-z0-9][A-Za-z0-9_.:-]{1,28}/g) || [];
    for (const rawTok of matches) {
      const tok = rawTok.replace(/^[:._-]+|[:._-]+$/g, "");
      if (tok.length < 2) continue;
      const low = tok.toLowerCase();
      if (/^[a-z]+$/.test(low) && (low.length < 3 || VERIFY_STOPWORDS.has(low))) continue;
      add(tok);
      if (candidates.length >= 6) return;
    }
  };
  const refs = (q.reference_answers || []).map((x) => String(x || "").trim()).filter(Boolean);
  for (const ref of refs) {
    const stripped = ref.replace(/[.,!?;:"'()（）《》【】]/g, " ").replace(/\s+/g, " ").trim();
    if (stripped.length >= 2 && stripped.length <= 22 && stripped.split(" ").length <= 2) add(stripped);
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

export function appendHighlightedText(container, text, queryStr) {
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
    if (i % 2 === 1) container.append(node("mark", parts[i], "hit-mark"));
    else container.append(document.createTextNode(parts[i]));
  }
}

export function updateDetailHeadingForView() {
  const titleEl = byId("detail-title");
  if (!titleEl) return;
  if (st.view === "questions") titleEl.textContent = "召回记忆详情";
  else if (st.view === "records") titleEl.textContent = "落库记忆详情";
  else if (st.view === "search") titleEl.textContent = IS_MCP ? "检索命中详情" : "试查命中详情";
  else titleEl.textContent = "记忆详情";
}

export function renderDetailOrigin(selectedUnitId = "", onLoadRecord = null) {
  const originEl = byId("detail-origin");
  if (!originEl) return;
  originEl.replaceChildren();
  if (st.view === "questions" && st.activeQuestionContexts) {
    const { queryId, entries } = st.activeQuestionContexts;
    originEl.hidden = false;
    const desc = node("div", "", "detail-origin-line");
    const cur =
      (st.detailOriginMeta?.kind === "question" && st.detailOriginMeta.queryId === queryId
        ? entries.find((e) => e.ctx === st.detailOriginMeta.ctx)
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
      if (typeof cur.ctx.score === "number") desc.append(node("span", "相关度 " + cur.ctx.score.toFixed(3), "muted"));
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
      for (const entry of entries.slice(0, maxPills)) {
        const { ctx, li } = entry;
        const canOpen = Boolean(ctx.unit_id && ctx.exists_in_snapshot);
        const btn = node("button", "#" + (ctx.rank ?? "—") + (ctx.is_gold ? " ★" : ""), "detail-rank-pill" + (ctx.is_gold ? " is-gold" : ""));
        btn.type = "button";
        btn.disabled = !canOpen;
        btn.setAttribute("aria-pressed", String(Boolean(selectedUnitId && cur && cur.ctx === ctx)));
        btn.title = canOpen
          ? "查看召回 #" + (ctx.rank ?? "—") + (ctx.is_gold ? "（标准证据命中）" : "") + " · " + ctx.unit_id
          : "该条召回不在当前持久化快照中";
        if (canOpen) {
          btn.addEventListener("click", () => {
            st.detailOriginMeta = { kind: "question", queryId, ctx };
            onLoadRecord?.(ctx.unit_id, li);
          });
        }
        strip.append(btn);
      }
      if (entries.length > maxPills) strip.append(node("span", "等共 " + entries.length + " 条（可在左侧展开全部）", "muted"));
      originEl.append(strip);
    }
    return;
  }
  if (st.view === "records" && selectedUnitId) {
    originEl.hidden = false;
    const desc = node("div", "", "detail-origin-line");
    desc.append(
      node("span", "关联说明：", "detail-origin-k"),
      node("span", st.recordQuery ? "来自当前对话样本记忆快照中命中「" + st.recordQuery + "」的记录" : "来自当前对话样本写入记忆库的离线快照"),
    );
    originEl.append(desc);
    return;
  }
  originEl.hidden = true;
}

export function resetDetail(onLoadRecord = null) {
  st.detailRequest?.abort();
  byId("detail-body").hidden = true;
  byId("detail-body").replaceChildren();
  updateDetailHeadingForView();
  byId("detail-subtitle").textContent =
    st.view === "questions"
      ? "选择左侧题目下方的召回记忆（或上方快捷序号），查看其完整落库内容。"
      : "点击左侧任意记忆记录查看其完整落库内容。";
  renderDetailOrigin("", onLoadRecord);
  document.querySelectorAll("tr.selected, li.selected, .q-retrieved-item.selected").forEach((row) => row.classList.remove("selected"));
}

export function renderVerifyBanner(onLoadRecords) {
  const banner = byId("verify-banner");
  const ctxEl = byId("verify-context");
  const chipsEl = byId("verify-chips");
  const recordQueryInput = byId("record-query");
  const recordQueryClear = byId("record-query-clear");
  if (!banner || !ctxEl || !chipsEl) return;
  if (!st.verifyContext || IS_MCP) {
    banner.hidden = true;
    return;
  }
  banner.hidden = false;
  ctxEl.replaceChildren(node("span", "正在核查 "), node("code", st.verifyContext.queryId));
  if (st.verifyContext.refText) {
    const refShort = st.verifyContext.refText.length > 64 ? st.verifyContext.refText.slice(0, 63) + "…" : st.verifyContext.refText;
    const refVal = node("strong", refShort);
    refVal.title = st.verifyContext.refText;
    ctxEl.append(node("span", " · 标准答案：", "muted"), refVal);
  }
  chipsEl.replaceChildren();
  const keywords = st.verifyContext.keywords || [];
  if (keywords.length) {
    chipsEl.hidden = false;
    chipsEl.append(node("span", "快捷词：", "verify-chips-label"));
    for (const kw of keywords) {
      const btn = node("button", kw, "verify-chip");
      btn.type = "button";
      btn.setAttribute("aria-pressed", String(st.recordQuery.toLowerCase() === kw.toLowerCase()));
      btn.addEventListener("click", () => {
        st.recordQuery = kw;
        if (recordQueryInput) recordQueryInput.value = kw;
        if (recordQueryClear) recordQueryClear.hidden = false;
        st.autoSelectNextRecord = true;
        renderVerifyBanner(onLoadRecords);
        onLoadRecords?.(0);
      });
      chipsEl.append(btn);
    }
    const allBtn = node("button", "全部快照", "verify-chip");
    allBtn.type = "button";
    allBtn.setAttribute("aria-pressed", String(!st.recordQuery));
    allBtn.addEventListener("click", () => {
      st.recordQuery = "";
      if (recordQueryInput) recordQueryInput.value = "";
      if (recordQueryClear) recordQueryClear.hidden = true;
      st.autoSelectNextRecord = false;
      renderVerifyBanner(onLoadRecords);
      onLoadRecords?.(0);
    });
    chipsEl.append(allBtn);
  } else {
    chipsEl.hidden = true;
  }
}

export function recordButton(id, preview, info, row, onLoadRecord, highlightQuery = "") {
  const button = node("button", "", "record-link");
  button.type = "button";
  const previewEl = node("span", "", "record-preview");
  appendHighlightedText(previewEl, preview || "（空内容）", highlightQuery);
  button.append(previewEl, node("span", info || id, "record-id"));
  button.addEventListener("click", () => onLoadRecord(id, row));
  return button;
}

export function updateTierOptions(tierCounts) {
  if (!tierCounts || typeof tierCounts !== "object") return;
  const select = byId("tier");
  const cur = select.value;
  for (const opt of select.options) {
    const base = TIER_LABELS.find(([v]) => v === opt.value)?.[1] || opt.value;
    opt.textContent = base + " (" + (tierCounts[opt.value] ?? 0) + ")";
  }
  select.value = cur;
}
