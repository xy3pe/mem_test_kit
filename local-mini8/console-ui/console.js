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
  if (t.trigger_source === "daily_manual") return '<span class="source-tag routine">例行</span>';
  return "";
};
const sourceLabel = (t) => {
  if (isScheduledTask(t)) return "每日定时自动触发";
  if (t.trigger_source === "daily_manual") return "网页手动触发例行";
  return "手动创建任务";
};
const escapeHTML = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (ch) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        ch
      ],
  );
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
const opt = (val, txt, selected) =>
  `<option value="${escapeHTML(val)}"${val === selected ? " selected" : ""}>${escapeHTML(txt)}</option>`;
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
  timer,
  clockTimer,
  generation = 0;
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
const taskFilter = { q: "", s: "", src: "" };
async function api(path, data) {
  const response = await fetch(
    path,
    data === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(data),
        },
  );
  const obj = await response.json();
  if (!response.ok) throw Error(obj.error || `请求失败（${response.status}）`);
  return obj;
}
function notify(msg) {
  const n = document.querySelector("#notice");
  n.textContent = msg;
  setTimeout(() => {
    if (n.textContent === msg) n.textContent = "";
  }, 4500);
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
const reportUrl = (id) => `/reports/${id}/daily_eval_report.html`;
const reportLink = (id) => `<a href="${reportUrl(id)}" target="_blank" rel="noopener">查看报告 ↗</a>`;
const storageLink = (id) => `<a href="#/storage?task=${id}">浏览存储</a>`;
const hasStorage = (task) => subjectOf(task.config) === "agent_memory" && task.status !== "draft";

async function listPage(gen) {
  const [items, dailyActive] = await Promise.all([
    api("/api/tasks"),
    api("/api/daily/runs/active").catch(() => null),
  ]);
  if (gen !== generation) return;
  const available = new Set(items.filter(t => t.has_report).map(t => t.id));
  for (const id of selectedReports) if (!available.has(id)) selectedReports.delete(id);
  let activeDailyBanner = "";
  const activeBatchId = dailyActive?.batch_id || "";
  const matchesActiveDaily = (t) =>
    Boolean(dailyActive?.active && activeBatchId) &&
    t.status === "running" &&
    (t.daily_batch_id === activeBatchId ||
      String(t.detail || "").includes(activeBatchId));
  const alreadyInTaskList = items.some(matchesActiveDaily);
  const activeDailyParts = [];
  if (dailyActive?.active) {
    const t0 = (dailyActive.targets || [])[0];
    const hb = t0?.jobs?.history_build;
    const qe = t0?.jobs?.query_eval;
    if (hb?.total) activeDailyParts.push(`构建历史 ${hb.succeeded}/${hb.total}`);
    if (qe?.total) activeDailyParts.push(`问答评测 ${qe.succeeded}/${qe.total}`);
    if (dailyActive.cache?.llm) activeDailyParts.push(`LLM 缓存 ${dailyActive.cache.llm.hit_rate_percent}%`);
    if (dailyActive.cache?.embedding) activeDailyParts.push(`Embedding 缓存 ${dailyActive.cache.embedding.hit_rate_percent}%`);
  }
  if (dailyActive?.active && !alreadyInTaskList) {
    const t0 = (dailyActive.targets || [])[0];
    activeDailyBanner = `<section class="daily-banner-compact" aria-label="运行中的每日例行">
      <div class="daily-banner-compact-info">
        <i class="live-dot" aria-hidden="true"></i>
        <strong>每日例行运行中</strong>
        ${dailyActive.batch_id ? `<code>${escapeHTML(dailyActive.batch_id)}</code>` : ""}
        ${t0?.config_group ? `<span>${escapeHTML(t0.subject_name)}（${escapeHTML(t0.config_group)}）</span>` : ""}
        ${activeDailyParts.length ? `<span>${escapeHTML(activeDailyParts.join(" · "))}</span>` : ""}
      </div>
      <a class="btn" href="#/daily">查看实时进度 →</a>
    </section>`;
  }
  main.innerHTML =
    header("任务管理", "查看评测进度、运行报告与任务存储。", btn("#/config", "+ 新建任务", true)) +
    activeDailyBanner +
    `<div class="metrics">${metric("任务总数", items.length)}${metric("运行中", items.filter(t => t.status === "running" || t.status === "queued").length)}${metric("已完成", items.filter(t => t.status === "succeeded").length)}${metric("已生成报告", available.size)}</div>
     <section class="panel"><div class="rowhead"><h2>任务列表</h2><div class="toolbar">
     <input type="search" aria-label="搜索任务" placeholder="搜索任务 ID、名称或模型" value="${escapeHTML(taskFilter.q)}">
     <select id="filter-source" aria-label="筛选来源">${opt("", "全部来源", taskFilter.src)}${opt("scheduled", "仅定时任务", taskFilter.src)}${opt("manual", "仅手动任务", taskFilter.src)}</select>
     <select id="filter-status" aria-label="筛选状态">${opt("", "全部状态", taskFilter.s)}${Object.entries(statusLabels).map(([k,v]) => opt(k,v,taskFilter.s)).join("")}</select>
     <span class="compare-count" aria-live="polite"></span><button type="button" id="compare" disabled>报告对比 ↗</button><button type="button" id="compare-diff" disabled title="同题交集配对对比：含根因迁移矩阵与时延退化门禁">配对 Diff ↗</button>
     </div></div><div id="rows"></div></section>`;
  const rows = main.querySelector("#rows");
  const compare = main.querySelector("#compare");
  const compareDiff = main.querySelector("#compare-diff");
  const search = main.querySelector('input[type="search"]');
  const sourceSel = main.querySelector("#filter-source");
  const status = main.querySelector("#filter-status");
  function syncSelection() {
    const ids = [...selectedReports];
    for (const box of rows.querySelectorAll("[data-compare]")) {
      const id = box.dataset.compare;
      box.checked = selectedReports.has(id);
      box.disabled = !available.has(id) || (!box.checked && ids.length === 2);
      box.closest("tr").classList.toggle("selected-task", box.checked);
      box.parentElement.title = !available.has(id) ? "任务尚无报告" : "选择此任务进行报告对比或配对 Diff";
    }
    compare.disabled = ids.length !== 2;
    compareDiff.disabled = ids.length !== 2;
    main.querySelector(".compare-count").textContent = `已选 ${ids.length}/2 · 先选为基线`;
  }
  function renderRows() {
    const visible = items.filter(t => {
      if (taskFilter.s && t.status !== taskFilter.s) return false;
      if (taskFilter.src === "scheduled" && !isScheduledTask(t)) return false;
      if (taskFilter.src === "manual" && isScheduledTask(t)) return false;
      return `${t.id} ${t.daily_batch_id || ""} ${t.config.name} ${t.config.model}`.toLowerCase().includes(taskFilter.q.trim().toLowerCase());
    });
    const table = visible.map(t => {
      const actions = [];
      if (t.has_report) actions.push(reportLink(t.id));
      else if (t.status === "draft") actions.push(`<a href="#/config/${t.id}">配置任务</a>`);
      else actions.push(`<a href="#/task/${t.id}">查看进度</a>`);
      if (t.matched_daily_baseline?.diff_url) {
        const b = t.matched_daily_baseline;
        actions.push(`<a href="${escapeHTML(b.diff_url)}" target="_blank" rel="noopener noreferrer" title="对比最新正式日评 ${escapeHTML(b.date)} ${escapeHTML(b.config_group)}">对比日评 Diff ↗</a>`);
      }
      if (hasStorage(t)) actions.push(storageLink(t.id));
      const rate = countRate(t);
      const pctWidth = rate == null ? 0 : Math.max(0, Math.min(100, rate));
      const progressCell =
        rate == null
          ? `<span class="muted">—</span><small>— / ${t.planned} 题</small>`
          : `<div class="progress-cell"><div class="progress-head"><strong>${percent(rate)}</strong><small>${t.completed ?? "—"} / ${t.planned} 题</small></div><div class="progress-bar" aria-hidden="true"><span class="progress-fill ${escapeHTML(t.status)}" style="width:${pctWidth.toFixed(2)}%"></span></div></div>`;
      const metaParts = [
        sampleLabel(t.config.sample, settings.samples),
        `Top ${t.config.cutoff}`,
      ];
      if (t.created_by) metaParts.push(`创建人 ${t.created_by}`);
      const idChip = t.daily_batch_id
        ? `批次 ${t.daily_batch_id}`
        : `#${String(t.id || "").slice(0, 8)}`;
      const liveStartAttr =
        t.status === "running" && t.started && Number.isFinite(Date.parse(t.started))
          ? ` data-live-since="${Date.parse(t.started)}"`
          : "";
      return `<tr><td><div class="task-entry"><label class="compare-choice"><input type="checkbox" data-compare="${t.id}" aria-label="选择对比任务 ${t.id}"></label>
        <div><a href="#/task/${t.id}">${escapeHTML(t.config.name)}</a>${sourceTag(t)}
        <small title="任务 ID：${escapeHTML(t.id)}">${escapeHTML(metaParts.join(" · "))} · <span class="mono">${escapeHTML(idChip)}</span></small></div></div></td>
        <td class="col-fit">${badge(t)}</td><td class="col-fit mono">${time(t.started)}</td><td class="col-fit num"${liveStartAttr}>${duration(t)}</td><td class="col-fit">${progressCell}</td>
        <td class="col-fit col-center">${percent(t.score)}</td><td class="col-fit col-actions"><div class="task-links">${actions.join("")}</div></td></tr>`;
    }).join("");
    rows.innerHTML = table
      ? `<div class="tablewrap"><table class="task-table"><thead><tr><th>任务名称</th><th class="col-fit">状态</th><th class="col-fit">开始时间（上海）</th><th class="col-fit num">执行耗时</th><th class="col-fit">执行进度</th><th class="col-fit col-center">评测均分</th><th class="col-fit col-actions">操作</th></tr></thead><tbody>${table}</tbody></table></div>`
      : items.length ? empty("没有匹配的任务", "调整搜索条件后即可查看。") : empty("还没有评测任务", btn("#/config", "配置第一个任务"));
    syncSelection();
    startLiveClockTicker();
  }
  rows.onchange = ({target}) => {
    if (!target.matches("[data-compare]")) return;
    const id = target.dataset.compare;
    if (target.checked && selectedReports.size < 2) selectedReports.add(id);
    else selectedReports.delete(id);
    syncSelection();
  };
  compare.onclick = () => {
    if (selectedReports.size === 2) window.open("/comparisons/" + [...selectedReports].join("/"), "_blank", "noopener");
  };
  compareDiff.onclick = () => {
    if (selectedReports.size === 2) window.open("/diffs/" + [...selectedReports].join("/"), "_blank", "noopener");
  };
  search.oninput = () => { taskFilter.q = search.value; renderRows(); };
  sourceSel.onchange = () => { taskFilter.src = sourceSel.value; renderRows(); };
  status.onchange = () => { taskFilter.s = status.value; renderRows(); };
  renderRows();
  if (items.some(t => t.status === "running" || t.status === "queued")) {
    function refresh() {
      if (document.activeElement === search) timer = setTimeout(refresh, 5000);
      else route();
    }
    timer = setTimeout(refresh, 5000);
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
  return `<div class="subject-version"><span>Commit ID <code>${escapeHTML(revision || "未检出")}</code></span>${agent ? `<span>Tag <code>${escapeHTML(settings.tags.join(" · ") || "无对应标签")}</code></span>` : ""}</div>`;
}
const pythonLabel = (p) =>
  [p.name, p.version && "Python " + p.version, !p.installed && "未安装"]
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
function cacheSize({ bytes, databases }) {
  if (!databases) return "尚未生成";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let size = bytes,
    unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit++;
  }
  return `${size.toLocaleString("zh-CN", { maximumFractionDigits: 1 })} ${units[unit]} · ${databases} 个库`;
}
async function environmentPage() {
  const catalog = settings.environments;
  const pythons = Object.values(catalog.python_envs)
    .map(
      (p) =>
        `<tr><th scope="row" class="col-fit">${escapeHTML(p.name)}</th><td class="col-fit">${escapeHTML(p.version || "未读取")}</td><td><code>${escapeHTML(p.executable)}</code></td><td class="col-fit col-actions"><span class="badge ${p.installed ? "succeeded" : ""}">${p.installed ? "已安装" : "未安装"}</span></td></tr>`,
    )
    .join("");
  const backends = Object.entries(catalog.backends)
    .filter(([, b]) => b.components.length)
    .map(
      ([id, b]) => `
    <div class="rowhead"><h2>检索后端镜像</h2><code>${escapeHTML(id)}</code></div><div class="tablewrap"><table><thead><tr><th class="col-fit">组件</th><th class="col-fit">镜像版本</th><th>基础镜像</th></tr></thead><tbody>
    ${b.components.map((c) => `<tr><th scope="row" class="col-fit">${escapeHTML(c.name)}</th><td class="col-fit">${escapeHTML(c.version)}</td><td><code>${escapeHTML(c.image)}</code></td></tr>`).join("")}</tbody></table></div>`,
    )
    .join("");
  main.innerHTML =
    header("环境管理", "查看登记的执行机，以及本地评测依赖和镜像构建版本。") +
    `<div class="env-host"><label>执行机<select>${machineOptions(catalog.machines[0])}</select></label><small>任务由当前控制台所在节点启动。</small></div>
    <div class="env-panels"><section class="panel"><div class="rowhead"><h2>Python 执行环境</h2></div><div class="tablewrap"><table><thead><tr><th class="col-fit">环境</th><th class="col-fit">Python 版本</th><th>解释器路径</th><th class="col-fit col-actions">本地状态</th></tr></thead><tbody>${pythons}</tbody></table></div>
    <p class="help">路径相对于本机评测依赖目录。竞品检索可使用独立环境，准备与评分使用日评环境。</p></section>
    <section class="panel">${backends}<p class="help">Agent Memory 使用此镜像组合。Resurface 和 mnemotree 使用任务独立的 SQLite。</p></section>
    <section class="panel cache-panel"><div class="rowhead"><h2>缓存管理</h2><button type="button" id="refresh-cache">刷新统计</button></div>
    <div class="tablewrap"><table><thead><tr><th>缓存类型</th><th class="col-fit num">日评共享缓存</th><th class="col-fit num">控制台任务缓存</th><th class="col-fit col-actions">新任务默认</th></tr></thead><tbody>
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
    <p class="help">控制台任务缓存按各任务的独立库合计。默认开关仅对新建任务生效。</p><p class="cache-error" role="status"></p></section></div>`;
  const panel = main.querySelector(".cache-panel");
  const refresh = panel.querySelector("#refresh-cache");
  const status = panel.querySelector(".cache-error");
  async function loadCache() {
    refresh.disabled = true;
    panel.querySelectorAll("input").forEach((input) => (input.disabled = true));
    const [policy, usage] = await Promise.allSettled([
      api("/api/cache-defaults"),
      api("/api/cache-usage"),
    ]);
    if (!panel.isConnected) return;
    const errors = [];
    for (const [key, label] of Object.entries(cacheLabels)) {
      const cell = panel.querySelector(`[data-policy="${key}"]`);
      if (policy.status === "fulfilled") {
        cell.innerHTML = cacheSwitch(
          key,
          policy.value[key],
          `新任务默认启用${label}`,
        );
      } else {
        cell.textContent = "未读取";
      }
      for (const scope of ["shared", "tasks"]) {
        panel.querySelector(`[data-usage="${scope}-${key}"]`).textContent =
          usage.status === "fulfilled"
            ? cacheSize(usage.value[scope][key])
            : "未读取";
      }
    }
    if (policy.status === "rejected") errors.push("默认开关读取失败");
    if (usage.status === "rejected") errors.push("缓存统计读取失败");
    status.textContent = errors.length
      ? errors.join("，") + "，请刷新重试。"
      : "";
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
  refresh.onclick = loadCache;
  await loadCache();
}
function subjectTabs(initial, container, show) {
  const tabs = document.createElement("div");
  tabs.className = "subject-tabs";
  tabs.setAttribute("role", "tablist");
  tabs.setAttribute("aria-label", "测试对象");
  const panel = document.createElement("div");
  panel.setAttribute("role", "tabpanel");
  panel.id = "subject-page";
  container.append(tabs, panel);
  function select(id) {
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
async function configLibrary(gen) {
  const items = await api("/api/tasks");
  if (gen !== generation) return;
  main.innerHTML = header(
    "配置管理",
    "编辑待启动的草稿，或复用已运行任务的配置。",
  );
  subjectTabs("agent_memory", main, (subject, panel) => {
    const rows = items
      .filter((t) => subjectOf(t.config) === subject)
      .map((t) => {
        const cfg = t.config;
        const isDraft = t.status === "draft";
        const targetHref = isDraft ? `#/config/${t.id}` : `#/task/${t.id}`;
        const actionsHtml = isDraft
          ? `<div class="task-links"><a href="#/config/${t.id}">编辑草稿</a></div>`
          : `<div class="task-links"><a href="#/task/${t.id}">查看配置</a><a href="#/copy/${t.id}">复制为新任务</a></div>`;
        return `<tr><td><a href="${targetHref}"><strong>${escapeHTML(cfg.name)}</strong></a>${sourceTag(t)}<small>${time(t.created)}</small></td><td class="col-fit">${escapeHTML(cfg.model)}</td><td class="col-fit">${t.planned} 题 · Top ${cfg.cutoff}</td><td class="col-fit">${badge(t)}</td><td class="col-fit col-actions">${actionsHtml}</td></tr>`;
      })
      .join("");
    panel.innerHTML =
      subjectVersion(subject) +
      `<section class="panel"><div class="rowhead"><h2>任务配置</h2>${btn("#/config?subject=" + subject, "+ 新建配置", true)}</div>${rows ? `<div class="tablewrap"><table><thead><tr><th>配置名称</th><th class="col-fit">LLM 模型</th><th class="col-fit">评测范围</th><th class="col-fit">任务状态</th><th class="col-fit col-actions">操作</th></tr></thead><tbody>${rows}</tbody></table></div>` : empty("暂无任务配置")}</section>`;
  });
}

async function configPage(id, copy, gen, requestedSubject) {
  const [task, newCache] = await Promise.all([
    id ? api(`/api/tasks/${id}`) : null,
    api("/api/cache-defaults"),
  ]);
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
  const forms = new Map();
  main.replaceChildren();
  subjectTabs(initial, main, (subject, panel) => {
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
  });
  function buildForm(cfg) {
    let taskId =
      task && !copy && subjectOf(task.config) === cfg.subject_id ? id : null;
    const agent = cfg.subject_id === "agent_memory";
    const meta = settings.subjects[cfg.subject_id];
    const form = document.createElement("form");
    form.id = "config-form";
    form.innerHTML = `${subjectVersion(cfg.subject_id)}
    <header class="config-head"><h1>${taskId ? "配置任务" : "新建任务"}</h1>
      <div class="task-identity">
        ${field("name", "任务名称", cfg.name, "text", 'maxlength="120"')}
        ${agent ? field("workers", "并行 Worker 数", cfg.workers, "number", 'min="1" max="40"') : ""}
      </div>
      <div class="actions">${btn("#/tasks", "返回列表")}<button type="submit" value="save">保存草稿</button><button type="submit" class="primary" value="start">启动评测</button></div>
    </header>
    <p role="alert" class="formerror"></p>
    <div class="setup-panels">
      <section class="panel" id="sample-editor"></section>
      <section class="panel basic-config"><h2>基本配置</h2>
        ${
          agent
            ? `<div class="sut-source-box" id="sut-source-box">
          <div class="sut-source-head">
            <strong>代码来源（支持官方 / Fork 仓分支 / MR）</strong>
            <div class="sut-mode-tabs" role="group" aria-label="代码来源模式">
              <button type="button" data-sut-mode="default" aria-pressed="true">本机默认源码</button>
              <button type="button" data-sut-mode="branch" aria-pressed="false">官方 / Fork 分支</button>
              <button type="button" data-sut-mode="mr" aria-pressed="false">MR 号 / 链接</button>
            </div>
          </div>
          <div class="sut-source-fields" id="sut-source-fields" hidden>
            <label id="sut-repo-wrap">代码仓库 URL<input type="text" name="sut_repo_url" value="${escapeHTML(cfg.sut_source?.repo_url || "")}" placeholder="默认官方仓，或填 Fork 仓 URL / tree 链接"></label>
            <label id="sut-ref-wrap"><span id="sut-ref-label">分支 / Commit</span><input type="text" name="sut_ref" value="${escapeHTML(cfg.sut_source?.ref || "")}" placeholder="如 mem2.0、feat/my-branch 或 commit SHA"></label>
            <button type="button" id="sut-resolve-btn">校验分支</button>
          </div>
          <p class="sut-resolve-result" id="sut-resolve-result" aria-live="polite"></p>
        </div>`
            : ""
        }
        ${environmentFields(cfg)}
        <div class="model-settings">
          ${field("endpoint", "LLM API 地址", cfg.endpoint, "url")}
          ${field("model", "模型名称", cfg.model)}
          <label>API Key<input type="password" name="key" autocomplete="off" placeholder="${settings.key_available ? "已配置本机凭据" : "启动时填写，仅用于本次执行"}"></label>
          ${field("max_tokens", "最大输出 Token", cfg.max_tokens, "number", 'min="1" max="131072"')}
        </div>
        <div class="storage-title"><strong>缓存策略</strong><span>推荐「复用日评共享缓存（只读）」：直接命中当日抽取与向量缓存，且绝不污染日评共享库。</span></div>
        <div class="cache-settings">${Object.entries(cacheLabels)
          .map(
            ([key, label]) =>
              `<label>${label}${cacheSwitch(key, cfg.cache[key], label)}</label>`,
          )
          .join("")}<label>缓存目录<select name="cache_scope">${opt("isolated", "任务独立缓存（默认隔离）", cfg.cache_scope || "isolated")}${opt("shared_ro", "复用日评共享缓存（只读，推荐）", cfg.cache_scope || "isolated")}${opt("shared", "复用日评共享缓存（读写）", cfg.cache_scope || "isolated")}</select></label></div>
        ${
          agent
            ? `<div class="storage-title"><strong>存储后端</strong><span>支持连接本机外部服务，或按任务自动拉起并销毁隔离容器。</span></div>
        <div class="storage-mode-row">
          <label>启动模式<select name="backend_mode">${opt("external", "外部后端（连接本机端口）", cfg.backend_mode || "external")}${opt("ephemeral-docker", "按任务自动起删容器（ephemeral-docker）", cfg.backend_mode || "external")}</select></label>
          <small id="backend-mode-note"></small>
        </div>
        <div class="storage-settings" id="storage-ports">
          ${field("redis_port", "Redis 端口", cfg.redis_port, "number", 'min="1" max="65535"')}
          ${field("es_port", "Elasticsearch 端口", cfg.es_port, "number", 'min="1" max="65535"')}
          ${field("milvus_port", "Milvus 端口", cfg.milvus_port, "number", 'min="1" max="65535"')}
        </div>`
            : '<div class="storage-title"><strong>存储后端</strong><span>SQLite · 每个任务独立存储</span></div>'
        }
      </section>
    </div>
    ${
      agent
        ? `<div class="sdk-mode"><label>Agent Memory 配置方式 <select id="memory-mode"><option value="daily">日评参数 · JSON</option><option value="sdk">插件流程画布 · SDK YAML</option></select></label></div>
    <fieldset id="daily-fields"><section class="panel memory-text-panel" aria-labelledby="memory-text-title">
      <div class="rowhead"><h2 id="memory-text-title"><label for="memory-text">Agent Memory 纯文本配置</label></h2>
        <div class="actions"><button type="button" data-memory-action="export">↑ 图形转文本</button><button type="button" data-memory-action="apply">↓ 文本转图形</button></div>
      </div><p class="help" id="memory-text-help">使用 JSON 编辑。修改 defaults 中的默认值会生成覆盖项，删除 overrides 中的参数可恢复默认值。</p>
      <textarea id="memory-text" rows="7" spellcheck="false" autocapitalize="off" aria-describedby="memory-text-help memory-text-status"></textarea>
      <p id="memory-text-status" role="status" aria-live="polite"></p>
    </section><section class="panel" id="memory-editor"></section>
    <section class="panel kv-panel"><div class="rowhead"><h2>自定义参数</h2><button type="button" id="add-kv">+ 添加参数</button></div><p class="help">参数键相对于 memory_api，值支持数值、布尔值和枚举。</p><datalist id="known-parameters"></datalist><div id="kv"></div></section></fieldset>
    <fieldset id="sdk-fields" hidden disabled><section class="panel"><div class="rowhead"><h2>评测接入方式</h2><label><select id="memory-access" aria-label="评测接入方式"><option value="sdk">SDK 进程内调用</option><option value="mcp">MCP 独立服务</option></select></label></div><p id="memory-access-path" class="muted" role="status"></p></section><section class="panel" id="sdk-editor"></section><section class="panel memory-text-panel"><div class="rowhead"><h2><label for="sdk-text">Agent Memory 纯文本配置</label></h2><div class="actions"><button type="button" id="sdk-export">↓ 画布转 YAML</button><button type="button" id="sdk-apply">↑ YAML 转画布</button></div></div>
    <textarea id="sdk-text" rows="8" spellcheck="false" aria-describedby="sdk-status"></textarea><p id="sdk-status" role="status"></p></section>
    <section class="panel"><h2>本次评测</h2><div class="native-fields">
    ${field("sdk-cutoff","检索深度 Top K",cfg.cutoff,"number",'min="1" max="200"')}
    <label>Embedding API Key<input type="password" name="embedding-key" autocomplete="off" placeholder="可选，仅用于本次启动"></label>
    <label>精排 API Key<input type="password" name="reranker-key" autocomplete="off" placeholder="可选，仅用于本次启动"></label>
    </div></section></fieldset>`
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
    const collectMemory = agent ? mountMemoryModes(form, settings, cfg, sdkYaml, task && cfg.subject_id === initial ? id : null, copy) : null;
    let sutMode = "default";
    if (agent) {
      const sutBox = form.querySelector("#sut-source-box");
      const sutFields = form.querySelector("#sut-source-fields");
      const sutRepoWrap = form.querySelector("#sut-repo-wrap");
      const sutRefLabel = form.querySelector("#sut-ref-label");
      const sutRepoInput = form.querySelector('input[name="sut_repo_url"]');
      const sutRefInput = form.querySelector('input[name="sut_ref"]');
      const sutResolveBtn = form.querySelector("#sut-resolve-btn");
      const sutResolveMsg = form.querySelector("#sut-resolve-result");
      const initRepo = cfg.sut_source?.repo_url || "";
      const initRef = cfg.sut_source?.ref || "";
      const isOfficialInitRepo =
        !initRepo || initRepo.toLowerCase() === "https://gitcode.com/openjiuwen/agent-memory.git";
      if (initRef && isOfficialInitRepo && /^(?:mr#|pr#|!|refs\/(?:merge-requests|pull)\/)/i.test(initRef)) {
        sutMode = "mr";
      } else if (initRepo || initRef) {
        sutMode = "branch";
      }
      function syncSutMode(next) {
        sutMode = next;
        sutBox.querySelectorAll("[data-sut-mode]").forEach((b) =>
          b.setAttribute("aria-pressed", String(b.dataset.sutMode === sutMode)),
        );
        sutFields.hidden = sutMode === "default";
        const mrHasCustomRepo =
          sutMode === "mr" &&
          Boolean(sutRepoInput.value.trim()) &&
          sutRepoInput.value.trim().toLowerCase() !== "https://gitcode.com/openjiuwen/agent-memory.git";
        sutFields.classList.toggle("mr-only", sutMode === "mr" && !mrHasCustomRepo);
        sutRepoWrap.hidden = sutMode === "mr" && !mrHasCustomRepo;
        if (sutMode === "mr") {
          sutRefLabel.textContent = "MR 号或链接";
          sutRefInput.placeholder = "如 !559、MR#559 或直接粘贴 MR 网页链接";
          sutResolveBtn.textContent = "校验 MR";
        } else {
          sutRefLabel.textContent = "分支 / Commit";
          sutRefInput.placeholder = "如 mem2.0、feat/my-recall 或 commit SHA";
          sutResolveBtn.textContent = "校验分支";
        }
        if (sutMode === "default") {
          sutResolveMsg.className = "sut-resolve-result";
          sutResolveMsg.textContent = "";
        }
      }
      sutBox.querySelectorAll("[data-sut-mode]").forEach((b) => {
        b.onclick = () => syncSutMode(b.dataset.sutMode);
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
          if (sutMode === "mr" && res.repo_url && res.repo_url.toLowerCase() !== "https://gitcode.com/openjiuwen/agent-memory.git") {
            syncSutMode("mr");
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
      }
      modeSel.onchange = syncBackendMode;
      syncBackendMode();
    }
    const collectSample = mountSampleEditor(
      form.querySelector("#sample-editor"),
      settings,
      cfg.sample,
    );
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
        if (sutMode === "default") {
          config.sut_source = { repo_url: "", ref: "" };
        } else if (sutMode === "mr") {
          const mrVal = String(raw.get("sut_ref") || "").trim();
          if (!mrVal) {
            msg.textContent = "请填写 MR 号（如 !559）或粘贴 MR 网页链接";
            return;
          }
          const mrRepo = /^https?:\/\//i.test(mrVal)
            ? ""
            : String(raw.get("sut_repo_url") || "").trim();
          config.sut_source = { repo_url: mrRepo, ref: mrVal };
        } else {
          config.sut_source = {
            repo_url: String(raw.get("sut_repo_url") || "").trim(),
            ref: String(raw.get("sut_ref") || "").trim(),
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
      const buttons = [...main.querySelectorAll("button:not(:disabled)")];
      buttons.forEach((b) => (b.disabled = true));
      try {
        const saved = await api(
          taskId ? `/api/tasks/${taskId}/save` : "/api/tasks",
          config,
        );
        taskId = saved.id;
        collectMemory?.saveView(taskId);
        if (action === "start") {
          await api(`/api/tasks/${taskId}/start`, {
            config,
            key: String(raw.get("key") || ""),
            service_keys: {embedding: raw.get("embedding-key") || "", reranker: raw.get("reranker-key") || ""},
          });
          form.elements.key.value = "";
          notify("评测已启动");
          location.hash = `/task/${taskId}`;
        } else {
          notify("草稿已保存");
          location.hash = "/tasks";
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
async function detail(id, gen) {
  const [t, dailyActive] = await Promise.all([
    api(`/api/tasks/${id}`),
    api("/api/daily/runs/active").catch(() => null),
  ]);
  if (gen !== generation) return;
  const cfg = t.config;
  const agent = subjectOf(cfg) === "agent_memory";
  const revision = agent
    ? t.sut_revision || settings.revision
    : t.subject_revision ||
      (t.status === "draft" && settings.subjects[cfg.subject_id].revision);
  const env = cfg.environment;
  const resolvedSrc = t.sut_source_resolved || (cfg.sut_source && (cfg.sut_source.repo_url || cfg.sut_source.ref) ? cfg.sut_source : null);
  const dailyDiffBtn = t.matched_daily_baseline?.diff_url
    ? `<a class="btn primary" href="${escapeHTML(t.matched_daily_baseline.diff_url)}" target="_blank" rel="noopener noreferrer" title="对比最新正式日评 ${escapeHTML(t.matched_daily_baseline.date)} ${escapeHTML(t.matched_daily_baseline.config_group)}">对比最新日评 Diff ↗</a>`
    : "";
  const reportBtn = t.has_report
    ? `<a class="btn" href="${reportUrl(id)}" target="_blank" rel="noopener">查看报告 ↗</a>`
    : "";
  const storageBtn = hasStorage(t) ? btn(`#/storage?task=${id}`, "浏览存储") : "";
  const activeBatchId = dailyActive?.batch_id || "";
  const showLiveDaily =
    Boolean(dailyActive?.active && activeBatchId) &&
    t.status === "running" &&
    (t.daily_batch_id === activeBatchId ||
      String(t.detail || "").includes(activeBatchId));
  const detailLiveDuration =
    t.status === "running" && t.started && Number.isFinite(Date.parse(t.started))
      ? `<div class="metric"><span>执行耗时</span><strong data-live-since="${Date.parse(t.started)}">${escapeHTML(duration(t))}</strong></div>`
      : metric("执行耗时", duration(t));
  main.innerHTML =
    header(
      cfg.name,
      `${sampleLabel(cfg.sample, settings.samples)} · ${t.planned} 题 · ${cfg.model}`,
      btn(
        t.status === "draft" ? `#/config/${id}` : `#/copy/${id}`,
        t.status === "draft" ? "编辑并启动" : "复制配置",
      ) + (t.status === "running" ? '<button type="button" id="stop-task" class="danger-btn">停止任务</button>' : "") + dailyDiffBtn + reportBtn + storageBtn,
      "任务详情",
    ) +
    `<div class="metrics">${metric("任务状态", statusLabels[t.status])}${metric("执行成功率", percent(countRate(t)))}${metric("评测均分", percent(t.score))}${detailLiveDuration}</div>` +
    (showLiveDaily ? renderDailyLiveBar(dailyActive) : "") +
    `<section class="panel"><div class="rowhead"><h2>本次执行</h2>${badge(t)}</div><dl class="meta">
       <dt>任务 ID</dt><dd><code>${id}</code></dd><dt>触发来源</dt><dd>${escapeHTML(sourceLabel(t))}${t.daily_batch_id ? ` · <code>${escapeHTML(t.daily_batch_id)}</code>` : ""}</dd>${t.created_by ? `<dt>创建人</dt><dd>${escapeHTML(t.created_by)}</dd>` : ""}<dt>开始 / 结束</dt><dd>${time(t.started)} / ${time(t.ended)}</dd><dt>完成题数</dt><dd>${t.completed ?? "—"} / ${t.planned}</dd>
       ${env ? `<dt>配置环境</dt><dd>${escapeHTML(env.machine)} · ${escapeHTML(settings.environments.python_envs[env.python_env]?.name ?? env.python_env)} · ${escapeHTML(env.backend_image)}</dd>` : ""}
       ${agent && resolvedSrc ? `<dt>代码来源</dt><dd><code>${escapeHTML(resolvedSrc.repo_label || resolvedSrc.repo_url || "官方仓")}</code>${resolvedSrc.ref ? ` @ <code>${escapeHTML(resolvedSrc.ref)}</code>` : ""}${resolvedSrc.short_commit ? ` · <code>${escapeHTML(resolvedSrc.short_commit)}</code>` : ""}${resolvedSrc.deps_warning ? `<br><small class="formerror">${escapeHTML(resolvedSrc.deps_warning)}</small>` : ""}</dd>` : ""}
       ${agent ? `<dt>记忆引擎</dt><dd>${escapeHTML(settings.memory_engines[cfg.engine].label)}</dd>` : ""}
       <dt>缓存策略</dt><dd>${Object.entries(cacheLabels)
         .map(([key, label]) => label + (cfg.cache[key] ? "开启" : "关闭"))
         .join(" · ")} · ${escapeHTML(cacheScopeLabels[cfg.cache_scope || "isolated"] || cfg.cache_scope)}</dd>
       ${agent ? `<dt>存储后端</dt><dd>${escapeHTML(backendModeLabels[cfg.backend_mode || "external"] || cfg.backend_mode)}${
         (cfg.backend_mode || "external") === "external"
           ? ` · 127.0.0.1（Redis ${cfg.redis_port} / ES ${cfg.es_port} / Milvus ${cfg.milvus_port}）`
           : t.ephemeral_backend_destroyed
             ? " · 临时容器已回收（记忆快照与日志保留）"
             : ""
       }</dd>` : ""}
       ${t.has_report ? `<dt>报告文件</dt><dd><a href="/reports/${id}/daily_eval_report.html" target="_blank" rel="noopener">HTML 报告 ↗</a> · <a href="/reports/${id}/daily_eval_report.json" target="_blank" rel="noopener">JSON</a> · <a href="/reports/${id}/daily_eval_report.md" target="_blank" rel="noopener">Markdown</a></dd>` : ""}
       ${t.launch_environment ? `<dt>实际启动节点</dt><dd>${escapeHTML(t.launch_environment.launch_node)} · Python ${escapeHTML(t.launch_environment.python_version || "版本未记录")}</dd>` : ""}
       <dt>测试对象</dt><dd>${escapeHTML(subjectLabel(cfg))}${revision ? ` · <code>${escapeHTML(revision)}</code>` : ""}</dd>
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
  const stopBtn = main.querySelector("#stop-task");
  if (stopBtn) {
    stopBtn.onclick = async () => {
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
  const dailyStopBtn = main.querySelector("#daily-stop-btn");
  if (dailyStopBtn) {
    dailyStopBtn.onclick = async () => {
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
  if (t.status === "running" || t.status === "queued") timer = setTimeout(() => route(), 4000);
}
async function storagePage(gen, query) {
  const catalog = await api("/api/explorer");
  if (gen !== generation) return;
  const sources = catalog.tasks.map(t => [t.id, t.id + " · " + t.name]);
  if (catalog.mcp) sources.push(["mcp", "本机 MCP 运行时"]);
  const params = new URLSearchParams(query);
  const initial = params.get("task") || sources[0]?.[0];
  if (initial && !sources.some(([id]) => id === initial)) {
    main.innerHTML = header("存储浏览器", "指定任务没有可浏览的存储。", btn("#/tasks", "返回任务管理"));
    return;
  }
  main.innerHTML = header("存储浏览器", "查看任务的记忆快照、检索结果与底层存储。") +
    (sources.length ? `<div class="explorer-controls"><label>任务 ID / 数据来源<select id="explorer-task">${sources.map(([id, label]) => opt(id, label, initial)).join("")}</select></label>
       <label>记忆范围<select id="explorer-store"></select></label></div><div id="explorer-view"></div>` :
      empty("尚无可浏览的任务", "启动 Agent Memory 任务后，这里会显示任务日志和已生成的存储。"));
  if (!sources.length) return;
  const task = main.querySelector("#explorer-task"), store = main.querySelector("#explorer-store");
  const view = main.querySelector("#explorer-view");
  function frame() {
    const args = new URLSearchParams({task:task.value});
    if (task.value !== "mcp") args.set("store", store.value || "logs-only");
    history.replaceState(null, "", "#/storage?" + args);
    const iframe = document.createElement("iframe");
    iframe.title = "记忆与存储浏览器";
    iframe.className = "explorer-frame";
    iframe.src = "/explorer?" + args;
    view.replaceChildren(iframe);
  }
  async function loadStores(wanted) {
    const source = task.value;
    store.replaceChildren();
    store.disabled = true;
    store.parentElement.hidden = source === "mcp";
    view.textContent = "正在读取存储范围…";
    try {
      const stores = source === "mcp" ? [] : await api(`/api/explorer/${source}/stores`);
      if (gen !== generation || task.value !== source) return;
      store.replaceChildren(...stores.map(s => new Option(s.name, s.id)));
      if (stores.some(s => s.id === wanted)) store.value = wanted;
      if (!stores.length) store.add(new Option("尚无记忆快照", ""));
      store.disabled = stores.length < 2;
      frame();
    } catch (err) {
      if (gen === generation && task.value === source) view.textContent = err.message;
    }
  }
  task.onchange = () => loadStores(null);
  store.onchange = frame;
  await loadStores(params.get("store"));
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
  const phaseLabels = {
    starting: "正在启动",
    preflight: "环境预检中",
    running: "评测运行中",
    reporting: "汇总报告生成中",
  };
  const phaseTxt = phaseLabels[status.phase] || "例行运行中";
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
        <div class="daily-progress-track"><div class="daily-progress-fill" style="width:${pct}%"></div></div>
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
  return `<section class="daily-live-card" aria-label="例行评测实时进度">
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
    ${targetsHtml ? `<div class="daily-live-targets">${targetsHtml}</div>` : '<p class="muted daily-live-empty">正在初始化例行任务目录与环境预检…</p>'}
    ${logHtml}
  </section>`;
}

async function dailyPage(gen, query) {
  const [catalog, liveStatus, schedStatus] = await Promise.all([
    api("/api/daily-reports"),
    api("/api/daily/runs/active").catch(() => null),
    api("/api/daily/schedule").catch(() => null),
  ]);
  if (gen !== generation) return;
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
  const fmtMs = (v) => (v == null ? "—" : `${Number(v).toFixed(1)} ms`);
  const fmtSec = (v) => (v == null ? "—" : `${Number(v).toFixed(2)} s`);
  const fmtNum = (v) => (v == null ? "—" : Number(v).toLocaleString("zh-CN"));
  const fmtBatchTime = (v) =>
    String(v || "").replace(
      /^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})$/,
      "$1 $2:$3:$4",
    );
  const latestLabel = fmtBatchTime(latestDate);
  const latestHtmlRuns = (latestDay?.runs || []).filter((r) => r.has_html);
  const latestChips = latestHtmlRuns
    .map((r) => {
      const rUrl = `/daily-reports/${encodeURIComponent(r.date)}/${encodeURIComponent(r.run_name)}/daily_eval_report.html`;
      const cfgTag = r.config_group ? ` (${r.config_group})` : "";
      const scoreTxt = r.score != null ? ` · ${percent(r.score)}` : "";
      return `<a class="daily-report-chip" href="${rUrl}" target="_blank" rel="noopener noreferrer"><span>${escapeHTML(r.subject_name + cfgTag)}</span><strong>${escapeHTML(scoreTxt)}</strong><em>↗</em></a>`;
    })
    .join("");
  const latestSummaryChip = latestDay?.has_summary
    ? `<a class="daily-report-chip daily-report-chip-summary" href="/daily-reports/${encodeURIComponent(latestDate)}/daily-summary.html" target="_blank" rel="noopener noreferrer"><span>当日汇总对比</span><em>↗</em></a>`
    : "";
  const latestBarHtml =
    latestChips || latestSummaryChip
      ? `<section class="daily-latest-bar" aria-label="最新批次报告直达">
           <div class="daily-latest-meta"><strong>最新报告直达</strong><code>${escapeHTML(latestLabel)}</code></div>
           <div class="daily-latest-links">${latestSummaryChip}${latestChips}</div>
         </section>`
      : "";

  const availTargets = liveStatus?.available_targets || [];
  const samplingPresets = liveStatus?.sampling_presets || [
    { id: "daily_422", label: "422 题正式日评" },
    { id: "smoke_8", label: "8 题快速冒烟" },
  ];
  const recentSources = liveStatus?.recent_sources || [];
  const defaultRepo = liveStatus?.default_repo_url || "https://gitcode.com/openJiuwen/agent-memory.git";
  const defaultRef = liveStatus?.default_ref || "mem2.0";
  const defaultLocalRev = liveStatus?.default_sut_revision || settings?.revision?.slice(0, 12) || "";
  const defaultDeadline = liveStatus?.default_deadline_at || "08:00";

  const triggerPanelHtml = `<section class="daily-trigger-panel" id="daily-trigger-panel" hidden>
    <div class="rowhead">
      <h2>触发例行评测</h2>
      <button type="button" id="daily-trigger-close">收起</button>
    </div>
    <form id="daily-trigger-form">
      <div class="daily-trigger-grid">
        <div>
          <div class="rowhead daily-subhead">
            <strong>选择测试目标</strong>
            <div class="quick-chips">
              <button type="button" class="quick-chip" data-target-preset="enabled">全部启用</button>
              <button type="button" class="quick-chip" data-target-preset="agent">仅 Agent Memory</button>
              <button type="button" class="quick-chip" data-target-preset="baseline">仅 baseline_top50</button>
            </div>
          </div>
          <div class="daily-target-list">
            ${availTargets
              .map(
                (t) => `<label class="daily-target-item">
                  <input type="checkbox" name="daily_target" value="${escapeHTML(t.id)}"${t.enabled ? " checked" : ""}>
                  <div><span>${escapeHTML(t.subject_name)} · <code>${escapeHTML(t.config_group)}</code></span><small>${escapeHTML(t.description || t.id)}</small></div>
                </label>`,
              )
              .join("")}
          </div>
        </div>
        <div>
          <div class="sut-source-head">
            <strong>Agent Memory 代码来源</strong>
            <div class="sut-mode-tabs" role="group" aria-label="例行代码来源模式">
              <button type="button" data-daily-sut-mode="branch" aria-pressed="true">官方 / Fork 分支</button>
              <button type="button" data-daily-sut-mode="mr" aria-pressed="false">MR 号 / 链接</button>
            </div>
          </div>
          <div id="daily-remote-fields">
            <div class="quick-chips" id="daily-recent-chips">
              <button type="button" class="quick-chip" data-recent-repo="${escapeHTML(defaultRepo)}" data-recent-ref="${escapeHTML(defaultRef)}">官方 mem2.0</button>
              ${recentSources
                .map(
                  (s) => `<button type="button" class="quick-chip" data-recent-repo="${escapeHTML(s.repo_url)}" data-recent-ref="${escapeHTML(s.ref)}">${escapeHTML(s.repo_label)}${s.ref ? ` @ ${escapeHTML(s.ref)}` : ""}</button>`,
                )
                .join("")}
            </div>
            <div class="daily-remote-stack">
              <label id="daily-repo-wrap">代码仓库 URL（官方或 Fork 仓，支持粘贴 /tree 或 /pull 链接）
                <input type="text" name="sut_repo" value="${escapeHTML(defaultRepo)}" placeholder="${escapeHTML(defaultRepo)}">
              </label>
              <div class="daily-ref-row">
                <label><span id="daily-ref-label">分支 / Commit</span>
                  <input type="text" name="sut_ref" value="${escapeHTML(defaultRef)}" placeholder="如 mem2.0、feat/my-branch 或 commit SHA">
                </label>
                <button type="button" id="daily-resolve-btn">校验分支</button>
              </div>
              <p class="sut-resolve-result" id="daily-resolve-result" aria-live="polite"></p>
            </div>
          </div>
          <div class="daily-trigger-options">
            <label>采样档位
              <select name="sampling_preset">
                ${samplingPresets.map((p) => opt(p.id, p.label, "daily_422")).join("")}
              </select>
            </label>
            <label>截止时间（上海，留空不限时）
              <input type="text" name="deadline_at" value="${escapeHTML(defaultDeadline)}" placeholder="08:00">
            </label>
          </div>
        </div>
      </div>
      <div class="daily-trigger-foot">
        <span class="help">自定义 Fork / 个人分支 / MR 运行结果自动与官方 mem2.0 主趋势隔离，可在「历史批次与 Diff」随时配对对比。</span>
        <div class="actions">
          <span class="formerror" id="daily-trigger-err"></span>
          <button type="submit" class="primary" id="daily-launch-btn"${liveStatus?.active ? " disabled" : ""}>启动例行评测</button>
        </div>
      </div>
    </form>
  </section>`;

  const subTitle = days.length
    ? `${days.length} 个归档批次 · ${totalRuns} 份报告 · 最新批次 ${latestLabel}`
    : "暂无定时日评归档，可直接触发例行评测";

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
    update_sut: false,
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
  const schedulePanelHtml = `<section class="daily-trigger-panel" id="daily-schedule-panel" hidden>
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
            <strong>每日评测目标</strong>
            <div class="quick-chips">
              <button type="button" class="quick-chip" data-sched-preset="enabled">全部启用</button>
              <button type="button" class="quick-chip" data-sched-preset="agent">仅 Agent Memory</button>
              <button type="button" class="quick-chip" data-sched-preset="baseline">仅 baseline_top50</button>
            </div>
          </div>
          <div class="daily-target-list">
            ${availTargets
              .map(
                (t) => `<label class="daily-target-item">
                  <input type="checkbox" name="sched_target" value="${escapeHTML(t.id)}"${schedSelectedSet.has(t.id) ? " checked" : ""}>
                  <div><span>${escapeHTML(t.subject_name)} · <code>${escapeHTML(t.config_group)}</code></span><small>${escapeHTML(t.description || t.id)}</small></div>
                </label>`,
              )
              .join("")}
          </div>
        </div>
        <div>
          <div class="sut-source-head">
            <strong>Agent Memory 代码来源（每次自动拉取最新）</strong>
            <div class="sut-mode-tabs" role="group" aria-label="定时代码来源模式">
              <button type="button" data-sched-sut-mode="branch" aria-pressed="${sched.sut_mode !== "mr"}">官方 / Fork 分支</button>
              <button type="button" data-sched-sut-mode="mr" aria-pressed="${sched.sut_mode === "mr"}">MR 号 / 链接</button>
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
              <label><span id="sched-ref-label">分支 / Commit</span>
                <input type="text" name="sched_sut_ref" value="${escapeHTML(sched.sut_ref || defaultRef)}" placeholder="如 mem2.0、feat/my-branch 或 !559">
              </label>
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
        <span class="help">定时触发的任务会自动登记到「任务管理」与「配置管理」并标注「每日定时」标签。</span>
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

  main.innerHTML =
    `<div class="head daily-head">
       <div>
         <h1>日评趋势</h1>
         <small title="日评归档目录：${escapeHTML(catalog.reports_dir)}">${escapeHTML(subTitle)}</small>
       </div>
       <div class="actions">
         <button type="button" id="daily-schedule-toggle">${schedBtnLabel}</button>
         <button type="button" id="daily-trigger-toggle" class="${liveStatus?.active ? "" : "primary"}">${liveStatus?.active ? "例行运行中" : "触发例行评测"}</button>
         <div class="daily-tabs" role="tablist" aria-label="日评视图">
           <button type="button" role="tab" data-daily-tab="trend" aria-selected="${initialTab === "trend"}">跨天趋势</button>
           <button type="button" role="tab" data-daily-tab="archive" aria-selected="${initialTab === "archive"}">历史批次与 Diff <span class="tab-count">${totalRuns}</span></button>
         </div>
       </div>
     </div>
     <div id="daily-live-slot">${renderDailyLiveBar(liveStatus)}</div>
     ${schedulePanelHtml}
     ${triggerPanelHtml}
     ${latestBarHtml}
     <div id="daily-pane-trend"${initialTab === "trend" ? "" : " hidden"}>
       ${
         catalog.has_trend && days.length
           ? `<iframe id="daily-trend-frame" class="daily-trend-frame" title="跨天趋势看板" src="/daily-reports/daily-trend.html?embed=1"></iframe>`
           : empty("尚未生成跨天趋势看板", "当前日评目录下还没有历史报告，可点击右上角「触发例行评测」立即运行。")
       }
     </div>
     <div id="daily-pane-archive"${initialTab === "archive" ? "" : " hidden"}>
       <section class="panel">
         <div class="rowhead">
           <h2>按批次归档（勾选任意两份报告发起同题配对 Diff）</h2>
           <div class="toolbar">
             <input type="search" id="daily-search" aria-label="筛选历史报告" placeholder="筛选批次、对象、分支或 commit">
             <span id="daily-diff-count" class="compare-count" aria-live="polite"></span>
             <button type="button" id="daily-diff-clear" hidden>清空</button>
             <button type="button" id="daily-diff-btn" class="primary" disabled>配对 Diff ↗</button>
           </div>
         </div>
         <div id="daily-batches"></div>
         <p class="daily-foot">定时日评归档目录：<code>${escapeHTML(catalog.reports_dir)}</code></p>
       </section>
     </div>`;

  // Wire trigger panel & live status controls.
  const triggerToggle = main.querySelector("#daily-trigger-toggle");
  const triggerPanel = main.querySelector("#daily-trigger-panel");
  const triggerClose = main.querySelector("#daily-trigger-close");
  const triggerForm = main.querySelector("#daily-trigger-form");
  const triggerErr = main.querySelector("#daily-trigger-err");
  const launchBtn = main.querySelector("#daily-launch-btn");
  const resolveBtn = main.querySelector("#daily-resolve-btn");
  const resolveMsg = main.querySelector("#daily-resolve-result");
  const liveSlot = main.querySelector("#daily-live-slot");
  const dailyRepoWrap = main.querySelector("#daily-repo-wrap");
  const dailyRecentChips = main.querySelector("#daily-recent-chips");
  const dailyRefLabel = main.querySelector("#daily-ref-label");
  let dailySutMode = "branch";

  function syncDailySutMode(next) {
    dailySutMode = next === "mr" ? "mr" : "branch";
    triggerForm.querySelectorAll("[data-daily-sut-mode]").forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.dailySutMode === dailySutMode)),
    );
    const mrHasCustomRepo =
      dailySutMode === "mr" &&
      Boolean(triggerForm.elements.sut_repo.value.trim()) &&
      triggerForm.elements.sut_repo.value.trim().toLowerCase() !== defaultRepo.toLowerCase();
    dailyRepoWrap.hidden = dailySutMode === "mr" && !mrHasCustomRepo;
    dailyRecentChips.hidden = dailySutMode === "mr";
    if (dailySutMode === "mr") {
      dailyRefLabel.textContent = "MR 号或链接";
      triggerForm.elements.sut_ref.placeholder = "如 !559、MR#559 或直接粘贴 MR 网页链接";
      if (triggerForm.elements.sut_ref.value === defaultRef) triggerForm.elements.sut_ref.value = "";
      resolveBtn.textContent = "校验 MR";
    } else {
      dailyRefLabel.textContent = "分支 / Commit";
      triggerForm.elements.sut_ref.placeholder = "如 mem2.0、feat/my-branch 或 commit SHA";
      if (!triggerForm.elements.sut_repo.value) triggerForm.elements.sut_repo.value = defaultRepo;
      if (!triggerForm.elements.sut_ref.value) triggerForm.elements.sut_ref.value = defaultRef;
      resolveBtn.textContent = "校验分支";
    }
    resolveMsg.className = "sut-resolve-result";
    resolveMsg.textContent = "";
  }
  triggerForm.querySelectorAll("[data-daily-sut-mode]").forEach((b) => {
    b.onclick = () => syncDailySutMode(b.dataset.dailySutMode);
  });
  syncDailySutMode("branch");

  // Wire daily schedule panel.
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
      schedRefLabel.textContent = "MR 号或链接";
      schedForm.elements.sched_sut_ref.placeholder = "如 !559、MR#559 或直接粘贴 MR 网页链接";
      if (schedForm.elements.sched_sut_ref.value === defaultRef) schedForm.elements.sched_sut_ref.value = "";
    } else {
      schedRefLabel.textContent = "分支 / Commit";
      schedForm.elements.sched_sut_ref.placeholder = "如 mem2.0、feat/my-branch 或 commit SHA";
      if (!schedForm.elements.sched_sut_repo.value) schedForm.elements.sched_sut_repo.value = defaultRepo;
      if (!schedForm.elements.sched_sut_ref.value) schedForm.elements.sched_sut_ref.value = defaultRef;
    }
  }
  schedForm.querySelectorAll("[data-sched-sut-mode]").forEach((b) => {
    b.onclick = () => syncSchedSutMode(b.dataset.schedSutMode);
  });
  syncSchedSutMode(schedSutMode);

  schedToggle.onclick = () => {
    const opening = schedPanel.hidden;
    schedPanel.hidden = !opening;
    if (opening) triggerPanel.hidden = true;
  };
  schedClose.onclick = () => {
    schedPanel.hidden = true;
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
      if (!sutRef) throw Error("MR 模式请填写 MR 号或链接");
      sutRepo = /^https?:\/\//i.test(sutRef) ? "" : schedForm.elements.sched_sut_repo.value.trim();
    } else if (schedSutMode === "branch") {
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
    try {
      payload = collectSchedPayload();
    } catch (err) {
      schedErr.textContent = err.message;
      return;
    }
    schedSaveBtn.disabled = true;
    try {
      const saved = await api("/api/daily/schedule", payload);
      main.querySelector("#sched-next-text").textContent = saved.next_trigger_at
        ? time(saved.next_trigger_at)
        : "未开启";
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
    try {
      payload = collectSchedPayload();
    } catch (err) {
      schedErr.textContent = err.message;
      return;
    }
    schedRunNowBtn.disabled = true;
    try {
      await api("/api/daily/runs", {
        targets: payload.targets,
        sut_repo: payload.sut_repo,
        sut_ref: payload.sut_ref,
        sampling_preset: payload.sampling_preset,
        deadline_at: payload.deadline_at,
        update_kit: payload.update_kit,
        update_sut: payload.update_sut,
        update_competitors: payload.update_competitors,
      });
      schedPanel.hidden = true;
      notify("已按定时配置立即启动例行评测");
      await refreshLive(true);
    } catch (err) {
      schedErr.textContent = err.message;
      schedRunNowBtn.disabled = false;
    }
  };

  triggerToggle.onclick = () => {
    const opening = triggerPanel.hidden;
    triggerPanel.hidden = !opening;
    if (opening) schedPanel.hidden = true;
  };
  triggerClose.onclick = () => {
    triggerPanel.hidden = true;
  };
  triggerForm.querySelectorAll("[data-target-preset]").forEach((b) => {
    b.onclick = () => {
      const mode = b.dataset.targetPreset;
      triggerForm.querySelectorAll('input[name="daily_target"]').forEach((box) => {
        const meta = availTargets.find((t) => t.id === box.value);
        if (mode === "enabled") box.checked = Boolean(meta?.enabled);
        else if (mode === "agent") box.checked = meta?.subject_type === "agent_memory" && Boolean(meta?.enabled);
        else if (mode === "baseline") box.checked = box.value === "agent_memory__baseline_top50";
      });
    };
  });
  triggerForm.querySelectorAll("[data-recent-repo]").forEach((b) => {
    b.onclick = () => {
      triggerForm.elements.sut_repo.value = b.dataset.recentRepo || "";
      triggerForm.elements.sut_ref.value = b.dataset.recentRef || "";
      resolveMsg.className = "sut-resolve-result";
      resolveMsg.textContent = "";
    };
  });
  resolveBtn.onclick = async () => {
    resolveBtn.disabled = true;
    resolveMsg.className = "sut-resolve-result";
    resolveMsg.textContent = "正在通过 git ls-remote 校验分支…";
    try {
      const refText = triggerForm.elements.sut_ref.value.trim();
      const repoText =
        dailySutMode === "mr" && /^https?:\/\//i.test(refText)
          ? ""
          : triggerForm.elements.sut_repo.value.trim();
      const res = await api("/api/daily/resolve-ref", {
        repo_url: repoText,
        ref: refText,
      });
      if (res.repo_url) triggerForm.elements.sut_repo.value = res.repo_url;
      if (res.ref) triggerForm.elements.sut_ref.value = res.ref;
      if (dailySutMode === "mr" && res.repo_url && res.repo_url.toLowerCase() !== defaultRepo.toLowerCase()) {
        syncDailySutMode("mr");
      }
      resolveMsg.className = "sut-resolve-result ok";
      const trackBadge = res.is_official_main
        ? '<span class="branch-pill official">正式 mem2.0 主趋势</span>'
        : '<span class="branch-pill">自定义分支 · 与主趋势隔离</span>';
      resolveMsg.innerHTML = `校验通过：<code>${escapeHTML(res.short_commit)}</code> · ${escapeHTML(res.repo_label)} @ <code>${escapeHTML(res.ref)}</code> ${trackBadge}`;
    } catch (err) {
      resolveMsg.className = "sut-resolve-result err";
      resolveMsg.textContent = `校验失败：${err.message}`;
    } finally {
      resolveBtn.disabled = false;
    }
  };
  triggerForm.onsubmit = async (ev) => {
    ev.preventDefault();
    triggerErr.textContent = "";
    const targets = [...triggerForm.querySelectorAll('input[name="daily_target"]:checked')].map((x) => x.value);
    if (!targets.length) {
      triggerErr.textContent = "请至少选择一个测试目标";
      return;
    }
    let sutRepo = "";
    let sutRef = "";
    if (dailySutMode === "mr") {
      sutRef = triggerForm.elements.sut_ref.value.trim();
      if (!sutRef) {
        triggerErr.textContent = "请填写 MR 号（如 !559）或粘贴 MR 网页链接";
        return;
      }
      sutRepo = /^https?:\/\//i.test(sutRef)
        ? ""
        : triggerForm.elements.sut_repo.value.trim();
    } else if (dailySutMode === "branch") {
      sutRepo = triggerForm.elements.sut_repo.value.trim();
      sutRef = triggerForm.elements.sut_ref.value.trim();
    }
    launchBtn.disabled = true;
    try {
      await api("/api/daily/runs", {
        targets,
        sut_repo: sutRepo,
        sut_ref: sutRef,
        sampling_preset: triggerForm.elements.sampling_preset.value,
        deadline_at: triggerForm.elements.deadline_at.value.trim(),
      });
      triggerPanel.hidden = true;
      notify("已启动每日例行评测");
      await refreshLive(true);
    } catch (err) {
      triggerErr.textContent = err.message;
      launchBtn.disabled = false;
    }
  };

  let wasActive = Boolean(liveStatus?.active);
  function wireStopBtn() {
    const stopBtn = liveSlot.querySelector("#daily-stop-btn");
    if (!stopBtn) return;
    stopBtn.onclick = async () => {
      stopBtn.disabled = true;
      try {
        await api("/api/daily/runs/stop", {});
        notify("已发送优雅停止信号，正在生成阶段报告并清理临时容器");
        await refreshLive(false);
      } catch (err) {
        notify(`停止失败：${err.message}`);
        stopBtn.disabled = false;
      }
    };
  }
  async function refreshLive(scheduleNext) {
    if (gen !== generation) return;
    try {
      const next = await api("/api/daily/runs/active");
      if (gen !== generation) return;
      liveSlot.innerHTML = renderDailyLiveBar(next);
      wireStopBtn();
      startLiveClockTicker();
      launchBtn.disabled = Boolean(next.active);
      if (schedRunNowBtn) schedRunNowBtn.disabled = Boolean(next.active);
      triggerToggle.textContent = next.active ? "例行运行中" : "触发例行评测";
      triggerToggle.className = next.active ? "" : "primary";
      if (wasActive && !next.active) {
        wasActive = false;
        notify("例行评测已结束，正在刷新报告与趋势");
        route();
        return;
      }
      wasActive = Boolean(next.active);
      if (next.active && scheduleNext) {
        timer = setTimeout(() => refreshLive(true), 4000);
      }
    } catch {
      if (wasActive && scheduleNext && gen === generation) {
        timer = setTimeout(() => refreshLive(true), 6000);
      }
    }
  }
  wireStopBtn();
  startLiveClockTicker();
  if (wasActive) {
    timer = setTimeout(() => refreshLive(true), 4000);
  }

  const paneTrend = main.querySelector("#daily-pane-trend");
  const paneArchive = main.querySelector("#daily-pane-archive");
  const trendFrame = main.querySelector("#daily-trend-frame");
  if (trendFrame) {
    dailyResizeListener = (ev) => {
      if (ev.origin !== location.origin || ev.source !== trendFrame.contentWindow) return;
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
      : "勾选任意 2 份可配对 Diff";
  }
  function renderBatches() {
    if (!days.length) {
      batchesEl.innerHTML = empty("尚无日评历史批次", "点击右上角「触发例行评测」后即可在此查看并对比。");
      syncDailyDiff();
      return;
    }
    const q = (searchEl.value || "").trim().toLowerCase();
    const filtered = days
      .map((day) => {
        const dayMatch = q && String(day.date || "").toLowerCase().includes(q);
        const runs = (day.runs || []).filter((r) => {
          if (!q || dayMatch) return true;
          const hay = [r.date, r.run_name, r.subject_name, r.config_group, r.commit, r.selection_key, r.sut_ref, r.repo_label]
            .filter(Boolean)
            .join(" ")
            .toLowerCase();
          return hay.includes(q);
        });
        return { day, runs };
      })
      .filter((entry) => entry.runs.length > 0);
    if (!filtered.length) {
      batchesEl.innerHTML = empty("没有匹配的日评报告", "请调整筛选关键词后重试。");
      syncDailyDiff();
      return;
    }
    batchesEl.innerHTML = filtered
      .map(({ day, runs }, idx) => {
        const isOpen = q ? " open" : idx < 3 ? " open" : "";
        const summaryLink = day.has_summary
          ? `<a href="/daily-reports/${encodeURIComponent(day.date)}/daily-summary.html" target="_blank" rel="noopener noreferrer">当日汇总对比 ↗</a>`
          : '<span class="muted">无当日汇总</span>';
        const rowsHtml = runs
          .map((r) => {
            const rUrl = `/daily-reports/${encodeURIComponent(r.date)}/${encodeURIComponent(r.run_name)}/daily_eval_report.html`;
            const tokTxt =
              r.llm_logical_tokens != null && r.llm_logical_tokens !== r.llm_total_tokens
                ? `${fmtNum(r.llm_total_tokens)} / ${fmtNum(r.llm_logical_tokens)}`
                : fmtNum(r.llm_total_tokens);
            const branchTag =
              r.is_official_main === false
                ? ` <span class="branch-pill" title="${escapeHTML(r.repository || "")}">${escapeHTML(r.repo_label ? `${r.repo_label}${r.sut_ref ? `@${r.sut_ref}` : ""}` : r.sut_ref || "自定义分支")}</span>`
                : "";
            return `<tr>
              <td><div class="task-entry"><label class="compare-choice"><input type="checkbox" data-daily-diff="${escapeHTML(r.run_dir)}" aria-label="选择日评报告 ${escapeHTML(r.run_dir)}"></label>
                <div><strong>${escapeHTML(r.subject_name)}</strong>${r.config_group ? ` <small>（${escapeHTML(r.config_group)}）</small>` : ""}${branchTag}<code class="task-id">${escapeHTML(r.run_name)}</code>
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
        return `<details class="daily-batch"${isOpen}><summary class="daily-batch-head"><span class="daily-batch-title"><strong>${escapeHTML(fmtBatchTime(day.date))}</strong><span class="badge">${runs.length} 份报告</span></span>${summaryLink}</summary>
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

async function route() {
  clearTimeout(timer);
  clearInterval(clockTimer);
  if (dailyResizeListener) {
    window.removeEventListener("message", dailyResizeListener);
    dailyResizeListener = null;
  }
  const gen = ++generation;
  const [path, query] = location.hash.replace(/^#\/?/, "").split("?");
  const [page = "tasks", id] = path.split("/");
  if (page === "reports") history.replaceState(null, "", "#/tasks");
  const active = ["configs", "config", "copy"].includes(page)
        ? "config"
        : ["environments", "storage", "daily"].includes(page)
          ? page
          : "tasks";
  document.querySelectorAll("[data-nav]").forEach((a) => {
    if (a.dataset.nav === active) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  document.title = `${{ tasks: "任务管理", config: "配置管理", environments: "环境管理", storage: "存储浏览器", daily: "日评趋势" }[active]} · Agent Memory`;
  main.setAttribute("aria-busy", "true");
  try {
    if (!settings) {
      settings = await api("/api/defaults");
      const inst = document.querySelector(".instance");
      if (inst && settings.current_user) {
        inst.innerHTML = `<i></i> ${escapeHTML(settings.current_user)}`;
      }
    }
    if (gen !== generation) return;
    if (page === "daily") await dailyPage(gen, query);
    else if (page === "storage") await storagePage(gen, query);
    else if (page === "environments") await environmentPage();
    else if (page === "configs") await configLibrary(gen);
    else if (page === "config" || page === "copy")
      await configPage(
        id,
        page === "copy",
        gen,
        new URLSearchParams(query).get("subject"),
      );
    else if (page === "task" && id) await detail(id, gen);
    else await listPage(gen);
  } catch (err) {
    if (gen === generation)
      main.innerHTML = empty(err.message, btn("#/tasks", "返回任务列表"));
  } finally {
    if (gen === generation) main.setAttribute("aria-busy", "false");
  }
}
window.addEventListener("hashchange", () => {
  window.scrollTo(0, 0);
  route();
});
route();
