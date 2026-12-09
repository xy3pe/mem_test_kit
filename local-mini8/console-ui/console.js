"use strict";
const main = document.querySelector("main");
const statusLabels = {
  draft: "草稿",
  queued: "排队中",
  running: "运行中",
  succeeded: "已完成",
  failed: "失败",
  interrupted: "已中断",
};
const isScheduledTask = (t) =>
  t.trigger_source === "daily_schedule" ||
  t.created_by === "daily" ||
  t.created_by === "daily-schedule";
const sourceTag = (t) => {
  if (isScheduledTask(t)) return '<span class="source-tag scheduled">每日定时</span>';
  if (t.trigger_source === "profile_suite") {
    return t.daily_is_sweep
      ? '<span class="source-tag suite">参数扫描</span>'
      : '<span class="source-tag suite">对比实验</span>';
  }
  if (t.trigger_source === "daily_manual") return '<span class="source-tag routine">例行</span>';
  return "";
};
const sourceLabel = (t) => {
  if (isScheduledTask(t)) return "每日定时自动触发";
  if (t.trigger_source === "profile_suite") {
    return t.daily_is_sweep ? "控制台发起参数扫描" : "控制台发起对比实验";
  }
  if (t.trigger_source === "daily_manual") return "网页手动触发例行";
  return "手动创建任务";
};
const time = (value) =>
  value
    ? new Date(value).toLocaleString("zh-CN", {
        timeZone: "Asia/Shanghai",
        hour12: false,
      })
    : "—";
const percent = (n) => (n == null ? "—" : `${Number(n.toFixed(2))}%`);
const countRate = (t) =>
  t.completed == null || !t.planned ? null : (100 * t.completed) / t.planned;
const badge = (t) =>
  `<span class="badge ${escapeHTML(t.status)}">${escapeHTML(statusLabels[t.status])}</span>`;
const metric = (title, val) =>
  `<div class="metric"><span>${title}</span><strong>${escapeHTML(val)}</strong></div>`;
const btn = (url, txt, primary = false) =>
  `<a class="btn ${primary ? "primary" : ""}" href="${url}">${txt}</a>`;
const empty = (title, extra = "") =>
  `<div class="empty"><strong>${escapeHTML(title)}</strong>${extra}</div>`;
const duration = (t) => {
  if (!t.started) return "—";
  const secs = Math.max(
    0,
    Math.floor(
      ((t.ended ? Date.parse(t.ended) : Date.now()) - Date.parse(t.started)) /
        1000,
    ),
  );
  return formatElapsedSeconds(secs);
};
let settings,
  settingsPromise = null,
  catalogPromise = null,
  timer,
  visibilityCleanup = null,
  clockTimer,
  routeAbort = null,
  generation = 0;
const viewCache = new Map();
const SESSION_CACHE_PREFIX = "mem2.vc.v1:";
const SESSION_DEFAULTS_KEY = "mem2.defaults.v1";
const SESSION_PERSIST_KEYS = new Set(["tasks", "daily-reports", "profiles"]);
function _shouldPersistCacheKey(key) {
  return (
    SESSION_PERSIST_KEYS.has(key) ||
    key.startsWith("suite:") ||
    key.startsWith("task:")
  );
}
function _shortRepoLabel(url) {
  const raw = String(url || "").trim();
  if (!raw) return "";
  return raw
    .replace(/^https?:\/\/[^/]+\//, "")
    .replace(/^git@[^:]+:/, "")
    .replace(/\.git$/, "")
    .replace(/^\/+|\/+$/g, "") || raw;
}
function formatSutSourceSummary(src) {
  if (!src || typeof src !== "object") return "";
  const repo = src.repo_label || _shortRepoLabel(src.repo_url || src.repository || "");
  const ref = String(src.ref || "").trim();
  const commit = String(src.short_commit || "").trim();
  if (repo && ref) return `${repo} @ ${ref}`;
  if (ref) return ref;
  if (repo) return commit ? `${repo} · ${commit}` : repo;
  return commit;
}
function _peekTaskCache(id) {
  const direct = readViewCache(`task:${id}`);
  if (direct && direct.value) return { task: direct.value, sig: direct.sig };
  const listEntry = readViewCache("tasks");
  const rows = listEntry?.value?.tasks;
  if (Array.isArray(rows)) {
    const found = rows.find((item) => item && item.id === id);
    if (found) return { task: found, sig: "" };
  }
  return null;
}
function _hydrateDefaultsFromSession() {
  try {
    const raw = window.sessionStorage?.getItem(SESSION_DEFAULTS_KEY);
    if (!raw) return;
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === "object" && parsed.subjects) {
      settings = parsed;
      const inst = document.querySelector(".instance");
      if (inst && settings.current_user) {
        inst.innerHTML = `<i></i> ${escapeHTML(settings.current_user)}`;
      }
    }
  } catch { /* ignore private mode / quota errors */ }
}
_hydrateDefaultsFromSession();
function readViewCache(key) {
  if (viewCache.has(key)) return viewCache.get(key);
  if (_shouldPersistCacheKey(key)) {
    try {
      const raw = window.sessionStorage?.getItem(SESSION_CACHE_PREFIX + key);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object" && "value" in parsed && typeof parsed.sig === "string") {
          viewCache.set(key, parsed);
          return parsed;
        }
      }
    } catch { /* ignore */ }
  }
  return null;
}
function writeViewCache(key, value) {
  const sig = JSON.stringify(value);
  const entry = { value, at: Date.now(), sig };
  viewCache.set(key, entry);
  if (_shouldPersistCacheKey(key)) {
    try {
      window.sessionStorage?.setItem(SESSION_CACHE_PREFIX + key, JSON.stringify(entry));
    } catch { /* ignore quota exceeded */ }
  }
  return entry;
}
function invalidateViewCache(prefix = "") {
  if (!prefix) {
    viewCache.clear();
    try {
      if (window.sessionStorage) {
        const toRemove = [];
        for (let i = 0; i < window.sessionStorage.length; i += 1) {
          const k = window.sessionStorage.key(i);
          if (k && k.startsWith(SESSION_CACHE_PREFIX)) toRemove.push(k);
        }
        toRemove.forEach((k) => window.sessionStorage.removeItem(k));
      }
    } catch { /* ignore */ }
    return;
  }
  for (const key of viewCache.keys()) {
    if (key.startsWith(prefix)) viewCache.delete(key);
  }
  try {
    if (window.sessionStorage) {
      const fullPrefix = SESSION_CACHE_PREFIX + prefix;
      const toRemove = [];
      for (let i = 0; i < window.sessionStorage.length; i += 1) {
        const k = window.sessionStorage.key(i);
        if (k && k.startsWith(fullPrefix)) toRemove.push(k);
      }
      toRemove.forEach((k) => window.sessionStorage.removeItem(k));
    }
  } catch { /* ignore */ }
}
let _defaultsRefreshedThisLoad = false;
function getDefaults(force = false) {
  if (!force && settings) {
    if (!_defaultsRefreshedThisLoad) {
      _defaultsRefreshedThisLoad = true;
      getDefaults(true).catch(() => {});
    }
    return Promise.resolve(settings);
  }
  if (!force && settingsPromise) return settingsPromise;
  const p = api("/api/defaults", undefined, { signal: null }).then(
    (doc) => {
      settings = doc;
      _defaultsRefreshedThisLoad = true;
      try {
        window.sessionStorage?.setItem(SESSION_DEFAULTS_KEY, JSON.stringify(doc));
      } catch { /* ignore */ }
      const inst = document.querySelector(".instance");
      if (inst && settings.current_user) {
        inst.innerHTML = `<i></i> ${escapeHTML(settings.current_user)}`;
      }
      if (settingsPromise === p) settingsPromise = null;
      return doc;
    },
    (err) => {
      if (settingsPromise === p) settingsPromise = null;
      throw err;
    },
  );
  settingsPromise = p;
  return p;
}
function getCanonicalCatalog(force = false) {
  if (!force && catalogPromise) return catalogPromise;
  const p = api("/api/canonical-profile/catalog", undefined, { signal: null }).catch((err) => {
    if (catalogPromise === p) catalogPromise = null;
    throw err;
  });
  catalogPromise = p;
  return p;
}
function clearScheduledPoll() {
  clearTimeout(timer);
  timer = null;
  if (visibilityCleanup) {
    visibilityCleanup();
    visibilityCleanup = null;
  }
}
function scheduleVisiblePoll(fn, delayMs) {
  clearScheduledPoll();
  const arm = () => {
    if (document.hidden) {
      const onVisible = () => {
        if (!document.hidden) {
          document.removeEventListener("visibilitychange", onVisible);
          visibilityCleanup = null;
          fn();
        }
      };
      document.addEventListener("visibilitychange", onVisible);
      visibilityCleanup = () => document.removeEventListener("visibilitychange", onVisible);
      return;
    }
    timer = setTimeout(() => {
      timer = null;
      if (document.hidden) arm();
      else fn();
    }, delayMs);
  };
  arm();
}
function formatElapsedSeconds(secs) {
  const s = Math.max(0, Math.floor(secs));
  if (s < 60) return `${s} 秒`;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  if (h > 0) return `${h} 时 ${String(m).padStart(2, "0")} 分 ${String(rem).padStart(2, "0")} 秒`;
  return `${m} 分 ${String(rem).padStart(2, "0")} 秒`;
}
function tickLiveClocks() {
  const now = Date.now();
  for (const el of main.querySelectorAll("[data-live-since]")) {
    const startMs = Number(el.dataset.liveSince);
    if (!Number.isFinite(startMs)) continue;
    const secs = (now - startMs) / 1000;
    el.textContent =
      el.dataset.liveFmt === "clock"
        ? formatClockDuration(secs)
        : formatElapsedSeconds(secs);
  }
  for (const el of main.querySelectorAll("[data-live-until]")) {
    const endMs = Number(el.dataset.liveUntil);
    if (!Number.isFinite(endMs)) continue;
    el.textContent = formatClockDuration((endMs - now) / 1000);
  }
}
function startLiveClockTicker() {
  clearInterval(clockTimer);
  if (main.querySelector("[data-live-since], [data-live-until]")) {
    clockTimer = setInterval(tickLiveClocks, 1000);
  }
}
const taskFilter = { q: "", s: "", kind: "all" };
const expandedSuites = new Set();
const expandedArchived = new Set();
const suiteLogState = new Map();
const suiteArchivedOpen = new Set();
let activeFormDirtyCheck = null;
let lastHash = location.hash;
let skipGuardOnce = false;
const fmtBatchTime = (v) =>
  String(v || "").replace(
    /^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})$/,
    "$1 $2:$3:$4",
  );
function batchPresetLabel(b, detailed = false) {
  if (b.is_smoke || b.sampling_preset === "smoke_8") {
    return detailed ? "8 题快速冒烟" : "8 题冒烟";
  }
  if (b.sampling_preset === "targeted") return "定向复测";
  if (b.sampling_preset === "custom") return "自选样本";
  return detailed && b.is_formal_daily ? "422 题正式日评" : "422 题正式集";
}
function batchKindInfo(b) {
  const src = b.sut_source || {};
  const isProfileSuite = b.trigger_source === "profile_suite";
  const isSweep = isProfileSuite && Boolean(b.is_sweep);
  const isRoutine = !isProfileSuite && b.kind === "daily_routine";
  const tagLabel = isRoutine
    ? "每日例行"
    : isSweep
      ? "参数扫描"
      : isProfileSuite
        ? "对比实验"
        : "手动例行";
  const tagClass = isRoutine ? "scheduled" : "suite";
  const hasCustomSut = Boolean(
    src.repo_label &&
      (src.repo_label !== "openJiuwen/agent-memory" ||
        (src.ref && src.ref !== "mem2.0")),
  );
  const title = isRoutine
    ? `${fmtBatchTime(b.batch_id)} 每日例行`
    : isProfileSuite
      ? hasCustomSut
        ? `${src.repo_label}${src.ref ? ` @ ${src.ref}` : ""} · ${fmtBatchTime(b.batch_id)}`
        : `${tagLabel} · ${fmtBatchTime(b.batch_id)}`
      : `${src.repo_label || "手动例行"}${src.ref ? ` @ ${src.ref}` : ""} · ${fmtBatchTime(b.batch_id)}`;
  const subtitle = isRoutine
    ? "官方 mem2.0 正式每日例行"
    : isSweep
      ? "1D 参数扫描批次"
      : isProfileSuite
        ? "多方案对比实验批次"
        : "手动例行 / 冒烟运行";
  const triggerText =
    b.trigger_source === "daily_schedule"
      ? "每日定时自动触发"
      : isSweep
        ? "控制台发起参数扫描"
        : isProfileSuite
          ? "控制台发起对比实验"
          : b.trigger_source === "daily_manual"
            ? "控制台手动触发"
            : "命令行 / 外部触发";
  return { isProfileSuite, isSweep, isRoutine, tagLabel, tagClass, title, subtitle, triggerText };
}
const fmtMs = (v) => (v == null ? "—" : `${Number(v).toFixed(1)} ms`);
const fmtSec = (v) => (v == null ? "—" : `${Number(v).toFixed(2)} s`);
const fmtNum = (v) => (v == null ? "—" : Number(v).toLocaleString("zh-CN"));

function openUnifiedDiff(baseKey, headKey) {
  const parseKey = (k) => {
    if (k.startsWith("task:")) return { type: "task", id: k.slice(5) };
    if (k.startsWith("daily:")) {
      const rest = k.slice(6);
      const slash = rest.indexOf("/");
      return { type: "daily", date: rest.slice(0, slash), run: rest.slice(slash + 1) };
    }
    return null;
  };
  const a = parseKey(baseKey);
  const b = parseKey(headKey);
  if (!a || !b) return;
  let url = "";
  if (a.type === "task" && b.type === "task") {
    url = `/diffs/${encodeURIComponent(a.id)}/${encodeURIComponent(b.id)}`;
  } else if (a.type === "daily" && b.type === "daily") {
    url = `/daily-diffs/${encodeURIComponent(a.date)}/${encodeURIComponent(a.run)}/${encodeURIComponent(b.date)}/${encodeURIComponent(b.run)}`;
  } else if (a.type === "daily" && b.type === "task") {
    url = `/task-vs-daily-diff/${encodeURIComponent(b.id)}/${encodeURIComponent(a.date)}/${encodeURIComponent(a.run)}`;
  } else if (a.type === "task" && b.type === "daily") {
    url = `/task-vs-daily-diff/${encodeURIComponent(a.id)}/${encodeURIComponent(b.date)}/${encodeURIComponent(b.run)}/task-base`;
  }
  if (url) window.open(url, "_blank", "noopener,noreferrer");
}
const READ_ONLY_POST_PREFIXES = [
  "/api/explorer/",
  "/api/canonical-profile/",
  "/api/memory-config/validate",
  "/api/memory-profile/convert",
  "/api/eval-sets/preview",
  "/api/launch/sweep-preview",
  "/api/daily/resolve-ref",
  "/api/system-profiles/text",
];
function isReadOnlyPost(path) {
  return READ_ONLY_POST_PREFIXES.some((prefix) => path.startsWith(prefix));
}
async function api(path, data, opts = {}) {
  const fetchOpts =
    data === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(data),
        };
  if (data === undefined && opts.signal !== null) {
    const sig = opts.signal || routeAbort?.signal;
    if (sig) fetchOpts.signal = sig;
  }
  const response = await fetch(path, fetchOpts);
  const rawText = await response.text();
  let obj = null;
  if (rawText) {
    try {
      obj = JSON.parse(rawText);
    } catch {
      obj = null;
    }
  }
  if (!response.ok) {
    throw Error(obj?.error || `服务响应异常（HTTP ${response.status}）`);
  }
  if (obj === null) {
    throw Error("服务返回了非 JSON 内容，请稍后刷新重试");
  }
  if (data !== undefined && !isReadOnlyPost(path)) {
    invalidateViewCache();
  }
  return obj;
}
function notify(msg) {
  const n = document.querySelector("#notice");
  n.textContent = msg;
  setTimeout(() => {
    if (n.textContent === msg) n.textContent = "";
  }, 4500);
}
function applyProgressWidths(root = main) {
  if (!root) return;
  for (const el of root.querySelectorAll("[data-progress-pct]")) {
    const pct = Number(el.dataset.progressPct);
    if (Number.isFinite(pct)) {
      el.style.width = `${Math.max(0, Math.min(100, pct)).toFixed(2)}%`;
    }
  }
}
function header(title, sub, action = "", back = "") {
  return `${back ? `<div class="crumb"><a href="#/tasks">任务管理</a> / ${escapeHTML(back)}</div>` : ""}<div class="head"><div><h1>${escapeHTML(title)}</h1><small>${escapeHTML(sub)}</small></div><div class="actions">${action}</div></div>`;
}
const cacheScopeLabels = {
  isolated: "任务独立缓存",
  shared_ro: "复用日评共享缓存（只读，推荐）",
  shared: "复用日评共享缓存（读写）",
};
const backendModeLabels = {
  external: "外部后端（本机端口）",
  "ephemeral-docker": "按任务临时容器（ephemeral-docker）",
};
const selectedReports = new Set();
const selectedDailyDiff = new Set();
let dailyResizeListener = null;
let activeInspectorCleanup = null;
const reportUrl = (id) => `/reports/${id}/daily_eval_report.html`;
const reportLink = (id) => `<a href="${reportUrl(id)}" target="_blank" rel="noopener">查看报告 ↗</a>`;
const storageLink = (id) => `<a href="#/storage?task=${id}">记忆检视</a>`;
const hasStorage = (task) => subjectOf(task.config) === "agent_memory" && task.status !== "draft";

async function listPage(gen, query, defaultsP, opts = {}) {
  const fetchFresh = async () => {
    const [, items, dailyRunsResp, schedStatus] = await Promise.all([
      defaultsP || getDefaults(),
      api("/api/tasks"),
      api("/api/daily/runs").catch((err) => {
        if (err?.name === "AbortError") throw err;
        return { runs: [], active: null };
      }),
      api("/api/daily/schedule").catch((err) => {
        if (err?.name === "AbortError") throw err;
        return null;
      }),
    ]);
    return { items, dailyRunsResp, schedStatus };
  };
  let bundle = opts.prefetched || null;
  let usedCacheSig = null;
  if (!bundle && !opts.fresh && settings) {
    const cached = readViewCache("tasks");
    if (cached) {
      bundle = cached.value;
      usedCacheSig = cached.sig;
    }
  }
  if (!bundle) {
    bundle = await fetchFresh();
    if (gen !== generation) return;
    writeViewCache("tasks", bundle);
  }
  const { items, dailyRunsResp, schedStatus } = bundle;
  if (gen !== generation) return;
  const dailyRuns = dailyRunsResp?.runs || [];
  const liveStatus = dailyRunsResp?.active || null;
  const batchIdSet = new Set(dailyRuns.map((r) => r.batch_id));
  const standaloneTasks = items.filter(
    (t) => !(t.daily_batch_id && batchIdSet.has(t.daily_batch_id)) && !t.daily_routine,
  );

  // Collect all selectable Diff report keys across standalone tasks and daily/suite target reports.
  const availableDiffKeys = new Set();
  for (const t of standaloneTasks) {
    if (t.has_report) availableDiffKeys.add(`task:${t.id}`);
  }
  for (const b of dailyRuns) {
    for (const sub of [...(b.targets || []), ...(b.archived_runs || [])]) {
      if (sub.has_report) availableDiffKeys.add(`daily:${sub.run_dir}`);
    }
  }
  for (const key of selectedReports) {
    if (!availableDiffKeys.has(key)) selectedReports.delete(key);
  }

  const availTargets = liveStatus?.available_targets || schedStatus?.available_targets || [];
  const samplingPresets = liveStatus?.sampling_presets || schedStatus?.sampling_presets || [
    { id: "daily_422", label: "422 题正式日评" },
    { id: "smoke_8", label: "8 题快速冒烟" },
  ];
  const recentSources = liveStatus?.recent_sources || schedStatus?.recent_sources || [];
  const defaultRepo = liveStatus?.default_repo_url || schedStatus?.default_repo_url || "https://gitcode.com/openJiuwen/agent-memory.git";
  const defaultRef = liveStatus?.default_ref || schedStatus?.default_ref || "mem2.0";
  const defaultDeadline = liveStatus?.default_deadline_at || schedStatus?.default_deadline_at || "08:00";

  const params = new URLSearchParams(query || "");
  const openSchedInitially = params.get("schedule") === "1" || params.get("trigger") === "1";

  const sched = schedStatus || {
    enabled: false,
    trigger_at: "00:00",
    deadline_at: defaultDeadline,
    targets: availTargets.filter((t) => t.enabled).map((t) => t.id),
    sampling_preset: "daily_422",
    sut_mode: "branch",
    sut_repo: defaultRepo,
    sut_ref: defaultRef,
    update_kit: true,
    update_competitors: true,
  };
  const schedStatusMap = {
    started: "已启动",
    launching: "启动中",
    skipped_busy: "跳过（当时已有任务运行）",
    error: "触发失败",
  };
  const schedLastText = sched.last_triggered_at
    ? `${time(sched.last_triggered_at)} · ${schedStatusMap[sched.last_status] || sched.last_status || "已记录"}${sched.last_batch_id ? `（${sched.last_batch_id}）` : ""}`
    : "尚未触发过";
  const schedSelectedSet = new Set(sched.targets || []);

  const schedulePanelHtml = `<section class="daily-trigger-panel" id="daily-schedule-panel"${openSchedInitially ? "" : " hidden"}>
    <div class="rowhead">
      <h2>每日定时调度设置</h2>
      <button type="button" id="daily-schedule-close">收起</button>
    </div>
    ${sched.host_cron_detected ? '<p class="schedule-warn">检测到宿主机系统 crontab 仍存在旧版每日例行任务。启用网站定时调度后，请移除宿主机 crontab 以免重复触发。</p>' : ""}
    <form id="daily-schedule-form">
      <div class="schedule-status-strip">
        <label>
          <span class="memory-switch"><input type="checkbox" role="switch" name="sched_enabled"${sched.enabled ? " checked" : ""}><span aria-hidden="true"></span></span>
          启用每日自动定时触发（上海时间）
        </label>
        <div class="schedule-meta">
          <span>下次预计触发 <strong id="sched-next-text">${sched.next_trigger_at ? escapeHTML(time(sched.next_trigger_at)) : "未开启"}</strong></span>
          <span>上次调度 <strong id="sched-last-text">${escapeHTML(schedLastText)}</strong></span>
        </div>
      </div>
      <div class="daily-trigger-grid">
        <div>
          <div class="rowhead daily-subhead">
            <strong>每日评测目标（来自配置管理）</strong>
            <div class="quick-chips">
              <a class="quick-chip" href="#/configs">管理例行配置 →</a>
              <button type="button" class="quick-chip" data-sched-preset="enabled">恢复默认</button>
              <button type="button" class="quick-chip" data-sched-preset="agent">仅 Agent Memory</button>
              <button type="button" class="quick-chip" data-sched-preset="baseline">仅 baseline_top50</button>
            </div>
          </div>
          <div class="daily-target-list">
            ${availTargets
              .map(
                (t) => `<label class="daily-target-item">
                  <input type="checkbox" name="sched_target" value="${escapeHTML(t.id)}"${schedSelectedSet.has(t.id) ? " checked" : ""}>
                  <div><span>${escapeHTML(t.name || `${t.subject_name} · ${t.config_group}`)}${
                    t.profile_id
                      ? ` <a class="inline-edit-link" href="#/configs?profile=${encodeURIComponent(t.profile_id)}">编辑方案 ↗</a>`
                      : t.task_id
                        ? ` <a class="inline-edit-link" href="#/config/${escapeHTML(t.task_id)}">编辑 ↗</a>`
                        : ""
                  }</span><small>${escapeHTML(t.description || t.id)}</small></div>
                </label>`,
              )
              .join("")}
          </div>
        </div>
        <div>
          <div class="sut-source-head">
            <strong>Agent Memory 代码来源（定时批次统一覆盖所有 Agent Memory 例行目标）</strong>
            <div class="sut-mode-tabs" role="group" aria-label="定时代码来源模式">
              <button type="button" data-sched-sut-mode="branch" aria-pressed="${sched.sut_mode !== "mr"}">官方 / Fork 分支</button>
              <button type="button" data-sched-sut-mode="mr" aria-pressed="${sched.sut_mode === "mr"}">PR 号 / 链接</button>
            </div>
          </div>
          <div id="sched-remote-fields">
            <div class="quick-chips" id="sched-recent-chips">
              <button type="button" class="quick-chip" data-sched-recent-repo="${escapeHTML(defaultRepo)}" data-sched-recent-ref="${escapeHTML(defaultRef)}">官方 mem2.0</button>
              ${recentSources
                .map(
                  (s) => `<button type="button" class="quick-chip" data-sched-recent-repo="${escapeHTML(s.repo_url)}" data-sched-recent-ref="${escapeHTML(s.ref)}">${escapeHTML(s.repo_label)}${s.ref ? ` @ ${escapeHTML(s.ref)}` : ""}</button>`,
                )
                .join("")}
            </div>
            <div class="daily-remote-stack">
              <label id="sched-repo-wrap">代码仓库 URL
                <input type="text" name="sched_sut_repo" value="${escapeHTML(sched.sut_repo || defaultRepo)}" placeholder="${escapeHTML(defaultRepo)}">
              </label>
              <div class="sched-ref-row">
                <label><span id="sched-ref-label">分支 / Commit</span>
                  <input type="text" name="sched_sut_ref" value="${escapeHTML(sched.sut_ref || defaultRef)}" placeholder="如 mem2.0、feat/my-branch 或 !559">
                </label>
                <button type="button" id="sched-resolve-btn">校验分支</button>
              </div>
              <p class="sut-resolve-result" id="sched-resolve-result" aria-live="polite"></p>
            </div>
          </div>
          <div class="daily-schedule-times">
            <label>每日触发时间
              <input type="text" name="sched_trigger_at" value="${escapeHTML(sched.trigger_at || "00:00")}" placeholder="00:00" required>
            </label>
            <label>截止时间（留空不限时）
              <input type="text" name="sched_deadline_at" value="${escapeHTML(sched.deadline_at ?? defaultDeadline)}" placeholder="08:00">
            </label>
            <label>采样档位
              <select name="sched_sampling_preset">
                ${samplingPresets.map((p) => opt(p.id, p.label, sched.sampling_preset || "daily_422")).join("")}
              </select>
            </label>
          </div>
          <div class="schedule-update-checks">
            <label><input type="checkbox" name="sched_update_kit"${sched.update_kit !== false ? " checked" : ""}>每次运行前更新 mem_test_kit</label>
            <label><input type="checkbox" name="sched_update_competitors"${sched.update_competitors !== false ? " checked" : ""}>更新竞品仓</label>
          </div>
        </div>
      </div>
      <div class="daily-trigger-foot">
        <span class="help">仅官方 mem2.0 + 正式日评题池的结果会纳入「日评趋势」主曲线；自定义分支或 8 题冒烟仅记录在本页，不影响主趋势。</span>
        <div class="actions">
          <span class="formerror" id="daily-schedule-err"></span>
          <button type="button" id="daily-schedule-run-now"${liveStatus?.active ? " disabled" : ""}>按此配置立即运行</button>
          <button type="submit" class="primary" id="daily-schedule-save">保存定时配置</button>
        </div>
      </div>
    </form>
  </section>`;

  const schedBtnLabel = sched.enabled
    ? `<i class="sched-dot on" aria-hidden="true"></i>每日定时 · ${escapeHTML(sched.trigger_at || "00:00")}`
    : `<i class="sched-dot" aria-hidden="true"></i>每日定时 · 未开启`;

  const totalExecCount = dailyRuns.length + standaloneTasks.length;
  const runningExecCount =
    dailyRuns.filter((b) => b.active || b.status === "running").length +
    standaloneTasks.filter((t) => t.status === "running" || t.status === "queued").length;
  const completedExecCount =
    dailyRuns.filter((b) => b.status === "succeeded").length +
    standaloneTasks.filter((t) => t.status === "succeeded").length;

  main.innerHTML =
    header(
      "任务管理",
      "统一管理每日例行、对比实验、单任务评测与跨报告配对 Diff。",
      `<button type="button" id="daily-schedule-toggle">${schedBtnLabel}</button>` +
        btn("#/launch", "+ 发起评测", true),
    ) +
    schedulePanelHtml +
    `<div class="metrics">${metric("执行记录", totalExecCount)}${metric("运行中", runningExecCount)}${metric("已完成", completedExecCount)}${metric("可对比报告", availableDiffKeys.size)}</div>
     <section class="panel"><div class="tasks-panel-head">
       <div class="kind-pills" role="group" aria-label="按类型筛选">
         <button type="button" data-kind="all" aria-pressed="${taskFilter.kind === "all"}">全部</button>
         <button type="button" data-kind="daily_routine" aria-pressed="${taskFilter.kind === "daily_routine"}">每日例行</button>
         <button type="button" data-kind="comparison" aria-pressed="${taskFilter.kind === "comparison"}">对比实验</button>
         <button type="button" data-kind="single" aria-pressed="${taskFilter.kind === "single"}">单任务</button>
       </div>
       <div class="toolbar">
         <input type="search" aria-label="搜索任务或批次" placeholder="搜索批次、名称、分支或模型" value="${escapeHTML(taskFilter.q)}">
         <select id="filter-status" aria-label="筛选状态">${opt("", "全部状态", taskFilter.s)}${Object.entries(statusLabels).map(([k, v]) => opt(k, v, taskFilter.s)).join("")}</select>
         <div class="compare-bar" id="compare-bar" hidden>
           <span class="compare-count" aria-live="polite"></span>
           <button type="button" id="compare-clear" class="btn-sm">清空</button>
           <button type="button" id="compare-diff" class="primary" disabled title="勾选任意 2 份报告（单任务或批次子报告）发起同题配对 Diff">配对 Diff ↗</button>
         </div>
       </div>
     </div><div id="rows"></div></section>`;

  const rows = main.querySelector("#rows");
  const compareBar = main.querySelector("#compare-bar");
  const compareClear = main.querySelector("#compare-clear");
  const compareDiff = main.querySelector("#compare-diff");
  const search = main.querySelector('input[type="search"]');
  const statusSel = main.querySelector("#filter-status");
  const schedToggle = main.querySelector("#daily-schedule-toggle");
  const schedPanel = main.querySelector("#daily-schedule-panel");
  const schedClose = main.querySelector("#daily-schedule-close");
  const schedForm = main.querySelector("#daily-schedule-form");
  const schedErr = main.querySelector("#daily-schedule-err");
  const schedSaveBtn = main.querySelector("#daily-schedule-save");
  const schedRunNowBtn = main.querySelector("#daily-schedule-run-now");
  const schedRepoWrap = main.querySelector("#sched-repo-wrap");
  const schedRecentChips = main.querySelector("#sched-recent-chips");
  const schedRefLabel = main.querySelector("#sched-ref-label");
  const schedResolveBtn = main.querySelector("#sched-resolve-btn");
  const schedResolveMsg = main.querySelector("#sched-resolve-result");

  // Wire daily schedule panel
  let schedSutMode = sched.sut_mode === "mr" ? "mr" : "branch";
  function syncSchedSutMode(next) {
    schedSutMode = next === "mr" ? "mr" : "branch";
    schedForm.querySelectorAll("[data-sched-sut-mode]").forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.schedSutMode === schedSutMode)),
    );
    const mrHasCustomRepo =
      schedSutMode === "mr" &&
      Boolean(schedForm.elements.sched_sut_repo.value.trim()) &&
      schedForm.elements.sched_sut_repo.value.trim().toLowerCase() !== defaultRepo.toLowerCase();
    schedRepoWrap.hidden = schedSutMode === "mr" && !mrHasCustomRepo;
    schedRecentChips.hidden = schedSutMode === "mr";
    if (schedSutMode === "mr") {
      schedRefLabel.textContent = "PR 号或链接";
      schedForm.elements.sched_sut_ref.placeholder = "如 PR#559、!559 或直接粘贴 PR 网页链接";
      if (schedForm.elements.sched_sut_ref.value === defaultRef) schedForm.elements.sched_sut_ref.value = "";
      if (schedResolveBtn) schedResolveBtn.textContent = "校验 PR";
    } else {
      schedRefLabel.textContent = "分支 / Commit";
      schedForm.elements.sched_sut_ref.placeholder = "如 mem2.0、feat/my-branch 或 commit SHA";
      if (!schedForm.elements.sched_sut_repo.value) schedForm.elements.sched_sut_repo.value = defaultRepo;
      if (!schedForm.elements.sched_sut_ref.value) schedForm.elements.sched_sut_ref.value = defaultRef;
      if (schedResolveBtn) schedResolveBtn.textContent = "校验分支";
    }
  }
  schedForm.querySelectorAll("[data-sched-sut-mode]").forEach((b) => {
    b.onclick = () => syncSchedSutMode(b.dataset.schedSutMode);
  });
  syncSchedSutMode(schedSutMode);
  if (schedResolveBtn) {
    schedResolveBtn.onclick = async () => {
      schedResolveBtn.disabled = true;
      schedResolveMsg.className = "sut-resolve-result";
      schedResolveMsg.textContent = "正在通过 git ls-remote 校验…";
      try {
        const refText = schedForm.elements.sched_sut_ref.value.trim();
        const repoText =
          schedSutMode === "mr" && /^https?:\/\//i.test(refText)
            ? ""
            : schedForm.elements.sched_sut_repo.value.trim();
        const res = await api("/api/daily/resolve-ref", {
          repo_url: repoText,
          ref: refText,
        });
        if (res.repo_url) schedForm.elements.sched_sut_repo.value = res.repo_url;
        if (res.ref) schedForm.elements.sched_sut_ref.value = res.ref;
        if (schedSutMode === "mr" && res.repo_url && res.repo_url.toLowerCase() !== defaultRepo.toLowerCase()) {
          syncSchedSutMode("mr");
        }
        if (res.is_official_main && res.commit && settings) {
          settings.revision = res.commit;
        }
        schedResolveMsg.className = "sut-resolve-result ok";
        schedResolveMsg.innerHTML = `校验通过：<code>${escapeHTML(res.short_commit)}</code> · ${escapeHTML(res.repo_label)} @ <code>${escapeHTML(res.ref)}</code>`;
      } catch (err) {
        schedResolveMsg.className = "sut-resolve-result err";
        schedResolveMsg.textContent = `校验失败：${err.message}`;
      } finally {
        schedResolveBtn.disabled = false;
      }
    };
  }
  schedToggle.onclick = () => {
    schedPanel.hidden = !schedPanel.hidden;
  };
  schedClose.onclick = () => {
    schedPanel.hidden = true;
    if (location.hash.includes("schedule=1")) {
      history.replaceState(null, "", "#/tasks");
    }
  };
  schedForm.querySelectorAll("[data-sched-preset]").forEach((b) => {
    b.onclick = () => {
      const mode = b.dataset.schedPreset;
      schedForm.querySelectorAll('input[name="sched_target"]').forEach((box) => {
        const meta = availTargets.find((t) => t.id === box.value);
        if (mode === "enabled") box.checked = Boolean(meta?.enabled);
        else if (mode === "agent") box.checked = meta?.subject_type === "agent_memory" && Boolean(meta?.enabled);
        else if (mode === "baseline") box.checked = box.value === "agent_memory__baseline_top50";
      });
    };
  });
  schedForm.querySelectorAll("[data-sched-recent-repo]").forEach((b) => {
    b.onclick = () => {
      schedForm.elements.sched_sut_repo.value = b.dataset.schedRecentRepo || "";
      schedForm.elements.sched_sut_ref.value = b.dataset.schedRecentRef || "";
    };
  });
  function collectSchedPayload() {
    const targets = [...schedForm.querySelectorAll('input[name="sched_target"]:checked')].map((x) => x.value);
    if (!targets.length) throw Error("请至少选择一个每日例行目标");
    let sutRepo = "";
    let sutRef = "";
    if (schedSutMode === "mr") {
      sutRef = schedForm.elements.sched_sut_ref.value.trim();
      if (!sutRef) throw Error("PR 模式请填写 PR 号或链接");
      sutRepo = /^https?:\/\//i.test(sutRef) ? "" : schedForm.elements.sched_sut_repo.value.trim();
    } else {
      sutRepo = schedForm.elements.sched_sut_repo.value.trim();
      sutRef = schedForm.elements.sched_sut_ref.value.trim();
    }
    return {
      enabled: Boolean(schedForm.elements.sched_enabled.checked),
      trigger_at: schedForm.elements.sched_trigger_at.value.trim(),
      deadline_at: schedForm.elements.sched_deadline_at.value.trim(),
      targets,
      sampling_preset: schedForm.elements.sched_sampling_preset.value,
      sut_mode: schedSutMode,
      sut_repo: sutRepo,
      sut_ref: sutRef,
      update_kit: Boolean(schedForm.elements.sched_update_kit.checked),
      update_sut: false,
      update_competitors: Boolean(schedForm.elements.sched_update_competitors.checked),
    };
  }
  schedForm.onsubmit = async (ev) => {
    ev.preventDefault();
    schedErr.textContent = "";
    let payload;
    try { payload = collectSchedPayload(); } catch (err) { schedErr.textContent = err.message; return; }
    schedSaveBtn.disabled = true;
    try {
      const saved = await api("/api/daily/schedule", payload);
      main.querySelector("#sched-next-text").textContent = saved.next_trigger_at ? time(saved.next_trigger_at) : "未开启";
      schedToggle.innerHTML = saved.enabled
        ? `<i class="sched-dot on" aria-hidden="true"></i>每日定时 · ${escapeHTML(saved.trigger_at || "00:00")}`
        : `<i class="sched-dot" aria-hidden="true"></i>每日定时 · 未开启`;
      notify(saved.enabled ? `每日定时已开启（每天 ${saved.trigger_at} 自动触发）` : "每日定时已暂停");
    } catch (err) {
      schedErr.textContent = err.message;
    } finally {
      schedSaveBtn.disabled = false;
    }
  };
  schedRunNowBtn.onclick = async () => {
    schedErr.textContent = "";
    let payload;
    try { payload = collectSchedPayload(); } catch (err) { schedErr.textContent = err.message; return; }
    schedRunNowBtn.disabled = true;
    try {
      const started = await api("/api/daily/runs", {
        targets: payload.targets,
        sut_repo: payload.sut_repo,
        sut_ref: payload.sut_ref,
        sampling_preset: payload.sampling_preset,
        deadline_at: payload.deadline_at,
        update_kit: payload.update_kit,
        update_sut: false,
        update_competitors: payload.update_competitors,
      });
      if (started?.batch_id) expandedSuites.add(started.batch_id);
      schedPanel.hidden = true;
      if (location.hash.includes("schedule=1")) {
        history.replaceState(null, "", "#/tasks");
      }
      notify("已按定时配置立即启动例行评测");
      route();
    } catch (err) {
      schedErr.textContent = err.message;
      schedRunNowBtn.disabled = false;
    }
  };

  function syncSelection() {
    const keys = [...selectedReports];
    for (const box of rows.querySelectorAll("[data-compare]")) {
      const key = box.dataset.compare;
      box.checked = selectedReports.has(key);
      box.disabled = !availableDiffKeys.has(key) || (!box.checked && keys.length === 2);
      box.closest("tr").classList.toggle("selected-task", box.checked);
      box.parentElement.title = !availableDiffKeys.has(key)
        ? "该项尚无报告"
        : "勾选任意 2 份报告发起同题配对 Diff（先选为基线）";
    }
    compareBar.hidden = keys.length === 0;
    compareDiff.disabled = keys.length !== 2;
    main.querySelector(".compare-count").textContent =
      keys.length === 1 ? "已选 1/2（先选为基线，再选 1 份）" : `已选 ${keys.length}/2 · 可发起对比`;
  }

  function renderProgressCell(done, planned, status) {
    if (done == null || !planned) {
      return `<span class="muted">—</span><small>— / ${planned ?? "—"} 题</small>`;
    }
    const rate = (100 * done) / planned;
    const pctWidth = Math.max(0, Math.min(100, rate));
    return `<div class="progress-cell"><div class="progress-head"><strong>${percent(rate)}</strong><small>${done} / ${planned} 题</small></div><div class="progress-bar" aria-hidden="true"><span class="progress-fill ${escapeHTML(status)}" data-progress-pct="${pctWidth.toFixed(2)}"></span></div></div>`;
  }

  function renderChildRow(sub, isArchived = false) {
    const diffKey = `daily:${sub.run_dir}`;
    const actions = [];
    if (sub.has_html) {
      actions.push(`<a href="${escapeHTML(sub.html_url)}" target="_blank" rel="noopener noreferrer">报告 ↗</a>`);
    } else if (sub.status === "running") {
      actions.push(`<a href="#/suite/${encodeURIComponent(sub.batch_id)}">进度详情</a>`);
    }
    const matchedAvail = availTargets.find(
      (item) =>
        (sub.target_id && item.id === sub.target_id) ||
        (sub.run_name && item.output_dir === sub.run_name) ||
        (sub.routine_config_id && item.task_id === sub.routine_config_id),
    );
    const subProfileId = sub.profile_id || matchedAvail?.profile_id || "";
    if (subProfileId) {
      actions.push(`<a target="_blank" rel="noopener" href="#/profile-edit/${encodeURIComponent(subProfileId)}">编辑方案 ↗</a>`);
    } else if (sub.routine_config_id) {
      actions.push(`<a href="#/config/${escapeHTML(sub.routine_config_id)}?from=configs">编辑模板</a>`);
    } else if (sub.console_task_id) {
      actions.push(`<a href="#/task/${escapeHTML(sub.console_task_id)}">查看配置</a>`);
    }
    if (sub.console_task_id && sub.subject_id === "agent_memory") {
      actions.push(`<a href="#/storage?task=${escapeHTML(sub.console_task_id)}">记忆</a>`);
    }
    const titleLabel = sub.config_group
      ? `${sub.subject_name} · ${sub.config_group}`
      : sub.subject_name;
    const subMeta = [];
    if (sub.commit) subMeta.push(`commit ${sub.commit}`);
    if (sub.cutoff) subMeta.push(`Top ${sub.cutoff}`);
    if (sub.cache?.llm) subMeta.push(`LLM缓存 ${sub.cache.llm.hit_rate_percent}%`);
    if (sub.is_smoke) subMeta.push("冒烟集");
    if (isArchived) subMeta.push(sub.run_name);
    const progHtml = renderProgressCell(sub.succeeded, sub.planned, sub.status);
    const titleHref = sub.console_task_id
      ? `#/task/${escapeHTML(sub.console_task_id)}`
      : (sub.routine_config_id ? `#/config/${escapeHTML(sub.routine_config_id)}` : "");
    let subDurHtml = "—";
    if (!sub.is_running && sub.started_at && sub.finished_at) {
      const sMs = Date.parse(sub.started_at);
      const eMs = Date.parse(sub.finished_at);
      if (Number.isFinite(sMs) && Number.isFinite(eMs) && eMs >= sMs) {
        subDurHtml = escapeHTML(formatClockDuration((eMs - sMs) / 1000));
      }
    } else if (sub.is_running && sub.started_at && Number.isFinite(Date.parse(sub.started_at))) {
      subDurHtml = `<span data-live-since="${Date.parse(sub.started_at)}" data-live-fmt="clock">${escapeHTML(formatClockDuration((Date.now() - Date.parse(sub.started_at)) / 1000))}</span>`;
    }
    return `<tr class="tree-child-row${isArchived ? " is-archived" : ""}">
      <td><div class="tree-child-entry">
        <label class="compare-choice"><input type="checkbox" data-compare="${escapeHTML(diffKey)}" aria-label="选择报告 ${escapeHTML(titleLabel)}"></label>
        <div>
          ${titleHref ? `<a href="${titleHref}">${escapeHTML(titleLabel)}</a>` : (sub.has_html ? `<a href="${escapeHTML(sub.html_url)}" target="_blank" rel="noopener noreferrer">${escapeHTML(titleLabel)}</a>` : `<strong>${escapeHTML(titleLabel)}</strong>`)}
          ${subMeta.length ? `<small class="mono">${escapeHTML(subMeta.join(" · "))}</small>` : ""}
        </div>
      </div></td>
      <td class="col-fit">${badge(sub)}</td>
      <td class="col-fit mono">${sub.started_at ? time(sub.started_at) : "—"}</td>
      <td class="col-fit num">${subDurHtml}</td>
      <td class="col-fit">${progHtml}</td>
      <td class="col-fit col-center">${percent(sub.score)}</td>
      <td class="col-fit col-actions"><div class="task-links">${actions.join("") || '<span class="muted">—</span>'}</div></td>
    </tr>`;
  }

  function renderSuiteRows(b) {
    const isExpanded = expandedSuites.has(b.batch_id);
    const info = batchKindInfo(b);
    const kindBadge = `<span class="source-tag ${info.tagClass}">${info.tagLabel}</span>`;
    const src = b.sut_source || {};
    const srcLabel = b.is_official_main
      ? `mem2.0${src.short_commit ? ` · ${src.short_commit}` : ""}`
      : `${src.repo_label || "自定义"}${src.ref ? ` @ ${src.ref}` : ""}${src.short_commit ? ` · ${src.short_commit}` : ""}`;
    const suiteTitle = info.title;
    const presetLabel = batchPresetLabel(b, false);
    const subParts = [srcLabel, presetLabel];
    if (b.triggered_by) subParts.push(`触发 ${b.triggered_by}`);

    const nowMs = Date.now();
    const elapsedAttr =
      b.active && b.elapsed_seconds != null && Number.isFinite(Number(b.elapsed_seconds))
        ? ` data-live-since="${Math.round(nowMs - Number(b.elapsed_seconds) * 1000)}" data-live-fmt="clock"`
        : "";
    const elapsedText =
      b.elapsed_seconds != null ? formatClockDuration(b.elapsed_seconds) : "—";

    const suiteSummaryHtml = b.active
      ? `<div class="suite-summary-cell"><strong>${b.completed_targets}/${b.total_targets} 目标完成</strong><small>${b.report_count} 份已出报告</small></div>`
      : `<div class="suite-summary-cell"><strong>${b.completed_targets}/${b.total_targets} 目标</strong><small>${b.report_count} 份报告</small></div>`;

    const suiteActions = [];
    if (b.has_summary) {
      suiteActions.push(`<a href="${escapeHTML(b.summary_url)}" target="_blank" rel="noopener noreferrer">汇总对比 ↗</a>`);
    }
    suiteActions.push(`<a href="#/suite/${encodeURIComponent(b.batch_id)}">详情</a>`);
    if (b.active && b.can_stop) {
      suiteActions.push(`<button type="button" class="btn-sm danger-btn" data-stop-suite="${escapeHTML(b.batch_id)}" data-suite-kind="${escapeHTML(info.tagLabel)}">优雅停止</button>`);
    } else if (!b.active && !(b.is_formal_daily && Number(b.completed_targets || 0) > 0)) {
      suiteActions.push(`<button type="button" class="link-btn danger-link" data-delete-suite="${escapeHTML(b.batch_id)}" data-suite-label="${escapeHTML(suiteTitle)}">删除</button>`);
    }

    let html = `<tr class="tree-suite-row">
      <td><div class="tree-suite-entry">
        <button type="button" class="tree-toggle" data-toggle-suite="${escapeHTML(b.batch_id)}" aria-expanded="${isExpanded}" aria-label="${isExpanded ? "收起" : "展开"}批次 ${escapeHTML(b.batch_id)}"><i aria-hidden="true"></i></button>
        <div>
          <a href="#/suite/${encodeURIComponent(b.batch_id)}"><strong>${escapeHTML(suiteTitle)}</strong></a>${kindBadge}
          <small>${escapeHTML(subParts.join(" · "))}</small>
        </div>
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
        const remAttr =
          b.remaining_seconds != null && Number.isFinite(Number(b.remaining_seconds))
            ? ` data-live-until="${Math.round(nowMs + Number(b.remaining_seconds) * 1000)}"`
            : "";
        liveParts.push(
          `截止 <strong>${escapeHTML(b.deadline_at)}</strong>${b.remaining_seconds != null ? `（剩余 <span${remAttr}>${escapeHTML(formatClockDuration(b.remaining_seconds))}</span>）` : ""}`,
        );
      }
      if (liveParts.length) {
        html += `<tr class="tree-live-row"><td colspan="7"><div class="tree-live-bar"><i class="live-dot" aria-hidden="true"></i>${liveParts.join(" · ")}</div></td></tr>`;
      }
    }

    if (isExpanded) {
      for (const sub of b.targets || []) {
        html += renderChildRow(sub, false);
      }
      const archived = b.archived_runs || [];
      if (archived.length) {
        const archOpen = expandedArchived.has(b.batch_id);
        html += `<tr class="tree-archived-row"><td colspan="7"><button type="button" class="tree-archived-btn" data-toggle-archived="${escapeHTML(b.batch_id)}">${archOpen ? "▾ 收起" : "▸ 展开"}同日历史重跑记录（${archived.length} 条）</button></td></tr>`;
        if (archOpen) {
          for (const sub of archived) {
            html += renderChildRow(sub, true);
          }
        }
      }
    }
    return html;
  }

  function renderStandaloneRow(t) {
    const diffKey = `task:${t.id}`;
    const actions = [];
    if (t.has_report) actions.push(reportLink(t.id));
    else if (t.status === "draft") actions.push(`<a href="#/config/${t.id}">配置任务</a>`);
    else actions.push(`<a href="#/task/${t.id}">查看进度</a>`);
    if (t.matched_daily_baseline?.diff_url) {
      const b = t.matched_daily_baseline;
      actions.push(`<a href="${escapeHTML(b.diff_url)}" target="_blank" rel="noopener noreferrer" title="对比最新正式日评 ${escapeHTML(b.date)} ${escapeHTML(b.config_group)}">对比日评 Diff ↗</a>`);
    }
    if (hasStorage(t)) actions.push(storageLink(t.id));
    if (t.status !== "running" && t.status !== "queued") {
      actions.push(`<button type="button" class="link-btn danger-link" data-delete-task="${escapeHTML(t.id)}" data-task-name="${escapeHTML(t.config.name)}">删除</button>`);
    }

    const metaParts = [sampleLabel(t.config.sample, settings.samples), `Top ${t.config.cutoff}`];
    if (t.sut_source_resolved?.repo_label) {
      metaParts.push(`${t.sut_source_resolved.repo_label}${t.sut_source_resolved.ref ? `@${t.sut_source_resolved.ref}` : ""}`);
    } else if (t.config.sut_source?.ref) {
      metaParts.push(t.config.sut_source.ref);
    }
    if (t.cache_stats?.llm) metaParts.push(`LLM缓存 ${t.cache_stats.llm.hit_rate_percent}%`);
    if (t.cache_stats?.embedding) metaParts.push(`Emb ${t.cache_stats.embedding.hit_rate_percent}%`);
    if (t.created_by) metaParts.push(`创建人 ${t.created_by}`);
    const idChip = `#${String(t.id || "").slice(0, 8)}`;
    const liveStartAttr =
      t.status === "running" && t.started && Number.isFinite(Date.parse(t.started))
        ? ` data-live-since="${Date.parse(t.started)}"`
        : "";
    return `<tr>
      <td><div class="task-entry">
        <label class="compare-choice"><input type="checkbox" data-compare="${escapeHTML(diffKey)}" aria-label="选择任务 ${escapeHTML(t.id)}"></label>
        <div>
          <a href="#/task/${t.id}">${escapeHTML(t.config.name)}</a><span class="source-tag routine">单任务</span>
          <small title="任务 ID：${escapeHTML(t.id)}">${escapeHTML(metaParts.join(" · "))} · <span class="mono">${escapeHTML(idChip)}</span></small>
        </div>
      </div></td>
      <td class="col-fit">${badge(t)}</td>
      <td class="col-fit mono">${time(t.started)}</td>
      <td class="col-fit num"${liveStartAttr}>${duration(t)}</td>
      <td class="col-fit">${renderProgressCell(t.completed, t.planned, t.status)}</td>
      <td class="col-fit col-center">${percent(t.score)}</td>
      <td class="col-fit col-actions"><div class="task-links">${actions.join("")}</div></td>
    </tr>`;
  }

  function parseBatchOrIsoMs(val) {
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

  function renderRows() {
    const q = taskFilter.q.trim().toLowerCase();
    const combined = [];
    for (const b of dailyRuns) {
      if (taskFilter.kind === "single") continue;
      if (taskFilter.kind === "daily_routine" && b.trigger_source === "profile_suite") continue;
      if (taskFilter.kind === "comparison" && b.trigger_source !== "profile_suite") continue;
      if (taskFilter.s && b.status !== taskFilter.s) continue;
      if (q) {
        const hay = [
          b.batch_id,
          b.sut_source?.repo_label,
          b.sut_source?.ref,
          b.sut_source?.commit,
          ...(b.targets || []).map((t) => `${t.subject_name} ${t.config_group} ${t.commit}`),
        ]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        if (!hay.includes(q)) continue;
      }
      const sortMs = b.active ? Number.MAX_SAFE_INTEGER : parseBatchOrIsoMs(b.started_at || b.batch_id);
      combined.push({ type: "suite", sortMs, data: b });
    }
    for (const t of standaloneTasks) {
      if (taskFilter.kind === "daily_routine" || taskFilter.kind === "comparison") continue;
      if (taskFilter.s && t.status !== taskFilter.s) continue;
      if (q) {
        const hay = `${t.id} ${t.config.name} ${t.config.model} ${t.config.sut_source?.ref || ""}`.toLowerCase();
        if (!hay.includes(q)) continue;
      }
      const sortMs = t.status === "running" ? Number.MAX_SAFE_INTEGER - 1 : parseBatchOrIsoMs(t.started || t.created);
      combined.push({ type: "single", sortMs, data: t });
    }
    combined.sort((a, b) => b.sortMs - a.sortMs);

    const bodyHtml = combined
      .map((entry) => (entry.type === "suite" ? renderSuiteRows(entry.data) : renderStandaloneRow(entry.data)))
      .join("");
    rows.innerHTML = bodyHtml
      ? `<div class="tablewrap"><table class="task-table"><thead><tr><th>任务 / 批次</th><th class="col-fit">状态</th><th class="col-fit">开始时间（上海）</th><th class="col-fit num">执行耗时</th><th class="col-fit">执行进度</th><th class="col-fit col-center">评测均分</th><th class="col-fit col-actions">操作</th></tr></thead><tbody>${bodyHtml}</tbody></table></div>`
      : totalExecCount
        ? empty("没有匹配的任务或批次", "调整类型、状态或搜索条件后即可查看。")
        : empty("还没有评测记录", btn("#/launch", "+ 发起评测", true));
    applyProgressWidths(rows);
    syncSelection();
    startLiveClockTicker();
  }

  main.querySelectorAll("[data-kind]").forEach((btnEl) => {
    btnEl.onclick = () => {
      taskFilter.kind = btnEl.dataset.kind;
      main.querySelectorAll("[data-kind]").forEach((b) => b.setAttribute("aria-pressed", String(b === btnEl)));
      renderRows();
    };
  });
  rows.onclick = async (ev) => {
    const toggleBtn = ev.target.closest("[data-toggle-suite]");
    if (toggleBtn) {
      const bid = toggleBtn.dataset.toggleSuite;
      if (expandedSuites.has(bid)) expandedSuites.delete(bid);
      else expandedSuites.add(bid);
      renderRows();
      return;
    }
    const archBtn = ev.target.closest("[data-toggle-archived]");
    if (archBtn) {
      const bid = archBtn.dataset.toggleArchived;
      if (expandedArchived.has(bid)) expandedArchived.delete(bid);
      else expandedArchived.add(bid);
      renderRows();
      return;
    }
    const stopSuiteBtn = ev.target.closest("[data-stop-suite]");
    if (stopSuiteBtn) {
      const kindName = stopSuiteBtn.dataset.suiteKind || "评测批次";
      if (!window.confirm(`确认优雅停止当前运行中的${kindName}？停止后将产出阶段报告并回收临时容器。`)) return;
      stopSuiteBtn.disabled = true;
      try {
        await api("/api/daily/runs/stop", {});
        notify("已发送优雅停止信号，正在生成阶段报告并清理临时容器");
        route();
      } catch (err) {
        notify(`停止失败：${err.message}`);
        stopSuiteBtn.disabled = false;
      }
      return;
    }
    const delSuiteBtn = ev.target.closest("[data-delete-suite]");
    if (delSuiteBtn) {
      const bid = delSuiteBtn.dataset.deleteSuite;
      const label = delSuiteBtn.dataset.suiteLabel || bid;
      if (!window.confirm(`确认删除批次「${label}」及其报告目录？不会影响共享缓存和记忆方案。`)) return;
      delSuiteBtn.disabled = true;
      try {
        await api(`/api/daily/runs/${encodeURIComponent(bid)}/delete`, {});
        expandedSuites.delete(bid);
        expandedArchived.delete(bid);
        for (const key of [...selectedReports]) {
          if (key.startsWith(`daily:${bid}/`)) selectedReports.delete(key);
        }
        notify(`已删除批次 ${bid}`);
        route({ preserveScroll: window.scrollY });
      } catch (err) {
        notify(`删除失败：${err.message}`);
        delSuiteBtn.disabled = false;
      }
      return;
    }
    const delTaskBtn = ev.target.closest("[data-delete-task]");
    if (delTaskBtn) {
      const tid = delTaskBtn.dataset.deleteTask;
      const tname = delTaskBtn.dataset.taskName || tid;
      if (!window.confirm(`确认删除任务「${tname}」及其报告与执行日志？不会影响共享缓存和记忆方案。`)) return;
      delTaskBtn.disabled = true;
      try {
        await api(`/api/tasks/${encodeURIComponent(tid)}/delete`, {});
        selectedReports.delete(`task:${tid}`);
        notify(`已删除任务「${tname}」`);
        route({ preserveScroll: window.scrollY });
      } catch (err) {
        notify(`删除失败：${err.message}`);
        delTaskBtn.disabled = false;
      }
    }
  };
  rows.onchange = ({ target }) => {
    if (!target.matches("[data-compare]")) return;
    const key = target.dataset.compare;
    if (target.checked && selectedReports.size < 2) selectedReports.add(key);
    else selectedReports.delete(key);
    syncSelection();
  };
  compareClear.onclick = () => {
    selectedReports.clear();
    syncSelection();
  };
  compareDiff.onclick = () => {
    const keys = [...selectedReports];
    if (keys.length === 2) openUnifiedDiff(keys[0], keys[1]);
  };
  search.oninput = () => { taskFilter.q = search.value; renderRows(); };
  statusSel.onchange = () => { taskFilter.s = statusSel.value; renderRows(); };
  renderRows();

  if (usedCacheSig !== null) {
    fetchFresh()
      .then((freshBundle) => {
        if (gen !== generation) return;
        const nextEntry = writeViewCache("tasks", freshBundle);
        if (nextEntry.sig === usedCacheSig) return;
        const formOpen = !schedPanel.hidden;
        const focused = document.activeElement;
        const editingInput =
          focused &&
          main.contains(focused) &&
          focused.matches("input, select, textarea");
        if (editingInput || formOpen) return;
        const y = window.scrollY;
        clearScheduledPoll();
        clearInterval(clockTimer);
        listPage(gen, query, defaultsP, { prefetched: freshBundle, fresh: true }).then(() => {
          if (gen === generation) window.scrollTo(0, y);
        });
      })
      .catch(() => {});
  }

  if (runningExecCount > 0) {
    function refresh() {
      const formOpen = !schedPanel.hidden;
      const focused = document.activeElement;
      const editingInput =
        focused &&
        main.contains(focused) &&
        focused.matches("input, select, textarea");
      if (editingInput || formOpen) {
        scheduleVisiblePoll(refresh, 5000);
      } else {
        route({ preserveScroll: window.scrollY, fresh: true, silent: true });
      }
    }
    scheduleVisiblePoll(refresh, 5000);
  }
}

async function suiteDetailPage(batchId, gen, defaultsP, opts = {}) {
  const cacheKey = `suite:${batchId}`;
  let b = opts.prefetched || null;
  let usedCacheSig = null;
  if (!b && !opts.fresh && settings) {
    const cached = readViewCache(cacheKey);
    if (cached) {
      b = cached.value;
      usedCacheSig = cached.sig;
    }
  }
  if (!b) {
    const [, fetched] = await Promise.all([
      defaultsP || getDefaults(),
      api(`/api/daily/runs/${encodeURIComponent(batchId)}`),
    ]);
    if (gen !== generation) return;
    b = fetched;
    writeViewCache(cacheKey, b);
  }
  if (gen !== generation) return;
  if (usedCacheSig !== null) {
    api(`/api/daily/runs/${encodeURIComponent(batchId)}`)
      .then((fresh) => {
        if (gen !== generation) return;
        const nextEntry = writeViewCache(cacheKey, fresh);
        if (nextEntry.sig === usedCacheSig) return;
        const y = window.scrollY;
        suiteDetailPage(batchId, gen, defaultsP, { prefetched: fresh, fresh: true }).then(() => {
          if (gen === generation) window.scrollTo(0, y);
        });
      })
      .catch(() => {});
  }
  const src = b.sut_source || {};
  const info = batchKindInfo(b);
  const isRoutine = info.isRoutine;
  const titleText = info.title;
  const presetText = batchPresetLabel(b, true);
  const subText = `${info.subtitle} · ${presetText} · ${b.total_targets} 个目标`;

  const isProtectedFormal = Boolean(b.is_formal_daily && Number(b.completed_targets || 0) > 0);
  const canDeleteBatch = !b.active;
  const actionsHtml =
    (b.has_summary ? `<a class="btn primary" href="${escapeHTML(b.summary_url)}" target="_blank" rel="noopener noreferrer">${b.is_formal_daily ? "当日汇总对比 ↗" : "批次汇总对比 ↗"}</a>` : "") +
    (!info.isProfileSuite ? btn("#/tasks?schedule=1", "每日定时设置") : "") +
    (b.active && b.can_stop ? '<button type="button" id="suite-stop" class="danger-btn">优雅停止</button>' : "") +
    (canDeleteBatch ? `<button type="button" id="suite-delete" class="danger-btn">${isProtectedFormal ? "删除正式基线" : "删除批次"}</button>` : "");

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
      const progCell =
        rate == null
          ? `<span class="muted">—</span>`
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
      if (t.profile_id) {
        links.push(`<a target="_blank" rel="noopener" href="#/profile-edit/${encodeURIComponent(t.profile_id)}">编辑方案 ↗</a>`);
      } else if (targetProfId && isRoutine) {
        links.push(`<a target="_blank" rel="noopener" href="#/configs?profile=${encodeURIComponent(targetProfId)}">编辑方案 ↗</a>`);
      } else if (t.routine_config_id) {
        links.push(`<a href="#/config/${escapeHTML(t.routine_config_id)}">${t.console_task_id ? "编辑配置" : "查看配置"}</a>`);
      }
      if (t.prev_official_baseline?.diff_url) {
        links.push(`<a href="${escapeHTML(t.prev_official_baseline.diff_url)}" target="_blank" rel="noopener noreferrer" title="对比上期正式主干 ${escapeHTML(t.prev_official_baseline.batch_id)}">对比上期主干 ↗</a>`);
      }
      if (t.console_task_id && t.subject_id === "agent_memory") {
        links.push(storageLink(t.console_task_id));
      }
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
    ? `<section class="panel"><details id="suite-archived-details"${suiteArchivedOpen.has(batchId) ? " open" : ""}><summary>同日历史重跑记录（${b.archived_runs.length} 条）</summary><div class="tablewrap wb-mt-12"><table><thead><tr><th>目录名</th><th class="col-fit">状态</th><th class="col-fit col-center">均分</th><th class="col-fit col-actions">报告</th></tr></thead><tbody>${b.archived_runs
        .map(
          (r) =>
            `<tr><td><code>${escapeHTML(r.run_name)}</code></td><td class="col-fit">${badge(r)}</td><td class="col-fit col-center">${percent(r.score)}</td><td class="col-fit col-actions">${r.has_html ? `<a href="${escapeHTML(r.html_url)}" target="_blank" rel="noopener noreferrer">查看报告 ↗</a>` : '<span class="muted">—</span>'}</td></tr>`,
        )
        .join("")}</tbody></table></div></details></section>`
    : "";

  const savedLogState = suiteLogState.get(batchId) || { open: true, scrollTop: 0, pinnedBottom: true };
  const logSection = b.log_tail
    ? `<section class="panel"><details class="daily-live-log"${savedLogState.open ? " open" : ""}><summary>运行日志尾部（最新 40 行）</summary><pre>${escapeHTML(b.log_tail)}</pre></details></section>`
    : "";

  main.innerHTML =
    header(titleText, subText, actionsHtml, `批次 ${b.batch_id}`) +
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
     ${archivedSection}
     ${logSection}`;
  applyProgressWidths(main);

  const stopBtn = main.querySelector("#suite-stop");
  if (stopBtn) {
    stopBtn.onclick = async () => {
      if (!window.confirm(`确认优雅停止当前运行中的${info.tagLabel}？停止后将产出阶段报告并回收临时容器。`)) return;
      stopBtn.disabled = true;
      try {
        await api("/api/daily/runs/stop", {});
        notify("已发送优雅停止信号，正在生成阶段报告并清理临时容器");
        route();
      } catch (err) {
        notify(`停止失败：${err.message}`);
        stopBtn.disabled = false;
      }
    };
  }
  const suiteDelBtn = main.querySelector("#suite-delete");
  if (suiteDelBtn) {
    suiteDelBtn.onclick = async () => {
      const payload = {};
      if (isProtectedFormal) {
        const typed = window.prompt(
          `该批次已产出 ${b.completed_targets}/${b.total_targets} 份正式每日例行报告，删除后会从日评趋势中移除并重建趋势图（不影响共享缓存和记忆方案）。\n\n如确认删除，请输入完整批次 ID：\n${batchId}`,
          "",
        );
        if (typed === null) return;
        if (typed.trim() !== batchId) {
          notify("输入的批次 ID 不匹配，已取消删除");
          return;
        }
        payload.confirm_batch_id = batchId;
      } else if (!window.confirm(`确认删除批次「${titleText}」及其报告目录？不会影响共享缓存和记忆方案。`)) {
        return;
      }
      suiteDelBtn.disabled = true;
      try {
        await api(`/api/daily/runs/${encodeURIComponent(batchId)}/delete`, payload);
        expandedSuites.delete(batchId);
        expandedArchived.delete(batchId);
        for (const key of [...selectedReports]) {
          if (key.startsWith(`daily:${batchId}/`)) selectedReports.delete(key);
        }
        notify(`已删除批次 ${batchId}`);
        location.hash = "#/tasks";
      } catch (err) {
        notify(`删除失败：${err.message}`);
        suiteDelBtn.disabled = false;
      }
    };
  }
  const archivedDetails = main.querySelector("#suite-archived-details");
  if (archivedDetails) {
    archivedDetails.addEventListener("toggle", () => {
      if (archivedDetails.open) suiteArchivedOpen.add(batchId);
      else suiteArchivedOpen.delete(batchId);
    });
  }
  const logDetails = main.querySelector(".daily-live-log");
  const logPre = logDetails?.querySelector("pre");
  if (logPre) {
    if (savedLogState.pinnedBottom) logPre.scrollTop = logPre.scrollHeight;
    else logPre.scrollTop = savedLogState.scrollTop;
  }
  startLiveClockTicker();
  if (b.active) {
    scheduleVisiblePoll(() => {
      if (logDetails) {
        const pinnedBottom = logPre
          ? logPre.scrollHeight - logPre.scrollTop - logPre.clientHeight < 24
          : true;
        suiteLogState.set(batchId, {
          open: logDetails.open,
          scrollTop: logPre ? logPre.scrollTop : 0,
          pinnedBottom,
        });
      }
      route({ preserveScroll: window.scrollY, fresh: true, silent: true });
    }, 4000);
  }
}
const field = (key, label, value, type = "text", attrs = "") =>
  `<label>${label}<input name="${key}" type="${type}" value="${escapeHTML(value)}" required ${attrs}></label>`;
const subjectOf = (cfg) => cfg.subject_id ?? "agent_memory";
const subjectLabel = (cfg) => settings.subjects[subjectOf(cfg)].label;
function subjectVersion(subject) {
  const agent = subject === "agent_memory";
  const revision = agent
    ? settings.revision
    : settings.subjects[subject].revision;
  const tagHtml = agent && settings.tags?.length
    ? `<span>Tag <code>${escapeHTML(settings.tags.join(" · "))}</code></span>`
    : "";
  return `<div class="subject-version"><span>Commit ID <code>${escapeHTML(revision || "未检出")}</code></span>${tagHtml}</div>`;
}
const pythonLabel = (p) =>
  [p.name, p.version && "Python " + p.version, !p.installed && (p.optional ? "未单独安装，可选" : "未安装")]
    .filter(Boolean)
    .join(" · ");
const machineOptions = (selected) =>
  settings.environments.machines
    .map((host) => opt(host, host, selected))
    .join("");
function environmentFields(cfg) {
  const e = cfg.environment,
    catalog = settings.environments;
  const options = (items, selected, format) =>
    Object.entries(items)
      .filter(([, item]) => item.subjects.includes(cfg.subject_id))
      .map(([key, item]) => opt(key, format(key, item), selected))
      .join("");
  return `<div class="env-settings">
    <label>执行机<select name="machine">${machineOptions(e.machine)}</select></label>
    <label>Python 环境<select name="python_env">${options(catalog.python_envs, e.python_env, (_, p) => pythonLabel(p))}</select></label>
    <label>检索后端镜像<select name="backend_image">${options(catalog.backends, e.backend_image, (key, p) => (p.components.length ? key : p.name))}</select></label>
  </div>`;
}
const cacheLabels = { llm: "LLM 缓存", embedding: "Embedding 缓存" };
const cacheHelp = {
  llm: "复用相同模型请求的响应。",
  embedding: "复用已计算的文本向量。",
};
function cacheSwitch(key, enabled, label) {
  return `<span class="memory-switch"><input type="checkbox" role="switch" name="cache_${key}" aria-label="${label}" ${enabled ? "checked" : ""}><span aria-hidden="true"></span></span>`;
}
function cacheSize({ bytes, databases }, scope = "shared") {
  if (!databases) return scope === "tasks" ? "0 B · 默认复用共享缓存" : "0 B";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let size = bytes,
    unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit++;
  }
  return `${size.toLocaleString("zh-CN", { maximumFractionDigits: 1 })} ${units[unit]} · ${databases} 个库`;
}
async function environmentPage(gen) {
  function renderEnvTables(catalog) {
    const pythons = Object.values(catalog.python_envs)
      .map((p) => {
        const verTxt = p.installed ? (p.version || "已就绪") : (p.optional ? "—" : "未读取");
        const badgeCls = p.installed ? "succeeded" : "";
        const badgeTxt = p.installed ? "已安装" : (p.optional ? "复用日评" : "未安装");
        const badgeTitle = p.optional && !p.installed ? ' title="默认复用日评环境（可选独立安装）"' : "";
        return `<tr><th scope="row" class="col-fit">${escapeHTML(p.name)}</th><td class="col-fit">${escapeHTML(verTxt)}</td><td><code>${escapeHTML(p.executable)}</code></td><td class="col-fit col-actions"><span class="badge ${badgeCls}"${badgeTitle}>${badgeTxt}</span></td></tr>`;
      })
      .join("");
    const dockerBackends = Object.entries(catalog.backends).filter(([, b]) => b.components.length);
    const sharedComponents = dockerBackends[0]?.[1]?.components || [];
    const backendTagsHtml = dockerBackends
      .map(([id, b]) => {
        const readyTxt = b.local_ready === true ? "已就绪" : (b.local_ready === false ? "未拉取" : "状态未知");
        const readyCls = b.local_ready === true ? "succeeded" : (b.local_ready === false ? "failed" : "");
        return `<span class="env-image-pill"><code>${escapeHTML(id)}</code>${dockerBackends.length > 1 && id.includes(":v2") ? '<span class="source-tag routine">推荐</span>' : ""}<span class="badge ${readyCls}">${readyTxt}</span></span>`;
      })
      .join("");
    const backendsHtml = dockerBackends.length
      ? `<div class="rowhead"><h2>检索后端镜像</h2></div>
         <div class="env-image-tags">${backendTagsHtml}</div>
         <div class="tablewrap"><table><thead><tr><th class="col-fit">组件</th><th class="col-fit">镜像版本</th><th>基础镜像</th></tr></thead><tbody>
         ${sharedComponents.map((c) => `<tr><th scope="row" class="col-fit">${escapeHTML(c.name)}</th><td class="col-fit">${escapeHTML(c.version)}</td><td><code>${escapeHTML(c.image)}</code></td></tr>`).join("")}</tbody></table></div>`
      : "";
    return { pythons, backendsHtml };
  }
  const catalog = settings.environments;
  const { pythons, backendsHtml } = renderEnvTables(catalog);
  const nodeHost = catalog.hostname || catalog.machines[0] || "localhost";
  const regHosts = (catalog.machines || []).join(" · ");
  main.innerHTML =
    header("环境管理", "查看当前执行节点、本地评测依赖与检索后端镜像状态。") +
    `<div class="env-host-strip"><span>当前节点 <code>${escapeHTML(nodeHost)}</code></span>${regHosts ? `<span>登记地址 <code>${escapeHTML(regHosts)}</code></span>` : ""}<small>任务由当前控制台所在节点直接调度启动。</small></div>
    <div class="env-panels"><section class="panel" id="env-py-panel"><div class="rowhead"><h2>Python 执行环境</h2></div><div class="tablewrap"><table><thead><tr><th class="col-fit">环境</th><th class="col-fit">Python 版本</th><th>解释器路径</th><th class="col-fit col-actions">本地状态</th></tr></thead><tbody id="env-py-tbody">${pythons}</tbody></table></div>
    <p class="help">路径相对于本机评测依赖目录。竞品默认直接复用「日评环境」，仅在依赖隔离需要时才需单独安装竞品检索环境。</p></section>
    <section class="panel" id="env-backends-panel"><div id="env-backends-slot">${backendsHtml}</div><p class="help">Agent Memory 使用此镜像组合。Resurface 和 mnemotree 使用任务独立的 SQLite。</p></section>
    <section class="panel cache-panel"><div class="rowhead"><h2>缓存管理</h2><button type="button" id="refresh-cache">刷新统计</button></div>
    <div class="tablewrap"><table><thead><tr><th>缓存类型</th><th class="col-fit num">日评共享缓存</th><th class="col-fit num">任务独立缓存</th><th class="col-fit col-actions">新任务默认</th></tr></thead><tbody>
    ${Object.entries(cacheLabels)
      .map(
        ([
          key,
          label,
        ]) => `<tr><th scope="row">${label}<small>${cacheHelp[key]}</small></th>
    <td class="col-fit num" data-usage="shared-${key}">读取中…</td><td class="col-fit num" data-usage="tasks-${key}">读取中…</td><td class="col-fit col-actions" data-policy="${key}">读取中…</td></tr>`,
      )
      .join("")}
    </tbody></table></div>
    <p class="help">任务独立缓存仅统计显式使用独立缓存库的任务（默认复用日评共享缓存时为 0 B）。默认开关仅对新建任务生效。</p><p class="cache-error" role="status"></p></section></div>`;
  const panel = main.querySelector(".cache-panel");
  const refresh = panel.querySelector("#refresh-cache");
  const status = panel.querySelector(".cache-error");
  function applyCache(policyVal, usageVal, policyErr = false, usageErr = false) {
    const errors = [];
    for (const [key, label] of Object.entries(cacheLabels)) {
      const cell = panel.querySelector(`[data-policy="${key}"]`);
      if (!policyErr && policyVal) {
        cell.innerHTML = cacheSwitch(
          key,
          policyVal[key],
          `新任务默认启用${label}`,
        );
      } else {
        cell.textContent = "未读取";
      }
      for (const scope of ["shared", "tasks"]) {
        panel.querySelector(`[data-usage="${scope}-${key}"]`).textContent =
          !usageErr && usageVal
            ? cacheSize(usageVal[scope][key], scope)
            : "读取失败";
      }
    }
    if (policyErr) errors.push("默认开关读取失败");
    if (usageErr) errors.push("缓存统计读取失败");
    status.textContent = errors.length
      ? errors.join("，") + "，请刷新重试。"
      : "";
  }
  const cachedEnvCache = readViewCache("env-cache")?.value;
  if (cachedEnvCache) {
    applyCache(cachedEnvCache.policy, cachedEnvCache.usage);
  }
  async function loadCache(showBusy = true) {
    if (showBusy) {
      refresh.disabled = true;
      panel.querySelectorAll("input").forEach((input) => (input.disabled = true));
    }
    const [policy, usage] = await Promise.allSettled([
      api("/api/cache-defaults"),
      api("/api/cache-usage"),
    ]);
    if (!panel.isConnected || gen !== generation) return;
    const pOk = policy.status === "fulfilled";
    const uOk = usage.status === "fulfilled";
    applyCache(pOk ? policy.value : null, uOk ? usage.value : null, !pOk, !uOk);
    if (pOk && uOk) {
      writeViewCache("env-cache", { policy: policy.value, usage: usage.value });
    }
    refresh.disabled = false;
  }
  panel.onchange = async (event) => {
    const input = event.target,
      key = input.closest("[data-policy]")?.dataset.policy;
    if (!key) return;
    const enabled = input.checked;
    refresh.disabled = true;
    panel
      .querySelectorAll("input")
      .forEach((control) => (control.disabled = true));
    try {
      await api("/api/cache-defaults", { [key]: enabled });
      if (panel.isConnected)
        notify(`新任务默认${enabled ? "启用" : "关闭"}${cacheLabels[key]}`);
    } catch (err) {
      input.checked = !enabled;
      status.textContent = `默认开关保存失败：${err.message}。请刷新确认。`;
    } finally {
      refresh.disabled = false;
      panel
        .querySelectorAll("input")
        .forEach((control) => (control.disabled = false));
    }
  };
  refresh.onclick = () => loadCache(true);
  const envGrid = main.querySelector(".env-panels");
  const bgJobs = [
    loadCache(!cachedEnvCache),
    api("/api/defaults")
      .then((fresh) => {
        if (!fresh || gen !== generation || !panel.isConnected) return;
        const prevEnvSig = JSON.stringify(settings.environments);
        settings = fresh;
        if (JSON.stringify(fresh.environments) !== prevEnvSig) {
          const updated = renderEnvTables(fresh.environments);
          const pyBody = document.getElementById("env-py-tbody");
          const bkSlot = document.getElementById("env-backends-slot");
          if (pyBody) pyBody.innerHTML = updated.pythons;
          if (bkSlot) bkSlot.innerHTML = updated.backendsHtml;
        }
      })
      .catch(() => {}),
  ];
  if (typeof window.mountEnvironmentOpsPanels === "function") {
    bgJobs.push(window.mountEnvironmentOpsPanels(envGrid));
  }
  if (!cachedEnvCache) {
    await Promise.allSettled(bgJobs);
  }
}
function subjectTabs(initial, container, show, canSwitch = null) {
  const tabs = document.createElement("div");
  tabs.className = "subject-tabs";
  tabs.setAttribute("role", "tablist");
  tabs.setAttribute("aria-label", "测试对象");
  const panel = document.createElement("div");
  panel.setAttribute("role", "tabpanel");
  panel.id = "subject-page";
  container.append(tabs, panel);
  let currentId = null;
  function select(id) {
    if (currentId !== null && id !== currentId && canSwitch && !canSwitch(currentId, id)) {
      return;
    }
    currentId = id;
    for (const b of tabs.children) {
      const on = b.dataset.subject === id;
      b.setAttribute("aria-selected", String(on));
      b.tabIndex = on ? 0 : -1;
    }
    panel.setAttribute("aria-labelledby", "tab-" + id);
    show(id, panel);
  }
  const ids = Object.keys(settings.subjects);
  tabs.innerHTML = ids
    .map(
      (id) =>
        `<button type="button" role="tab" data-subject="${id}" id="tab-${id}" aria-controls="subject-page">${escapeHTML(settings.subjects[id].label)}</button>`,
    )
    .join("");
  for (const button of tabs.children) {
    button.onclick = () => select(button.dataset.subject);
    button.onkeydown = (ev) => {
      const index = ids.indexOf(button.dataset.subject);
      const next = {
        ArrowLeft: (index + ids.length - 1) % ids.length,
        ArrowRight: (index + 1) % ids.length,
        Home: 0,
        End: ids.length - 1,
      }[ev.key];
      if (next === undefined) return;
      ev.preventDefault();
      tabs.children[next].focus();
      select(ids[next]);
    };
  }
  select(initial);
}

async function configPage(id, copy, gen, requestedSubject, requestedRoutine = false, fromConfigs = false) {
  const [task, newCache, freshDefaults, schedMeta] = await Promise.all([
    id ? api(`/api/tasks/${id}`) : null,
    api("/api/cache-defaults"),
    api("/api/defaults").catch(() => null),
    api("/api/daily/schedule").catch(() => null),
  ]);
  if (gen !== generation) return;
  if (freshDefaults) settings = freshDefaults;
  const recentSources = schedMeta?.recent_sources || [];
  const sdkYaml = task?.config.sdk_profile
    ? (await api("/api/memory-profile/convert", {profile: task.config.sdk_profile})).yaml
    : null;
  if (gen !== generation) return;
  if (task && !copy && task.status !== "draft") {
    location.hash = `/task/${id}`;
    return;
  }
  const initial = task
    ? subjectOf(task.config)
    : Object.hasOwn(settings.subjects, requestedSubject)
      ? requestedSubject
      : "agent_memory";
  const initialRoutine = copy ? Boolean(requestedRoutine) : Boolean(task ? task.daily_routine : requestedRoutine);
  const forms = new Map();
  let formDirty = false;
  activeFormDirtyCheck = () => formDirty;
  main.replaceChildren();
  const canSwitchSubject = (_fromId, _toId) => {
    if (task && !copy) {
      return window.confirm(
        formDirty
          ? "当前正在编辑已有草稿且有未保存修改，切换测试对象将脱离原草稿并以新任务打开，确认切换吗？"
          : "当前正在编辑已有草稿，切换测试对象将脱离原草稿并以新任务打开，确认切换吗？",
      );
    }
    return true;
  };
  let activeSubjectPanel = null;
  subjectTabs(initial, main, (subject, panel) => {
    activeSubjectPanel = panel;
    if (!forms.has(subject)) {
      const source =
        task && subject === initial
          ? task.config
          : settings.subjects[subject].config;
      const cfg = { ...structuredClone(source), subject_id: subject };
      if (!task || subject !== initial) cfg.cache = { ...newCache };
      cfg.environment ??= structuredClone(
        settings.subjects[subject].config.environment,
      );
      if (copy && subject === initial) cfg.name += " · 副本";
      forms.set(subject, buildForm(cfg));
    }
    panel.replaceChildren(forms.get(subject));
  }, canSwitchSubject);
  function buildForm(cfg, overrideTaskId, overrideRoutine, forceMemoryMode = null) {
    let taskId =
      overrideTaskId !== undefined
        ? overrideTaskId
        : (task && !copy && subjectOf(task.config) === cfg.subject_id ? id : null);
    const isRoutineInitially =
      overrideRoutine !== undefined
        ? Boolean(overrideRoutine)
        : (cfg.subject_id === initial ? initialRoutine : Boolean(requestedRoutine));
    const agent = cfg.subject_id === "agent_memory";
    const meta = settings.subjects[cfg.subject_id];
    const OFFICIAL_REPO = "https://gitcode.com/openJiuwen/agent-memory.git";
    const backHref = fromConfigs || isRoutineInitially ? "#/configs" : "#/tasks";
    const backLabel = fromConfigs || isRoutineInitially ? "返回配置管理" : "返回任务列表";
    const cacheScopeVal = cfg.cache_scope || "shared_ro";
    const backendModeVal = cfg.backend_mode || "external";
    const recentChipsHtml = agent
      ? `<div class="quick-chips" id="cfg-recent-chips">
          <button type="button" class="quick-chip" data-cfg-recent-repo="${escapeHTML(OFFICIAL_REPO)}" data-cfg-recent-ref="mem2.0">官方 mem2.0</button>
          ${recentSources
            .map(
              (s) => `<button type="button" class="quick-chip" data-cfg-recent-repo="${escapeHTML(s.repo_url)}" data-cfg-recent-ref="${escapeHTML(s.ref)}">${escapeHTML(s.repo_label)}${s.ref ? ` @ ${escapeHTML(s.ref)}` : ""}</button>`,
            )
            .join("")}
        </div>`
      : "";
    const presetBarHtml = agent
      ? `<div class="preset-bar" aria-label="一键套用配置模板">
          <span class="preset-label">快捷模板：</span>
          <button type="button" class="quick-chip" data-apply-preset="daily_baseline">同日评 baseline_top50（422 题 · infer=on）</button>
          <button type="button" class="quick-chip" data-apply-preset="daily_infer_false">同日评 infer_false（422 题 · keyword）</button>
          <button type="button" class="quick-chip" data-apply-preset="smoke_8">8 题快速冒烟（Top 50）</button>
        </div>`
      : "";
    const form = document.createElement("form");
    form.id = "config-form";
    form.innerHTML = `${subjectVersion(cfg.subject_id)}
    <header class="config-head">
      <div class="config-head-main">
        <h1>${taskId ? (isRoutineInitially ? "编辑每日例行配置" : "配置任务") : (isRoutineInitially ? "新建每日例行配置" : "新建任务")}</h1>
        <div class="task-identity">
          ${field("name", "任务名称", cfg.name, "text", 'maxlength="120"')}
          ${agent ? field("workers", "并行 Worker 数", cfg.workers, "number", 'min="1" max="40"') : ""}
          <label class="routine-toggle-field"><span>加入每日例行</span><span class="memory-switch"><input type="checkbox" role="switch" name="daily_routine"${isRoutineInitially ? " checked" : ""}><span aria-hidden="true"></span></span></label>
        </div>
        <div class="actions">${btn(backHref, backLabel)}<button type="submit" value="save" id="cfg-save-btn">${isRoutineInitially ? "保存例行配置" : "保存草稿"}</button><button type="submit" value="start" class="primary" id="cfg-start-btn">${isRoutineInitially ? "保存并单跑一次" : "启动评测"}</button></div>
      </div>
      <p role="alert" class="formerror"></p>
    </header>
    ${presetBarHtml}
    <div class="setup-panels">
      <div class="setup-left-stack">
        <section class="panel" id="sample-editor"></section>
        ${
          agent
            ? `<section class="panel sut-source-panel"><div class="sut-source-box" id="sut-source-box">
          <div class="sut-source-head">
            <strong>代码来源（启动时自动拉取所选分支 / PR）</strong>
            <div class="sut-mode-tabs" role="group" aria-label="代码来源模式">
              <button type="button" data-sut-mode="branch" aria-pressed="true">官方 / Fork 分支</button>
              <button type="button" data-sut-mode="mr" aria-pressed="false">PR 号 / 链接</button>
            </div>
          </div>
          ${recentChipsHtml}
          <div class="sut-source-fields" id="sut-source-fields">
            <label id="sut-repo-wrap">代码仓库 URL<input type="text" name="sut_repo_url" value="${escapeHTML(cfg.sut_source?.repo_url || OFFICIAL_REPO)}" placeholder="${escapeHTML(OFFICIAL_REPO)}"></label>
            <label id="sut-ref-wrap"><span id="sut-ref-label">分支 / Commit</span><input type="text" name="sut_ref" value="${escapeHTML(cfg.sut_source?.ref || "mem2.0")}" placeholder="如 mem2.0、feat/my-branch 或 commit SHA"></label>
            <button type="button" id="sut-resolve-btn">校验分支</button>
          </div>
          <p class="sut-resolve-result" id="sut-resolve-result" aria-live="polite"></p>
        </div></section>`
            : ""
        }
      </div>
      <section class="panel basic-config"><h2>模型与运行配置</h2>
        <div class="model-settings">
          ${field("endpoint", "LLM API 地址", cfg.endpoint, "url")}
          ${field("model", "模型名称", cfg.model)}
          <label>API Key<input type="password" name="key" autocomplete="off" placeholder="${settings.key_available ? "已配置本机凭据" : "启动时填写，仅用于本次执行"}"></label>
          ${field("max_tokens", "最大输出 Token", cfg.max_tokens, "number", 'min="1" max="131072"')}
        </div>
        <details class="advanced-config" id="advanced-config">
          <summary><span class="adv-title">高级运行配置（执行环境 / 缓存 / 存储后端）</span><small id="adv-summary"></small></summary>
          <div class="adv-body">
            ${environmentFields(cfg)}
            <div class="storage-title"><strong>缓存策略</strong><span>推荐「复用日评共享缓存（只读）」：直接命中当日抽取与向量缓存，且绝不污染日评共享库。</span></div>
            <div class="cache-settings">${Object.entries(cacheLabels)
              .map(
                ([key, label]) =>
                  `<label>${label}${cacheSwitch(key, cfg.cache[key], label)}</label>`,
              )
              .join("")}<label>缓存目录<select name="cache_scope">${opt("shared_ro", "复用日评共享缓存（只读，推荐）", cacheScopeVal)}${opt("isolated", "任务独立缓存（完全隔离）", cacheScopeVal)}${opt("shared", "复用日评共享缓存（读写）", cacheScopeVal)}</select></label></div>
            ${
              agent
                ? `<div class="storage-title"><strong>存储后端</strong><span>支持连接本机外部服务，或按任务自动拉起并销毁隔离容器。</span></div>
            <div class="storage-mode-row">
              <label>启动模式<select name="backend_mode">${opt("external", "外部后端（连接本机端口）", backendModeVal)}${opt("ephemeral-docker", "按任务自动起删容器（ephemeral-docker）", backendModeVal)}</select></label>
              <small id="backend-mode-note"></small>
            </div>
            <div class="storage-settings" id="storage-ports">
              ${field("redis_port", "Redis 端口", cfg.redis_port, "number", 'min="1" max="65535"')}
              ${field("es_port", "Elasticsearch 端口", cfg.es_port, "number", 'min="1" max="65535"')}
              ${field("milvus_port", "Milvus 端口", cfg.milvus_port, "number", 'min="1" max="65535"')}
            </div>`
                : '<div class="storage-title"><strong>存储后端</strong><span>SQLite · 每个任务独立存储</span></div>'
            }
          </div>
        </details>
      </section>
    </div>
    ${
      agent
        ? `<div class="sdk-mode"><label>Agent Memory 配置方式 <select id="memory-mode"><option value="daily">日评参数 · 图形 / JSON（推荐）</option><option value="sdk">插件流程画布 · SDK YAML</option></select></label></div>
    <fieldset id="daily-fields"><section class="panel" id="memory-editor"></section>
    <details class="panel text-config-fold"><summary>Agent Memory 纯文本配置（JSON，按需展开）</summary><div class="memory-text-panel">
      <div class="rowhead"><p class="help fold-help" id="memory-text-help">使用 JSON 编辑。修改 defaults 中的默认值会生成覆盖项，删除 overrides 中的参数可恢复默认值。</p>
        <div class="actions"><button type="button" data-memory-action="export">↓ 图形转文本</button><button type="button" data-memory-action="apply">↑ 文本转图形</button></div>
      </div>
      <textarea id="memory-text" class="fold-textarea" aria-label="Agent Memory 纯文本配置（JSON）" rows="7" spellcheck="false" autocapitalize="off" aria-describedby="memory-text-help memory-text-status"></textarea>
      <p id="memory-text-status" role="status" aria-live="polite"></p>
    </div></details>
    <section class="panel kv-panel"><div class="rowhead"><h2>自定义参数</h2><button type="button" id="add-kv">+ 添加参数</button></div><p class="help">参数键相对于 memory_api，值支持数值、布尔值和枚举。</p><datalist id="known-parameters"></datalist><div id="kv"></div></section></fieldset>
    <fieldset id="sdk-fields" hidden disabled><section class="panel"><h2>本次评测</h2><div class="native-fields">
    ${field("sdk-cutoff","检索深度 Top K",cfg.cutoff,"number",'min="1" max="200"')}
    <label>Embedding API Key<input type="password" name="embedding-key" autocomplete="off" placeholder="可选，仅用于本次启动"></label>
    <label>精排 API Key<input type="password" name="reranker-key" autocomplete="off" placeholder="可选，仅用于本次启动"></label>
    </div></section><section class="panel"><div class="rowhead"><h2>评测接入方式</h2><label><select id="memory-access" aria-label="评测接入方式"><option value="sdk">SDK 进程内调用</option><option value="mcp">MCP 独立服务</option></select></label></div><p id="memory-access-path" class="muted" role="status"></p></section><section class="panel" id="sdk-editor"></section><details class="panel text-config-fold"><summary>SDK YAML 纯文本配置（按需展开）</summary><div class="memory-text-panel"><div class="rowhead"><span class="help fold-help">画布与 YAML 可双向转换；手动修改后请先点击「YAML 转画布」。</span><div class="actions"><button type="button" id="sdk-export">↓ 画布转 YAML</button><button type="button" id="sdk-apply">↑ YAML 转画布</button></div></div>
    <textarea id="sdk-text" class="fold-textarea" aria-label="SDK YAML 纯文本配置" rows="8" spellcheck="false" aria-describedby="sdk-status"></textarea><p id="sdk-status" role="status"></p></div></details></fieldset>`
        : `<section class="panel"><h2>${escapeHTML(meta.label)} 配置</h2><div class="native-fields">
    ${field("cutoff", "检索深度 Top K", cfg.cutoff, "number", 'min="1" max="200"')}
    ${Object.entries(meta.fields)
      .map(([key, [label, min, max]]) =>
        min === undefined
          ? `<label class="native-toggle"><strong>${escapeHTML(label)}</strong><span class="memory-switch"><input type="checkbox" role="switch" name="${key}" ${cfg.system_params[key] ? "checked" : ""}><span aria-hidden="true"></span></span></label>`
          : field(
              key,
              escapeHTML(label),
              cfg.system_params[key],
              "number",
              `min="${min}" max="${max}"`,
            ),
      )
      .join("")}</div></section>`
    }`;
    const collectMemory = agent ? mountMemoryModes(form, settings, cfg, sdkYaml, task && cfg.subject_id === initial ? id : null, copy, forceMemoryMode) : null;
    if (agent) {
      form.querySelector("#sdk-editor")?.addEventListener("profilechange", () => {
        formDirty = true;
      });
    }
    form.addEventListener("invalid", (ev) => {
      let cur = ev.target?.closest?.("details");
      while (cur) {
        cur.open = true;
        cur = cur.parentElement?.closest?.("details");
      }
      const errBox = form.querySelector(".formerror");
      if (errBox && ev.target?.validationMessage) {
        errBox.textContent = `表单校验未通过：${ev.target.validationMessage}`;
      }
    }, true);
    const advSummary = form.querySelector("#adv-summary");
    function updateAdvSummary() {
      if (!advSummary) return;
      const scopeMap = { shared_ro: "共享只读缓存", isolated: "任务独立缓存", shared: "共享读写缓存" };
      const scopeTxt = scopeMap[form.elements.cache_scope?.value] || "共享只读缓存";
      const machineTxt = form.elements.machine?.value || "";
      const parts = [scopeTxt];
      if (agent) {
        const bm = form.elements.backend_mode?.value || "external";
        parts.push(bm === "ephemeral-docker" ? "ephemeral-docker" : `外部后端(${form.elements.redis_port?.value || cfg.redis_port})`);
      } else {
        parts.push("SQLite");
      }
      if (machineTxt) parts.push(machineTxt);
      advSummary.textContent = parts.join(" · ");
    }
    form.addEventListener("input", () => {
      formDirty = true;
      updateAdvSummary();
    });
    form.addEventListener("change", () => {
      formDirty = true;
      updateAdvSummary();
    });

    let sutMode = "branch";
    if (agent) {
      const sutBox = form.querySelector("#sut-source-box");
      const sutFields = form.querySelector("#sut-source-fields");
      const sutRepoWrap = form.querySelector("#sut-repo-wrap");
      const sutRefLabel = form.querySelector("#sut-ref-label");
      const sutRepoInput = form.querySelector('input[name="sut_repo_url"]');
      const sutRefInput = form.querySelector('input[name="sut_ref"]');
      const sutResolveBtn = form.querySelector("#sut-resolve-btn");
      const sutResolveMsg = form.querySelector("#sut-resolve-result");
      const recentChipsBox = form.querySelector("#cfg-recent-chips");
      const initRef = cfg.sut_source?.ref || "";
      if (initRef && /^(?:mr#|pr#|!|refs\/(?:merge-requests|pull)\/)/i.test(initRef)) {
        sutMode = "mr";
      } else {
        sutMode = "branch";
      }
      function syncSutMode(next) {
        sutMode = next === "mr" ? "mr" : "branch";
        sutBox.querySelectorAll("[data-sut-mode]").forEach((b) =>
          b.setAttribute("aria-pressed", String(b.dataset.sutMode === sutMode)),
        );
        const mrHasCustomRepo =
          sutMode === "mr" &&
          Boolean(sutRepoInput.value.trim()) &&
          sutRepoInput.value.trim().toLowerCase() !== OFFICIAL_REPO.toLowerCase();
        sutFields.classList.toggle("mr-only", sutMode === "mr" && !mrHasCustomRepo);
        sutRepoWrap.hidden = sutMode === "mr" && !mrHasCustomRepo;
        if (recentChipsBox) recentChipsBox.hidden = sutMode === "mr";
        if (sutMode === "mr") {
          sutRefLabel.textContent = "PR 号或链接";
          sutRefInput.placeholder = "如 PR#559、!559 或直接粘贴 PR 网页链接";
          if (sutRefInput.value === "mem2.0") sutRefInput.value = "";
          sutResolveBtn.textContent = "校验 PR";
        } else {
          sutRefLabel.textContent = "分支 / Commit";
          sutRefInput.placeholder = "如 mem2.0、feat/my-recall 或 commit SHA";
          if (!sutRepoInput.value.trim()) sutRepoInput.value = OFFICIAL_REPO;
          if (!sutRefInput.value.trim()) sutRefInput.value = "mem2.0";
          sutResolveBtn.textContent = "校验分支";
        }
      }
      sutBox.querySelectorAll("[data-sut-mode]").forEach((b) => {
        b.onclick = () => syncSutMode(b.dataset.sutMode);
      });
      sutBox.querySelectorAll("[data-cfg-recent-repo]").forEach((b) => {
        b.onclick = () => {
          sutRepoInput.value = b.dataset.cfgRecentRepo || OFFICIAL_REPO;
          sutRefInput.value = b.dataset.cfgRecentRef || "mem2.0";
          formDirty = true;
        };
      });
      sutResolveBtn.onclick = async () => {
        sutResolveBtn.disabled = true;
        sutResolveMsg.className = "sut-resolve-result";
        sutResolveMsg.textContent = "正在通过 git ls-remote 校验…";
        try {
          const refText = sutRefInput.value.trim();
          const repoText =
            sutMode === "mr" && /^https?:\/\//i.test(refText)
              ? ""
              : sutRepoInput.value.trim();
          const res = await api("/api/daily/resolve-ref", {
            repo_url: repoText,
            ref: refText,
          });
          if (res.repo_url) sutRepoInput.value = res.repo_url;
          if (res.ref) sutRefInput.value = res.ref;
          if (sutMode === "mr" && res.repo_url && res.repo_url.toLowerCase() !== OFFICIAL_REPO.toLowerCase()) {
            syncSutMode("mr");
          }
          if (res.is_official_main && res.commit) {
            settings.revision = res.commit;
            const verCode = form.querySelector(".subject-version code");
            if (verCode) verCode.textContent = res.commit;
          }
          sutResolveMsg.className = "sut-resolve-result ok";
          sutResolveMsg.innerHTML = `校验通过：<code>${escapeHTML(res.short_commit)}</code> · ${escapeHTML(res.repo_label)} @ <code>${escapeHTML(res.ref)}</code>`;
        } catch (err) {
          sutResolveMsg.className = "sut-resolve-result err";
          sutResolveMsg.textContent = `校验失败：${err.message}`;
        } finally {
          sutResolveBtn.disabled = false;
        }
      };
      syncSutMode(sutMode);

      const modeSel = form.querySelector('select[name="backend_mode"]');
      const portsBox = form.querySelector("#storage-ports");
      const modeNote = form.querySelector("#backend-mode-note");
      function syncBackendMode() {
        const ephem = modeSel.value === "ephemeral-docker";
        portsBox.classList.toggle("storage-ports-disabled", ephem);
        portsBox.querySelectorAll("input").forEach((inp) => { inp.disabled = ephem; });
        modeNote.textContent = ephem
          ? "启动时按所选检索后端镜像自动拉起独立容器并分配随机端口，任务结束后自动清理容器与卷（记忆快照与日志仍保留于存储浏览器）。"
          : "连接 127.0.0.1 上已启动的 Redis / Elasticsearch / Milvus 端口。";
        updateAdvSummary();
      }
      modeSel.onchange = syncBackendMode;
      syncBackendMode();

      form.querySelectorAll("[data-apply-preset]").forEach((btnPreset) => {
        btnPreset.onclick = () => {
          const presetKey = btnPreset.dataset.applyPreset;
          const v2Backend = Object.keys(settings.environments?.backends || {}).find((k) =>
            k.includes(":v2"),
          );
          const nextCfg = structuredClone(cfg);
          const presetNames = {
            daily_baseline: "Agent Memory · baseline_top50（422 题）",
            daily_infer_false: "Agent Memory · infer_false（422 题）",
            smoke_8: "Agent Memory · 8 题快速冒烟",
          };
          const defaultNames = new Set([
            settings.subjects.agent_memory.config.name,
            ...Object.values(presetNames),
          ]);
          const curName = form.elements.name.value.trim();
          nextCfg.name = (!curName || defaultNames.has(curName))
            ? (presetNames[presetKey] || curName || cfg.name)
            : curName;
          nextCfg.endpoint = form.elements.endpoint.value.trim() || cfg.endpoint;
          nextCfg.model = form.elements.model.value.trim() || cfg.model;
          nextCfg.sut_source = {
            repo_url: sutRepoInput.value.trim() || OFFICIAL_REPO,
            ref: sutRefInput.value.trim() || "mem2.0",
          };
          nextCfg.environment = {
            machine: form.elements.machine?.value || cfg.environment.machine,
            python_env: form.elements.python_env?.value || cfg.environment.python_env,
            backend_image: v2Backend || form.elements.backend_image?.value || cfg.environment.backend_image,
          };
          nextCfg.cache = {
            llm: Boolean(form.elements.cache_llm?.checked),
            embedding: Boolean(form.elements.cache_embedding?.checked),
          };
          nextCfg.cache_scope = "shared_ro";
          nextCfg.backend_mode = "ephemeral-docker";
          nextCfg.sdk_profile = null;
          nextCfg.access_mode = "sdk";
          nextCfg.overrides = {};
          nextCfg.max_tokens = 65536;
          nextCfg.cutoff = 50;
          nextCfg.rewrite = false;
          const routineWorkers = Number(settings?.default_workers) || 32;
          if (presetKey === "daily_baseline") {
            nextCfg.sample = "extended";
            nextCfg.workers = routineWorkers;
            nextCfg.infer = true;
            nextCfg.classifier = "llm";
          } else if (presetKey === "daily_infer_false") {
            nextCfg.sample = "extended";
            nextCfg.workers = routineWorkers;
            nextCfg.infer = false;
            nextCfg.classifier = "keyword";
          } else if (presetKey === "smoke_8") {
            nextCfg.sample = "mini";
            nextCfg.workers = 8;
            nextCfg.infer = true;
            nextCfg.classifier = "llm";
          }
          const wantRoutineNow = Boolean(form.elements.daily_routine?.checked);
          const rebuilt = buildForm(nextCfg, taskId, wantRoutineNow, "daily");
          forms.set("agent_memory", rebuilt);
          if (activeSubjectPanel) activeSubjectPanel.replaceChildren(rebuilt);
          formDirty = true;
          notify(`已套用模板「${btnPreset.textContent.trim()}」`);
        };
      });
    }
    updateAdvSummary();
    const collectSample = mountSampleEditor(
      form.querySelector("#sample-editor"),
      settings,
      cfg.sample,
    );
    const routineInput = form.querySelector('input[name="daily_routine"]');
    const saveBtn = form.querySelector("#cfg-save-btn");
    const startBtn = form.querySelector("#cfg-start-btn");
    if (routineInput && saveBtn && startBtn) {
      routineInput.onchange = () => {
        const on = routineInput.checked;
        saveBtn.textContent = on ? "保存例行配置" : "保存草稿";
        startBtn.textContent = on ? "保存并单跑一次" : "启动评测";
      };
    }
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      const action = ev.submitter?.value || "save";
      const msg = form.querySelector(".formerror");
      msg.textContent = "";
      const raw = new FormData(form),
        config = { ...cfg };
      config.cache = Object.fromEntries(
        Object.keys(cacheLabels).map((key) => [key, raw.has("cache_" + key)]),
      );
      config.environment = Object.fromEntries(
        ["machine", "python_env", "backend_image"].map((key) => [
          key,
          raw.get(key),
        ]),
      );
      for (const key of Object.keys(cfg)) {
        if (!raw.has(key)) continue;
        config[key] =
          typeof cfg[key] === "boolean"
            ? raw.has(key)
            : typeof cfg[key] === "number"
              ? Number(raw.get(key))
              : String(raw.get(key)).trim();
      }
      if (agent) {
        if (sutMode === "mr") {
          const mrVal = String(raw.get("sut_ref") || "").trim();
          if (!mrVal) {
            msg.textContent = "请填写 PR 号（如 PR#559、!559）或粘贴 PR 网页链接";
            return;
          }
          const mrRepo = /^https?:\/\//i.test(mrVal)
            ? ""
            : String(raw.get("sut_repo_url") || "").trim();
          config.sut_source = { repo_url: mrRepo, ref: mrVal };
        } else {
          config.sut_source = {
            repo_url: String(raw.get("sut_repo_url") || "").trim() || "https://gitcode.com/openJiuwen/agent-memory.git",
            ref: String(raw.get("sut_ref") || "").trim() || "mem2.0",
          };
        }
      } else {
        config.system_params = Object.fromEntries(
          Object.entries(meta.fields).map(([k, spec]) => [
            k,
            spec.length === 1 ? raw.has(k) : Number(raw.get(k)),
          ]),
        );
      }
      try {
        if (agent) Object.assign(config, collectMemory());
        config.sample = collectSample();
      } catch (err) {
        msg.textContent = err.message;
        notify(err.message);
        return;
      }
      const wantRoutine = raw.has("daily_routine");
      const savePayload = { ...config, daily_routine: wantRoutine };
      const buttons = [...main.querySelectorAll("button:not(:disabled)")];
      buttons.forEach((b) => (b.disabled = true));
      try {
        const saved = await api(
          taskId ? `/api/tasks/${taskId}/save` : "/api/tasks",
          savePayload,
        );
        taskId = saved.id;
        collectMemory?.saveView(taskId);
        if (action === "start") {
          let runTaskId = taskId;
          let clonedOneOffId = null;
          if (wantRoutine) {
            // Keep the routine template permanently editable; clone a one-off task for manual run.
            const clone = await api("/api/tasks", { ...config, daily_routine: false });
            runTaskId = clone.id;
            clonedOneOffId = clone.id;
          }
          try {
            await api(`/api/tasks/${runTaskId}/start`, {
              config,
              key: String(raw.get("key") || ""),
              service_keys: {embedding: raw.get("embedding-key") || "", reranker: raw.get("reranker-key") || ""},
            });
          } catch (startErr) {
            if (clonedOneOffId) {
              await api(`/api/tasks/${clonedOneOffId}/delete`, {}).catch(() => {});
            }
            throw startErr;
          }
          form.elements.key.value = "";
          formDirty = false;
          notify(wantRoutine ? "例行配置已保存，已启动单次评测" : "评测已启动");
          location.hash = `/task/${runTaskId}`;
        } else {
          formDirty = false;
          notify(wantRoutine ? "每日例行配置已保存" : "草稿已保存");
          location.hash = wantRoutine || fromConfigs ? "/configs" : "/tasks";
        }
      } catch (err) {
        msg.textContent = err.message;
        if (taskId) history.replaceState(null, "", `#/config/${taskId}`);
      } finally {
        buttons.forEach((b) => (b.disabled = false));
      }
    };
    return form;
  }
}
async function detail(id, gen, defaultsP, opts = {}) {
  const cacheKey = `task:${id}`;
  let t = opts.prefetched || null;
  let dailyActive = opts.prefetchedDailyActive ?? null;
  let usedCacheSig = null;
  if (!t && !opts.fresh && settings) {
    const peek = _peekTaskCache(id);
    if (peek) {
      t = peek.task;
      usedCacheSig = peek.sig;
      const listEntry = readViewCache("tasks");
      if (dailyActive == null && listEntry?.value?.dailyActive) {
        dailyActive = listEntry.value.dailyActive;
      }
    }
  }
  const fetchFresh = async (needDailyActive) => {
    const reqs = [defaultsP || getDefaults(), api(`/api/tasks/${id}`)];
    if (needDailyActive) reqs.push(api("/api/daily/runs/active").catch(() => null));
    const [, freshTask, freshActive = null] = await Promise.all(reqs);
    return { task: freshTask, dailyActive: freshActive };
  };
  if (!t) {
    const fresh = await fetchFresh(false);
    if (gen !== generation) return;
    t = fresh.task;
    writeViewCache(cacheKey, t);
    if (t.status === "running" || t.daily_batch_id) {
      dailyActive = await api("/api/daily/runs/active").catch(() => null);
      if (gen !== generation) return;
    }
  }
  if (gen !== generation) return;
  if (usedCacheSig !== null) {
    const wantActive = t.status === "running" || Boolean(t.daily_batch_id);
    fetchFresh(wantActive)
      .then((fresh) => {
        if (gen !== generation) return;
        const nextEntry = writeViewCache(cacheKey, fresh.task);
        if (nextEntry.sig === usedCacheSig && (!wantActive || dailyActive)) return;
        const y = window.scrollY;
        clearScheduledPoll();
        clearInterval(clockTimer);
        detail(id, gen, defaultsP, {
          prefetched: fresh.task,
          prefetchedDailyActive: fresh.dailyActive,
          fresh: true,
        }).then(() => {
          if (gen === generation) window.scrollTo(0, y);
        });
      })
      .catch(() => {});
  }
  const cfg = t.config;
  const agent = subjectOf(cfg) === "agent_memory";
  const revision = agent
    ? t.sut_revision || settings.revision
    : t.subject_revision ||
      (t.status === "draft" && settings.subjects[cfg.subject_id].revision);
  const env = cfg.environment;
  const resolvedSrc = t.sut_source_resolved || (cfg.sut_source && (cfg.sut_source.repo_url || cfg.sut_source.ref) ? cfg.sut_source : null);
  const sutSubText = agent ? formatSutSourceSummary(resolvedSrc) : "";
  const detailSubParts = [
    sutSubText,
    sampleLabel(cfg.sample, settings.samples),
    `${t.planned} 题`,
    cfg.model,
  ].filter(Boolean);
  const cacheStats = t.cache_stats || null;
  const cacheHitParts = [];
  if (cacheStats?.llm) {
    const llmHit = cacheStats.llm;
    const lowLlm =
      Boolean(cfg.cache?.llm) &&
      llmHit.total >= 5 &&
      Number(llmHit.hit_rate_percent) < 50;
    cacheHitParts.push(
      `<span class="cache-pill${lowLlm ? " low" : ""}">LLM 命中 ${escapeHTML(String(llmHit.hit_rate_percent))}%（${escapeHTML(String(llmHit.hits))}/${escapeHTML(String(llmHit.total))}）</span>`,
    );
  }
  if (cacheStats?.embedding) {
    const embHit = cacheStats.embedding;
    cacheHitParts.push(
      `<span class="cache-pill">Embedding 命中 ${escapeHTML(String(embHit.hit_rate_percent))}%（${escapeHTML(String(embHit.hits))}/${escapeHTML(String(embHit.total))}）</span>`,
    );
  }
  const dailyDiffBtn = t.matched_daily_baseline?.diff_url
    ? `<a class="btn primary" href="${escapeHTML(t.matched_daily_baseline.diff_url)}" target="_blank" rel="noopener noreferrer" title="对比最新正式日评 ${escapeHTML(t.matched_daily_baseline.date)} ${escapeHTML(t.matched_daily_baseline.config_group)}">对比最新日评 Diff ↗</a>`
    : "";
  const reportBtn = t.has_report
    ? `<a class="btn" href="${reportUrl(id)}" target="_blank" rel="noopener">查看报告 ↗</a>`
    : "";
  const storageBtn = hasStorage(t) ? btn(`#/storage?task=${id}`, "记忆检视") : "";
  const activeBatchId = dailyActive?.batch_id || "";
  const showLiveDaily =
    Boolean(dailyActive?.active && activeBatchId) &&
    t.status === "running" &&
    (t.daily_batch_id === activeBatchId ||
      String(t.detail || "").includes(activeBatchId));
  const matchedRoutineTarget = (dailyActive?.available_targets || []).find(
    (item) =>
      (t.routine_config_id && item.task_id === t.routine_config_id) ||
      (t.daily_target_id && item.id === t.daily_target_id) ||
      (t.daily_run_dir && item.output_dir === t.daily_run_dir),
  );
  const routineProfileId = matchedRoutineTarget?.profile_id || "";
  const taskProfileId = routineProfileId || t.system_profile_id || "";
  const routineConfigId = !taskProfileId ? (t.routine_config_id || matchedRoutineTarget?.task_id || "") : "";
  const routineEditBtn = taskProfileId
    ? `<a class="btn" target="_blank" rel="noopener" href="#/profile-edit/${encodeURIComponent(taskProfileId)}">${routineProfileId ? "编辑例行方案 ↗" : "编辑记忆方案 ↗"}</a>`
    : routineConfigId
      ? btn(`#/config/${routineConfigId}`, "编辑例行配置")
      : "";
  const detailLiveDuration =
    t.status === "running" && t.started && Number.isFinite(Date.parse(t.started))
      ? `<div class="metric"><span>执行耗时</span><strong data-live-since="${Date.parse(t.started)}">${escapeHTML(duration(t))}</strong></div>`
      : metric("执行耗时", duration(t));
  const canDeleteTask = !t.daily_batch_id && t.status !== "running" && t.status !== "queued";
  const shortRev = revision && revision.length > 16 ? revision.slice(0, 12) : revision;
  main.innerHTML =
    header(
      cfg.name,
      detailSubParts.join(" · "),
      btn(
        t.status === "draft" ? `#/config/${id}` : `#/copy/${id}`,
        t.status === "draft" ? "编辑并启动" : "复制配置",
      ) + routineEditBtn + (t.status === "running" ? '<button type="button" id="stop-task" class="danger-btn">停止任务</button>' : "") + (canDeleteTask ? '<button type="button" id="delete-task-btn" class="danger-btn">删除任务</button>' : "") + dailyDiffBtn + reportBtn + storageBtn,
      "任务详情",
    ) +
    `<div class="metrics">${metric("任务状态", statusLabels[t.status])}${metric("执行成功率", percent(countRate(t)))}${metric("评测均分", percent(t.score))}${detailLiveDuration}</div>` +
    (showLiveDaily ? renderDailyLiveBar(dailyActive) : "") +
    `<section class="panel"><div class="rowhead"><h2>本次执行</h2>${badge(t)}</div><dl class="meta">
       <dt>任务 ID</dt><dd><code>${id}</code></dd><dt>触发来源</dt><dd>${escapeHTML(sourceLabel(t))}${t.daily_batch_id ? ` · <a href="#/suite/${encodeURIComponent(t.daily_batch_id)}"><code>${escapeHTML(t.daily_batch_id)}</code></a>` : ""}</dd>${t.created_by ? `<dt>创建人</dt><dd>${escapeHTML(t.created_by)}</dd>` : ""}<dt>开始 / 结束</dt><dd>${time(t.started)} / ${time(t.ended)}</dd><dt>完成题数</dt><dd>${t.completed ?? "—"} / ${t.planned}</dd>
       ${env ? `<dt>配置环境</dt><dd>${escapeHTML(env.machine)} · ${escapeHTML(settings.environments.python_envs[env.python_env]?.name ?? env.python_env)} · ${escapeHTML(env.backend_image)}</dd>` : ""}
       ${agent && resolvedSrc ? `<dt>代码来源</dt><dd><code>${escapeHTML(resolvedSrc.repo_label || _shortRepoLabel(resolvedSrc.repo_url) || "官方仓")}</code>${resolvedSrc.ref ? ` @ <code>${escapeHTML(resolvedSrc.ref)}</code>` : ""}${resolvedSrc.short_commit ? ` · <code>${escapeHTML(resolvedSrc.short_commit)}</code>` : ""}${resolvedSrc.deps_warning ? `<br><small class="formerror">${escapeHTML(resolvedSrc.deps_warning)}</small>` : ""}</dd>` : ""}
       ${agent ? `<dt>记忆引擎</dt><dd>${escapeHTML(settings.memory_engines[cfg.engine].label)}</dd>` : ""}
       ${t.profile_metadata || t.config_fingerprint ? `<dt>方案指纹</dt><dd>${t.system_profile_id ? `<a target="_blank" rel="noopener" href="#/profile-edit/${encodeURIComponent(t.system_profile_id)}"><code>${escapeHTML(t.system_profile_id)}</code> ↗</a>${t.system_profile_revision ? ` v${escapeHTML(String(t.system_profile_revision))}` : ""} · ` : ""}<code>${escapeHTML(String(t.config_fingerprint || t.profile_metadata?.config_fingerprint || "").slice(0, 12) || "—")}</code>${t.judge_model_fingerprint || t.profile_metadata?.judge_model_fingerprint ? ` · Judge FP <code>${escapeHTML(String(t.judge_model_fingerprint || t.profile_metadata?.judge_model_fingerprint || "").slice(0, 10))}</code>` : ""}</dd>` : ""}
       <dt>缓存策略</dt><dd>${Object.entries(cacheLabels)
         .map(([key, label]) => label + (cfg.cache[key] ? "开启" : "关闭"))
         .join(" · ")} · ${escapeHTML(cacheScopeLabels[cfg.cache_scope || "isolated"] || cfg.cache_scope)}</dd>
       ${cacheHitParts.length ? `<dt>缓存命中率</dt><dd class="cache-hit-line">${cacheHitParts.join(" ")}${t.status === "running" ? ' <span class="muted">（实时）</span>' : ""}</dd>` : ""}
       ${agent ? `<dt>存储后端</dt><dd>${escapeHTML(backendModeLabels[cfg.backend_mode || "external"] || cfg.backend_mode)}${
         (cfg.backend_mode || "external") === "external"
           ? ` · 127.0.0.1（Redis ${cfg.redis_port} / ES ${cfg.es_port} / Milvus ${cfg.milvus_port}）`
           : t.ephemeral_backend_destroyed
             ? " · 临时容器已回收（记忆快照与日志保留）"
             : ""
       }</dd>` : ""}
       ${t.has_report ? `<dt>报告文件</dt><dd><a href="/reports/${id}/daily_eval_report.html" target="_blank" rel="noopener">HTML 报告 ↗</a> · <a href="/reports/${id}/daily_eval_report.json" target="_blank" rel="noopener">JSON</a> · <a href="/reports/${id}/daily_eval_report.md" target="_blank" rel="noopener">Markdown</a></dd>` : ""}
       ${t.launch_environment ? `<dt>实际启动节点</dt><dd>${escapeHTML(t.launch_environment.launch_node)} · Python ${escapeHTML(t.launch_environment.python_version || "版本未记录")}</dd>` : ""}
       <dt>测试对象</dt><dd>${escapeHTML(subjectLabel(cfg))}${shortRev ? ` · <code title="${escapeHTML(revision)}">${escapeHTML(shortRev)}</code>` : ""}</dd>
       ${agent ? `<dt>接入方式</dt><dd>${cfg.access_mode === "mcp" ? "MCP 独立服务 · Streamable HTTP" : "SDK 进程内调用"}</dd>` : ""}
       ${(t.mcp_services || []).map(s => `<dt>MCP 服务地址</dt><dd><code>${escapeHTML(s.endpoint)}</code>
         <small>执行机连接文件（含本次任务凭据）</small> <code>${escapeHTML(s.connection_file)}</code></dd>`).join("")}
       <dt>运行配置</dt><dd>Top ${cfg.cutoff}${
         agent
           ? ` · ${cfg.classifier === "llm" ? "LLM" : "关键词"}分类 · 写入推理${cfg.infer ? "开启" : "关闭"} · 查询改写${cfg.rewrite ? "开启" : "关闭"}`
           : Object.entries(cfg.system_params)
               .map(
                 ([k, v]) =>
                   " · " +
                   escapeHTML(settings.subjects[cfg.subject_id].fields[k][0]) +
                   " " +
                   escapeHTML(
                     typeof v === "boolean" ? (v ? "开启" : "关闭") : v,
                   ),
               )
               .join("")
       }</dd>
       ${
         cfg.overrides && Object.keys(cfg.overrides).length
           ? `<dt>自定义参数</dt><dd><code>${escapeHTML(
               Object.entries(cfg.overrides)
                 .map(([k, v]) => k + " = " + v)
                 .join(" · "),
             )}</code></dd>`
           : ""
       }
       ${t.detail ? `<dt>执行说明</dt><dd>${escapeHTML(t.detail)}</dd>` : ""}</dl></section>`;
  applyProgressWidths(main);
  const stopBtn = main.querySelector("#stop-task");
  if (stopBtn) {
    stopBtn.onclick = async () => {
      if (!window.confirm("确认停止当前运行中的任务？停止后已分配的临时容器会被清理。")) return;
      stopBtn.disabled = true;
      try {
        await api(`/api/tasks/${id}/stop`, {});
        notify("已发送停止信号，正在清理任务资源");
        route();
      } catch (err) {
        notify(`停止失败：${err.message}`);
        stopBtn.disabled = false;
      }
    };
  }
  const delTaskBtn = main.querySelector("#delete-task-btn");
  if (delTaskBtn) {
    delTaskBtn.onclick = async () => {
      if (!window.confirm(`确认删除任务「${cfg.name}」及其报告与执行日志？不会影响共享缓存和记忆方案。`)) return;
      delTaskBtn.disabled = true;
      try {
        await api(`/api/tasks/${encodeURIComponent(id)}/delete`, {});
        notify(`已删除任务「${cfg.name}」`);
        location.hash = "#/tasks";
      } catch (err) {
        notify(`删除失败：${err.message}`);
        delTaskBtn.disabled = false;
      }
    };
  }
  const dailyStopBtn = main.querySelector("#daily-stop-btn");
  if (dailyStopBtn) {
    dailyStopBtn.onclick = async () => {
      const activeKind = dailyActive ? batchKindInfo(dailyActive).tagLabel : "评测批次";
      if (!window.confirm(`确认优雅停止当前运行中的${activeKind}？停止后将产出阶段报告并回收临时容器。`)) return;
      dailyStopBtn.disabled = true;
      try {
        await api("/api/daily/runs/stop", {});
        notify("已发送优雅停止信号，正在生成阶段报告并清理临时容器");
        route();
      } catch (err) {
        notify(`停止失败：${err.message}`);
        dailyStopBtn.disabled = false;
      }
    };
  }
  startLiveClockTicker();
  if (t.status === "running" || t.status === "queued") {
    scheduleVisiblePoll(() => route({ preserveScroll: window.scrollY }), 4000);
  }
}
async function storagePage(gen, query) {
  if (typeof window.mountMemoryInspector !== "function") {
    main.innerHTML = empty("记忆检视模块加载失败", "请刷新页面后重试。");
    return;
  }
  const cleanupFn = await window.mountMemoryInspector({
    main,
    query,
    api,
    notify,
    escapeHTML,
    opt,
    percent,
    statusLabels,
    empty,
    btn,
    isCurrent: () => gen === generation,
  });
  if (gen !== generation) {
    if (typeof cleanupFn === "function") {
      try { cleanupFn(); } catch { /* ignore */ }
    }
    return;
  }
  activeInspectorCleanup = cleanupFn;
}

function formatClockDuration(secs) {
  if (secs == null || !Number.isFinite(secs)) return "—";
  const s = Math.max(0, Math.floor(secs));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m ${String(rem).padStart(2, "0")}s`;
  if (m > 0) return `${m}m ${String(rem).padStart(2, "0")}s`;
  return `${rem}s`;
}

function renderDailyLiveBar(status) {
  if (!status || !status.active) return "";
  const liveInfo = batchKindInfo(status);
  const phaseLabels = {
    starting: "正在启动",
    preflight: "环境预检中",
    running: `${liveInfo.tagLabel}运行中`,
    reporting: "汇总报告生成中",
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
      if (hb && hb.total > 0) {
        parts.push(`构建历史 ${hb.succeeded}/${hb.total}${hb.running ? `（运行 ${hb.running}）` : ""}`);
      }
      if (qe && qe.total > 0) {
        parts.push(`问答评测 ${qe.succeeded}/${qe.total}${qe.running ? `（运行 ${qe.running}）` : ""}`);
      }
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
        ${status.can_stop ? '<button type="button" id="daily-stop-btn" class="danger-btn">优雅停止</button>' : '<span class="muted">由定时任务 / CLI 启动</span>'}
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

async function dailyPage(gen, query, opts = {}) {
  let catalog = opts.prefetched || null;
  let usedCacheSig = null;
  if (!catalog && !opts.fresh) {
    const cached = readViewCache("daily-reports");
    if (cached) {
      catalog = cached.value;
      usedCacheSig = cached.sig;
    }
  }
  if (!catalog) {
    catalog = await api("/api/daily-reports?official_only=1");
    if (gen !== generation) return;
    writeViewCache("daily-reports", catalog);
  }
  if (gen !== generation) return;
  if (usedCacheSig !== null) {
    api("/api/daily-reports?official_only=1")
      .then((freshCatalog) => {
        if (gen !== generation) return;
        const nextEntry = writeViewCache("daily-reports", freshCatalog);
        if (nextEntry.sig === usedCacheSig) return;
        const y = window.scrollY;
        dailyPage(gen, query, { prefetched: freshCatalog, fresh: true }).then(() => {
          if (gen === generation) window.scrollTo(0, y);
        });
      })
      .catch(() => {});
  }
  const days = catalog.days || [];
  const allKeys = new Set();
  for (const d of days) {
    for (const r of d.runs || []) allKeys.add(r.run_dir);
  }
  for (const key of selectedDailyDiff) if (!allKeys.has(key)) selectedDailyDiff.delete(key);
  const totalRuns = days.reduce((n, d) => n + (d.runs || []).length, 0);
  const latestDay = days[0] || null;
  const latestDate = latestDay?.date || "";
  const params = new URLSearchParams(query || "");
  const initialTab =
    params.get("tab") === "archive" || !catalog.has_trend ? "archive" : "trend";
  const latestLabel = fmtBatchTime(latestDate);

  const subTitle = days.length
    ? `仅展示官方主干 mem2.0 正式每日例行 · ${days.length} 个正式批次 · ${totalRuns} 份报告 · 最新 ${latestLabel}`
    : "仅展示官方主干 mem2.0 正式每日例行，当前暂无正式归档";

  main.innerHTML =
    `<div class="head daily-head">
       <div>
         <h1>日评趋势</h1>
         <small title="日评归档目录：${escapeHTML(catalog.reports_dir)}">${escapeHTML(subTitle)}</small>
       </div>
       <div class="actions">
         <a class="btn" href="#/tasks?schedule=1">每日定时设置</a>
         <div class="daily-tabs" role="tablist" aria-label="日评视图">
           <button type="button" role="tab" data-daily-tab="trend" aria-selected="${initialTab === "trend"}">跨天趋势</button>
           <button type="button" role="tab" data-daily-tab="archive" aria-selected="${initialTab === "archive"}">正式日评基线 <span class="tab-count">${totalRuns}</span></button>
         </div>
       </div>
     </div>
     <div id="daily-pane-trend"${initialTab === "trend" ? "" : " hidden"}>
       ${
         catalog.has_trend && days.length
           ? `<iframe id="daily-trend-frame" class="daily-trend-frame" title="官方主干跨天趋势看板" src="/daily-reports/daily-trend.html?embed=1"></iframe>`
           : empty("尚未生成官方主干跨天趋势看板", btn("#/tasks?schedule=1", "前往任务管理设置每日定时"))
       }
     </div>
     <div id="daily-pane-archive"${initialTab === "archive" ? "" : " hidden"}>
       <section class="panel">
         <div class="rowhead">
           <h2>官方主干 mem2.0 正式基线表（勾选任意 2 天发起跨日 Diff）</h2>
           <div class="toolbar">
             <input type="search" id="daily-search" aria-label="筛选正式日评" placeholder="筛选批次日期、对象或 commit">
             <span id="daily-diff-count" class="compare-count" aria-live="polite"></span>
             <button type="button" id="daily-diff-clear" hidden>清空</button>
             <button type="button" id="daily-diff-btn" class="primary" disabled>跨日 Diff ↗</button>
           </div>
         </div>
         <div id="daily-batches"></div>
         <p class="daily-foot">Fork / 个人分支 / PR 及 8 题冒烟批次已隔离，请前往 <a href="#/tasks">任务管理</a> 查看与配对 Diff。</p>
       </section>
     </div>`;

  const paneTrend = main.querySelector("#daily-pane-trend");
  const paneArchive = main.querySelector("#daily-pane-archive");
  const trendFrame = main.querySelector("#daily-trend-frame");
  if (trendFrame) {
    dailyResizeListener = (ev) => {
      if (ev.source !== trendFrame.contentWindow) return;
      if (ev.origin !== "null" && ev.origin !== location.origin) return;
      if (!ev.data || ev.data.type !== "mem2-daily-trend-height") return;
      const h = Number(ev.data.height);
      if (Number.isFinite(h) && h > 0) {
        trendFrame.style.height = `${Math.max(520, Math.ceil(h))}px`;
      }
    };
    window.addEventListener("message", dailyResizeListener);
  }
  main.querySelectorAll("[data-daily-tab]").forEach((b) => {
    b.onclick = () => {
      const target = b.dataset.dailyTab;
      main.querySelectorAll("[data-daily-tab]").forEach((x) => x.setAttribute("aria-selected", String(x === b)));
      paneTrend.hidden = target !== "trend";
      paneArchive.hidden = target !== "archive";
      history.replaceState(null, "", target === "archive" ? "#/daily?tab=archive" : "#/daily");
    };
  });
  const batchesEl = main.querySelector("#daily-batches");
  const searchEl = main.querySelector("#daily-search");
  const diffBtn = main.querySelector("#daily-diff-btn");
  const diffClear = main.querySelector("#daily-diff-clear");
  const diffCnt = main.querySelector("#daily-diff-count");
  function syncDailyDiff() {
    const picked = [...selectedDailyDiff];
    for (const box of batchesEl.querySelectorAll("[data-daily-diff]")) {
      const key = box.dataset.dailyDiff;
      box.checked = selectedDailyDiff.has(key);
      box.disabled = !box.checked && picked.length === 2;
      box.closest("tr").classList.toggle("selected-task", box.checked);
    }
    diffBtn.disabled = picked.length !== 2;
    diffClear.hidden = picked.length === 0;
    diffCnt.textContent = picked.length
      ? `已选 ${picked.length}/2 · 先选为基线`
      : "勾选任意 2 份可跨日 Diff";
  }
  function renderBatches() {
    if (!days.length) {
      batchesEl.innerHTML = empty("尚无官方主干正式日评", btn("#/tasks?schedule=1", "前往任务管理设置每日定时"));
      syncDailyDiff();
      return;
    }
    const q = (searchEl.value || "").trim().toLowerCase();
    const filtered = days
      .map((day) => {
        const dayMatch = q && String(day.date || "").toLowerCase().includes(q);
        const runs = (day.runs || []).filter((r) => {
          if (!q || dayMatch) return true;
          const hay = [r.date, r.run_name, r.subject_name, r.config_group, r.commit, r.selection_key]
            .filter(Boolean)
            .join(" ")
            .toLowerCase();
          return hay.includes(q);
        });
        return { day, runs };
      })
      .filter((entry) => entry.runs.length > 0);
    if (!filtered.length) {
      batchesEl.innerHTML = empty("没有匹配的正式日评报告", "请调整筛选关键词后重试。");
      syncDailyDiff();
      return;
    }
    batchesEl.innerHTML = filtered
      .map(({ day, runs }) => {
        const isOpen = q ? " open" : "";
        const headLinks = `<span class="daily-batch-actions"><a href="#/suite/${encodeURIComponent(day.date)}">查看完整批次 →</a>${
          day.has_summary
            ? `<a href="/daily-reports/${encodeURIComponent(day.date)}/daily-summary.html" target="_blank" rel="noopener noreferrer">当日汇总对比 ↗</a>`
            : ""
        }</span>`;
        const primaryRun =
          runs.find((r) => r.subject_id === "agent_memory" && r.config_group === "baseline_top50" && r.score != null) ||
          runs.find((r) => r.score != null);
        const primaryScoreChip = primaryRun
          ? `<span class="badge succeeded">主基线 ${percent(primaryRun.score)}</span>`
          : "";
        const rowsHtml = runs
          .map((r) => {
            const rUrl = `/daily-reports/${encodeURIComponent(r.date)}/${encodeURIComponent(r.run_name)}/daily_eval_report.html`;
            const tokTxt =
              r.llm_logical_tokens != null && r.llm_logical_tokens !== r.llm_total_tokens
                ? `${fmtNum(r.llm_total_tokens)} / ${fmtNum(r.llm_logical_tokens)}`
                : fmtNum(r.llm_total_tokens);
            return `<tr>
              <td><div class="task-entry"><label class="compare-choice"><input type="checkbox" data-daily-diff="${escapeHTML(r.run_dir)}" aria-label="选择正式日评 ${escapeHTML(r.run_dir)}"></label>
                <div><strong>${escapeHTML(r.subject_name)}</strong>${r.config_group ? ` <small>（${escapeHTML(r.config_group)}）</small>` : ""}
                <small>${escapeHTML(r.selection_key || "—")} · Top ${escapeHTML(r.cutoff ?? "—")}${r.commit ? ` · ${escapeHTML(r.commit)}` : ""}</small></div></div></td>
              <td class="col-fit num">${percent(r.score)}<small>${r.succeeded ?? "—"} / ${r.planned ?? "—"} 题</small></td>
              <td class="col-fit num">${fmtMs(r.ret_p50_ms)} / ${fmtMs(r.ret_p95_ms)}</td>
              <td class="col-fit num">${fmtMs(r.write_p50_ms)}</td>
              <td class="col-fit num">${fmtSec(r.e2e_p50_s)}</td>
              <td class="col-fit num">${escapeHTML(tokTxt)}</td>
              <td class="col-fit col-actions">${r.has_html ? `<a href="${rUrl}" target="_blank" rel="noopener noreferrer">查看报告 ↗</a>` : '<span class="muted">仅 JSON</span>'}</td>
            </tr>`;
          })
          .join("");
        return `<details class="daily-batch"${isOpen}><summary class="daily-batch-head"><span class="daily-batch-title"><strong>${escapeHTML(fmtBatchTime(day.date))}</strong><span class="badge">${runs.length} 份报告</span>${primaryScoreChip}</span>${headLinks}</summary>
          <div class="tablewrap"><table class="daily-table"><thead><tr><th>对象 / 配置组</th><th class="col-fit num">综合均分</th><th class="col-fit num">检索 P50/P95</th><th class="col-fit num">写入 P50</th><th class="col-fit num">用户 E2E P50</th><th class="col-fit num">LLM Token (实际/等效)</th><th class="col-fit col-actions">操作</th></tr></thead><tbody>${rowsHtml}</tbody></table></div></details>`;
      })
      .join("");
    batchesEl.querySelectorAll(".daily-batch-head a").forEach((link) => {
      link.addEventListener("click", (ev) => ev.stopPropagation());
    });
    syncDailyDiff();
  }
  searchEl.oninput = renderBatches;
  batchesEl.onchange = ({ target }) => {
    if (!target.matches("[data-daily-diff]")) return;
    const key = target.dataset.dailyDiff;
    if (target.checked && selectedDailyDiff.size < 2) selectedDailyDiff.add(key);
    else selectedDailyDiff.delete(key);
    syncDailyDiff();
  };
  diffClear.onclick = () => {
    selectedDailyDiff.clear();
    syncDailyDiff();
  };
  diffBtn.onclick = () => {
    if (selectedDailyDiff.size === 2) {
      const [a, b] = [...selectedDailyDiff];
      window.open(`/daily-diffs/${a}/${b}`, "_blank", "noopener,noreferrer");
    }
  };
  renderBatches();
}

let renderedRouteKey = "";

async function route(opts = {}) {
  clearScheduledPoll();
  clearInterval(clockTimer);
  if (routeAbort) routeAbort.abort();
  routeAbort = new AbortController();
  activeFormDirtyCheck = null;
  lastHash = location.hash;
  if (dailyResizeListener) {
    window.removeEventListener("message", dailyResizeListener);
    dailyResizeListener = null;
  }
  if (activeInspectorCleanup) {
    try { activeInspectorCleanup(); } catch { /* ignore */ }
    activeInspectorCleanup = null;
  }
  const gen = ++generation;
  const [path, rawQuery = ""] = location.hash.replace(/^#\/?/, "").split("?");
  const query = rawQuery.split("#")[0];
  const [page = "tasks", id] = path.split("/");
  const routeKey = `${page}/${id || ""}`;
  main.classList.toggle("is-inspector-page", page === "storage");
  document.body.classList.toggle("is-inspector-page", page === "storage");
  if (page === "reports") history.replaceState(null, "", "#/tasks");
  const active = ["configs", "profiles", "config", "copy", "profile-edit", "profile-new", "profile-copy", "profile-diff"].includes(page)
        ? "config"
        : ["environments", "storage", "daily"].includes(page)
          ? page
          : "tasks";
  document.querySelectorAll("[data-nav]").forEach((a) => {
    if (a.dataset.nav === active) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  const titleMap = { tasks: "任务管理", config: "配置管理", environments: "环境管理", storage: "记忆检视", daily: "日评趋势" };
  document.title = `${page === "launch" ? "发起评测" : titleMap[active]} · Agent Memory`;
  const hasWarmCache =
    (page === "tasks" && settings && readViewCache("tasks")) ||
    ((page === "configs" || page === "profiles") && settings && readViewCache("profiles")) ||
    (page === "daily" && readViewCache("daily-reports")) ||
    (page === "suite" && id && settings && readViewCache(`suite:${decodeURIComponent(id)}`)) ||
    (page === "task" && id && settings && Boolean(_peekTaskCache(id)));
  if (!opts.silent) {
    main.setAttribute("aria-busy", "true");
    if (!main.children.length || (routeKey !== renderedRouteKey && !hasWarmCache)) {
      main.innerHTML = `<div class="empty"><p class="muted">正在加载${escapeHTML(titleMap[active] || "页面")}…</p></div>`;
    }
  }
  renderedRouteKey = routeKey;
  try {
    const defaultsP = getDefaults();
    if (["profile-new", "profile-edit", "profile-copy"].includes(page)) {
      await profileEditorPage(gen, page, id, new URLSearchParams(query), defaultsP);
    } else if (page === "launch" && typeof launchPage === "function") {
      await launchPage(gen, query, defaultsP);
    } else if ((page === "configs" || page === "profiles") && typeof profilesPage === "function") {
      await profilesPage(gen, query, defaultsP, opts);
    } else if (page === "suite" && id) {
      await suiteDetailPage(decodeURIComponent(id), gen, defaultsP, opts);
    } else if (page === "task" && id) {
      await detail(id, gen, defaultsP, opts);
    } else if (page === "daily") {
      await dailyPage(gen, query, opts);
    } else if (!["profile-diff", "daily", "storage", "environments", "config", "copy"].includes(page)) {
      await listPage(gen, query, defaultsP, opts);
    } else {
      await defaultsP;
      if (gen !== generation) return;
      if (page === "profile-diff") await profileDiffPage(gen, new URLSearchParams(query));
      else if (page === "storage") await storagePage(gen, query);
      else if (page === "environments") await environmentPage(gen);
      else if (page === "config" || page === "copy") {
        const sp = new URLSearchParams(query);
        await configPage(
          id,
          page === "copy",
          gen,
          sp.get("subject"),
          sp.get("routine") === "1" || sp.get("routine") === "true",
          sp.get("from") === "configs",
        );
      }
    }
    if (gen === generation && opts.preserveScroll != null) {
      window.scrollTo(0, opts.preserveScroll);
    }
  } catch (err) {
    if (err?.name === "AbortError" || gen !== generation) return;
    main.innerHTML = empty(err.message, btn("#/tasks", "返回任务列表"));
  } finally {
    if (gen === generation) main.setAttribute("aria-busy", "false");
  }
}
window.addEventListener("storage", event => {
  if (event.key === "mem2.profile.saved") document.getElementById("sp-refresh")?.click();
});
window.addEventListener("beforeunload", (ev) => {
  if (activeFormDirtyCheck?.()) {
    ev.preventDefault();
    ev.returnValue = "";
  }
});
window.addEventListener("hashchange", () => {
  if (skipGuardOnce) {
    skipGuardOnce = false;
    return;
  }
  if (activeFormDirtyCheck?.() && location.hash !== lastHash) {
    if (!window.confirm("当前配置有未保存的修改，确认离开吗？")) {
      skipGuardOnce = true;
      location.hash = lastHash;
      return;
    }
  }
  lastHash = location.hash;
  window.scrollTo(0, 0);
  route();
});
route();
