// Daily / comparison / sweep batch detail page (#/suite/:batchId).
import { refreshMarkup } from "../core/refresh.js";
import { api, getDefaults } from "../core/api.js";
import { readViewCache, writeViewCache } from "../core/cache.js";
import { applyProgressWidths, badge, btn, confirmModal, empty, header, metric, notify, storageLink } from "../core/dom.js";
import {
  batchKindInfo, batchPresetLabel, escapeHTML, fmtMs, fmtSec,
  formatClockDuration, percent, statusLabels, time,
} from "../core/format.js";
import { getMain, scheduleVisiblePoll, startLiveClockTicker, state, triggerRoute } from "../core/state.js";

export async function suiteDetailPage(batchId, gen, defaultsP, opts = {}) {
  const main = getMain();
  const cacheKey = `suite:${batchId}`;
  let b = opts.prefetched || null;
  let usedCacheSig = null;
  if (!b && !opts.fresh && state.settings) {
    const cached = readViewCache(cacheKey);
    if (cached) { b = cached.value; usedCacheSig = cached.sig; }
  }
  if (!b) {
    const [, fetched] = await Promise.all([defaultsP || getDefaults(), api(`/api/daily/runs/${encodeURIComponent(batchId)}`)]);
    if (gen !== state.generation) return;
    b = fetched;
    writeViewCache(cacheKey, b);
  }
  if (gen !== state.generation) return;
  if (usedCacheSig !== null) {
    api(`/api/daily/runs/${encodeURIComponent(batchId)}`)
      .then((fresh) => {
        if (gen !== state.generation) return;
        const nextEntry = writeViewCache(cacheKey, fresh);
        if (nextEntry.sig === usedCacheSig) return;
        const y = window.scrollY;
        suiteDetailPage(batchId, gen, defaultsP, { prefetched: fresh, fresh: true }).then(() => {
          if (gen === state.generation) window.scrollTo(0, y);
        });
      })
      .catch(() => {});
  }

  const src = b.sut_source || {};
  const info = batchKindInfo(b);
  const presetText = batchPresetLabel(b, true);
  const subText = `${info.subtitle} · ${presetText} · ${b.total_targets} 个目标`;
  const isProtectedFormal = Boolean(b.is_formal_daily && Number(b.completed_targets || 0) > 0);
  const actionsHtml =
    (b.has_summary ? `<a class="btn primary" href="${escapeHTML(b.summary_url)}" target="_blank" rel="noopener noreferrer">${b.is_formal_daily ? "当日汇总对比 ↗" : "批次汇总对比 ↗"}</a>` : "") +
    (!info.isProfileSuite ? btn("#/tasks?schedule=1", "定时评测") : "") +
    (b.active && b.can_stop ? '<button type="button" id="suite-stop" class="danger-btn">优雅停止</button>' : "") +
    (!b.active ? `<button type="button" id="suite-delete" class="danger-btn">${isProtectedFormal ? "删除正式基线" : "删除批次"}</button>` : "");

  const nowMs = Date.now();
  const elapsedMetric =
    b.active && b.elapsed_seconds != null && Number.isFinite(Number(b.elapsed_seconds))
      ? `<div class="metric"><span>执行耗时</span><strong data-live-since="${Math.round(nowMs - Number(b.elapsed_seconds) * 1000)}" data-live-fmt="clock">${escapeHTML(formatClockDuration(b.elapsed_seconds))}</strong></div>`
      : metric("执行耗时", b.elapsed_seconds != null ? formatClockDuration(b.elapsed_seconds) : "—");
  const remainingHtml =
    b.active && b.deadline_at
      ? `${escapeHTML(b.deadline_at)}${b.remaining_seconds != null ? `（剩余 <span data-live-until="${Math.round(nowMs + Number(b.remaining_seconds) * 1000)}">${escapeHTML(formatClockDuration(b.remaining_seconds))}</span>）` : ""}`
      : b.deadline_at || "—";
  const cacheTextParts = [];
  if (b.cache?.llm) cacheTextParts.push(`LLM 命中 ${b.cache.llm.hit_rate_percent}%（${b.cache.llm.hits}/${b.cache.llm.total}）`);
  if (b.cache?.embedding) cacheTextParts.push(`Embedding 命中 ${b.cache.embedding.hit_rate_percent}%`);

  const targetRowsHtml = (b.targets || [])
    .map((t) => {
      const rate = t.succeeded != null && t.planned ? (100 * t.succeeded) / t.planned : null;
      const pctW = rate == null ? 0 : Math.max(0, Math.min(100, rate));
      const progCell = rate == null
        ? '<span class="muted">—</span>'
        : `<div class="progress-cell"><div class="progress-head"><strong>${percent(rate)}</strong><small>${t.succeeded} / ${t.planned} 题</small></div><div class="progress-bar" aria-hidden="true"><span class="progress-fill ${escapeHTML(t.status)}" data-progress-pct="${pctW.toFixed(2)}"></span></div></div>`;
      const cacheParts = [];
      if (t.cache?.llm) cacheParts.push(`LLM ${t.cache.llm.hit_rate_percent}%`);
      if (t.cache?.embedding) cacheParts.push(`Emb ${t.cache.embedding.hit_rate_percent}%`);
      const links = [];
      if (t.has_html) links.push(`<a href="${escapeHTML(t.html_url)}" target="_blank" rel="noopener noreferrer">HTML ↗</a>`);
      if (t.json_url) links.push(`<a href="${escapeHTML(t.json_url)}" target="_blank" rel="noopener noreferrer">JSON</a>`);
      if (t.md_url) links.push(`<a href="${escapeHTML(t.md_url)}" target="_blank" rel="noopener noreferrer">MD</a>`);
      if (t.console_task_id) links.push(`<a href="#/task/${escapeHTML(t.console_task_id)}">查看配置</a>`);
      const targetProfId = t.profile_id || (t.subject_id && t.config_group ? `${t.subject_id}__${t.config_group}` : "");
      if (t.profile_id) links.push(`<a target="_blank" rel="noopener" href="#/profile-edit/${encodeURIComponent(t.profile_id)}">编辑方案 ↗</a>`);
      else if (targetProfId && info.isRoutine) links.push(`<a target="_blank" rel="noopener" href="#/configs?profile=${encodeURIComponent(targetProfId)}">编辑方案 ↗</a>`);
      if (t.prev_official_baseline?.diff_url) {
        links.push(`<a href="${escapeHTML(t.prev_official_baseline.diff_url)}" target="_blank" rel="noopener noreferrer" title="对比上期正式主干 ${escapeHTML(t.prev_official_baseline.batch_id)}">对比上期主干 ↗</a>`);
      }
      if (t.console_task_id && t.subject_id === "agent_memory") links.push(storageLink(t.console_task_id));
      return `<tr>
        <td><strong>${escapeHTML(t.subject_name)}</strong>${t.config_group ? ` <small>（${escapeHTML(t.config_group)}）</small>` : ""}<small class="mono">${escapeHTML([t.commit ? `commit ${t.commit}` : "", t.cutoff ? `Top ${t.cutoff}` : ""].filter(Boolean).join(" · ") || t.run_name)}</small></td>
        <td class="col-fit">${badge(t)}</td>
        <td class="col-fit">${progCell}</td>
        <td class="col-fit col-center"><strong>${percent(t.score)}</strong></td>
        <td class="col-fit num">${fmtMs(t.ret_p50_ms)} / ${fmtMs(t.ret_p95_ms)}</td>
        <td class="col-fit num">${fmtMs(t.write_p50_ms)}</td>
        <td class="col-fit num">${fmtSec(t.e2e_p50_s)}</td>
        <td class="col-fit num">${escapeHTML(cacheParts.join(" / ") || "—")}</td>
        <td class="col-fit col-actions"><div class="task-links">${links.join("") || '<span class="muted">—</span>'}</div></td>
      </tr>`;
    })
    .join("");

  const archivedSection = (b.archived_runs || []).length
    ? `<section class="panel"><details id="suite-archived-details"${state.suiteArchivedOpen.has(batchId) ? " open" : ""}><summary>同日历史重跑记录（${b.archived_runs.length} 条）</summary><div class="tablewrap wb-mt-12"><table><thead><tr><th>目录名</th><th class="col-fit">状态</th><th class="col-fit col-center">均分</th><th class="col-fit col-actions">报告</th></tr></thead><tbody>${b.archived_runs
        .map((r) => `<tr><td><code>${escapeHTML(r.run_name)}</code></td><td class="col-fit">${badge(r)}</td><td class="col-fit col-center">${percent(r.score)}</td><td class="col-fit col-actions">${r.has_html ? `<a href="${escapeHTML(r.html_url)}" target="_blank" rel="noopener noreferrer">查看报告 ↗</a>` : '<span class="muted">—</span>'}</td></tr>`)
        .join("")}</tbody></table></div></details></section>`
    : "";

  const savedLogState = state.suiteLogState.get(batchId) || { open: true, scrollTop: 0, pinnedBottom: true };
  const logSection = b.log_tail
    ? `<section class="panel"><details class="daily-live-log"${savedLogState.open ? " open" : ""}><summary>运行日志尾部（最新 40 行）</summary><pre>${escapeHTML(b.log_tail)}</pre></details></section>`
    : "";

  const markup =
    header(info.fullTitle || info.title, subText, actionsHtml, `批次 ${b.batch_id}`) +
    `<div class="metrics">${metric("批次状态", statusLabels[b.status] || b.status)}${metric("目标进度", `${b.completed_targets} / ${b.total_targets}`)}${metric("主基线均分", percent(b.primary_score))}${elapsedMetric}</div>
     <section class="panel"><div class="rowhead"><h2>批次信息</h2>${badge(b)}</div><dl class="meta">
       <dt>批次 ID</dt><dd><code>${escapeHTML(b.batch_id)}</code></dd>
       <dt>触发方式</dt><dd>${escapeHTML(info.triggerText)}${b.triggered_by ? ` · ${escapeHTML(b.triggered_by)}` : ""}</dd>
       <dt>开始 / 结束</dt><dd>${time(b.started_at)} / ${time(b.ended_at)}</dd>
       ${b.deadline_at ? `<dt>截止时间</dt><dd>${remainingHtml}</dd>` : ""}
       <dt>代码来源</dt><dd><code>${escapeHTML(src.repo_label || "openJiuwen/agent-memory")}</code>${src.ref ? ` @ <code>${escapeHTML(src.ref)}</code>` : ""}${src.short_commit ? ` · <code>${escapeHTML(src.short_commit)}</code>` : ""} <span class="branch-pill${b.is_formal_daily ? " official" : ""}">${b.is_formal_daily ? "纳入官方主趋势" : "与官方主趋势隔离"}</span></dd>
       <dt>采样档位</dt><dd>${escapeHTML(presetText)}</dd>
       ${cacheTextParts.length ? `<dt>缓存命中率</dt><dd>${escapeHTML(cacheTextParts.join(" · "))}</dd>` : ""}
     </dl></section>
     <section class="panel"><div class="rowhead"><h2>各目标报告与指标</h2></div>
       ${targetRowsHtml ? `<div class="tablewrap"><table><thead><tr><th>目标对象 / 配置组</th><th class="col-fit">状态</th><th class="col-fit">进度</th><th class="col-fit col-center">均分</th><th class="col-fit num">检索 P50/P95</th><th class="col-fit num">写入 P50</th><th class="col-fit num">E2E P50</th><th class="col-fit num">缓存命中</th><th class="col-fit col-actions">报告与操作</th></tr></thead><tbody>${targetRowsHtml}</tbody></table></div>` : empty("该批次尚无目标执行记录")}
     </section>
     ${archivedSection}${logSection}`;
  if (opts.fresh || opts.prefetched) refreshMarkup(main, markup);
  else main.innerHTML = markup;
  applyProgressWidths(main);

  const stopBtn = main.querySelector("#suite-stop");
  if (stopBtn) {
    stopBtn.onclick = async () => {
      const ok = await confirmModal({
        title: `优雅停止${info.tagLabel}`,
        message: "停止后将产出阶段报告并回收临时容器，不会影响共享缓存。",
        confirmText: "确认停止",
        danger: true,
      });
      if (!ok) return;
      stopBtn.disabled = true;
      try { await api("/api/daily/runs/stop", { batch_id: b.batch_id, instance_id: b.instance_id }); notify("已发送优雅停止信号，正在生成阶段报告并清理临时容器"); triggerRoute(); }
      catch (err) { notify(`停止失败：${err.message}`); stopBtn.disabled = false; }
    };
  }
  const suiteDelBtn = main.querySelector("#suite-delete");
  if (suiteDelBtn) {
    suiteDelBtn.onclick = async () => {
      const payload = { confirm_batch_id: batchId };
      const ok = isProtectedFormal
        ? await confirmModal({
            title: "删除正式每日例行批次",
            message: `该批次已产出 ${b.completed_targets}/${b.total_targets} 份正式每日例行报告，删除后会从日评趋势中移除并重建趋势图。`,
            note: "仅清理本批次报告目录，不会影响共享模型缓存和记忆方案配置。",
            confirmText: "确认删除",
            danger: true,
            requireText: batchId,
            requireLabel: "为防误删，请输入或复制下方完整批次 ID：",
          })
        : await confirmModal({
            title: "删除评测批次",
            message: `确认删除批次「${info.fullTitle || info.title}」及其报告目录？`,
            note: "不会影响共享缓存和记忆方案配置。",
            confirmText: "确认删除",
            danger: true,
          });
      if (!ok) return;
      suiteDelBtn.disabled = true;
      try {
        await api(`/api/daily/runs/${encodeURIComponent(batchId)}/delete`, payload);
        state.expandedSuites.delete(batchId); state.expandedArchived.delete(batchId);
        for (const k of [...state.selectedReports]) if (k.startsWith(`daily:${batchId}/`)) state.selectedReports.delete(k);
        notify(`已删除批次 ${batchId}`); location.hash = "#/tasks";
      } catch (err) { notify(`删除失败：${err.message}`); suiteDelBtn.disabled = false; }
    };
  }
  const archivedDetails = main.querySelector("#suite-archived-details");
  if (archivedDetails) {
    archivedDetails.ontoggle = () => {
      if (archivedDetails.open) state.suiteArchivedOpen.add(batchId);
      else state.suiteArchivedOpen.delete(batchId);
    };
  }
  const logDetails = main.querySelector(".daily-live-log");
  const logPre = logDetails?.querySelector("pre");
  if (logPre) logPre.scrollTop = savedLogState.pinnedBottom ? logPre.scrollHeight : savedLogState.scrollTop;
  startLiveClockTicker();
  if (b.active) {
    scheduleVisiblePoll(() => {
      if (logDetails) {
        const pinnedBottom = logPre ? logPre.scrollHeight - logPre.scrollTop - logPre.clientHeight < 24 : true;
        state.suiteLogState.set(batchId, { open: logDetails.open, scrollTop: logPre ? logPre.scrollTop : 0, pinnedBottom });
      }
      triggerRoute({ preserveScroll: window.scrollY, fresh: true, silent: true });
    }, 4000);
  }
}
