// Live daily/suite progress bar renderer shared by task detail & batch views.
import { batchKindInfo, escapeHTML, formatClockDuration } from "../core/format.js";

export function renderDailyLiveBar(status) {
  if (!status || !status.active) return "";
  const liveInfo = batchKindInfo(status);
  const phaseLabels = {
    starting: "正在启动",
    preflight: "环境预检中",
    running: `${liveInfo.tagLabel}运行中`,
    reporting: "汇总报告生成中",
    stopping: "正在停止，等待进程退出",
    finalizing: "正在生成报告并清理环境",
    unknown: "正在核对进程状态",
  };
  const phaseTxt = phaseLabels[status.phase] || `${liveInfo.tagLabel}运行中`;
  const src = status.sut_source || {};
  const srcTxt = src.repo_label
    ? `${src.repo_label}${src.ref ? ` @ ${src.ref}` : ""}${src.commit ? ` (${String(src.commit).slice(0, 8)})` : ""}`
    : "";
  const cacheParts = [];
  if (status.cache?.llm) {
    cacheParts.push(`LLM 缓存命中 ${status.cache.llm.hit_rate_percent}% (${status.cache.llm.hits}/${status.cache.llm.total})`);
  }
  if (status.cache?.embedding) {
    cacheParts.push(`Embedding 缓存命中 ${status.cache.embedding.hit_rate_percent}%`);
  }
  const targetsHtml = (status.targets || [])
    .map((t) => {
      const hb = t.jobs?.history_build;
      const qe = t.jobs?.query_eval;
      const parts = [];
      let pct = 0;
      if (hb && hb.total > 0) parts.push(`构建历史 ${hb.succeeded}/${hb.total}${hb.running ? `（运行 ${hb.running}）` : ""}`);
      if (qe && qe.total > 0) parts.push(`问答评测 ${qe.succeeded}/${qe.total}${qe.running ? `（运行 ${qe.running}）` : ""}`);
      const totalAll = (hb?.total || 0) + (qe?.total || 0);
      const doneAll = (hb?.succeeded || 0) + (qe?.succeeded || 0);
      if (totalAll > 0) pct = Math.min(100, Math.round((100 * doneAll) / totalAll));
      else if (t.has_report) pct = 100;
      const tCache = [];
      if (t.cache?.llm) tCache.push(`LLM ${t.cache.llm.hit_rate_percent}%`);
      if (t.cache?.embedding) tCache.push(`Emb ${t.cache.embedding.hit_rate_percent}%`);
      return `<div class="daily-live-target">
        <div class="daily-live-target-row">
          <span><strong>${escapeHTML(t.subject_name)}</strong>${t.config_group ? ` <small>（${escapeHTML(t.config_group)}）</small>` : ""} <span class="badge ${t.is_running ? "running" : t.has_report ? "succeeded" : ""}">${escapeHTML(t.state)}</span></span>
          <span>${escapeHTML(parts.join(" · ") || "等待调度")}${tCache.length ? ` · ${escapeHTML(tCache.join(" / "))}` : ""}</span>
        </div>
        <div class="daily-progress-track"><div class="daily-progress-fill" data-progress-pct="${pct}"></div></div>
      </div>`;
    })
    .join("");
  const logHtml = status.log_tail
    ? `<details class="daily-live-log"><summary>查看最近运行日志（最新 40 行）</summary><pre>${escapeHTML(status.log_tail)}</pre></details>`
    : "";
  const nowMs = Date.now();
  const elapsedAttr =
    status.elapsed_seconds != null && Number.isFinite(Number(status.elapsed_seconds))
      ? ` data-live-since="${Math.round(nowMs - Number(status.elapsed_seconds) * 1000)}" data-live-fmt="clock"`
      : "";
  const remainingAttr =
    status.remaining_seconds != null && Number.isFinite(Number(status.remaining_seconds))
      ? ` data-live-until="${Math.round(nowMs + Number(status.remaining_seconds) * 1000)}"`
      : "";
  return `<section class="daily-live-card" aria-label="${escapeHTML(liveInfo.tagLabel)}实时进度">
    <div class="daily-live-head">
      <div class="daily-live-title">
        <i class="live-dot" aria-hidden="true"></i>
        <strong>${escapeHTML(phaseTxt)}</strong>
        ${status.batch_id ? `<code>${escapeHTML(status.batch_id)}</code>` : ""}
        ${srcTxt ? `<span class="branch-pill${status.is_official_main ? " official" : ""}">${escapeHTML(srcTxt)}</span>` : ""}
      </div>
      <div class="actions">
        ${status.can_stop ? '<button type="button" id="daily-stop-btn" class="danger-btn">优雅停止</button>' : ''}
      </div>
    </div>
    <div class="daily-live-meta">
      <span>已耗时 <strong${elapsedAttr}>${escapeHTML(formatClockDuration(status.elapsed_seconds))}</strong></span>
      ${status.deadline_at ? `<span>截止时间 <strong>${escapeHTML(status.deadline_at)}</strong>${status.remaining_seconds != null ? `（剩余 <span${remainingAttr}>${escapeHTML(formatClockDuration(status.remaining_seconds))}</span>）` : ""}</span>` : ""}
      ${cacheParts.length ? `<span>${escapeHTML(cacheParts.join(" · "))}</span>` : ""}
    </div>
    ${targetsHtml ? `<div class="daily-live-targets">${targetsHtml}</div>` : '<p class="muted daily-live-empty">正在初始化批次任务目录与环境预检…</p>'}
    ${logHtml}
  </section>`;
}
