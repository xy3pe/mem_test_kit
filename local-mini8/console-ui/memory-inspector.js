/* Native 3-column full-height Memory Inspector (Master Sample Rail -> List -> Content-First Inspector). */
(function () {
  const SAMPLE_PAGE_SIZE = 25;
  const QUESTION_PAGE_SIZE = 25;
  const RECORD_PAGE_SIZE = 20;
  const BACKEND_NAMES = { redis: "Redis", elasticsearch: "Elasticsearch", milvus: "Milvus" };
  const BACKEND_LABELS = {
    redis: ["Redis 记忆键", "记录 ID 或文本", "搜索 Redis 记录", "查询记录"],
    elasticsearch: ["Elasticsearch 文档", "关键词", "输入要查询的索引文本", "查询文档"],
    milvus: ["Milvus 向量", "逻辑记录 ID", "输入完整 ID", "筛选向量"],
  };
  const TIER_LABELS = [
    ["", "全部层级"],
    ["working", "工作记忆"],
    ["core", "核心记忆"],
    ["episodic", "情景记忆"],
    ["semantic", "语义记忆"],
    ["procedural", "程序记忆"],
    ["archival", "归档记忆"],
  ];
  const TIER_SHORT = {
    working: "工作",
    core: "核心",
    episodic: "情景",
    semantic: "语义",
    procedural: "程序",
    archival: "归档",
  };
  const LIFECYCLE_SHORT = {
    active: "活跃",
    archived: "归档",
    superseded: "已替代",
    deleted: "已删除",
    expired: "已过期",
  };
  const TIME_FIELD_LABELS = {
    t_event: "事件时间",
    t_ingest: "入库时间",
    t_valid_from: "生效时间",
    t_valid_to: "失效时间",
    t_created: "创建时间",
    t_updated: "更新时间",
    event_time: "事件时间",
    occurred_at: "发生时间",
    created_at: "写入时间",
    updated_at: "更新时间",
    valid_from: "生效时间",
    valid_until: "失效时间",
  };
  const STOPWORDS = new Set([
    "the", "and", "for", "with", "that", "this", "these", "those", "from", "into", "about",
    "have", "has", "had", "was", "were", "are", "been", "being", "will", "would", "could",
    "should", "can", "may", "might", "did", "does", "not", "yes", "no", "you", "your", "yours",
    "our", "their", "his", "her", "its", "who", "what", "when", "where", "which", "why", "how",
    "user", "assistant", "based", "conversation", "mentioned", "worked", "using", "used",
    "during", "after", "before", "between", "under", "over", "also", "just", "very", "more",
    "most", "some", "any", "all", "both", "each", "other", "than", "then", "there", "here",
  ]);

  function el(tag, text = "", className = "") {
    const n = document.createElement(tag);
    if (text !== "") n.textContent = text;
    if (className) n.className = className;
    return n;
  }

  function shortTime(raw) {
    const s = String(raw || "").trim();
    if (!s) return "";
    const m = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/.exec(s);
    return m ? `${m[1]} ${m[2]}` : s;
  }

  function shortId(id) {
    const s = String(id || "");
    return s.length > 12 ? `${s.slice(0, 8)}…` : s;
  }

  function tierFull(tier) {
    const hit = TIER_LABELS.find(([k]) => k === tier);
    return hit ? hit[1] : tier || "未分级";
  }

  function diagTone(code, failed) {
    if (!failed || code === "passed") return "pass";
    if (code && (code.includes("write") || code.includes("extract") || code.includes("error"))) return "fail";
    return "warn";
  }

  function extractKeywords(textList) {
    const out = [];
    const seen = new Set();
    const add = (raw) => {
      const clean = String(raw || "").trim();
      if (clean.length < 2) return;
      const key = clean.toLowerCase();
      if (seen.has(key) || STOPWORDS.has(key)) return;
      seen.add(key);
      out.push(clean);
    };
    const scan = (str) => {
      const matches = String(str || "").match(/[\u4e00-\u9fff]{2,8}|[A-Za-z0-9][A-Za-z0-9_.:-]{1,28}/g) || [];
      for (const rawTok of matches) {
        const tok = rawTok.replace(/^[:._-]+|[:._-]+$/g, "");
        if (tok.length < 2) continue;
        const low = tok.toLowerCase();
        if (/^[a-z]+$/.test(low) && (low.length < 3 || STOPWORDS.has(low))) continue;
        add(tok);
        if (out.length >= 6) return;
      }
    };
    for (const item of textList) {
      if (!item) continue;
      const stripped = String(item).replace(/[.,!?;:"'()（）《》【】]/g, " ").replace(/\s+/g, " ").trim();
      if (stripped.length >= 2 && stripped.length <= 22 && stripped.split(" ").length <= 2) {
        add(stripped);
      }
      scan(stripped);
      if (out.length >= 6) break;
    }
    return out.slice(0, 6);
  }

  function appendHighlighted(container, text, queryStr) {
    const content = String(text || "");
    const tokens = String(queryStr || "").trim().split(/\s+/).filter((t) => t.length >= 1);
    if (!tokens.length || !content) {
      container.textContent = content || "（空内容）";
      return;
    }
    const re = new RegExp("(" + tokens.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|") + ")", "gi");
    const parts = content.split(re);
    for (let i = 0; i < parts.length; i++) {
      if (!parts[i]) continue;
      if (i % 2 === 1) container.append(el("mark", parts[i], "mi-hit-mark"));
      else container.append(document.createTextNode(parts[i]));
    }
  }

  function printable(val) {
    if (val === null || val === undefined || val === "") return "—";
    return typeof val === "object" ? JSON.stringify(val, null, 2) : String(val);
  }

  function formatScopePath(sc) {
    if (!sc || typeof sc !== "object") return "—";
    const parts = [sc.org, sc.space, sc.user, sc.agent, sc.session].filter(Boolean);
    return parts.length ? parts.join(" / ") : "—";
  }

  async function copyText(text, label, notify) {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        notify(`已复制${label}`);
        return;
      }
    } catch { /* fallback below */ }
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.append(ta);
    ta.select();
    try {
      document.execCommand("copy");
      notify(`已复制${label}`);
    } catch {
      notify(`复制${label}失败`);
    }
    ta.remove();
  }

  async function mountMemoryInspector(opts) {
    const {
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
      isCurrent,
    } = opts;

    let catalog = null;
    const cachedCat = typeof readViewCache === "function" ? readViewCache("explorer-catalog") : null;
    if (cachedCat) {
      catalog = cachedCat.value;
      api("/api/explorer")
        .then((fresh) => {
          if (typeof writeViewCache === "function") writeViewCache("explorer-catalog", fresh);
        })
        .catch(() => {});
    } else {
      catalog = await api("/api/explorer");
      if (!isCurrent()) return;
      if (typeof writeViewCache === "function") writeViewCache("explorer-catalog", catalog);
    }

    const fmtShortTime = (iso) => {
      if (!iso) return "";
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return "";
      const s = d.toLocaleString("zh-CN", {
        timeZone: "Asia/Shanghai",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      });
      return s.replace(/\//g, "-");
    };
    const fmtBatchHeader = (bid) =>
      String(bid || "").replace(/^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})$/, "$1 $2:$3:$4");
    const taskKindLabel = (t) => {
      if (t.id === "mcp") return "MCP 实时";
      if (!t.daily_batch_id) return "单任务";
      if (t.trigger_source === "profile_suite") return t.daily_is_sweep ? "参数扫描" : "对比实验";
      if (t.trigger_source === "daily_schedule") return "每日例行";
      return "手动例行";
    };
    const taskEntries = catalog.tasks.map((t) => {
      const kind = taskKindLabel(t);
      const timeTxt = t.daily_batch_id
        ? fmtBatchHeader(t.daily_batch_id).slice(5, 16)
        : fmtShortTime(t.started || t.created);
      const st = statusLabels[t.status] || t.status || "";
      const metricTxt =
        t.score != null
          ? percent(t.score)
          : t.planned
            ? `${t.completed ?? 0}/${t.planned} 题`
            : "";
      const metaParts = [
        timeTxt,
        t.cutoff ? `Top ${t.cutoff}` : "",
        t.sut_ref ? t.sut_ref : "",
        t.commit ? t.commit.slice(0, 8) : "",
        `#${String(t.id || "").slice(0, 8)}`,
      ].filter(Boolean);
      const searchText = [
        t.name,
        t.id,
        t.daily_batch_id,
        fmtBatchHeader(t.daily_batch_id),
        kind,
        st,
        t.sut_ref,
        t.commit,
        timeTxt,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return {
        ...t,
        kind,
        timeTxt,
        statusLabel: st,
        metricTxt,
        metaLine: metaParts.join(" · "),
        searchText,
      };
    });
    if (catalog.mcp) {
      taskEntries.push({
        id: "mcp",
        name: "本机 MCP 运行时",
        kind: "MCP 实时",
        timeTxt: "实时",
        status: "running",
        statusLabel: "实时",
        metricTxt: "",
        metaLine: "Streamable HTTP · 实时连接",
        daily_batch_id: "",
        has_report: false,
        searchText: "mcp 本机 实时 运行时",
      });
    }
    const entryById = new Map(taskEntries.map((x) => [x.id, x]));

    const cleanQuery = String(query || "").split("#")[0];
    const params = new URLSearchParams(cleanQuery);
    const initialTask = params.get("task") || taskEntries[0]?.id;
    if (initialTask && !entryById.has(initialTask)) {
      main.innerHTML = `<div class="head"><div><h1>记忆检视</h1><small>指定任务没有可检视的记忆快照。</small></div><div class="actions">${btn("#/tasks", "返回任务管理")}</div></div>`;
      return;
    }
    if (!taskEntries.length) {
      main.innerHTML = `<div class="head"><div><h1>记忆检视</h1><small>查看被测 Agent Memory 写入记忆库的快照、关联错题与底层索引。</small></div></div>` +
        empty("尚无可检视的任务", "启动 Agent Memory 评测任务后，这里会显示离线记忆快照、关联题目与执行日志。");
      return;
    }

    main.innerHTML = `
      <div class="mi-workbench" id="mi-workbench">
        <header class="mi-topbar">
          <div class="mi-topbar-left">
            <h1 class="mi-title">记忆检视</h1>
            <div class="mi-task-picker" id="mi-task-picker">
              <input type="hidden" id="mi-task" value="${escapeHTML(initialTask)}" />
              <button type="button" id="mi-task-trigger" class="mi-task-trigger" aria-haspopup="listbox" aria-expanded="false" aria-label="选择评测任务或数据来源"></button>
              <div id="mi-task-popover" class="mi-task-popover" hidden>
                <div class="mi-task-pop-head">
                  <input type="search" id="mi-task-search" placeholder="搜索方案名、批次时间、分支、commit 或 #ID…" aria-label="筛选任务" />
                  <div class="mi-seg-pills mi-task-filters" id="mi-task-filters" role="group" aria-label="快捷筛选">
                    <button type="button" data-tf="all" aria-pressed="true">全部 (${taskEntries.length})</button>
                    <button type="button" data-tf="running" aria-pressed="false">运行中</button>
                    <button type="button" data-tf="report" aria-pressed="false">有报告</button>
                    <button type="button" data-tf="single" aria-pressed="false">单任务</button>
                  </div>
                </div>
                <div id="mi-task-list" class="mi-task-list" role="listbox" aria-label="可选评测任务"></div>
              </div>
            </div>
          </div>
          <div class="mi-topbar-right">
            <span id="mi-mode-pill" class="mi-mode-pill is-snapshot" title="正在检测存储后端状态">○ 加载中…</span>
            <a id="mi-report-link" class="btn btn-sm" target="_blank" rel="noopener noreferrer" hidden>打开完整报告 ↗</a>
          </div>
        </header>

        <div id="mi-mcp-host" class="mi-mcp-host" hidden></div>

        <div id="mi-body" class="mi-body">
          <aside class="mi-rail" aria-label="全部题目与对话样本导航">
            <div class="mi-rail-head">
              <div class="mi-rail-title-row">
                <div class="mi-seg-pills mi-rail-mode" id="mi-rail-mode" role="tablist" aria-label="导航维度">
                  <button type="button" role="tab" data-rail-mode="questions" aria-selected="true">全部题目 <span id="mi-rail-q-total">0</span></button>
                  <button type="button" role="tab" data-rail-mode="stores" aria-selected="false">对话样本 <span id="mi-rail-total">0</span></button>
                </div>
              </div>
              <div class="mi-rail-filters">
                <input type="search" id="mi-rail-search" placeholder="搜 #题号 / query_id / 题干 / 样本…" aria-label="筛选题目或对话样本" />
                <div class="mi-rail-subrow">
                  <select id="mi-rail-dataset" aria-label="按数据集筛选"><option value="">全部数据集</option></select>
                  <label class="switch-inline mi-rail-switch" title="仅显示错题或含错题的样本">
                    <span class="memory-switch"><input type="checkbox" role="switch" id="mi-rail-failed-only" /><span aria-hidden="true"></span></span>
                    <span>仅错题</span>
                    <span id="mi-rail-failed-badge" class="explorer-failed-badge is-zero">0</span>
                  </label>
                </div>
              </div>
            </div>
            <div id="mi-rail-list" class="mi-rail-list"></div>
            <div id="mi-rail-pager" class="mi-pager" hidden></div>
          </aside>

          <section class="mi-workspace" aria-label="检视主工作区">
            <div id="mi-context-strip" class="mi-context-strip" hidden></div>
            <div class="mi-tabs-bar">
              <div class="mi-tabs-primary" role="tablist" aria-label="检视视图">
                <button type="button" role="tab" id="mi-tab-questions" data-mi-tab="questions" aria-selected="true">关联题目 <span id="mi-badge-questions" class="mi-tab-badge" hidden></span></button>
                <button type="button" role="tab" id="mi-tab-records" data-mi-tab="records" aria-selected="false">记忆快照 <span id="mi-badge-records" class="mi-tab-badge" hidden></span></button>
                <button type="button" role="tab" id="mi-tab-logs" data-mi-tab="logs" aria-selected="false">执行日志</button>
              </div>
              <div id="mi-diag-slot" class="mi-diag-slot"></div>
            </div>

            <div id="mi-split" class="mi-split">
              <div id="mi-list-col" class="mi-list-col"></div>
              <div id="mi-inspector-col" class="mi-inspector-col"></div>
            </div>

            <div id="mi-logs-pane" class="mi-full-pane" hidden>
              <div class="mi-pane-head">
                <div>
                  <h2>任务执行日志</h2>
                  <p id="mi-log-range" class="muted">正在读取日志…</p>
                </div>
                <div class="mi-pane-actions">
                  <button type="button" id="mi-log-earlier" class="btn-sm" disabled>加载更早日志</button>
                  <button type="button" id="mi-log-follow" class="btn-sm" aria-pressed="true">实时跟随</button>
                </div>
              </div>
              <pre id="mi-log-output" class="mi-log-pre" tabindex="0"></pre>
            </div>

            <div id="mi-diag-pane" class="mi-full-pane" hidden></div>
          </section>
        </div>
      </div>`;

    const taskSel = main.querySelector("#mi-task");
    const taskPicker = main.querySelector("#mi-task-picker");
    const taskTrigger = main.querySelector("#mi-task-trigger");
    const taskPopover = main.querySelector("#mi-task-popover");
    const taskSearch = main.querySelector("#mi-task-search");
    const taskFilters = main.querySelector("#mi-task-filters");
    const taskList = main.querySelector("#mi-task-list");
    let taskPopFilter = "all";

    function renderTaskTrigger() {
      const cur = entryById.get(taskSel.value) || taskEntries[0];
      if (!cur) return;
      const badgeCls =
        cur.status === "running"
          ? "is-live"
          : cur.status === "succeeded"
            ? "is-pass"
            : cur.status === "failed" || cur.status === "interrupted"
              ? "is-fail"
              : "";
      const summaryParts = [
        cur.timeTxt,
        cur.metricTxt,
        cur.id !== "mcp" ? `#${cur.id.slice(0, 8)}` : "",
      ].filter(Boolean);
      taskTrigger.title = `${cur.name} · ${cur.kind} · ${cur.metaLine}`;
      taskTrigger.innerHTML = `
        <span class="mi-tt-main">
          <strong class="mi-tt-name">${escapeHTML(cur.name)}</strong>
          <span class="mi-tt-kind">${escapeHTML(cur.kind)}</span>
          ${cur.statusLabel ? `<span class="mi-badge ${badgeCls}">${escapeHTML(cur.statusLabel)}</span>` : ""}
          ${summaryParts.length ? `<span class="mi-tt-meta">${escapeHTML(summaryParts.join(" · "))}</span>` : ""}
        </span>
        <span class="mi-tt-caret" aria-hidden="true">▾</span>`;
    }

    function renderTaskPopoverList() {
      const q = (taskSearch.value || "").trim().toLowerCase();
      const filtered = taskEntries.filter((t) => {
        if (taskPopFilter === "running" && t.status !== "running" && t.status !== "queued") return false;
        if (taskPopFilter === "report" && !t.has_report) return false;
        if (taskPopFilter === "single" && (t.daily_batch_id || t.id === "mcp")) return false;
        if (q && !t.searchText.includes(q)) return false;
        return true;
      });
      if (!filtered.length) {
        taskList.innerHTML = '<div class="mi-task-empty">没有匹配的评测任务</div>';
        return;
      }
      // Preserve chronological order while grouping consecutive/same-batch items cleanly.
      const groups = [];
      const groupMap = new Map();
      for (const t of filtered) {
        const gKey = t.id === "mcp" ? "__mcp__" : t.daily_batch_id ? `batch:${t.daily_batch_id}` : "__single__";
        if (!groupMap.has(gKey)) {
          const gLabel =
            gKey === "__mcp__"
              ? "实时运行时"
              : gKey === "__single__"
                ? "单任务评测"
                : `${t.kind} · ${fmtBatchHeader(t.daily_batch_id)}`;
          const grp = { key: gKey, label: gLabel, items: [] };
          groupMap.set(gKey, grp);
          groups.push(grp);
        }
        groupMap.get(gKey).items.push(t);
      }
      const curId = taskSel.value;
      taskList.innerHTML = groups
        .map(
          (g) => `
          <div class="mi-task-group">
            <div class="mi-task-group-head">${escapeHTML(g.label)}</div>
            ${g.items
              .map((t) => {
                const selected = t.id === curId;
                const badgeCls =
                  t.status === "running"
                    ? "is-live"
                    : t.status === "succeeded"
                      ? "is-pass"
                      : t.status === "failed" || t.status === "interrupted"
                        ? "is-fail"
                        : "";
                return `<button type="button" role="option" class="mi-task-opt${selected ? " is-selected" : ""}" data-task-opt="${escapeHTML(t.id)}" aria-selected="${selected}">
                  <div class="mi-task-opt-top">
                    <strong>${escapeHTML(t.name)}</strong>
                    <span class="mi-task-opt-right">
                      ${t.metricTxt ? `<span class="mi-task-opt-metric">${escapeHTML(t.metricTxt)}</span>` : ""}
                      ${t.statusLabel ? `<span class="mi-badge ${badgeCls}">${escapeHTML(t.statusLabel)}</span>` : ""}
                    </span>
                  </div>
                  <div class="mi-task-opt-meta">${escapeHTML(t.metaLine)}</div>
                </button>`;
              })
              .join("")}
          </div>`,
        )
        .join("");
    }

    function setTaskPopoverOpen(open) {
      taskPopover.hidden = !open;
      taskTrigger.setAttribute("aria-expanded", String(open));
      if (open) {
        renderTaskPopoverList();
        taskSearch.focus();
        taskSearch.select();
      }
    }

    renderTaskTrigger();
    taskTrigger.onclick = () => setTaskPopoverOpen(taskPopover.hidden);
    taskSearch.oninput = renderTaskPopoverList;
    taskSearch.onkeydown = (ev) => {
      if (ev.key === "Escape") {
        setTaskPopoverOpen(false);
        taskTrigger.focus();
      }
    };
    taskFilters.onclick = (ev) => {
      const b = ev.target.closest("button[data-tf]");
      if (!b) return;
      taskPopFilter = b.dataset.tf;
      taskFilters.querySelectorAll("button[data-tf]").forEach((x) =>
        x.setAttribute("aria-pressed", String(x === b)),
      );
      renderTaskPopoverList();
    };
    taskList.onclick = (ev) => {
      const optBtn = ev.target.closest("button[data-task-opt]");
      if (!optBtn) return;
      const nextId = optBtn.dataset.taskOpt;
      setTaskPopoverOpen(false);
      if (nextId && nextId !== taskSel.value) {
        taskSel.value = nextId;
        renderTaskTrigger();
        if (typeof taskSel.onchange === "function") taskSel.onchange();
      }
    };
    const modePill = main.querySelector("#mi-mode-pill");
    const reportLink = main.querySelector("#mi-report-link");
    const contextStrip = main.querySelector("#mi-context-strip");
    const mcpHost = main.querySelector("#mi-mcp-host");
    const bodyEl = main.querySelector("#mi-body");
    const railModeEl = main.querySelector("#mi-rail-mode");
    const railTotal = main.querySelector("#mi-rail-total");
    const railQTotal = main.querySelector("#mi-rail-q-total");
    const railFailedOnly = main.querySelector("#mi-rail-failed-only");
    const railFailedBadge = main.querySelector("#mi-rail-failed-badge");
    const railSearch = main.querySelector("#mi-rail-search");
    const railDataset = main.querySelector("#mi-rail-dataset");
    const railList = main.querySelector("#mi-rail-list");
    const railPager = main.querySelector("#mi-rail-pager");
    const badgeQ = main.querySelector("#mi-badge-questions");
    const badgeR = main.querySelector("#mi-badge-records");
    const diagSlot = main.querySelector("#mi-diag-slot");
    const splitEl = main.querySelector("#mi-split");
    const listCol = main.querySelector("#mi-list-col");
    const inspectorCol = main.querySelector("#mi-inspector-col");
    const logsPane = main.querySelector("#mi-logs-pane");
    const diagPane = main.querySelector("#mi-diag-pane");
    const logOutput = main.querySelector("#mi-log-output");
    const logRange = main.querySelector("#mi-log-range");
    const logEarlier = main.querySelector("#mi-log-earlier");
    const logFollowBtn = main.querySelector("#mi-log-follow");

    // State
    let allStores = [];
    let allQuestionsIndex = [];
    let storeQuestionsBlob = new Map();
    let allDatasets = [];
    let railMode = "questions"; // questions (default: exact report #1..#N order) | stores
    let railPage = 0;

    let activeStoreId = "";
    let activeScope = null;
    let backendConfig = null;
    let activeTab = "questions"; // questions | records | logs | search | redis | elasticsearch | milvus

    // Questions tab state
    let sampleQuestions = null;
    let qFilter = "all"; // all | failed
    let qSearch = "";
    let qPage = 0;
    let activeQueryId = "";
    let rightUnitContext = null; // { unitId, fromQuestionId, ctx, entries } when inspecting a recalled unit from a question

    // Records tab state
    let recordQuery = "";
    let recordTier = "";
    let recordOffset = 0;
    let recordScopeMode = "all"; // all | recalled
    let recordData = null;
    let selectedRecordId = "";
    let verifyCtx = null; // { queryId, refText, keywords }

    // Logs state
    let logTimer = null;
    let logCtrl = null;
    let logPageData = null;
    let followLogs = true;

    // Abort controllers
    let sampleCtrl = null;
    let listCtrl = null;
    let unitCtrl = null;
    let diagCtrl = null;
    let diagDetCtrl = null;

    function onDocumentClick(ev) {
      const menu = diagSlot.querySelector("#mi-diag-menu");
      if (menu && menu.open && !menu.contains(ev.target)) {
        menu.open = false;
      }
      if (!taskPopover.hidden && !taskPicker.contains(ev.target)) {
        setTaskPopoverOpen(false);
      }
    }
    document.addEventListener("click", onDocumentClick);

    function stopLogs() {
      logCtrl?.abort();
      clearTimeout(logTimer);
      logTimer = null;
    }

    function resetTaskState() {
      stopLogs();
      sampleCtrl?.abort();
      listCtrl?.abort();
      unitCtrl?.abort();
      diagCtrl?.abort();
      diagDetCtrl?.abort();
    }

    function cleanup() {
      resetTaskState();
      mcpHost.replaceChildren();
      document.removeEventListener("click", onDocumentClick);
    }

    function syncUrl() {
      if (!isCurrent()) return;
      const args = new URLSearchParams({ task: taskSel.value });
      if (taskSel.value !== "mcp") {
        if (activeStoreId) args.set("store", activeStoreId);
        const st = allStores.find((s) => s.id === activeStoreId);
        if (st?.name) args.set("history", st.name);
        if (activeQueryId) args.set("query", activeQueryId);
        if (activeTab === "records" && selectedRecordId) args.set("unit", selectedRecordId);
        if (activeTab === "logs") args.set("tab", "logs");
      }
      history.replaceState(null, "", "#/storage?" + args);
    }

    async function callExplorer(op, payload, signal) {
      const taskId = taskSel.value;
      const storeId = activeStoreId;
      const cacheable = taskId !== "mcp" && ["backends", "questions", "list", "get"].includes(op);
      const taskEntry = entryById.get(taskId);
      const isRunningTask = taskEntry?.status === "running" || taskEntry?.status === "queued";
      const cacheKey = cacheable ? `explorer-op:${taskId}:${storeId}:${op}:${JSON.stringify(payload || {})}` : "";
      if (cacheable && typeof readViewCache === "function") {
        const cached = readViewCache(cacheKey);
        if (cached && (!isRunningTask || Date.now() - cached.at < 8000)) {
          return cached.value;
        }
      }
      const url = `/api/explorer/${encodeURIComponent(taskId)}/${encodeURIComponent(storeId)}/${op}`;
      const res = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal,
        body: JSON.stringify(payload || {}),
      });
      const text = await res.text();
      let data = null;
      try { data = text ? JSON.parse(text) : null; } catch { data = null; }
      if (!res.ok) throw new Error(data?.error || data?.message || `请求失败 (${res.status})`);
      if (data === null) throw new Error("服务返回了非 JSON 内容");
      if (cacheable && typeof writeViewCache === "function") {
        writeViewCache(cacheKey, data);
      }
      return data;
    }

    function parseReportIndexQuery(raw) {
      const m = /^#?(\d{1,5})$/.exec(String(raw || "").trim());
      return m ? Number(m[1]) : null;
    }

    function filteredStores() {
      const rawKw = (railSearch.value || "").trim();
      const kw = rawKw.toLowerCase();
      const idxNum = parseReportIndexQuery(rawKw);
      const ds = railDataset.value || "";
      const onlyFailed = railFailedOnly.checked;
      return allStores.filter((s) => {
        if (onlyFailed && !(s.failed_count > 0)) return false;
        if (ds && s.dataset !== ds) return false;
        if (kw) {
          if (idxNum !== null) {
            const matchIdx = Array.isArray(s.report_indices) && s.report_indices.includes(idxNum);
            const matchSample = s.sample === idxNum;
            if (matchIdx || matchSample) return true;
            if (rawKw.startsWith("#")) return false;
          }
          const extra = storeQuestionsBlob.get(s.id) || "";
          const hay = `${s.name} ${s.dataset || ""} ${s.dataset_label || ""} #${s.sample ?? ""} ${s.report_index_range || ""} ${s.sample_question || ""} ${s.sample_query_id || ""} ${s.sample_diagnosis || ""} ${extra}`.toLowerCase();
          if (!hay.includes(kw)) return false;
        }
        return true;
      });
    }

    function filteredAllQuestions() {
      const rawKw = (railSearch.value || "").trim();
      const kw = rawKw.toLowerCase();
      const idxNum = parseReportIndexQuery(rawKw);
      const ds = railDataset.value || "";
      const onlyFailed = railFailedOnly.checked;
      return allQuestionsIndex.filter((q) => {
        if (onlyFailed && !q.failed) return false;
        if (ds && q.dataset !== ds) return false;
        if (kw) {
          if (idxNum !== null) {
            if (q.index === idxNum) return true;
            if (rawKw.startsWith("#")) return false;
          }
          const hay = `#${q.index} ${q.query_id} ${q.question} ${q.history_id} ${q.dataset} ${q.dataset_label} ${q.diagnosis_label} 样本#${q.sample ?? ""}`.toLowerCase();
          if (!hay.includes(kw)) return false;
        }
        return true;
      });
    }

    function renderContextStrip(missingQuestion = null) {
      if (!contextStrip) return;
      if (missingQuestion) {
        contextStrip.hidden = false;
        contextStrip.replaceChildren();
        contextStrip.append(
          el("span", `报告 #${missingQuestion.index}`, "mi-badge is-fail"),
          el("strong", `对话样本 ${missingQuestion.history_id || "未知"} 无落盘记忆快照`),
          el("span", "（该对话样本在建库阶段失败或未生成持久化快照，无法浏览记忆库）", "muted"),
        );
        return;
      }
      const st = allStores.find((s) => s.id === activeStoreId);
      if (!st) {
        contextStrip.hidden = true;
        return;
      }
      contextStrip.hidden = false;
      contextStrip.replaceChildren();
      const ds = st.dataset_label || st.dataset || "未分类";
      contextStrip.append(
        el("span", "当前记忆库", "mi-ctx-label"),
        el("span", ds, "mi-badge"),
        el("strong", `样本 ${st.sample}`),
        el("code", st.name, "mi-ctx-hid"),
        el("span", `· ${st.unit_count} 条记忆`, "muted"),
      );
      if (st.question_count > 1) {
        contextStrip.append(
          el("span", `· 供报告 ${st.report_index_range || `${st.question_count} 题`} 共 ${st.question_count} 题共用`, "mi-ctx-map"),
        );
        const fIdxs = st.failed_indices || [];
        if (fIdxs.length) {
          contextStrip.append(el("span", "错题：", "muted"));
          const maxShow = 8;
          for (const fIdx of fIdxs.slice(0, maxShow)) {
            const fq = (sampleQuestions?.items || []).find((q) => q.index === fIdx)
              || allQuestionsIndex.find((q) => q.index === fIdx && q.store_id === st.id);
            const chip = el("button", `#${fIdx}`, "mi-ctx-qchip" + (fq && fq.query_id === activeQueryId ? " is-active" : ""));
            chip.type = "button";
            chip.title = fq ? `聚焦报告 #${fIdx} · ${fq.query_id}` : `报告 #${fIdx}`;
            chip.onclick = () => {
              if (!fq) return;
              focusQuestionInCurrentStore(fq.query_id);
            };
            contextStrip.append(chip);
          }
          if (fIdxs.length > maxShow) {
            contextStrip.append(el("span", `等 ${fIdxs.length} 错`, "muted"));
          }
        } else {
          contextStrip.append(el("span", "全部通过", "mi-badge is-pass"));
        }
      } else if (st.question_count === 1) {
        const onlyIdx = st.report_index_range || "#—";
        const diagTxt = st.sample_diagnosis ? `（${st.sample_diagnosis}）` : "（已通过）";
        contextStrip.append(
          el("span", `· 对应报告 ${onlyIdx} · 1 对 1 独立库${diagTxt}`, "mi-ctx-map"),
        );
      } else {
        contextStrip.append(el("span", "· 暂无评测报告关联题目", "muted"));
      }
    }

    function renderRailDatasetOptions() {
      const prev = railDataset.value || "";
      const isQ = railMode === "questions" && allQuestionsIndex.length > 0;
      const totalLabel = isQ
        ? `全部数据集 (${allQuestionsIndex.length} 题)`
        : `全部数据集 (${allStores.length} 样本)`;
      railDataset.innerHTML = `<option value="">${escapeHTML(totalLabel)}</option>` +
        allDatasets
          .map((d) => {
            const detail = isQ
              ? `${d.question_count} 题${d.failed_count ? ` · ${d.failed_count} 错` : ""}`
              : `${d.store_count} 样本${d.failed_store_count ? ` · ${d.failed_store_count} 含错` : ""}`;
            return `<option value="${escapeHTML(d.dataset)}">${escapeHTML(d.dataset_label)} (${escapeHTML(detail)})</option>`;
          })
          .join("");
      if (prev && [...railDataset.options].some((o) => o.value === prev)) {
        railDataset.value = prev;
      }
    }

    function renderRail() {
      railTotal.textContent = String(allStores.length);
      railQTotal.textContent = String(allQuestionsIndex.length);
      railModeEl.querySelectorAll("[data-rail-mode]").forEach((b) => {
        b.setAttribute("aria-selected", String(b.dataset.railMode === railMode));
        if (b.dataset.railMode === "questions") b.disabled = allQuestionsIndex.length === 0;
      });

      const isQ = railMode === "questions" && allQuestionsIndex.length > 0;
      const failedCount = isQ
        ? allQuestionsIndex.filter((q) => q.failed).length
        : allStores.filter((s) => s.failed_count > 0).length;
      railFailedBadge.textContent = `${failedCount}`;
      railFailedBadge.classList.toggle("is-zero", failedCount === 0);
      railFailedOnly.disabled = failedCount === 0;

      const items = isQ ? filteredAllQuestions() : filteredStores();
      if (!items.length) {
        railList.innerHTML = `<div class="mi-empty-rail">${(isQ ? allQuestionsIndex.length : allStores.length) ? "当前筛选条件下无匹配项，可清空关键词或关闭「仅错题」。" : "该任务尚无已落盘的记忆快照。"}</div>`;
        railPager.hidden = true;
        return;
      }
      const totalPages = Math.max(1, Math.ceil(items.length / SAMPLE_PAGE_SIZE));
      if (railPage >= totalPages) railPage = totalPages - 1;
      if (railPage < 0) railPage = 0;
      const start = railPage * SAMPLE_PAGE_SIZE;
      const slice = items.slice(start, start + SAMPLE_PAGE_SIZE);

      if (isQ) {
        railList.innerHTML = slice
          .map((q) => {
            const active = q.query_id === activeQueryId && (q.store_id === activeStoreId || !q.has_snapshot);
            const statusPill = q.passed
              ? `<span class="mi-pill-pass">✓ 通过</span>`
              : `<span class="mi-pill-fail">✗ ${escapeHTML(q.diagnosis_label || "未通过")}</span>`;
            const metaText = q.has_snapshot
              ? `${escapeHTML(q.dataset_label || q.dataset)} · 样本 ${q.sample}`
              : `${escapeHTML(q.dataset_label || q.dataset)} · 无快照`;
            return `<button type="button" class="mi-sample-item${active ? " is-active" : ""}" data-store-id="${escapeHTML(q.store_id || "")}" data-query-id="${escapeHTML(q.query_id)}" data-q-index="${q.index}" title="${escapeHTML(q.query_id)}">
              <div class="mi-sample-row1">
                <strong class="mi-qidx">#${q.index}</strong>
                ${statusPill}
              </div>
              <div class="mi-sample-q-1" title="${escapeHTML(q.question)}">${escapeHTML(q.question || "（无题干）")}</div>
              <div class="mi-sample-row2">
                <span class="mi-sample-stat">${metaText}</span>
              </div>
            </button>`;
          })
          .join("");
      } else {
        railList.innerHTML = slice
          .map((s) => {
            const active = s.id === activeStoreId;
            const dsLabel = s.dataset_label || s.dataset || "未分类";
            const statusPill =
              s.question_count > 0
                ? s.failed_count > 0
                  ? `<span class="mi-pill-fail">${s.failed_count} 错 / ${s.question_count} 题</span>`
                  : `<span class="mi-pill-pass">全过 (${s.question_count})</span>`
                : `<span class="mi-pill-muted">无题</span>`;
            const rangeTxt = s.report_index_range
              ? `报告 ${s.report_index_range}`
              : "无报告题号";
            const failedIdxTxt = s.failed_indices?.length
              ? ` · 错题 ${s.failed_indices.slice(0, 4).map((i) => "#" + i).join(" ")}${s.failed_indices.length > 4 ? "…" : ""}`
              : "";
            return `<button type="button" class="mi-sample-item${active ? " is-active" : ""}" data-store-id="${escapeHTML(s.id)}">
              <div class="mi-sample-row1">
                <span class="mi-sample-ds">${escapeHTML(dsLabel)}</span>
                <span class="mi-sample-num">样本 ${s.sample}</span>
                ${statusPill}
              </div>
              <div class="mi-sample-row2">
                <span class="mi-range-chip">${escapeHTML(rangeTxt)}</span>
                <span class="mi-sample-stat">${s.unit_count} 记忆</span>
              </div>
              <div class="mi-sample-q" title="${escapeHTML(s.name + failedIdxTxt)}">${escapeHTML(s.name + failedIdxTxt)}</div>
            </button>`;
          })
          .join("");
      }

      const end = start + slice.length;
      railPager.hidden = items.length <= SAMPLE_PAGE_SIZE;
      railPager.innerHTML =
        `<span class="muted">${start + 1}–${end} / ${items.length}</span>` +
        `<div class="mi-pager-btns">` +
        `<button type="button" data-rail-page="${railPage - 1}" ${railPage === 0 ? "disabled" : ""} aria-label="上一页">‹</button>` +
        `<span>${railPage + 1}/${totalPages}</span>` +
        `<button type="button" data-rail-page="${railPage + 1}" ${railPage + 1 >= totalPages ? "disabled" : ""} aria-label="下一页">›</button>` +
        `</div>`;
    }

    function renderModeAndDiagnostics() {
      if (!backendConfig) {
        modePill.className = "mi-mode-pill is-snapshot";
        modePill.textContent = "○ 离线快照";
        modePill.title = "仅可查看离线记忆快照、关联题目与执行日志";
        diagSlot.innerHTML = `<span class="mi-diag-offline" title="当前任务无在线存储后端">○ 底层离线</span>`;
        return;
      }
      const isLive = backendConfig.mode === "live";
      const offlineList = backendConfig.backends_offline || [];
      if (isLive) {
        modePill.className = "mi-mode-pill is-live";
        modePill.textContent = "● 实时模式";
        modePill.title = "外部后端在线，可查离线快照、关联题目、执行日志及在线 Redis / ES / Milvus" +
          (offlineList.length ? `（离线：${offlineList.join(" / ")}）` : "");
      } else if (backendConfig.ephemeral_recycled) {
        modePill.className = "mi-mode-pill is-snapshot";
        modePill.textContent = "○ 离线快照";
        modePill.title = "临时容器已回收，可完整检索离线记忆快照、关联题目与执行日志";
      } else {
        modePill.className = "mi-mode-pill is-snapshot";
        modePill.textContent = "○ 离线快照";
        modePill.title = "当前任务后端端口未在线，可完整检索离线记忆快照、关联题目与执行日志";
      }

      const liveItems = [];
      if (backendConfig.elasticsearch) liveItems.push(["search", "ES 全文试查"]);
      for (const b of ["redis", "elasticsearch", "milvus"]) {
        if (backendConfig[b]) liveItems.push([b, BACKEND_NAMES[b]]);
      }
      if (!liveItems.length) {
        const reason = backendConfig.ephemeral_recycled
          ? "临时容器已回收，Redis / ES / Milvus 探针已关闭"
          : "当前任务后端端口未在线，仅支持离线检视";
        diagSlot.innerHTML = `<span class="mi-diag-offline" title="${escapeHTML(reason)}">○ 底层离线${backendConfig.ephemeral_recycled ? "（容器已回收）" : ""}</span>`;
        return;
      }
      const inDiag = ["search", "redis", "elasticsearch", "milvus"].includes(activeTab);
      const curLabel = inDiag ? (liveItems.find(([k]) => k === activeTab)?.[1] || "底层诊断") : "底层诊断";
      diagSlot.innerHTML = `
        <details class="mi-diag-menu${inDiag ? " is-active" : ""}" id="mi-diag-menu">
          <summary><i class="mi-dot-live" aria-hidden="true"></i>${escapeHTML(curLabel)} ▾</summary>
          <div class="mi-diag-pop">
            ${liveItems.map(([k, label]) => `<button type="button" data-mi-diag="${k}" aria-pressed="${String(activeTab === k)}">${escapeHTML(label)}</button>`).join("")}
          </div>
        </details>`;
      diagSlot.querySelectorAll("[data-mi-diag]").forEach((b) => {
        b.onclick = () => {
          const menu = diagSlot.querySelector("#mi-diag-menu");
          if (menu) menu.open = false;
          switchTab(b.dataset.miDiag);
        };
      });
    }

    function updateTabButtons() {
      main.querySelectorAll("[data-mi-tab]").forEach((b) => {
        b.setAttribute("aria-selected", String(b.dataset.miTab === activeTab));
      });
      renderModeAndDiagnostics();
      const isSplit = activeTab === "questions" || activeTab === "records";
      splitEl.hidden = !isSplit;
      logsPane.hidden = activeTab !== "logs";
      diagPane.hidden = !["search", "redis", "elasticsearch", "milvus"].includes(activeTab);
    }

    function switchTab(nextTab, optsTab = {}) {
      stopLogs();
      listCtrl?.abort();
      unitCtrl?.abort();
      diagCtrl?.abort();
      diagDetCtrl?.abort();
      activeTab = nextTab;
      updateTabButtons();
      syncUrl();

      if ((activeTab === "questions" || activeTab === "records") && !activeStoreId) {
        listCol.replaceChildren(el("div", "当前题目所属对话样本建库失败，无持久化记忆快照。", "mi-empty-col"));
        if (!activeQueryId) {
          inspectorCol.replaceChildren(el("div", "请选择其他有记忆快照的题目或对话样本。", "mi-empty-col"));
        }
        return;
      }

      if (activeTab === "questions") {
        if (!optsTab.keepRightUnit) rightUnitContext = null;
        renderQuestionsMiddleShell();
        renderQuestionsListItems();
        renderQuestionsRight();
      } else if (activeTab === "records") {
        renderRecordsMiddleShell();
        if (optsTab.keepQuestionOnRight && sampleQuestions?.items?.length) {
          rightUnitContext = null;
          renderQuestionsRight();
          loadRecords(optsTab.resetOffset ? 0 : recordOffset, { autoSelectFirst: false, preserveRight: true });
        } else {
          loadRecords(optsTab.resetOffset ? 0 : recordOffset, { autoSelectFirst: Boolean(optsTab.autoSelectFirst) });
        }
      } else if (activeTab === "logs") {
        readLogs(logPageData ? "after" : undefined);
      } else if (["search", "redis", "elasticsearch", "milvus"].includes(activeTab)) {
        renderDiagnosticView(activeTab);
      }
    }

    // ---------- Questions Tab (Middle: lightweight list, Right: rich diagnosis OR recalled unit detail) ----------
    function filteredSampleQuestions() {
      const items = sampleQuestions?.items || [];
      const kw = qSearch.trim().toLowerCase();
      return items.filter((q) => {
        if (qFilter === "failed" && !q.failed) return false;
        if (kw) {
          const hay = [q.query_id, q.question, q.diagnosis?.label, q.diagnosis?.reason, ...(q.reference_answers || [])]
            .filter(Boolean).join(" ").toLowerCase();
          if (!hay.includes(kw)) return false;
        }
        return true;
      });
    }

    function renderQuestionsMiddleShell() {
      const data = sampleQuestions;
      listCol.replaceChildren();

      const head = el("div", "", "mi-col-head");
      const meta = el("div", "", "mi-col-head-row");
      const titleWrap = el("div");
      titleWrap.append(
        el("strong", "本样本题目"),
        el("span", data ? ` · ${data.count} 题（${data.failed_count} 错）` : "", "muted"),
      );
      const filterPills = el("div", "", "mi-seg-pills");
      filterPills.id = "mi-q-filter-pills";
      for (const [k, label] of [["all", "全部"], ["failed", "仅错题"]]) {
        const b = el("button", label);
        b.type = "button";
        b.dataset.qf = k;
        b.setAttribute("aria-pressed", String(qFilter === k));
        b.onclick = () => {
          qFilter = k;
          qPage = 0;
          filterPills.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", String(x.dataset.qf === qFilter)));
          renderQuestionsListItems();
          renderQuestionsRight();
        };
        filterPills.append(b);
      }
      meta.append(titleWrap, filterPills);
      const searchBox = el("input", "", "mi-col-search");
      searchBox.type = "search";
      searchBox.id = "mi-q-search";
      searchBox.placeholder = data?.count ? `在当前样本的 ${data.count} 道题内搜索…` : "在当前样本题目内搜索…";
      searchBox.value = qSearch;
      searchBox.oninput = () => {
        qSearch = searchBox.value;
        qPage = 0;
        const prevQid = activeQueryId;
        renderQuestionsListItems();
        if (activeQueryId !== prevQid) renderQuestionsRight();
      };
      head.append(meta, searchBox);

      const listBody = el("div", "", "mi-col-scroll");
      listBody.id = "mi-q-list";
      const pager = el("div", "", "mi-pager");
      pager.id = "mi-q-pager";
      pager.hidden = true;
      listCol.append(head, listBody, pager);
    }

    function renderQuestionsListItems() {
      const data = sampleQuestions;
      const listBody = listCol.querySelector("#mi-q-list");
      const pager = listCol.querySelector("#mi-q-pager");
      if (!listBody || !pager) return;
      listBody.replaceChildren();

      if (!data || !data.items?.length) {
        listBody.append(el("div", data?.has_report ? "该样本在评测报告中无关联题目。" : "任务尚未生成评测报告，暂无关联题目。", "mi-empty-col"));
        pager.hidden = true;
        return;
      }

      const visible = filteredSampleQuestions();
      if (!visible.length) {
        listBody.append(el("div", qFilter === "failed" ? "该样本所有题目均已通过，无错题。" : "本样本内无匹配题目（如需跨全任务查找请用左侧搜索框）。", "mi-empty-col"));
        pager.hidden = true;
        return;
      }

      if (!activeQueryId || !visible.some((q) => q.query_id === activeQueryId)) {
        const firstFailed = visible.find((q) => q.failed);
        activeQueryId = (firstFailed || visible[0]).query_id;
        rightUnitContext = null;
      }

      const totalPages = Math.max(1, Math.ceil(visible.length / QUESTION_PAGE_SIZE));
      if (qPage >= totalPages) qPage = totalPages - 1;
      const start = qPage * QUESTION_PAGE_SIZE;
      const slice = visible.slice(start, start + QUESTION_PAGE_SIZE);

      for (const q of slice) {
        const isSel = q.query_id === activeQueryId;
        const row = el("button", "", "mi-q-row" + (isSel ? " is-active" : ""));
        row.type = "button";
        const top = el("div", "", "mi-q-row-top");
        if (q.index) top.append(el("strong", `#${q.index}`, "mi-qidx"));
        const scoreTxt = q.score != null ? `${Math.round(Number(q.score) * 100)}%` : (q.result_label || "—");
        top.append(el("span", (q.passed ? "通过 " : "未通过 ") + scoreTxt, "mi-badge is-" + (q.passed ? "pass" : "fail")));
        if (q.failed && q.diagnosis?.label) {
          top.append(el("span", q.diagnosis.label, "mi-badge is-" + diagTone(q.diagnosis.code, true)));
        }
        const ev = q.evidence_check || {};
        if (ev.gold_total > 0 && ev.persisted_hits != null) {
          top.append(el("span", `入库 ${ev.persisted_hits}/${ev.gold_total}`, "mi-badge"));
        }
        row.append(
          top,
          el("div", q.question || "（无题干）", "mi-q-row-text"),
          el("code", q.query_id, "mi-q-row-id"),
        );
        row.onclick = () => {
          activeQueryId = q.query_id;
          rightUnitContext = null;
          syncUrl();
          renderQuestionsListItems();
          renderQuestionsRight();
          renderContextStrip();
          if (railMode === "questions") renderRail();
        };
        listBody.append(row);
      }

      pager.hidden = visible.length <= QUESTION_PAGE_SIZE;
      if (!pager.hidden) {
        pager.replaceChildren(el("span", `${start + 1}–${start + slice.length} / ${visible.length}`, "muted"));
        const btns = el("div", "", "mi-pager-btns");
        const pBtn = el("button", "‹");
        pBtn.type = "button";
        pBtn.disabled = qPage === 0;
        pBtn.onclick = () => { qPage -= 1; listBody.scrollTop = 0; renderQuestionsListItems(); };
        const nBtn = el("button", "›");
        nBtn.type = "button";
        nBtn.disabled = qPage + 1 >= totalPages;
        nBtn.onclick = () => { qPage += 1; listBody.scrollTop = 0; renderQuestionsListItems(); };
        btns.append(pBtn, el("span", `${qPage + 1}/${totalPages}`), nBtn);
        pager.append(btns);
      }
    }

    function jumpToVerifyInSnapshot(q, customKeywords) {
      const keywords = customKeywords?.length
        ? customKeywords
        : extractKeywords([
            ...(q.reference_answers || []),
            ...((q.evidence_check?.gold_items || []).map((g) => g.text)),
            q.question,
          ]);
      verifyCtx = {
        queryId: q.query_id || "",
        refText: (q.reference_answers || []).filter(Boolean).join(" / "),
        keywords,
      };
      recordQuery = keywords[0] || "";
      recordTier = ""; // Always reset tier filter to avoid false "not persisted"
      recordOffset = 0;
      recordScopeMode = "all";
      switchTab("records", { resetOffset: true, autoSelectFirst: true });
    }

    function renderQuestionsRight() {
      if (rightUnitContext) {
        loadAndRenderUnitDetail(rightUnitContext.unitId, {
          fromQuestion: rightUnitContext,
        });
        return;
      }
      inspectorCol.replaceChildren();
      const items = sampleQuestions?.items || [];
      const q = items.find((item) => item.query_id === activeQueryId) || items[0];
      if (!q) {
        inspectorCol.append(el("div", "当前样本没有关联评测题目，可切换到「记忆快照」浏览全部落库记忆。", "mi-empty-col"));
        return;
      }

      const head = el("div", "", "mi-insp-head");
      const meta = el("div", "", "mi-insp-tags");
      if (q.index) meta.append(el("span", `报告 #${q.index}`, "mi-badge is-accent"));
      const scoreTxt = q.score != null ? `${Math.round(Number(q.score) * 100)}%` : (q.result_label || "—");
      meta.append(
        el("span", (q.passed ? "通过 " : "未通过 ") + scoreTxt, "mi-badge is-" + (q.passed ? "pass" : "fail")),
      );
      if (q.failed && q.diagnosis?.label) {
        meta.append(el("span", q.diagnosis.label, "mi-badge is-" + diagTone(q.diagnosis.code, true)));
      }
      if (q.dataset_name) meta.append(el("span", q.dataset_name, "mi-badge"));
      meta.append(el("code", q.query_id));
      head.append(meta, el("h2", q.question || "（无题干）", "mi-insp-question"));
      inspectorCol.append(head);

      const scroll = el("div", "", "mi-insp-scroll");

      // 1) Diagnosis callout (keep concise 1-line conclusion inline; collapse long rubric rationale)
      const diagReason = q.diagnosis?.reason || q.diagnosis?.label || "";
      const rationaleRaw = String(q.judge_rationale || "").trim();
      const longRationale = rationaleRaw.length > 160;
      if (diagReason || (rationaleRaw && !longRationale) || q.error) {
        const box = el("div", "", "mi-diag-callout is-" + diagTone(q.diagnosis?.code, q.failed));
        if (diagReason) {
          const r = el("div", "", "mi-diag-line");
          r.append(el("span", "错因结论", "mi-diag-k"), el("span", diagReason, "mi-diag-v"));
          box.append(r);
        }
        if (rationaleRaw && !longRationale) {
          const r = el("div", "", "mi-diag-line");
          r.append(el("span", "判分理由", "mi-diag-k"), el("span", rationaleRaw, "mi-diag-v"));
          box.append(r);
        }
        if (q.error) {
          const r = el("div", "", "mi-diag-line");
          r.append(el("span", "运行报错", "mi-diag-k"), el("span", q.error, "mi-diag-v"));
          box.append(r);
        }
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

      // 2) Reference vs Model Answer
      const cmp = el("div", "", "mi-compare-grid");
      const refBox = el("div", "", "mi-ans-card is-ref");
      refBox.append(
        el("div", "标准答案", "mi-ans-label"),
        el("div", (q.reference_answers || []).filter(Boolean).join(" / ") || "（无标准答案）", "mi-ans-text"),
      );
      const modelBox = el("div", "", "mi-ans-card " + (q.passed ? "is-pass" : "is-fail"));
      modelBox.append(
        el("div", "模型作答", "mi-ans-label"),
        el("div", q.model_answer || "（无作答文本）", "mi-ans-text"),
      );
      cmp.append(refBox, modelBox);
      scroll.append(cmp);

      if (q.model_thinking) {
        const det = el("details", "", "mi-fold");
        det.append(
          el("summary", `查看作答思考过程（${q.model_thinking.length} 字）`),
          el("pre", q.model_thinking, "mi-pre"),
        );
        scroll.append(det);
      }

      // 3) Gold Evidence Check (uses backend evidence_check.gold_items!)
      const ev = q.evidence_check || {};
      const goldItems = ev.gold_items || [];
      const evSec = el("section", "", "mi-sec");
      const evHead = el("div", "", "mi-sec-head");
      const evTitle = goldItems.length
        ? `标准证据核查（${ev.persisted_hits ?? "—"}/${ev.gold_total || goldItems.length} 入库 · ${ev.retrieved_hits ?? "—"}/${ev.gold_total || goldItems.length} 召回）`
        : "记忆落库核查";
      evHead.append(el("h3", evTitle));
      const verifyAllBtn = el("button", "在记忆快照中核查 →", "btn-sm primary");
      verifyAllBtn.type = "button";
      verifyAllBtn.onclick = () => jumpToVerifyInSnapshot(q);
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
          if (gi.retrieved_in_top_k === true) {
            leftTags.append(el("span", `✓ 召回 #${gi.retrieved_rank ?? "—"}`, "mi-badge is-pass"));
          } else if (gi.retrieved_in_top_k === false) {
            leftTags.append(el("span", "✗ 未召回", "mi-badge is-warn"));
          }
          if (gi.speaker) leftTags.append(el("span", gi.speaker, "mi-badge"));
          if (gi.timestamp) leftTags.append(el("span", shortTime(gi.timestamp), "muted"));
          if (gi.event_id || gi.session_id) leftTags.append(el("code", gi.event_id || gi.session_id));

          const searchBtn = el("button", "搜快照 →", "mi-mini-link");
          searchBtn.type = "button";
          searchBtn.onclick = () => {
            const kws = extractKeywords([gi.text, ...(q.reference_answers || []), q.question]);
            jumpToVerifyInSnapshot(q, kws);
          };
          top.append(leftTags, searchBtn);
          li.append(top);
          if (gi.text) li.append(el("div", gi.text, "mi-gold-text"));
          gList.append(li);
        }
        evSec.append(gList);
      } else {
        evSec.append(el("p", "该数据集未提供逐条金标原文，可点击右侧按钮在离线记忆快照中按关键词核查。", "muted"));
      }
      scroll.append(evSec);

      // 4) Top-K Retrieved Memories
      const ctxs = q.retrieved_contexts || [];
      const retSec = el("section", "", "mi-sec");
      const retHead = el("div", "", "mi-sec-head");
      retHead.append(el("h3", `Top-K 召回记忆（共 ${ctxs.length} 条）`));
      retHead.append(el("span", "点击任意条查看完整落库记忆", "muted"));
      retSec.append(retHead);

      if (ctxs.length) {
        const list = el("ul", "", "mi-ret-list");
        const initialCap = 8;
        const hiddenLis = [];
        ctxs.forEach((ctx, idx) => {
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
            const openBtn = el("button", canOpen ? `查看落库记忆 →` : `不在快照 (${shortId(ctx.unit_id)})`, "mi-mini-link");
            openBtn.type = "button";
            openBtn.disabled = !canOpen;
            openBtn.title = ctx.unit_id;
            if (canOpen) {
              const openUnit = (ev) => {
                ev?.stopPropagation();
                rightUnitContext = { unitId: ctx.unit_id, fromQuestionId: q.query_id, fromQuestionIndex: q.index, ctx, ctxs };
                renderQuestionsRight();
              };
              openBtn.onclick = openUnit;
              li.onclick = openUnit;
            }
            top.append(openBtn);
          }
          li.append(top, el("div", ctx.content || "（无内容预览）", "mi-ret-snippet"));
          if (idx >= initialCap && !ctx.is_gold) {
            li.hidden = true;
            hiddenLis.push(li);
          }
          list.append(li);
        });
        retSec.append(list);
        if (hiddenLis.length) {
          const moreBtn = el("button", `展开其余 ${hiddenLis.length} 条召回记忆 ▾`, "btn-sm mi-more-btn");
          moreBtn.type = "button";
          moreBtn.onclick = () => {
            hiddenLis.forEach((n) => { n.hidden = false; });
            moreBtn.remove();
          };
          retSec.append(moreBtn);
        }
      } else {
        retSec.append(el("p", "本题无召回记录。", "muted"));
      }
      scroll.append(retSec);
      inspectorCol.append(scroll);
    }

    // ---------- Records Tab (Middle: search + tier + compact cards, Right: Content-First Memory Detail) ----------
    function renderRecordsMiddleShell() {
      listCol.replaceChildren();

      if (verifyCtx) {
        const banner = el("div", "", "mi-verify-banner");
        const top = el("div", "", "mi-verify-top");
        const backBtn = el("button", "← 返回题目", "btn-sm mi-back-btn");
        backBtn.type = "button";
        backBtn.onclick = () => {
          activeQueryId = verifyCtx.queryId;
          rightUnitContext = null;
          switchTab("questions");
        };
        const ctxSpan = el("div", "", "mi-verify-ctx");
        ctxSpan.append(el("span", "核查 "), el("code", verifyCtx.queryId));
        if (verifyCtx.refText) {
          const shortRef = verifyCtx.refText.length > 42 ? verifyCtx.refText.slice(0, 41) + "…" : verifyCtx.refText;
          ctxSpan.append(el("span", " · ", "muted"), el("strong", shortRef));
        }
        const closeBtn = el("button", "×", "mi-icon-close");
        closeBtn.type = "button";
        closeBtn.title = "关闭核查条";
        closeBtn.onclick = () => { verifyCtx = null; renderRecordsMiddleShell(); renderRecordListItems(); };
        top.append(backBtn, ctxSpan, closeBtn);
        banner.append(top);

        if (verifyCtx.keywords?.length) {
          const chips = el("div", "", "mi-verify-chips");
          for (const kw of verifyCtx.keywords) {
            const c = el("button", kw, "mi-chip-btn");
            c.type = "button";
            c.setAttribute("aria-pressed", String(recordQuery.toLowerCase() === kw.toLowerCase()));
            c.onclick = () => {
              recordQuery = kw;
              recordOffset = 0;
              recordScopeMode = "all";
              renderRecordsMiddleShell();
              loadRecords(0, { autoSelectFirst: true });
            };
            chips.append(c);
          }
          const allC = el("button", "全部快照", "mi-chip-btn");
          allC.type = "button";
          allC.setAttribute("aria-pressed", String(!recordQuery));
          allC.onclick = () => {
            recordQuery = "";
            recordOffset = 0;
            recordScopeMode = "all";
            renderRecordsMiddleShell();
            loadRecords(0, { autoSelectFirst: true });
          };
          chips.append(allC);
          banner.append(chips);
        }
        listCol.append(banner);
      }

      const head = el("div", "", "mi-col-head");
      const form = el("form", "", "mi-rec-search-form");
      const qInp = el("input");
      qInp.type = "search";
      qInp.id = "mi-rec-query";
      qInp.placeholder = "离线搜 L0 / L1 / 全文 / 标签 / 时间 / ID…";
      qInp.value = recordQuery;
      const goBtn = el("button", "搜索", "btn-sm primary");
      goBtn.type = "submit";
      form.append(qInp, goBtn);
      if (recordQuery) {
        const clr = el("button", "清空", "btn-sm");
        clr.type = "button";
        clr.onclick = () => {
          recordQuery = "";
          recordOffset = 0;
          renderRecordsMiddleShell();
          if (recordScopeMode === "recalled") renderRecordListItems();
          else loadRecords(0, { autoSelectFirst: true });
        };
        form.append(clr);
      }
      form.onsubmit = (ev) => {
        ev.preventDefault();
        recordQuery = qInp.value.trim();
        recordOffset = 0;
        renderRecordsMiddleShell();
        if (recordScopeMode === "recalled") renderRecordListItems();
        else loadRecords(0, { autoSelectFirst: true });
      };

      const focusedQ = (sampleQuestions?.items || []).find((q) => q.query_id === activeQueryId) || null;
      const recalledList = focusedQ?.retrieved_contexts || [];
      if (recordScopeMode === "recalled" && (!focusedQ || !recalledList.length)) {
        recordScopeMode = "all";
      }

      const tierSel = el("select", "", "mi-tier-select");
      tierSel.id = "mi-rec-tier";
      tierSel.setAttribute("aria-label", "按记忆层级过滤");
      tierSel.hidden = recordScopeMode === "recalled";
      for (const [val, label] of TIER_LABELS) {
        const cnt = recordData?.tier_counts?.[val];
        const text = typeof cnt === "number" ? `${label} (${cnt})` : label;
        const o = new Option(text, val);
        if (val === recordTier) o.selected = true;
        tierSel.add(o);
      }
      tierSel.onchange = () => {
        recordTier = tierSel.value;
        recordOffset = 0;
        if (recordScopeMode !== "all") {
          recordScopeMode = "all";
          renderRecordsMiddleShell();
        }
        loadRecords(0, { autoSelectFirst: true });
      };
      form.append(tierSel);
      head.append(form);

      const subRow = el("div", "", "mi-col-head-row");
      const countEl = el("span", "正在读取快照…", "muted");
      countEl.id = "mi-rec-count";
      if (focusedQ && recalledList.length > 0) {
        const modePills = el("div", "", "mi-seg-pills");
        const allCount = typeof recordData?.total_count === "number" ? recordData.total_count : (sampleQuestions?.snapshot_unit_count ?? "");
        for (const [k, label] of [
          ["recalled", `本题召回 (${recalledList.length})`],
          ["all", `全部记忆${allCount !== "" ? ` (${allCount})` : ""}`],
        ]) {
          const b = el("button", label);
          b.type = "button";
          b.setAttribute("aria-pressed", String(recordScopeMode === k));
          b.onclick = () => {
            recordScopeMode = k;
            renderRecordsMiddleShell();
            if (k === "all") loadRecords(0, { preserveRight: true });
            else renderRecordListItems();
          };
          modePills.append(b);
        }
        subRow.append(modePills, countEl);
      } else {
        subRow.append(countEl);
      }
      head.append(subRow);
      listCol.append(head);

      const listBody = el("div", "", "mi-col-scroll");
      listBody.id = "mi-rec-list";
      const pager = el("div", "", "mi-pager");
      pager.id = "mi-rec-pager";
      pager.hidden = true;
      listCol.append(listBody, pager);
    }

    function renderRecordListItems() {
      const listBody = listCol.querySelector("#mi-rec-list");
      const countEl = listCol.querySelector("#mi-rec-count");
      const pager = listCol.querySelector("#mi-rec-pager");
      const tierSel = listCol.querySelector("#mi-rec-tier");
      if (!listBody) return;

      const focusedQ = (sampleQuestions?.items || []).find((q) => q.query_id === activeQueryId) || null;
      if (recordScopeMode === "recalled" && (!focusedQ || !(focusedQ.retrieved_contexts || []).length)) {
        recordScopeMode = "all";
      }
      if (recordScopeMode === "recalled" && focusedQ) {
        const ctxs = focusedQ.retrieved_contexts || [];
        const tokens = recordQuery.trim().toLowerCase().split(/\s+/).filter(Boolean);
        const filteredCtxs = tokens.length
          ? ctxs.filter((c) => {
              const hay = `${c.unit_id || ""} ${c.content || ""} ${c.speaker || ""} ${c.timestamp || ""}`.toLowerCase();
              return tokens.every((tok) => hay.includes(tok));
            })
          : ctxs;
        if (countEl) countEl.textContent = `本题召回 ${filteredCtxs.length} / ${ctxs.length} 条`;
        listBody.replaceChildren();
        pager.hidden = true;
        if (!filteredCtxs.length) {
          listBody.append(el("div", "当前关键词未命中本题召回列表。", "mi-empty-col"));
          return;
        }
        for (const c of filteredCtxs) {
          const canOpen = Boolean(c.unit_id && c.exists_in_snapshot);
          const active = c.unit_id && c.unit_id === selectedRecordId;
          const card = el("button", "", "mi-rec-card is-recalled" + (active ? " is-active" : ""));
          card.type = "button";
          card.disabled = !canOpen;
          const prevEl = el("div", "", "mi-rec-preview");
          appendHighlighted(prevEl, c.content || "（无内容预览）", recordQuery);
          const meta = el("div", "", "mi-rec-meta");
          meta.append(el("span", `#${focusedQ.index || "?"} 召回 #${c.rank ?? "—"}${c.is_gold ? " ★" : ""}`, "mi-badge " + (c.is_gold ? "is-pass" : "is-accent")));
          if (typeof c.score === "number") meta.append(el("span", c.score.toFixed(3), "muted"));
          if (c.timestamp) meta.append(el("span", shortTime(c.timestamp), "muted"));
          if (c.unit_id) meta.append(el("code", shortId(c.unit_id), "mi-rec-id"));
          card.append(prevEl, meta);
          if (canOpen) {
            card.onclick = () => {
              selectedRecordId = c.unit_id;
              syncUrl();
              renderRecordListItems();
              loadAndRenderUnitDetail(c.unit_id, {
                fromQuestion: { unitId: c.unit_id, fromQuestionId: focusedQ.query_id, fromQuestionIndex: focusedQ.index, ctx: c, ctxs },
              });
            };
          }
          listBody.append(card);
        }
        return;
      }

      if (!recordData) return;

      if (tierSel && recordData.tier_counts) {
        for (const o of tierSel.options) {
          const base = TIER_LABELS.find(([k]) => k === o.value)?.[1] || o.value;
          const cnt = recordData.tier_counts[o.value] ?? 0;
          o.textContent = `${base} (${cnt})`;
        }
      }
      if (countEl) {
        countEl.textContent = recordQuery
          ? `命中 ${recordData.count} / ${recordData.total_count} 条`
          : `共 ${recordData.count} 条记忆`;
      }
      listBody.replaceChildren();
      const items = recordData.items || [];
      if (!items.length) {
        listBody.append(
          el("div", recordQuery ? `未命中「${recordQuery}」——可点击上方其它快捷词或缩短关键词。` : "当前层级下没有记忆记录。", "mi-empty-col"),
        );
        pager.hidden = true;
        return;
      }

      const recalledByUnit = new Map();
      if (focusedQ) {
        for (const c of focusedQ.retrieved_contexts || []) {
          if (c.unit_id && !recalledByUnit.has(c.unit_id)) {
            recalledByUnit.set(c.unit_id, {
              qIndex: focusedQ.index,
              rank: c.rank,
              isGold: Boolean(c.is_gold),
            });
          }
        }
      }

      for (const rec of items) {
        const active = rec.id === selectedRecordId;
        const hitInfo = recalledByUnit.get(rec.id) || null;
        const card = el("button", "", "mi-rec-card" + (active ? " is-active" : "") + (hitInfo ? " is-recalled" : ""));
        card.type = "button";
        const preview = rec.layers?.l0 || rec.layers?.l1 || rec.segments?.map((p) => p.content).join(" ") || "（空内容）";
        const prevEl = el("div", "", "mi-rec-preview");
        appendHighlighted(prevEl, preview, recordQuery);

        const meta = el("div", "", "mi-rec-meta");
        meta.append(el("span", TIER_SHORT[rec.tier] || rec.tier || "—", "mi-badge"));
        if (hitInfo) {
          const tagTxt = `${hitInfo.qIndex ? `#${hitInfo.qIndex} ` : ""}召回 #${hitInfo.rank ?? "—"}${hitInfo.isGold ? " ★" : ""}`;
          meta.append(el("span", tagTxt, "mi-badge " + (hitInfo.isGold ? "is-pass" : "is-accent")));
        }
        const temp = rec.temporal && typeof rec.temporal === "object" ? rec.temporal : {};
        const tVal = temp.t_event || temp.event_time || temp.occurred_at || temp.t_ingest || temp.created_at;
        if (tVal) meta.append(el("span", shortTime(tVal), "muted"));
        meta.append(el("code", shortId(rec.id), "mi-rec-id"));

        card.append(prevEl, meta);
        card.onclick = () => {
          selectedRecordId = rec.id;
          syncUrl();
          renderRecordListItems();
          const backQ = focusedQ
            ? { unitId: rec.id, fromQuestionId: focusedQ.query_id, fromQuestionIndex: focusedQ.index, ctx: hitInfo ? { rank: hitInfo.rank, is_gold: hitInfo.isGold } : null, ctxs: [] }
            : null;
          loadAndRenderUnitDetail(rec.id, { fromQuestion: backQ });
        };
        listBody.append(card);
      }

      const totalPages = Math.max(1, Math.ceil(recordData.count / RECORD_PAGE_SIZE));
      const curPage = Math.floor(recordOffset / RECORD_PAGE_SIZE);
      pager.hidden = recordData.count <= RECORD_PAGE_SIZE;
      pager.replaceChildren(
        el("span", `${recordOffset + 1}–${recordOffset + items.length} / ${recordData.count}`, "muted"),
      );
      const btns = el("div", "", "mi-pager-btns");
      const pBtn = el("button", "‹");
      pBtn.type = "button";
      pBtn.disabled = recordOffset === 0;
      pBtn.onclick = () => loadRecords(Math.max(0, recordOffset - RECORD_PAGE_SIZE), { autoSelectFirst: true });
      const nBtn = el("button", "›");
      nBtn.type = "button";
      nBtn.disabled = recordOffset + items.length >= recordData.count;
      nBtn.onclick = () => loadRecords(recordOffset + RECORD_PAGE_SIZE, { autoSelectFirst: true });
      btns.append(pBtn, el("span", `${curPage + 1}/${totalPages}`), nBtn);
      pager.append(btns);
    }

    async function loadRecords(targetOffset, { autoSelectFirst = false, preferredUnitId = "", preserveRight = false } = {}) {
      if (!activeScope) return;
      listCtrl?.abort();
      listCtrl = new AbortController();
      const signal = listCtrl.signal;
      const countEl = listCol.querySelector("#mi-rec-count");
      if (countEl) countEl.textContent = "正在读取快照…";
      const payload = { scope: activeScope, offset: targetOffset, limit: RECORD_PAGE_SIZE };
      if (recordTier) payload.filters = { field: "tier", op: "eq", value: recordTier };
      if (recordQuery) payload.query = recordQuery;
      try {
        const data = await callExplorer("list", payload, signal);
        if (signal.aborted || !isCurrent()) return;
        if (targetOffset > 0 && data.items.length === 0 && data.count > 0) {
          await loadRecords(Math.max(0, Math.floor((data.count - 1) / RECORD_PAGE_SIZE) * RECORD_PAGE_SIZE), { autoSelectFirst, preserveRight });
          return;
        }
        recordOffset = targetOffset;
        recordData = data;
        if (typeof data.total_count === "number") {
          badgeR.textContent = String(data.total_count);
          badgeR.hidden = false;
        }
        if (preferredUnitId) {
          selectedRecordId = preferredUnitId;
          syncUrl();
          renderRecordListItems();
          await loadAndRenderUnitDetail(preferredUnitId);
        } else if (preserveRight) {
          selectedRecordId = "";
          renderRecordListItems();
        } else if (autoSelectFirst || !selectedRecordId || !data.items.some((i) => i.id === selectedRecordId)) {
          if (data.items.length) {
            selectedRecordId = data.items[0].id;
            renderRecordListItems();
            await loadAndRenderUnitDetail(selectedRecordId);
          } else {
            selectedRecordId = "";
            renderRecordListItems();
            inspectorCol.replaceChildren(el("div", "左侧无匹配记忆记录，可更换关键词或清空筛选。", "mi-empty-col"));
          }
        } else {
          renderRecordListItems();
        }
      } catch (err) {
        if (!signal.aborted && isCurrent()) {
          if (countEl) countEl.textContent = `读取失败：${err.message}`;
        }
      }
    }

    // ---------- Content-First Memory Detail (Shared Renderer) ----------
    function renderUnitRecordInto(container, record, { fromQuestion = null } = {}) {
      container.replaceChildren();

      if (fromQuestion) {
        const crumb = el("div", "", "mi-unit-crumb");
        const topRow = el("div", "", "mi-unit-crumb-top");
        const qLabel = fromQuestion.fromQuestionIndex ? `报告 #${fromQuestion.fromQuestionIndex}` : fromQuestion.fromQuestionId;
        const backBtn = el("button", `← 返回 ${qLabel} 诊断`, "btn-sm mi-back-btn");
        backBtn.type = "button";
        backBtn.onclick = () => {
          rightUnitContext = null;
          selectedRecordId = "";
          if (activeTab === "records") renderRecordListItems();
          renderQuestionsRight();
        };
        const desc = el("div", "", "mi-unit-crumb-desc");
        desc.append(el("span", "来自 "), el("code", fromQuestion.fromQuestionId));
        if (fromQuestion.ctx?.rank != null) {
          desc.append(el("span", ` 召回 #${fromQuestion.ctx.rank}`));
        }
        if (fromQuestion.ctx?.is_gold) desc.append(el("span", "金标命中", "mi-badge is-pass"));
        if (typeof fromQuestion.ctx?.score === "number") {
          desc.append(el("span", `相关度 ${fromQuestion.ctx.score.toFixed(3)}`, "muted"));
        }
        topRow.append(backBtn, desc);
        crumb.append(topRow);

        const ctxs = fromQuestion.ctxs || [];
        if (ctxs.length > 1) {
          const strip = el("div", "", "mi-rank-strip");
          strip.append(el("span", "快切召回：", "muted"));
          for (const c of ctxs.slice(0, 12)) {
            const canOpen = Boolean(c.unit_id && c.exists_in_snapshot);
            const b = el("button", `#${c.rank ?? "—"}${c.is_gold ? " ★" : ""}`, "mi-rank-pill" + (c.is_gold ? " is-gold" : ""));
            b.type = "button";
            b.disabled = !canOpen;
            b.setAttribute("aria-pressed", String(c === fromQuestion.ctx));
            if (canOpen) {
              b.onclick = () => {
                rightUnitContext = { ...fromQuestion, unitId: c.unit_id, ctx: c };
                loadAndRenderUnitDetail(c.unit_id, { fromQuestion: rightUnitContext });
              };
            }
            strip.append(b);
          }
          crumb.append(strip);
        }
        container.append(crumb);
      }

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
      copyIdBtn.onclick = () => copyText(record.id, "记忆 ID", notify);
      attrBar.append(attrLeft, copyIdBtn);
      container.append(attrBar);

      const scroll = el("div", "", "mi-insp-scroll");
      const l0 = String(record.layers?.l0 || "").trim();
      const l1 = String(record.layers?.l1 || "").trim();
      const fullText = (record.segments || []).map((p) => p.content).filter(Boolean).join("\n").trim();

      if (l0) {
        const card = el("section", "", "mi-content-card is-l0");
        card.append(el("div", "L0 记忆摘要", "mi-card-k"), el("div", l0, "mi-card-v"));
        scroll.append(card);
      }
      if (l1 && l1 !== l0) {
        const card = el("section", "", "mi-content-card");
        card.append(el("div", "L1 概览", "mi-card-k"), el("div", l1, "mi-card-v"));
        scroll.append(card);
      }
      if (fullText) {
        const card = el("section", "", "mi-content-card");
        card.append(el("div", "完整记忆正文（L2 / 片段）", "mi-card-k"), el("div", fullText, "mi-card-v is-body"));
        scroll.append(card);
      }
      if (!l0 && !l1 && !fullText) {
        scroll.append(el("p", "该条记忆记录没有可读正文内容。", "muted"));
      }

      if (Array.isArray(record.tags) && record.tags.length) {
        const tagRow = el("div", "", "mi-tag-row");
        tagRow.append(el("span", "标签", "mi-card-k"));
        for (const tg of record.tags) {
          if (tg) tagRow.append(el("span", `#${tg}`, "mi-badge"));
        }
        scroll.append(tagRow);
      }

      const timeMeta = [];
      for (const [k, v] of Object.entries(temp)) {
        if (v) timeMeta.push([TIME_FIELD_LABELS[k] || k, shortTime(v)]);
      }
      if (record.provenance && typeof record.provenance === "object") {
        const provTxt = Object.entries(record.provenance)
          .filter(([, v]) => v !== null && v !== undefined && v !== "")
          .map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`).join(" · ");
        if (provTxt) timeMeta.push(["溯源信息", provTxt]);
      } else if (record.provenance) {
        timeMeta.push(["溯源信息", String(record.provenance)]);
      }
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
      if (record.user_metadata && Object.keys(record.user_metadata).length) {
        sdl.append(el("dt", "用户元数据"), el("dd", printable(record.user_metadata)));
      }
      if (record.system_metadata && Object.keys(record.system_metadata).length) {
        sdl.append(el("dt", "系统元数据"), el("dd", printable(record.system_metadata)));
      }
      scopeDet.append(sdl);
      scroll.append(scopeDet);

      const rawDet = el("details", "", "mi-fold");
      const rawSum = el("summary", "原始 JSON");
      const rawText = JSON.stringify(record, null, 2);
      const rawCopy = el("button", "复制 JSON", "btn-sm mi-raw-copy");
      rawCopy.type = "button";
      rawCopy.onclick = (ev) => { ev.preventDefault(); copyText(rawText, "原始 JSON", notify); };
      const rawHead = el("div", "", "mi-raw-head");
      rawHead.append(rawCopy);
      rawDet.append(rawSum, rawHead, el("pre", rawText, "mi-pre"));
      scroll.append(rawDet);

      container.append(scroll);
    }

    async function loadAndRenderUnitDetail(unitId, { fromQuestion = null } = {}) {
      if (!activeScope || !unitId) return;
      unitCtrl?.abort();
      unitCtrl = new AbortController();
      const signal = unitCtrl.signal;
      inspectorCol.replaceChildren(el("div", `正在加载记忆 ${shortId(unitId)}…`, "mi-empty-col"));
      try {
        const record = await callExplorer("get", { scope: activeScope, unit_id: unitId }, signal);
        if (signal.aborted || !isCurrent()) return;
        renderUnitRecordInto(inspectorCol, record, { fromQuestion });
      } catch (err) {
        if (!signal.aborted && isCurrent()) {
          inspectorCol.replaceChildren(el("div", `读取记忆详情失败：${err.message}`, "mi-empty-col is-error"));
        }
      }
    }

    // ---------- Logs Tab ----------
    async function readLogs(direction) {
      stopLogs();
      logCtrl = new AbortController();
      const signal = logCtrl.signal;
      const qp = new URLSearchParams();
      if (direction === "before" && logPageData) qp.set("before", logPageData.start);
      if (direction === "after" && logPageData) qp.set("after", logPageData.end);
      if (direction && logPageData) qp.set("file", logPageData.file_id);
      logEarlier.disabled = true;
      let delay = 2000;
      let retry = true;
      const storePart = activeStoreId || "logs-only";
      try {
        const res = await fetch(`/api/explorer/${encodeURIComponent(taskSel.value)}/${encodeURIComponent(storePart)}/logs?${qp}`, { signal });
        if (res.status === 404 || res.status === 405) {
          retry = false;
          throw new Error("当前任务尚无可读取的执行日志。");
        }
        const rawText = await res.text();
        let data = null;
        try { data = rawText ? JSON.parse(rawText) : null; } catch { data = null; }
        if (!res.ok) throw new Error(data?.error || `读取日志失败 (${res.status})`);
        if (!data) throw new Error("日志接口返回了非 JSON 内容");
        if (signal.aborted || !isCurrent()) return;

        const MAX_LOG_CHARS = 262144;
        const sameFile = logPageData?.file_id === data.file_id;
        const progressed = data.end > data.start;
        if (sameFile && direction === "before" && data.end === logPageData.start) {
          const prevH = logOutput.scrollHeight;
          const prevTop = logOutput.scrollTop;
          if (data.text) logOutput.prepend(document.createTextNode(data.text));
          if (logOutput.textContent.length > MAX_LOG_CHARS) {
            logOutput.textContent = logOutput.textContent.slice(0, MAX_LOG_CHARS);
          }
          logPageData.start = data.start;
          logOutput.scrollTop = prevTop + logOutput.scrollHeight - prevH;
        } else if (sameFile && direction === "after" && data.start === logPageData.end) {
          const atBottom = logOutput.scrollHeight - logOutput.scrollTop - logOutput.clientHeight < 24;
          if (data.text) logOutput.append(document.createTextNode(data.text));
          if (logOutput.textContent.length > MAX_LOG_CHARS) {
            logOutput.textContent = logOutput.textContent.slice(-MAX_LOG_CHARS);
          }
          logPageData.end = data.end;
          if (atBottom) logOutput.scrollTop = logOutput.scrollHeight;
        } else {
          const txt = data.text || "";
          logOutput.textContent = txt.length > MAX_LOG_CHARS ? txt.slice(-MAX_LOG_CHARS) : txt;
          logPageData = { ...data };
          logOutput.scrollTop = logOutput.scrollHeight;
        }
        const finished = data.task_active === false && logPageData.end >= data.size;
        logRange.textContent = data.size
          ? `${logPageData.start === 0 ? "从文件开头 · " : "可加载更早日志 · "}${(logPageData.end - logPageData.start).toLocaleString()} / ${data.size.toLocaleString()} 字节${finished ? "（任务已结束）" : ""}`
          : "日志为空。";
        if (logPageData.end < data.size && progressed) delay = 0;
        if (finished) {
          retry = false;
          followLogs = false;
          logFollowBtn.setAttribute("aria-pressed", "false");
        }
      } catch (err) {
        if (!signal.aborted && isCurrent()) logRange.textContent = err.message;
      } finally {
        if (!signal.aborted && isCurrent()) {
          logEarlier.disabled = !logPageData?.start;
          if (followLogs && retry) logTimer = setTimeout(() => readLogs("after"), delay);
        }
      }
    }

    // ---------- Live Diagnostics (ES Search / Redis / Elasticsearch / Milvus) ----------
    function renderDiagnosticView(mode) {
      diagPane.replaceChildren();
      if (!backendConfig || !activeScope) {
        diagPane.append(el("div", "当前存储后端未在线，无法使用底层实时诊断。", "mi-empty-col"));
        return;
      }
      if (mode === "search") {
        diagPane.innerHTML = `
          <div class="mi-diag-split">
            <div class="mi-list-col">
              <div class="mi-col-head">
                <div class="mi-col-head-row"><strong>ES 全文试查</strong><span class="muted">仅查在线 Elasticsearch L2 索引</span></div>
                <form id="mi-es-form" class="mi-rec-search-form">
                  <input id="mi-es-q" type="search" required placeholder="输入要试查的关键词…">
                  <input id="mi-es-k" type="number" min="1" max="50" value="10" class="mi-topk-inp" aria-label="Top K">
                  <button type="submit" class="btn-sm primary">试查</button>
                </form>
              </div>
              <div id="mi-es-hits" class="mi-col-scroll"><div class="mi-empty-col">输入关键词后点击试查。</div></div>
            </div>
            <div id="mi-es-detail" class="mi-inspector-col"><div class="mi-empty-col">点击左侧命中项查看详情。</div></div>
          </div>`;
        const form = diagPane.querySelector("#mi-es-form");
        const hitsEl = diagPane.querySelector("#mi-es-hits");
        const detEl = diagPane.querySelector("#mi-es-detail");
        form.onsubmit = async (ev) => {
          ev.preventDefault();
          const q = diagPane.querySelector("#mi-es-q").value.trim();
          const top_k = Number(diagPane.querySelector("#mi-es-k").value) || 10;
          if (!q) return;
          diagCtrl?.abort();
          diagDetCtrl?.abort();
          diagCtrl = new AbortController();
          const signal = diagCtrl.signal;
          hitsEl.replaceChildren(el("div", "正在试查…", "mi-empty-col"));
          try {
            const data = await callExplorer("search", { context: { scope: activeScope }, query: q, top_k, with_trajectory: true }, signal);
            if (signal.aborted || !isCurrent()) return;
            hitsEl.replaceChildren();
            if (!data.items?.length) {
              hitsEl.append(el("div", "无匹配结果。", "mi-empty-col"));
              return;
            }
            for (const h of data.items) {
              const b = el("button", "", "mi-rec-card");
              b.type = "button";
              b.append(
                el("div", h.abstract || h.overview || h.content || "（空内容）", "mi-rec-preview"),
                el("div", `${h.unit_id}${typeof h.score === "number" ? ` · 得分 ${h.score.toFixed(3)}` : ""}`, "muted"),
              );
              b.onclick = async () => {
                diagDetCtrl?.abort();
                diagDetCtrl = new AbortController();
                const dSignal = diagDetCtrl.signal;
                detEl.replaceChildren(el("div", "正在读取记忆…", "mi-empty-col"));
                try {
                  const rec = await callExplorer("get", { scope: activeScope, unit_id: h.unit_id }, dSignal);
                  if (dSignal.aborted || !isCurrent()) return;
                  renderUnitRecordInto(detEl, rec);
                } catch (e) {
                  if (!dSignal.aborted && isCurrent()) detEl.replaceChildren(el("div", e.message, "mi-empty-col is-error"));
                }
              };
              hitsEl.append(b);
            }
          } catch (err) {
            if (!signal.aborted && isCurrent()) hitsEl.replaceChildren(el("div", err.message, "mi-empty-col is-error"));
          }
        };
        return;
      }

      // Redis / Elasticsearch / Milvus browser
      const [title, , placeholder, action] = BACKEND_LABELS[mode];
      const scopeStr = `${activeScope.org}/${activeScope.user}`;
      diagPane.innerHTML = `
        <div class="mi-diag-split">
          <div class="mi-list-col">
            <div class="mi-col-head">
              <div class="mi-col-head-row">
                <strong>${escapeHTML(title)}</strong>
                ${mode !== "redis" ? `<select id="mi-bk-layer" class="mi-tier-select" aria-label="索引层级"><option value="0">L0 摘要</option><option value="1">L1 概览</option><option value="2" selected>L2 正文</option></select>` : ""}
              </div>
              <form id="mi-bk-form" class="mi-rec-search-form">
                <input id="mi-bk-q" type="search" placeholder="${escapeHTML(placeholder)}">
                <button type="submit" class="btn-sm primary">${escapeHTML(action)}</button>
              </form>
            </div>
            <div id="mi-bk-rows" class="mi-col-scroll"></div>
            <div id="mi-bk-pager" class="mi-pager"></div>
          </div>
          <div id="mi-bk-detail" class="mi-inspector-col"><div class="mi-empty-col">点击左侧记录 ID 查看原始存储内容。</div></div>
        </div>`;
      const rowsEl = diagPane.querySelector("#mi-bk-rows");
      const pagerEl = diagPane.querySelector("#mi-bk-pager");
      const detEl = diagPane.querySelector("#mi-bk-detail");
      const layerSel = diagPane.querySelector("#mi-bk-layer");
      let bkPage = 0;

      async function loadBk(page) {
        diagCtrl?.abort();
        diagDetCtrl?.abort();
        diagCtrl = new AbortController();
        const signal = diagCtrl.signal;
        rowsEl.replaceChildren(el("div", `正在读取 ${BACKEND_NAMES[mode]}…`, "mi-empty-col"));
        const payload = {
          offset: page * RECORD_PAGE_SIZE,
          query: diagPane.querySelector("#mi-bk-q").value.trim(),
          scope: scopeStr,
        };
        if (layerSel) payload.layer = Number(layerSel.value);
        try {
          const data = await callExplorer(mode, payload, signal);
          if (signal.aborted || !isCurrent()) return;
          bkPage = page;
          rowsEl.replaceChildren();
          if (!data.items?.length) {
            rowsEl.append(el("div", "没有匹配的存储记录。", "mi-empty-col"));
          } else {
            for (const item of data.items) {
              const b = el("button", "", "mi-rec-card");
              b.type = "button";
              b.append(el("code", item.id), item.score != null ? el("span", `得分 ${item.score.toFixed(3)}`, "muted") : "");
              b.onclick = async () => {
                diagDetCtrl?.abort();
                diagDetCtrl = new AbortController();
                const dSignal = diagDetCtrl.signal;
                detEl.replaceChildren(el("div", `正在读取 ${item.id}…`, "mi-empty-col"));
                try {
                  const p = { id: item.id, scope: scopeStr };
                  if (layerSel) p.layer = Number(layerSel.value);
                  const rec = await callExplorer(mode, p, dSignal);
                  if (dSignal.aborted || !isCurrent()) return;
                  let val = rec.text || "";
                  if (!rec.truncated) {
                    try { val = JSON.stringify(JSON.parse(val), null, 2); } catch { /* plain text */ }
                  }
                  detEl.replaceChildren(
                    el("div", `${rec.key}${rec.truncated ? " · 前 64 KiB" : ""}`, "mi-diag-det-head"),
                    el("pre", val, "mi-pre mi-pre-pad"),
                  );
                } catch (e) {
                  if (!dSignal.aborted && isCurrent()) detEl.replaceChildren(el("div", e.message, "mi-empty-col is-error"));
                }
              };
              rowsEl.append(b);
            }
          }
          pagerEl.replaceChildren(el("span", mode === "milvus" ? `第 ${page + 1} 页` : `共 ${data.count} 条 · 第 ${page + 1} 页`, "muted"));
          const btns = el("div", "", "mi-pager-btns");
          const prev = el("button", "‹");
          prev.type = "button";
          prev.disabled = page === 0;
          prev.onclick = () => loadBk(page - 1);
          const next = el("button", "›");
          next.type = "button";
          next.disabled = data.next === null;
          next.onclick = () => loadBk(page + 1);
          btns.append(prev, next);
          pagerEl.append(btns);
        } catch (err) {
          if (!signal.aborted && isCurrent()) rowsEl.replaceChildren(el("div", err.message, "mi-empty-col is-error"));
        }
      }
      diagPane.querySelector("#mi-bk-form").onsubmit = (ev) => { ev.preventDefault(); loadBk(0); };
      if (layerSel) layerSel.onchange = () => loadBk(0);
      loadBk(0);
    }

    // ---------- Sample Selection & Loading ----------
    async function selectStore(storeId, { wantedQuery = "", wantedUnit = "", wantedTab = "" } = {}) {
      stopLogs();
      sampleCtrl?.abort();
      listCtrl?.abort();
      unitCtrl?.abort();
      diagCtrl?.abort();
      diagDetCtrl?.abort();
      sampleCtrl = new AbortController();
      const signal = sampleCtrl.signal;

      activeStoreId = storeId || "";
      activeScope = null;
      backendConfig = null;
      sampleQuestions = null;
      recordData = null;
      recordQuery = "";
      recordTier = "";
      recordOffset = 0;
      recordScopeMode = "all";
      selectedRecordId = wantedUnit || "";
      verifyCtx = null;
      rightUnitContext = null;
      qFilter = "all";
      qSearch = "";
      qPage = 0;
      activeQueryId = wantedQuery || "";
      logPageData = null;
      followLogs = true;
      logFollowBtn.setAttribute("aria-pressed", "true");
      renderRail();
      renderContextStrip();
      syncUrl();

      if (!activeStoreId) {
        badgeQ.hidden = true;
        badgeR.hidden = true;
        renderModeAndDiagnostics();
        switchTab("logs");
        return;
      }

      listCol.replaceChildren(el("div", "正在加载样本数据…", "mi-empty-col"));
      inspectorCol.replaceChildren(el("div", "正在读取详情…", "mi-empty-col"));

      try {
        const binfo = await callExplorer("backends", {}, signal);
        if (signal.aborted || !isCurrent()) return;
        backendConfig = binfo;
        activeScope = binfo.scope;
        renderModeAndDiagnostics();

        const qdata = await callExplorer("questions", { scope: activeScope }, signal);
        if (signal.aborted || !isCurrent()) return;
        sampleQuestions = qdata;

        badgeQ.textContent = qdata.failed_count > 0 ? `${qdata.failed_count} 错 / ${qdata.count}` : String(qdata.count);
        badgeQ.hidden = false;
        if (typeof qdata.snapshot_unit_count === "number") {
          badgeR.textContent = String(qdata.snapshot_unit_count);
          badgeR.hidden = false;
        }

        if (wantedQuery && qdata.items?.some((q) => q.query_id === wantedQuery)) {
          activeQueryId = wantedQuery;
          const idx = qdata.items.findIndex((q) => q.query_id === wantedQuery);
          qPage = idx >= 0 ? Math.floor(idx / QUESTION_PAGE_SIZE) : 0;
        } else if (qdata.items?.length) {
          const firstFailed = qdata.items.find((q) => q.failed);
          activeQueryId = (firstFailed || qdata.items[0]).query_id;
        }
        renderContextStrip();
        if (railMode === "questions") renderRail();

        if (wantedTab === "logs") {
          switchTab("logs");
        } else if (wantedUnit) {
          activeTab = "records";
          updateTabButtons();
          renderRecordsMiddleShell();
          await loadRecords(0, { preferredUnitId: wantedUnit });
        } else if (wantedTab === "records" || (!wantedQuery && (!qdata.items || qdata.items.length === 0))) {
          switchTab("records", { resetOffset: true, autoSelectFirst: true });
        } else if (railMode === "questions" || (qdata.items && qdata.items.length <= 1)) {
          // Default to recalled memories for the focused question when available (cuts text noise & stays relevant)
          const activeQObj = (qdata.items || []).find((q) => q.query_id === activeQueryId) || null;
          recordScopeMode = (activeQObj?.retrieved_contexts?.length || 0) > 0 ? "recalled" : "all";
          switchTab("records", { resetOffset: true, keepQuestionOnRight: true });
        } else {
          switchTab("questions");
        }
      } catch (err) {
        if (!signal.aborted && isCurrent()) {
          listCol.replaceChildren(el("div", `加载样本失败：${err.message}`, "mi-empty-col is-error"));
          inspectorCol.replaceChildren(el("div", "请重试或选择其他对话样本。", "mi-empty-col"));
        }
      }
    }

    async function loadTask(wantedStore, wantedHistory, wantedQuery, wantedUnit, wantedTab) {
      resetTaskState();
      followLogs = true;
      logFollowBtn.setAttribute("aria-pressed", "true");
      const source = taskSel.value;
      const isMcp = source === "mcp";
      mcpHost.hidden = !isMcp;
      bodyEl.hidden = isMcp;
      if (isMcp) {
        modePill.className = "mi-mode-pill is-live";
        modePill.textContent = "● MCP 实时模式";
        modePill.title = "已连接本机 MCP 运行时";
        reportLink.hidden = true;
        mcpHost.innerHTML = `<iframe class="mi-mcp-frame" title="本机 MCP 记忆检视器" src="/explorer?task=mcp"></iframe>`;
        syncUrl();
        return;
      }
      mcpHost.replaceChildren();

      allStores = [];
      allQuestionsIndex = [];
      allDatasets = [];
      railPage = 0;
      railSearch.value = "";
      railFailedOnly.checked = false;
      reportLink.hidden = true;
      contextStrip.hidden = true;
      railDataset.innerHTML = `<option value="">全部数据集</option>`;
      railList.innerHTML = `<div class="mi-empty-rail">正在加载全部题目与对话样本…</div>`;
      railPager.hidden = true;
      listCol.replaceChildren(el("div", "正在加载任务样本索引…", "mi-empty-col"));
      inspectorCol.replaceChildren(el("div", "请选择题目或对话样本查看详情。", "mi-empty-col"));

      try {
        const qCacheKey = `explorer-q:${source}`;
        const taskEntry = entryById.get(source);
        const isRunningTask = taskEntry?.status === "running" || taskEntry?.status === "queued";
        const cachedQ = typeof readViewCache === "function" ? readViewCache(qCacheKey) : null;
        let data = null;
        if (cachedQ && (!isRunningTask || Date.now() - cachedQ.at < 8000)) {
          data = cachedQ.value;
          if (isRunningTask) {
            api(`/api/explorer/${encodeURIComponent(source)}/questions`)
              .then((fresh) => {
                if (typeof writeViewCache === "function") writeViewCache(qCacheKey, fresh);
              })
              .catch(() => {});
          }
        } else {
          data = await api(`/api/explorer/${encodeURIComponent(source)}/questions`);
          if (!isCurrent() || taskSel.value !== source) return;
          if (typeof writeViewCache === "function") writeViewCache(qCacheKey, data);
        }
        if (!isCurrent() || taskSel.value !== source) return;
        if (data.has_report_html || data.has_report) {
          reportLink.href = `/reports/${encodeURIComponent(source)}/daily_eval_report.html`;
          reportLink.hidden = false;
        }
        allStores = (data.stores || []).slice().sort((a, b) => {
          const ai = a.report_indices?.[0] ?? 999999;
          const bi = b.report_indices?.[0] ?? 999999;
          if (ai !== bi) return ai - bi;
          return (a.sample ?? 0) - (b.sample ?? 0);
        });
        allQuestionsIndex = data.items || [];
        storeQuestionsBlob = new Map();
        for (const q of allQuestionsIndex) {
          if (!q.store_id) continue;
          const prev = storeQuestionsBlob.get(q.store_id) || "";
          storeQuestionsBlob.set(q.store_id, `${prev} #${q.index} ${q.query_id} ${q.question} ${q.diagnosis_label}`);
        }
        allDatasets = data.datasets || [];
        railMode = allQuestionsIndex.length > 0 ? "questions" : "stores";
        renderRailDatasetOptions();

        let targetStore = "";
        let targetQuery = wantedQuery || "";
        let targetUnit = wantedUnit || "";
        let deepMissed = false;

        if (targetQuery) {
          const mq = allQuestionsIndex.find((q) => q.query_id === targetQuery);
          if (mq?.store_id) targetStore = mq.store_id;
        }
        if (!targetStore && wantedStore && allStores.some((s) => s.id === wantedStore)) {
          targetStore = wantedStore;
        } else if (!targetStore && wantedHistory) {
          const byHist = allStores.find((s) => s.name === wantedHistory);
          if (byHist) targetStore = byHist.id;
        }
        if (!targetStore && (wantedStore || wantedHistory || wantedQuery)) {
          deepMissed = true;
          targetQuery = "";
          targetUnit = "";
        }
        if (!targetStore) {
          const firstWithSnap = allQuestionsIndex.find((q) => q.has_snapshot && q.failed)
            || allQuestionsIndex.find((q) => q.has_snapshot);
          if (firstWithSnap) {
            targetStore = firstWithSnap.store_id;
            targetQuery = firstWithSnap.query_id;
          } else if (allStores.length) {
            targetStore = allStores[0].id;
          }
        }

        if (railMode === "questions") {
          const qIdx = allQuestionsIndex.findIndex((q) => q.query_id === targetQuery && (!targetStore || q.store_id === targetStore));
          railPage = qIdx >= 0 ? Math.floor(qIdx / SAMPLE_PAGE_SIZE) : 0;
        } else {
          const idx = allStores.findIndex((s) => s.id === targetStore);
          railPage = idx >= 0 ? Math.floor(idx / SAMPLE_PAGE_SIZE) : 0;
        }
        renderRail();

        if (deepMissed) {
          notify(`未在当前任务中找到指定历史快照（${wantedHistory || wantedQuery || wantedStore}），已切换至可用样本`);
        }
        await selectStore(targetStore, { wantedQuery: targetQuery, wantedUnit: targetUnit, wantedTab });
      } catch (err) {
        if (isCurrent() && taskSel.value === source) {
          railList.innerHTML = `<div class="mi-empty-rail">${escapeHTML(err.message)}</div>`;
          listCol.replaceChildren(el("div", err.message, "mi-empty-col is-error"));
        }
      }
    }

    function focusQuestionInCurrentStore(qid) {
      activeQueryId = qid;
      rightUnitContext = null;
      selectedRecordId = "";
      const focusedObj = (sampleQuestions?.items || []).find((q) => q.query_id === qid) || null;
      const fellBackToAll = recordScopeMode === "recalled" && !(focusedObj?.retrieved_contexts?.length);
      if (fellBackToAll) {
        recordScopeMode = "all";
      }
      const visible = filteredSampleQuestions();
      const qIdx = visible.findIndex((q) => q.query_id === qid);
      if (qIdx >= 0) {
        qPage = Math.floor(qIdx / QUESTION_PAGE_SIZE);
      } else if (qFilter !== "all" || qSearch) {
        qFilter = "all";
        qSearch = "";
        const allItems = sampleQuestions?.items || [];
        const rawIdx = allItems.findIndex((q) => q.query_id === qid);
        qPage = rawIdx >= 0 ? Math.floor(rawIdx / QUESTION_PAGE_SIZE) : 0;
        if (activeTab === "questions") renderQuestionsMiddleShell();
      }
      if (activeTab === "questions") {
        renderQuestionsListItems();
        renderQuestionsRight();
      } else if (activeTab === "records") {
        renderRecordsMiddleShell();
        if (fellBackToAll && (!recordData || recordQuery)) {
          loadRecords(0, { preserveRight: true });
        } else {
          renderRecordListItems();
        }
        renderQuestionsRight();
      } else {
        switchTab("records", { keepQuestionOnRight: true });
      }
      renderContextStrip();
      renderRail();
      syncUrl();
    }

    // Event bindings
    taskSel.onchange = () => loadTask(null, null, "", "", "");
    railSearch.oninput = () => { railPage = 0; renderRail(); };
    railDataset.onchange = () => { railPage = 0; renderRail(); };
    railFailedOnly.onchange = () => { railPage = 0; renderRail(); };
    railModeEl.onclick = (ev) => {
      const b = ev.target.closest("[data-rail-mode]");
      if (!b || b.disabled) return;
      railMode = b.dataset.railMode;
      railPage = 0;
      railList.scrollTop = 0;
      renderRailDatasetOptions();
      renderRail();
    };
    railList.onclick = (ev) => {
      const btnItem = ev.target.closest("[data-store-id]");
      if (!btnItem) return;
      const sid = btnItem.dataset.storeId;
      const qid = btnItem.dataset.queryId || "";
      if (!sid && qid) {
        resetTaskState();
        const missingQ = allQuestionsIndex.find((q) => q.query_id === qid) || { index: btnItem.dataset.qIndex || "?", query_id: qid, history_id: "" };
        activeStoreId = "";
        activeScope = null;
        backendConfig = null;
        sampleQuestions = null;
        recordData = null;
        verifyCtx = null;
        selectedRecordId = "";
        rightUnitContext = null;
        activeQueryId = qid;
        badgeQ.hidden = true;
        badgeR.hidden = true;
        renderModeAndDiagnostics();
        activeTab = "records";
        updateTabButtons();
        renderRail();
        renderContextStrip(missingQ);
        listCol.replaceChildren(el("div", "该题目所属对话样本建库失败，无持久化记忆快照。", "mi-empty-col"));
        inspectorCol.replaceChildren();
        const head = el("div", "", "mi-insp-head");
        const tags = el("div", "", "mi-insp-tags");
        if (missingQ.index) tags.append(el("span", `报告 #${missingQ.index}`, "mi-badge is-accent"));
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
        inspectorCol.append(head, body);
        syncUrl();
        notify(`报告 #${missingQ.index || "?"} 所属样本建库失败，无记忆快照`);
        return;
      }
      if (sid && sid !== activeStoreId) {
        selectStore(sid, { wantedQuery: qid });
      } else if (qid) {
        focusQuestionInCurrentStore(qid);
      }
    };
    railPager.onclick = (ev) => {
      const b = ev.target.closest("[data-rail-page]");
      if (!b || b.disabled) return;
      railPage = Number(b.dataset.railPage) || 0;
      railList.scrollTop = 0;
      renderRail();
    };
    main.querySelectorAll("[data-mi-tab]").forEach((b) => {
      b.onclick = () => {
        const next = b.dataset.miTab;
        if (next === activeTab) return;
        switchTab(next, { autoSelectFirst: next === "records" });
      };
    });
    logEarlier.onclick = () => readLogs("before");
    logFollowBtn.onclick = () => {
      followLogs = !followLogs;
      logFollowBtn.setAttribute("aria-pressed", String(followLogs));
      if (followLogs) readLogs("after");
      else clearTimeout(logTimer);
    };

    const initialTab = params.get("tab") || (location.hash.endsWith("#logs") ? "logs" : "");
    // Kick off async load after returning cleanup immediately so navigating away mid-load still cleans up!
    void loadTask(params.get("store"), params.get("history"), params.get("query"), params.get("unit"), initialTab);
    return cleanup;
  }

  window.mountMemoryInspector = mountMemoryInspector;
})();
