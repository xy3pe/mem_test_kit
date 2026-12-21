// Single task detail page (#/task/:id).
import { refreshMarkup } from "../core/refresh.js";
import { api, getDefaults } from "../core/api.js";
import { peekTaskCache, readViewCache, writeViewCache } from "../core/cache.js";
import { applyProgressWidths, badge, btn, header, metric, notify, reportUrl } from "../core/dom.js";
import {
  sampleLabel, backendModeLabels, batchKindInfo, cacheLabels, cacheScopeLabels, countRate,
  duration, escapeHTML, formatSutSourceSummary, percent, shortRepoLabel,
  sourceLabel, statusLabels, time,
} from "../core/format.js";
import {
  clearScheduledPoll, getMain, hasStorage, scheduleVisiblePoll,
  startLiveClockTicker, state, stopLiveClockTicker, subjectLabel, subjectOf, triggerRoute,
} from "../core/state.js";
import { renderDailyLiveBar } from "./daily-live.js";

export async function taskDetailPage(id, gen, defaultsP, opts = {}) {
  const main = getMain();
  const cacheKey = `task:${id}`;
  let t = opts.prefetched || null;
  let dailyActive = opts.prefetchedDailyActive ?? null;
  let usedCacheSig = null;
  if (!t && !opts.fresh && state.settings) {
    const peek = peekTaskCache(id);
    if (peek) {
      t = peek.task;
      usedCacheSig = peek.sig;
      const listEntry = readViewCache("tasks");
      if (dailyActive == null && listEntry?.value?.dailyRunsResp?.active) dailyActive = listEntry.value.dailyRunsResp.active;
    }
  }
  const fetchFresh = async (needDailyActive) => {
    const reqs = [defaultsP || getDefaults(), api(`/api/tasks/${encodeURIComponent(id)}`)];
    if (needDailyActive) reqs.push(api("/api/daily/runs/active").catch(() => null));
    const [, freshTask, freshActive = null] = await Promise.all(reqs);
    return { task: freshTask, dailyActive: freshActive };
  };
  if (!t) {
    const fresh = await fetchFresh(false);
    if (gen !== state.generation) return;
    t = fresh.task;
    writeViewCache(cacheKey, t);
    if (t.status === "running" || t.daily_batch_id) {
      dailyActive = await api("/api/daily/runs/active").catch(() => null);
      if (gen !== state.generation) return;
    }
  }
  if (gen !== state.generation) return;
  if (usedCacheSig !== null) {
    const wantActive = t.status === "running" || Boolean(t.daily_batch_id);
    fetchFresh(wantActive)
      .then((fresh) => {
        if (gen !== state.generation) return;
        const nextEntry = writeViewCache(cacheKey, fresh.task);
        if (nextEntry.sig === usedCacheSig && (!wantActive || JSON.stringify(dailyActive) === JSON.stringify(fresh.dailyActive))) return;
        const y = window.scrollY;
        clearScheduledPoll();
        stopLiveClockTicker();
        taskDetailPage(id, gen, defaultsP, { prefetched: fresh.task, prefetchedDailyActive: fresh.dailyActive, fresh: true }).then(() => {
          if (gen === state.generation) window.scrollTo(0, y);
        });
      })
      .catch(() => {});
  }

  const cfg = t.config;
  const agent = subjectOf(cfg) === "agent_memory";
  const revision = agent
    ? t.sut_revision || state.settings.revision
    : t.subject_revision || (t.status === "draft" && state.settings.subjects[cfg.subject_id]?.revision);
  const env = cfg.environment;
  const resolvedSrc = t.sut_source_resolved || (cfg.sut_source && (cfg.sut_source.repo_url || cfg.sut_source.ref) ? cfg.sut_source : null);
  const sutSubText = agent ? formatSutSourceSummary(resolvedSrc) : "";
  const detailSubParts = [sutSubText, sampleLabel(cfg.sample), t.planned != null ? `${t.planned} 题` : "", cfg.model].filter(Boolean);
  const cacheStats = t.cache_stats || null;
  const cacheHitParts = [];
  if (cacheStats?.llm) {
    const llmHit = cacheStats.llm;
    const lowLlm = Boolean(cfg.cache?.llm) && llmHit.total >= 5 && Number(llmHit.hit_rate_percent) < 50;
    cacheHitParts.push(`<span class="cache-pill${lowLlm ? " low" : ""}">LLM 命中 ${escapeHTML(String(llmHit.hit_rate_percent))}%（${escapeHTML(String(llmHit.hits))}/${escapeHTML(String(llmHit.total))}）</span>`);
  }
  if (cacheStats?.embedding) {
    const embHit = cacheStats.embedding;
    cacheHitParts.push(`<span class="cache-pill">Embedding 命中 ${escapeHTML(String(embHit.hit_rate_percent))}%（${escapeHTML(String(embHit.hits))}/${escapeHTML(String(embHit.total))}）</span>`);
  }
  const dailyDiffBtn = t.matched_daily_baseline?.diff_url
    ? `<a class="btn primary" href="${escapeHTML(t.matched_daily_baseline.diff_url)}" target="_blank" rel="noopener noreferrer" title="对比最新正式日评 ${escapeHTML(t.matched_daily_baseline.date)} ${escapeHTML(t.matched_daily_baseline.config_group)}">对比最新日评 Diff ↗</a>`
    : "";
  const reportBtn = t.has_report ? `<a class="btn" href="${reportUrl(id)}" target="_blank" rel="noopener noreferrer">查看报告 ↗</a>` : "";
  const exportUrl = `/api/explorer/${encodeURIComponent(id)}/export.json`;
  const exportBtn = hasStorage(t) ? `<a class="btn" id="export-task-json-btn" href="${exportUrl}" download>导出数据 JSON</a>` : "";
  const storageBtn = hasStorage(t) ? btn(`#/storage?task=${encodeURIComponent(id)}`, "记忆检视") : "";
  const activeBatchId = dailyActive?.batch_id || "";
  const showLiveDaily =
    Boolean(dailyActive?.active && activeBatchId) &&
    t.status === "running" &&
    (t.daily_batch_id === activeBatchId || String(t.detail || "").includes(activeBatchId));
  const matchedRoutineTarget = (dailyActive?.available_targets || []).find(
    (item) =>
      (t.routine_config_id && item.task_id === t.routine_config_id) ||
      (t.daily_target_id && item.id === t.daily_target_id) ||
      (t.daily_run_dir && item.output_dir === t.daily_run_dir),
  );
  const routineProfileId = matchedRoutineTarget?.profile_id || "";
  const taskProfileId = routineProfileId || t.system_profile_id || "";
  const profileEditBtn = taskProfileId
    ? `<a class="btn" target="_blank" rel="noopener" href="#/profile-edit/${encodeURIComponent(taskProfileId)}">${routineProfileId ? "编辑例行方案 ↗" : "编辑记忆方案 ↗"}</a>`
    : "";
  const relaunchBtn = taskProfileId ? btn(`#/launch?profiles=${encodeURIComponent(taskProfileId)}`, "再次发起") : "";
  const detailLiveDuration =
    t.status === "running" && t.started && Number.isFinite(Date.parse(t.started))
      ? `<div class="metric"><span>执行耗时</span><strong data-live-since="${Date.parse(t.started)}">${escapeHTML(duration(t))}</strong></div>`
      : metric("执行耗时", duration(t));
  const canDeleteTask = !t.daily_batch_id && !["running", "queued", "stopping"].includes(t.status);
  const shortRev = revision && revision.length > 16 ? revision.slice(0, 12) : revision;

  const markup =
    header(
      cfg.name || "任务详情",
      detailSubParts.join(" · "),
      relaunchBtn +
        profileEditBtn +
        (t.status === "running" ? '<button type="button" id="stop-task" class="danger-btn">停止任务</button>' : "") +
        (canDeleteTask ? '<button type="button" id="delete-task-btn" class="danger-btn">删除任务</button>' : "") +
        dailyDiffBtn +
        reportBtn +
        storageBtn +
        exportBtn,
      "任务详情",
    ) +
    `<div class="metrics">${metric("任务状态", statusLabels[t.status] || t.status)}${metric("执行成功率", percent(countRate(t)))}${metric("评测均分", percent(t.score))}${detailLiveDuration}</div>` +
    (showLiveDaily ? renderDailyLiveBar(dailyActive) : "") +
    `<section class="panel"><div class="rowhead"><h2>本次执行</h2>${badge(t)}</div><dl class="meta">
       <dt>任务 ID</dt><dd><code>${escapeHTML(id)}</code></dd><dt>触发来源</dt><dd>${escapeHTML(sourceLabel(t))}${t.daily_batch_id ? ` · <a href="#/suite/${encodeURIComponent(t.daily_batch_id)}"><code>${escapeHTML(t.daily_batch_id)}</code></a>` : ""}</dd>${t.created_by ? `<dt>创建人</dt><dd>${escapeHTML(t.created_by)}</dd>` : ""}<dt>开始 / 结束</dt><dd>${time(t.started)} / ${time(t.ended)}</dd><dt>完成题数</dt><dd>${t.completed ?? "—"} / ${t.planned}${t.jobs?.history_build?.total ? ` · 构建历史 ${t.jobs.history_build.succeeded || 0}/${t.jobs.history_build.total}${t.jobs.history_build.running ? `（${t.jobs.history_build.running} 并发）` : ""}` : ""}</dd>
       ${env ? `<dt>配置环境</dt><dd>${escapeHTML(env.machine)} · ${escapeHTML(state.settings.environments.python_envs[env.python_env]?.name ?? env.python_env)} · ${escapeHTML(env.backend_image)}</dd>` : ""}
       ${agent && resolvedSrc ? `<dt>代码来源</dt><dd><code>${escapeHTML(resolvedSrc.repo_label || shortRepoLabel(resolvedSrc.repo_url) || "官方仓")}</code>${resolvedSrc.ref ? ` @ <code>${escapeHTML(resolvedSrc.ref)}</code>` : ""}${resolvedSrc.short_commit ? ` · <code>${escapeHTML(resolvedSrc.short_commit)}</code>` : ""}${resolvedSrc.deps_warning ? `<br><small class="formerror">${escapeHTML(resolvedSrc.deps_warning)}</small>` : ""}</dd>` : ""}
       ${agent ? `<dt>记忆引擎</dt><dd>${escapeHTML(state.settings.memory_engines[cfg.engine]?.label || cfg.engine)}</dd>` : ""}
       ${t.profile_metadata || t.config_fingerprint ? `<dt>方案指纹</dt><dd>${t.system_profile_id ? `<a target="_blank" rel="noopener" href="#/profile-edit/${encodeURIComponent(t.system_profile_id)}"><code>${escapeHTML(t.system_profile_id)}</code> ↗</a>${t.system_profile_revision ? ` v${escapeHTML(String(t.system_profile_revision))}` : ""} · ` : ""}<code>${escapeHTML(String(t.config_fingerprint || t.profile_metadata?.config_fingerprint || "").slice(0, 12) || "—")}</code>${t.judge_model_fingerprint || t.profile_metadata?.judge_model_fingerprint ? ` · Judge FP <code>${escapeHTML(String(t.judge_model_fingerprint || t.profile_metadata?.judge_model_fingerprint || "").slice(0, 10))}</code>` : ""}</dd>` : ""}
       <dt>缓存策略</dt><dd>${Object.entries(cacheLabels).map(([key, label]) => label + (cfg.cache?.[key] ? "开启" : "关闭")).join(" · ")} · ${escapeHTML(cacheScopeLabels[cfg.cache_scope || "isolated"] || cfg.cache_scope)}</dd>
       ${cacheHitParts.length ? `<dt>缓存命中率</dt><dd class="cache-hit-line">${cacheHitParts.join(" ")}${t.status === "running" ? ' <span class="muted">（实时）</span>' : ""}</dd>` : ""}
       ${agent ? `<dt>存储后端</dt><dd>${escapeHTML(backendModeLabels[cfg.backend_mode || "external"] || cfg.backend_mode)}${(cfg.backend_mode || "external") === "external" ? ` · 127.0.0.1（Redis ${cfg.redis_port} / ES ${cfg.es_port} / Milvus ${cfg.milvus_port}）` : t.ephemeral_backend_destroyed ? " · 临时容器已回收（记忆快照与日志保留）" : ""}</dd>` : ""}
       ${t.has_report ? `<dt>报告文件</dt><dd><a href="/reports/${encodeURIComponent(id)}/daily_eval_report.html" target="_blank" rel="noopener noreferrer">HTML 报告 ↗</a> · <a href="/reports/${encodeURIComponent(id)}/daily_eval_report.json" target="_blank" rel="noopener">JSON</a> · <a href="/reports/${encodeURIComponent(id)}/daily_eval_report.md" target="_blank" rel="noopener">Markdown</a>${hasStorage(t) ? ` · <a href="${exportUrl}" download>写入与查询数据 JSON</a>` : ""}</dd>` : ""}
       ${t.launch_environment ? `<dt>实际启动节点</dt><dd>${escapeHTML(t.launch_environment.launch_node)} · Python ${escapeHTML(t.launch_environment.python_version || "版本未记录")}</dd>` : ""}
       <dt>测试对象</dt><dd>${escapeHTML(subjectLabel(cfg))}${shortRev ? ` · <code title="${escapeHTML(revision)}">${escapeHTML(shortRev)}</code>` : ""}</dd>
       ${agent ? `<dt>接入方式</dt><dd>${cfg.access_mode === "mcp" ? "MCP 独立服务 · Streamable HTTP" : "SDK 进程内调用"}</dd>` : ""}
       ${(t.mcp_services || []).map((s) => `<dt>MCP 服务地址</dt><dd><code>${escapeHTML(s.endpoint)}</code> <small>执行机连接文件（含本次任务凭据）</small> <code>${escapeHTML(s.connection_file)}</code></dd>`).join("")}
       <dt>运行配置</dt><dd>Top ${cfg.cutoff}${agent ? ` · ${cfg.classifier === "llm" ? "LLM" : "关键词"}分类 · 写入推理${cfg.infer ? "开启" : "关闭"} · 查询改写${cfg.rewrite ? "开启" : "关闭"}` : Object.entries(cfg.system_params || {}).map(([k, v]) => " · " + escapeHTML(state.settings.subjects[cfg.subject_id]?.fields?.[k]?.[0] || k) + " " + escapeHTML(typeof v === "boolean" ? (v ? "开启" : "关闭") : v)).join("")}</dd>
       ${cfg.overrides && Object.keys(cfg.overrides).length ? `<dt>自定义参数</dt><dd><code>${escapeHTML(Object.entries(cfg.overrides).map(([k, v]) => k + " = " + v).join(" · "))}</code></dd>` : ""}
       ${t.detail ? `<dt>执行说明</dt><dd>${escapeHTML(t.detail)}</dd>` : ""}</dl></section>`;
  if (opts.fresh || opts.prefetched) refreshMarkup(main, markup);
  else main.innerHTML = markup;
  applyProgressWidths(main);

  const stopBtn = main.querySelector("#stop-task");
  if (stopBtn) {
    stopBtn.onclick = async () => {
      if (!window.confirm("确认停止当前运行中的任务？停止后已分配的临时容器会被清理。")) return;
      stopBtn.disabled = true;
      try { await api(`/api/tasks/${encodeURIComponent(id)}/stop`, {}); notify("已发送停止信号，正在清理任务资源"); triggerRoute(); }
      catch (err) { notify(`停止失败：${err.message}`); stopBtn.disabled = false; }
    };
  }
  const delTaskBtn = main.querySelector("#delete-task-btn");
  if (delTaskBtn) {
    delTaskBtn.onclick = async () => {
      if (!window.confirm(`确认删除任务「${cfg.name}」及其报告与执行日志？不会影响共享缓存和记忆方案。`)) return;
      delTaskBtn.disabled = true;
      try { await api(`/api/tasks/${encodeURIComponent(id)}/delete`, {}); notify(`已删除任务「${cfg.name}」`); location.hash = "#/tasks"; }
      catch (err) { notify(`删除失败：${err.message}`); delTaskBtn.disabled = false; }
    };
  }
  const dailyStopBtn = main.querySelector("#daily-stop-btn");
  if (dailyStopBtn) {
    dailyStopBtn.onclick = async () => {
      const activeKind = dailyActive ? batchKindInfo(dailyActive).tagLabel : "评测批次";
      if (!window.confirm(`确认优雅停止当前运行中的${activeKind}？停止后将产出阶段报告并回收临时容器。`)) return;
      dailyStopBtn.disabled = true;
      try { await api("/api/daily/runs/stop", { batch_id: dailyActive.batch_id, instance_id: dailyActive.instance_id }); notify("已发送优雅停止信号，正在生成阶段报告并清理临时容器"); triggerRoute(); }
      catch (err) { notify(`停止失败：${err.message}`); dailyStopBtn.disabled = false; }
    };
  }
  startLiveClockTicker();
  if (["running","queued","stopping"].includes(t.status)) {
    scheduleVisiblePoll(() => triggerRoute({ preserveScroll: window.scrollY, fresh:true, silent:true }), 4000);
  }
}
