// Daily and weekly trends have separate baselines, archives, URLs, and caches.
import { api } from "../core/api.js";
import { readViewCache, writeViewCache } from "../core/cache.js";
import { btn, empty } from "../core/dom.js";
import { escapeHTML, fmtBatchTime, fmtMs, fmtNum, fmtSec, percent } from "../core/format.js";
import { getMain, state } from "../core/state.js";

export async function dailyPage(gen, query, opts = {}) {
  const main = getMain();
  const params = new URLSearchParams(query || "");
  const weekly = params.get("period") === "weekly";
  const period = weekly ? "weekly" : "daily";
  const label = weekly ? "LoCoMo 周评" : "正式日评";
  const cacheKey = "daily-reports:" + period;
  const catalogUrl = "/api/daily-reports?period=" + period;
  const urlFor = (scope, archive) => {
    const search = new URLSearchParams();
    if (scope === "weekly") search.set("period", scope);
    if (archive) search.set("tab", "archive");
    return "#/daily" + (search.size ? "?" + search : "");
  };
  if (gen !== state.generation) return;
  const cached = opts.fresh ? null : readViewCache(cacheKey);
  let catalog = opts.prefetched || cached?.value;
  let days = [];
  const initialTab = params.get("tab") === "archive" ? "archive" : "trend";
  const periodCopy = weekly ? "LoCoMo 全量" : "官方主干 mem2.0";

  main.innerHTML = `<div class="head daily-head">
       <div>
         <div class="trend-heading">
           <h1>评测趋势</h1>
           <nav class="daily-tabs" aria-label="评测周期">
             <a href="${urlFor("daily", initialTab === "archive")}"${weekly ? "" : ' aria-current="page"'}>日评</a>
             <a href="${urlFor("weekly", initialTab === "archive")}"${weekly ? ' aria-current="page"' : ""}>周评</a>
           </nav>
         </div>
         <small>${periodCopy} · 正在加载报告目录…</small>
       </div>
       <div class="actions">
         <a class="btn" href="#/tasks?schedule=1">定时评测</a>
         <div class="daily-tabs" role="tablist" aria-label="趋势视图">
           <button type="button" role="tab" data-daily-tab="trend" aria-selected="${initialTab === "trend"}">趋势图</button>
           <button type="button" role="tab" data-daily-tab="archive" aria-selected="${initialTab === "archive"}">报告归档 <span class="tab-count">…</span></button>
         </div>
       </div>
     </div>
     <div id="daily-pane-trend"${initialTab === "trend" ? "" : " hidden"}>
       <div role="status" id="daily-chart-status">正在加载${label}趋势图…</div>
       <iframe id="daily-trend-frame" class="daily-trend-frame" title="${label}趋势图" data-src="/daily-reports/daily-trend.html?embed=1&amp;period=${period}"></iframe>
     </div>
     <div id="daily-pane-archive"${initialTab === "archive" ? "" : " hidden"}>
       <section class="panel">
         <div class="rowhead">
           <h2>${label}报告</h2>
           <div class="toolbar">
             <input type="search" id="daily-search" aria-label="筛选${label}" placeholder="筛选批次日期、对象或 commit">
             <span id="daily-diff-count" class="compare-count" aria-live="polite"></span>
             <button type="button" id="daily-diff-clear" hidden>清空</button>
             <button type="button" id="daily-diff-btn" class="primary" disabled>配对 Diff ↗</button>
           </div>
         </div>
         <div id="daily-batches">正在加载报告目录…</div>
         <p class="daily-foot">对比实验和冒烟批次请前往 <a href="#/tasks">任务管理</a> 查看与配对 Diff。</p>
       </section>
     </div>`;

  const paneTrend = main.querySelector("#daily-pane-trend");
  const paneArchive = main.querySelector("#daily-pane-archive");
  const trendFrame = main.querySelector("#daily-trend-frame");
  if (state.dailyResizeListener) window.removeEventListener("message", state.dailyResizeListener);
  const chartStatus = main.querySelector("#daily-chart-status");
  trendFrame.onload = () => {
    if (trendFrame.hasAttribute("src") && !trendFrame.hidden) chartStatus.hidden = true;
  };
  if (trendFrame) {
    state.dailyResizeListener = (ev) => {
      if (ev.source !== trendFrame.contentWindow) return;
      if (ev.origin !== "null" && ev.origin !== location.origin) return;
      if (!ev.data || ev.data.type !== "mem-eval-daily-trend-height") return;
      const h = Number(ev.data.height);
      if (Number.isFinite(h) && h > 0) trendFrame.style.height = `${Math.max(520, Math.ceil(h))}px`;
    };
    window.addEventListener("message", state.dailyResizeListener);
  }
  function loadTab(target) {
    if (target === "trend" && !trendFrame.hidden && !trendFrame.hasAttribute("src")) trendFrame.src = trendFrame.dataset.src;
    if (target === "archive" && catalog && !batchesEl.childElementCount) renderBatches();
  }
  main.querySelectorAll("[data-daily-tab]").forEach((b) => {
    b.onclick = () => {
      const target = b.dataset.dailyTab;
      main.querySelectorAll("[data-daily-tab]").forEach((x) => x.setAttribute("aria-selected", String(x === b)));
      paneTrend.hidden = target !== "trend";
      paneArchive.hidden = target !== "archive";
      loadTab(target);
      main.querySelectorAll(".trend-heading a").forEach((link, index) => {
        link.href = urlFor(index ? "weekly" : "daily", target === "archive");
      });
      history.replaceState(null, "", urlFor(period, target === "archive"));
    };
  });

  const batchesEl = main.querySelector("#daily-batches");
  const searchEl = main.querySelector("#daily-search");
  const diffBtn = main.querySelector("#daily-diff-btn");
  const diffClear = main.querySelector("#daily-diff-clear");
  const diffCnt = main.querySelector("#daily-diff-count");

  function syncDailyDiff() {
    const picked = [...state.selectedDailyDiff];
    for (const box of batchesEl.querySelectorAll("[data-daily-diff]")) {
      const key = box.dataset.dailyDiff;
      box.checked = state.selectedDailyDiff.has(key);
      box.disabled = !box.checked && picked.length === 2;
      box.closest("tr").classList.toggle("selected-task", box.checked);
    }
    diffBtn.disabled = picked.length !== 2;
    diffClear.hidden = picked.length === 0;
    diffCnt.textContent = picked.length ? `已选 ${picked.length}/2 · 先选为基线` : "勾选任意 2 份可配对 Diff";
  }

  function renderBatches() {
    if (!days.length) {
      batchesEl.innerHTML = empty(`尚无${label}报告`, btn("#/tasks?schedule=1", "设置定时评测"));
      syncDailyDiff();
      return;
    }
    const q = (searchEl.value || "").trim().toLowerCase();
    const filtered = days
      .map((day) => {
        const dayMatch = q && String(day.date || "").toLowerCase().includes(q);
        const runs = (day.runs || []).filter((r) => {
          if (!q || dayMatch) return true;
          return [r.date, r.run_name, r.subject_name, r.config_group, r.commit, r.selection_key]
            .filter(Boolean)
            .join(" ")
            .toLowerCase()
            .includes(q);
        });
        return { day, runs };
      })
      .filter((entry) => entry.runs.length > 0);
    if (!filtered.length) {
      batchesEl.innerHTML = empty(`没有匹配的${label}报告`, "请调整筛选关键词后重试。");
      syncDailyDiff();
      return;
    }
    batchesEl.innerHTML = filtered
      .map(({ day, runs }) => {
        const isOpen = q ? " open" : "";
        const headLinks = `<span class="daily-batch-actions"><a href="#/suite/${encodeURIComponent(day.date)}">查看完整批次 →</a>${
          day.has_summary ? `<a href="/daily-reports/${encodeURIComponent(day.date)}/daily-summary.html" target="_blank" rel="noopener noreferrer">批次汇总对比 ↗</a>` : ""
        }</span>`;
        const primaryRun =
          runs.find((r) => r.subject_id === "agent_memory" && r.config_group === "baseline_top50" && r.score != null) ||
          runs.find((r) => r.score != null);
        const primaryScoreChip = primaryRun ? `<span class="badge succeeded">主基线 ${percent(primaryRun.score)}</span>` : "";
        const rowsHtml = runs
          .map((r) => {
            const rUrl = `/daily-reports/${encodeURIComponent(r.date)}/${encodeURIComponent(r.run_name)}/daily_eval_report.html`;
            const tokTxt =
              r.llm_logical_tokens != null && r.llm_logical_tokens !== r.llm_total_tokens
                ? `${fmtNum(r.llm_total_tokens)} / ${fmtNum(r.llm_logical_tokens)}`
                : fmtNum(r.llm_total_tokens);
            return `<tr>
              <td><div class="task-entry"><label class="compare-choice"><input type="checkbox" data-daily-diff="${escapeHTML(r.run_dir)}" aria-label="选择${label} ${escapeHTML(r.run_dir)}"></label>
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

  function applyCatalog(next) {
    catalog = next;
    days = catalog.days || [];
    const keys = new Set(days.flatMap(day => (day.runs || []).map(run => run.run_dir)));
    for (const key of state.selectedDailyDiff) if (!keys.has(key)) state.selectedDailyDiff.delete(key);
    const latest = fmtBatchTime(days[0]?.date || "").slice(0, 16);
    main.querySelector(".daily-head small").textContent = days.length
      ? `${periodCopy} · ${days.length} 个批次 · 最新 ${latest}`
      : `${periodCopy} · 暂无报告`;
    main.querySelector(".daily-head .tab-count").textContent = days.reduce((n, day) => n + (day.runs || []).length, 0);
    const wasHidden = trendFrame.hidden;
    trendFrame.hidden = !catalog.has_trend || !days.length;
    if (trendFrame.hidden) {
      chartStatus.innerHTML = empty(`暂无${label}趋势数据`, btn("#/tasks?schedule=1", "设置定时评测"));
      chartStatus.hidden = false;
    } else if (wasHidden) {
      chartStatus.textContent = `正在加载${label}趋势图…`;
    }
    if (!paneArchive.hidden || batchesEl.childElementCount) renderBatches();
    if (!paneTrend.hidden) loadTab("trend");
  }

  searchEl.oninput = () => { if (catalog) renderBatches(); };
  batchesEl.onchange = ({ target }) => {
    if (!target.matches("[data-daily-diff]")) return;
    const key = target.dataset.dailyDiff;
    if (target.checked && state.selectedDailyDiff.size < 2) state.selectedDailyDiff.add(key);
    else state.selectedDailyDiff.delete(key);
    syncDailyDiff();
  };
  diffClear.onclick = () => { state.selectedDailyDiff.clear(); syncDailyDiff(); };
  diffBtn.onclick = () => {
    if (state.selectedDailyDiff.size === 2) {
      const [a, b] = [...state.selectedDailyDiff];
      window.open(`/daily-diffs/${a}/${b}`, "_blank", "noopener,noreferrer");
    }
  };
  // The chart has its own endpoint. Mount it immediately and keep its document
  // (including metric and legend selections) when the archive response arrives.
  if (catalog) applyCatalog(catalog);
  else loadTab(initialTab);
  if (opts.prefetched) return;
  try {
    const fresh = await api(catalogUrl);
    if (gen !== state.generation) return;
    if (writeViewCache(cacheKey, fresh).sig !== cached?.sig) applyCatalog(fresh);
  } catch (error) {
    if (catalog || gen !== state.generation || error.name === "AbortError") return;
    main.querySelector(".daily-head small").textContent = `${periodCopy} · 报告目录加载失败`;
    batchesEl.textContent = error.message;
    main.querySelector(".daily-head .tab-count").textContent = "—";
  }
}
