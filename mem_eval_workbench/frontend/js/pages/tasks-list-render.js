// Table row HTML renderers and pure list helpers for Tasks & Daily Suites (#/tasks).
import { badge, reportLink, storageLink } from "../core/dom.js";
import {
  batchKindInfo,
  batchPresetLabel,
  duration,
  escapeHTML,
  fmtBatchTime,
  formatClockDuration,
  percent,
  time,
} from "../core/format.js";
import { hasStorage, state } from "../core/state.js";
import { sampleLabel } from "../components/sample-editor.js";

export const PAGE_SIZE_OPTIONS = [10, 20, 50];

export const TASK_STATUS_FILTER_OPTIONS = [
  ["running", "运行中"],
  ["succeeded", "已完成"],
  ["partial", "部分完成"],
  ["failed", "失败"],
  ["time_boxed", "达到时间上限"],
  ["stopped", "已停止"],
  ["interrupted", "已中断"],
];

export function filterStandaloneTasks(items) {
  return (items || []).filter((t) => !t?.daily_batch_id && !t?.daily_routine);
}

export function paginateItems(items, rawPage, rawPageSize) {
  const list = items || [];
  const pageSize = PAGE_SIZE_OPTIONS.includes(Number(rawPageSize)) ? Number(rawPageSize) : 10;
  const totalItems = list.length;
  const totalPages = Math.max(1, Math.ceil(totalItems / pageSize));
  const page = Math.min(Math.max(1, Number(rawPage) || 1), totalPages);
  const startIdx = (page - 1) * pageSize;
  const slice = list.slice(startIdx, startIdx + pageSize);
  const start = totalItems === 0 ? 0 : startIdx + 1;
  const end = Math.min(startIdx + pageSize, totalItems);
  return { slice, page, pageSize, totalItems, totalPages, start, end };
}

export function parseBatchOrIsoMs(val) {
  if (!val) return 0;
  const s = String(val).trim();
  const bm = /^(\d{4}-\d{2}-\d{2})(?:_(\d{2})-(\d{2})-(\d{2}))?$/.exec(s);
  if (bm) {
    const iso = bm[2] ? `${bm[1]}T${bm[2]}:${bm[3]}:${bm[4]}+08:00` : `${bm[1]}T00:00:00+08:00`;
    const ms = Date.parse(iso);
    return Number.isFinite(ms) ? ms : 0;
  }
  const ms = Date.parse(s);
  return Number.isFinite(ms) ? ms : 0;
}

export function renderProgressCell(done, planned, status, jobs = null) {
  if (status === "running" || status === "stopping") {
    const hb = jobs?.history_build;
    if (hb?.total > 0 && (!done || done === 0)) {
      const rate = (100 * (hb.succeeded || 0)) / hb.total;
      const pctWidth = Math.max(0, Math.min(100, rate));
      const runNote = hb.running ? ` · ${hb.running} 并发` : "";
      return `<div class="progress-cell"><div class="progress-head"><strong>构建历史 ${hb.succeeded || 0}/${hb.total}</strong><small>${planned ? `${planned} 题待答` : ""}${runNote}</small></div><div class="progress-bar" aria-hidden="true"><span class="progress-fill ${escapeHTML(status)}" data-progress-pct="${pctWidth.toFixed(2)}"></span></div></div>`;
    }
    if (done == null || !planned) {
      return `<div class="suite-summary-cell"><strong>准备中</strong><small>— / ${planned ?? "—"} 题</small></div>`;
    }
    const rate = (100 * done) / planned;
    const pctWidth = Math.max(0, Math.min(100, rate));
    return `<div class="progress-cell"><div class="progress-head"><strong>${percent(rate)}</strong><small>${done} / ${planned} 题</small></div><div class="progress-bar" aria-hidden="true"><span class="progress-fill ${escapeHTML(status)}" data-progress-pct="${pctWidth.toFixed(2)}"></span></div></div>`;
  }
  if (done == null || !planned) {
    return `<div class="suite-summary-cell"><strong>—</strong><small>— / ${planned ?? "—"} 题</small></div>`;
  }
  const rate = (100 * done) / planned;
  return `<div class="suite-summary-cell"><strong>${done}/${planned} 题</strong><small>完成率 ${percent(rate)}</small></div>`;
}

export function renderChildRow(sub, availTargets, isArchived = false, opts = {}) {
  const compareMode = Boolean(opts.compareMode);
  const diffKey = `daily:${sub.run_dir}`;
  const actions = [];
  if (sub.has_html) actions.push(`<a href="${escapeHTML(sub.html_url)}" target="_blank" rel="noopener noreferrer">报告 ↗</a>`);
  else if (sub.status === "running") actions.push(`<a href="#/suite/${encodeURIComponent(sub.batch_id)}">进度详情</a>`);
  const matchedAvail = availTargets.find(
    (item) => (sub.target_id && item.id === sub.target_id) || (sub.run_name && item.output_dir === sub.run_name) || (sub.routine_config_id && item.task_id === sub.routine_config_id),
  );
  const subProfileId = sub.profile_id || matchedAvail?.profile_id || "";
  if (subProfileId) actions.push(`<a target="_blank" rel="noopener" href="#/profile-edit/${encodeURIComponent(subProfileId)}">编辑方案 ↗</a>`);
  else if (sub.console_task_id) actions.push(`<a href="#/task/${escapeHTML(sub.console_task_id)}">查看配置</a>`);
  if (sub.console_task_id && sub.subject_id === "agent_memory") actions.push(`<a href="#/storage?task=${escapeHTML(sub.console_task_id)}">记忆</a>`);
  const titleLabel = sub.config_group ? `${sub.subject_name} · ${sub.config_group}` : sub.subject_name;
  const subMeta = [];
  if (sub.commit) subMeta.push(`commit ${sub.commit}`);
  if (sub.cutoff) subMeta.push(`Top ${sub.cutoff}`);
  if (sub.cache?.llm) subMeta.push(`LLM缓存 ${sub.cache.llm.hit_rate_percent}%`);
  if (sub.is_smoke) subMeta.push("冒烟集");
  if (isArchived) subMeta.push(sub.run_name);
  const titleHref = sub.console_task_id ? `#/task/${escapeHTML(sub.console_task_id)}` : "";
  let subDurHtml = "—";
  if (!sub.is_running && sub.started_at && sub.finished_at) {
    const sMs = Date.parse(sub.started_at);
    const eMs = Date.parse(sub.finished_at);
    if (Number.isFinite(sMs) && Number.isFinite(eMs) && eMs >= sMs) subDurHtml = escapeHTML(formatClockDuration((eMs - sMs) / 1000));
  } else if (!sub.is_running && sub.elapsed_seconds != null && Number.isFinite(Number(sub.elapsed_seconds))) {
    subDurHtml = escapeHTML(formatClockDuration(Number(sub.elapsed_seconds)));
  } else if (sub.is_running && sub.started_at && Number.isFinite(Date.parse(sub.started_at))) {
    subDurHtml = `<span data-live-since="${Date.parse(sub.started_at)}" data-live-fmt="clock">${escapeHTML(formatClockDuration((Date.now() - Date.parse(sub.started_at)) / 1000))}</span>`;
  }
  const leadingHtml = compareMode
    ? `<label class="compare-choice"><input type="checkbox" data-compare="${escapeHTML(diffKey)}" aria-label="选择报告 ${escapeHTML(titleLabel)}"></label>`
    : '<span class="tree-leaf-dot" aria-hidden="true"></span>';
  return `<tr class="tree-child-row${isArchived ? " is-archived" : ""}">
    <td><div class="tree-child-entry">
      ${leadingHtml}
      <div>
        ${titleHref ? `<a href="${titleHref}">${escapeHTML(titleLabel)}</a>` : sub.has_html ? `<a href="${escapeHTML(sub.html_url)}" target="_blank" rel="noopener noreferrer">${escapeHTML(titleLabel)}</a>` : `<strong>${escapeHTML(titleLabel)}</strong>`}
        ${subMeta.length ? `<small class="mono">${escapeHTML(subMeta.join(" · "))}</small>` : ""}
      </div>
    </div></td>
    <td class="col-fit">${badge(sub)}</td>
    <td class="col-fit mono">${sub.started_at ? time(sub.started_at) : "—"}</td>
    <td class="col-fit num">${subDurHtml}</td>
    <td class="col-fit">${renderProgressCell(sub.succeeded, sub.planned, sub.status)}</td>
    <td class="col-fit col-center">${percent(sub.score)}</td>
    <td class="col-fit col-actions"><div class="task-links">${actions.join("") || '<span class="muted">—</span>'}</div></td>
  </tr>`;
}

export function renderSuiteRows(b, availTargets, opts = {}) {
  const compareMode = Boolean(opts.compareMode);
  const isExpanded = state.expandedSuites.has(b.batch_id);
  const info = batchKindInfo(b);
  const src = b.sut_source || {};
  const isDefaultRepo = !src.repo_label || src.repo_label === "openJiuwen/agent-memory";
  const srcLabel = b.is_official_main || isDefaultRepo
    ? `${src.ref || "mem2.0"}${src.short_commit ? ` · ${src.short_commit}` : ""}`
    : `${src.repo_label}${src.ref ? ` @ ${src.ref}` : ""}${src.short_commit ? ` · ${src.short_commit}` : ""}`;
  const subParts = [srcLabel, batchPresetLabel(b, false)];
  if (b.triggered_by) subParts.push(`触发 ${b.triggered_by}`);
  const nowMs = Date.now();
  const elapsedAttr = b.active && b.elapsed_seconds != null && Number.isFinite(Number(b.elapsed_seconds))
    ? ` data-live-since="${Math.round(nowMs - Number(b.elapsed_seconds) * 1000)}" data-live-fmt="clock"` : "";
  const elapsedText = b.elapsed_seconds != null ? formatClockDuration(b.elapsed_seconds) : "—";
  const suiteSummaryHtml = b.active
    ? `<div class="suite-summary-cell"><strong>${b.completed_targets}/${b.total_targets} 目标完成</strong><small>${b.report_count} 份已出报告</small></div>`
    : `<div class="suite-summary-cell"><strong>${b.completed_targets}/${b.total_targets} 目标</strong><small>${b.report_count} 份报告</small></div>`;
  const isProtectedFormal = Boolean(b.is_formal_daily && Number(b.completed_targets || 0) > 0);
  const suiteActions = [];
  if (b.has_summary) suiteActions.push(`<a href="${escapeHTML(b.summary_url)}" target="_blank" rel="noopener noreferrer">汇总对比 ↗</a>`);
  suiteActions.push(`<a href="#/suite/${encodeURIComponent(b.batch_id)}">详情</a>`);
  if (b.active && b.can_stop) {
    suiteActions.push(`<button type="button" class="btn-sm danger-btn" data-stop-suite="${escapeHTML(b.batch_id)}" data-suite-kind="${escapeHTML(info.tagLabel)}">优雅停止</button>`);
  } else if (!b.active) {
    suiteActions.push(
      `<button type="button" class="link-btn danger-link" data-delete-suite="${escapeHTML(b.batch_id)}" data-suite-label="${escapeHTML(info.fullTitle || info.title)}" data-protected-formal="${isProtectedFormal ? "1" : "0"}" data-completed-targets="${Number(b.completed_targets || 0)}" data-total-targets="${Number(b.total_targets || 0)}">删除</button>`,
    );
  }
  let html = `<tr class="tree-suite-row">
    <td><div class="tree-suite-entry">
      <button type="button" class="tree-toggle" data-toggle-suite="${escapeHTML(b.batch_id)}" aria-expanded="${isExpanded}" aria-label="${isExpanded ? "收起" : "展开"}批次 ${escapeHTML(b.batch_id)}"><i aria-hidden="true"></i></button>
      <div><a href="#/suite/${encodeURIComponent(b.batch_id)}"><strong>${escapeHTML(info.title)}</strong></a><span class="source-tag ${info.tagClass}">${info.tagLabel}</span><small>${escapeHTML(subParts.join(" · "))}</small></div>
    </div></td>
    <td class="col-fit">${badge(b)}</td>
    <td class="col-fit mono">${b.started_at ? time(b.started_at) : escapeHTML(fmtBatchTime(b.batch_id))}</td>
    <td class="col-fit num"${elapsedAttr}>${escapeHTML(elapsedText)}</td>
    <td class="col-fit">${suiteSummaryHtml}</td>
    <td class="col-fit col-center">${percent(b.primary_score)}</td>
    <td class="col-fit col-actions"><div class="task-links">${suiteActions.join("")}</div></td>
  </tr>`;
  if (b.active) {
    const activeTarget = (b.targets || []).find((t) => t.is_running) || (b.targets || [])[0];
    const hb = activeTarget?.jobs?.history_build;
    const qe = activeTarget?.jobs?.query_eval;
    const liveParts = [];
    if (hb?.total) liveParts.push(`构建历史 <strong>${hb.succeeded}/${hb.total}</strong>`);
    if (qe?.total) liveParts.push(`问答评测 <strong>${qe.succeeded}/${qe.total}</strong>`);
    if (b.cache?.llm) liveParts.push(`LLM 缓存 <strong>${b.cache.llm.hit_rate_percent}%</strong>`);
    if (b.cache?.embedding) liveParts.push(`Embedding 缓存 <strong>${b.cache.embedding.hit_rate_percent}%</strong>`);
    if (b.deadline_at) {
      const remAttr = b.remaining_seconds != null && Number.isFinite(Number(b.remaining_seconds)) ? ` data-live-until="${Math.round(nowMs + Number(b.remaining_seconds) * 1000)}"` : "";
      liveParts.push(`截止 <strong>${escapeHTML(b.deadline_at)}</strong>${b.remaining_seconds != null ? `（剩余 <span${remAttr}>${escapeHTML(formatClockDuration(b.remaining_seconds))}</span>）` : ""}`);
    }
    if (liveParts.length) html += `<tr class="tree-live-row"><td colspan="7"><div class="tree-live-bar"><i class="live-dot" aria-hidden="true"></i>${liveParts.join(" · ")}</div></td></tr>`;
  }
  if (isExpanded) {
    for (const sub of b.targets || []) html += renderChildRow(sub, availTargets, false, { compareMode });
    const archived = b.archived_runs || [];
    if (archived.length) {
      const archOpen = state.expandedArchived.has(b.batch_id);
      html += `<tr class="tree-archived-row"><td colspan="7"><button type="button" class="tree-archived-btn" data-toggle-archived="${escapeHTML(b.batch_id)}">${archOpen ? "▾ 收起" : "▸ 展开"}同日历史重跑记录（${archived.length} 条）</button></td></tr>`;
      if (archOpen) for (const sub of archived) html += renderChildRow(sub, availTargets, true, { compareMode });
    }
  }
  return html;
}

export function renderStandaloneRow(t, opts = {}) {
  const compareMode = Boolean(opts.compareMode);
  const diffKey = `task:${t.id}`;
  const actions = [];
  if (t.has_report) actions.push(reportLink(t.id));
  else actions.push(`<a href="#/task/${encodeURIComponent(t.id)}">查看进度</a>`);
  if (t.matched_daily_baseline?.diff_url) {
    const b = t.matched_daily_baseline;
    actions.push(`<a href="${escapeHTML(b.diff_url)}" target="_blank" rel="noopener noreferrer" title="对比最新正式日评 ${escapeHTML(b.date)} ${escapeHTML(b.config_group)}">对比日评 Diff ↗</a>`);
  }
  if (hasStorage(t)) actions.push(storageLink(t.id));
  if (t.status !== "running" && t.status !== "queued") {
    actions.push(`<button type="button" class="link-btn danger-link" data-delete-task="${escapeHTML(t.id)}" data-task-name="${escapeHTML(t.config.name)}">删除</button>`);
  }
  const metaParts = [sampleLabel(t.config.sample, state.settings.samples), `Top ${t.config.cutoff}`];
  if (t.sut_source_resolved?.repo_label) {
    const repo = t.sut_source_resolved.repo_label === "openJiuwen/agent-memory" ? "" : t.sut_source_resolved.repo_label;
    const ref = t.sut_source_resolved.ref || "";
    const label = repo && ref ? `${repo}@${ref}` : repo || ref;
    if (label) metaParts.push(label);
  } else if (t.config.sut_source?.ref) {
    metaParts.push(t.config.sut_source.ref);
  }
  if (t.cache_stats?.llm) metaParts.push(`LLM缓存 ${t.cache_stats.llm.hit_rate_percent}%`);
  if (t.cache_stats?.embedding) metaParts.push(`Emb ${t.cache_stats.embedding.hit_rate_percent}%`);
  if (t.created_by) metaParts.push(`创建人 ${t.created_by}`);
  const startMs = t.started ? Date.parse(t.started) : Number.NaN;
  const endMs = t.ended ? Date.parse(t.ended) : t.status === "running" ? Date.now() : Number.NaN;
  const durSecs = Number.isFinite(startMs) && Number.isFinite(endMs) && endMs >= startMs ? (endMs - startMs) / 1000 : null;
  const durText = durSecs != null ? escapeHTML(formatClockDuration(durSecs)) : duration(t);
  const liveStartAttr = t.status === "running" && Number.isFinite(startMs) ? ` data-live-since="${startMs}" data-live-fmt="clock"` : "";
  const leadingHtml = compareMode
    ? `<span class="row-leading-slot"><label class="compare-choice"><input type="checkbox" data-compare="${escapeHTML(diffKey)}" aria-label="选择任务 ${escapeHTML(t.id)}"></label></span>`
    : '<span class="row-leading-slot" aria-hidden="true"><span class="row-leading-dot"></span></span>';
  return `<tr>
    <td><div class="task-entry">
      ${leadingHtml}
      <div>
        <a href="#/task/${encodeURIComponent(t.id)}">${escapeHTML(t.config.name)}</a><span class="source-tag routine">单任务</span>
        <small title="任务 ID：${escapeHTML(t.id)}">${escapeHTML(metaParts.join(" · "))} · <span class="mono">#${escapeHTML(String(t.id || "").slice(0, 8))}</span></small>
      </div>
    </div></td>
    <td class="col-fit">${badge(t)}</td>
    <td class="col-fit mono">${time(t.started)}</td>
    <td class="col-fit num"${liveStartAttr}>${durText}</td>
    <td class="col-fit">${renderProgressCell(t.completed, t.planned, t.status, t.jobs)}</td>
    <td class="col-fit col-center">${percent(t.score)}</td>
    <td class="col-fit col-actions"><div class="task-links">${actions.join("")}</div></td>
  </tr>`;
}

export function renderPaginationBar({ page, totalPages, totalItems, pageSize, start, end }) {
  if (totalItems === 0) return "";
  const pages = [];
  for (let p = 1; p <= totalPages; p += 1) {
    if (p === 1 || p === totalPages || Math.abs(p - page) <= 1) pages.push(p);
    else if (pages[pages.length - 1] !== "…") pages.push("…");
  }
  const pageButtons = pages
    .map((p) =>
      p === "…"
        ? '<span class="page-ellipsis" aria-hidden="true">…</span>'
        : `<button type="button" class="btn-sm page-num" data-page="${p}" aria-current="${p === page ? "page" : "false"}">${p}</button>`,
    )
    .join("");
  const sizeOpts = PAGE_SIZE_OPTIONS.map(
    (n) => `<option value="${n}"${n === pageSize ? " selected" : ""}>${n} 条/页</option>`,
  ).join("");
  return `<div class="tasks-pagination" aria-label="分页导航">
    <span class="pagination-info">共 <strong>${totalItems}</strong> 条 · 显示第 ${start}–${end} 条</span>
    <div class="pagination-controls">
      <select id="tasks-page-size" aria-label="每页显示条数">${sizeOpts}</select>
      ${totalPages > 1 ? `<button type="button" class="btn-sm" data-page="${page - 1}" ${page <= 1 ? "disabled" : ""}>上一页</button>${pageButtons}<button type="button" class="btn-sm" data-page="${page + 1}" ${page >= totalPages ? "disabled" : ""}>下一页</button>` : ""}
    </div>
  </div>`;
}
