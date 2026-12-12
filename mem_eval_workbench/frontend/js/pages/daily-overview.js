// Official main-branch Daily Evaluation Trend & Baseline Archive page (#/daily).
import { api } from "../core/api.js";
import { readViewCache, writeViewCache } from "../core/cache.js";
import { btn, empty } from "../core/dom.js";
import { escapeHTML, fmtBatchTime, fmtMs, fmtNum, fmtSec, percent } from "../core/format.js";
import { getMain, state } from "../core/state.js";

export async function dailyPage(gen, query, opts = {}) {
  const main = getMain();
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
    if (gen !== state.generation) return;
    writeViewCache("daily-reports", catalog);
  }
  if (gen !== state.generation) return;
  if (usedCacheSig !== null) {
    api("/api/daily-reports?official_only=1")
      .then((freshCatalog) => {
        if (gen !== state.generation) return;
        const nextEntry = writeViewCache("daily-reports", freshCatalog);
        if (nextEntry.sig === usedCacheSig) return;
        const y = window.scrollY;
        dailyPage(gen, query, { prefetched: freshCatalog, fresh: true }).then(() => {
          if (gen === state.generation) window.scrollTo(0, y);
        });
      })
      .catch(() => {});
  }

  const days = catalog.days || [];
  const allKeys = new Set();
  for (const d of days) for (const r of d.runs || []) allKeys.add(r.run_dir);
  for (const key of state.selectedDailyDiff) if (!allKeys.has(key)) state.selectedDailyDiff.delete(key);

  const totalRuns = days.reduce((n, d) => n + (d.runs || []).length, 0);
  const latestDate = days[0]?.date || "";
  const params = new URLSearchParams(query || "");
  const initialTab = params.get("tab") === "archive" || !catalog.has_trend ? "archive" : "trend";
  const latestLabel = fmtBatchTime(latestDate);
  const subTitle = days.length
    ? `仅展示官方主干 mem2.0 正式每日例行 · ${days.length} 个正式批次 · ${totalRuns} 份报告 · 最新 ${latestLabel}`
    : "仅展示官方主干 mem2.0 正式每日例行，当前暂无正式归档";

  main.innerHTML = `<div class="head daily-head">
       <div>
         <h1>日评趋势</h1>
         <small title="日评归档目录：${escapeHTML(catalog.reports_dir)}">${escapeHTML(subTitle)}</small>
       </div>
       <div class="actions">
         <a class="btn" href="#/tasks?schedule=1">例行计划设置</a>
         <div class="daily-tabs" role="tablist" aria-label="日评视图">
           <button type="button" role="tab" data-daily-tab="trend" aria-selected="${initialTab === "trend"}">跨天趋势</button>
           <button type="button" role="tab" data-daily-tab="archive" aria-selected="${initialTab === "archive"}">正式日评基线 <span class="tab-count">${totalRuns}</span></button>
         </div>
       </div>
     </div>
     <div id="daily-pane-trend"${initialTab === "trend" ? "" : " hidden"}>
       ${
         catalog.has_trend && days.length
           ? '<iframe id="daily-trend-frame" class="daily-trend-frame" title="官方主干跨天趋势看板" src="/daily-reports/daily-trend.html?embed=1"></iframe>'
           : empty("尚未生成官方主干跨天趋势看板", btn("#/tasks?schedule=1", "前往任务管理设置例行计划"))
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
    state.dailyResizeListener = (ev) => {
      if (ev.source !== trendFrame.contentWindow) return;
      if (ev.origin !== "null" && ev.origin !== location.origin) return;
      if (!ev.data || ev.data.type !== "mem-eval-daily-trend-height") return;
      const h = Number(ev.data.height);
      if (Number.isFinite(h) && h > 0) trendFrame.style.height = `${Math.max(520, Math.ceil(h))}px`;
    };
    window.addEventListener("message", state.dailyResizeListener);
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
    const picked = [...state.selectedDailyDiff];
    for (const box of batchesEl.querySelectorAll("[data-daily-diff]")) {
      const key = box.dataset.dailyDiff;
      box.checked = state.selectedDailyDiff.has(key);
      box.disabled = !box.checked && picked.length === 2;
      box.closest("tr").classList.toggle("selected-task", box.checked);
    }
    diffBtn.disabled = picked.length !== 2;
    diffClear.hidden = picked.length === 0;
    diffCnt.textContent = picked.length ? `已选 ${picked.length}/2 · 先选为基线` : "勾选任意 2 份可跨日 Diff";
  }

  function renderBatches() {
    if (!days.length) {
      batchesEl.innerHTML = empty("尚无官方主干正式日评", btn("#/tasks?schedule=1", "前往任务管理设置例行计划"));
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
      batchesEl.innerHTML = empty("没有匹配的正式日评报告", "请调整筛选关键词后重试。");
      syncDailyDiff();
      return;
    }
    batchesEl.innerHTML = filtered
      .map(({ day, runs }) => {
        const isOpen = q ? " open" : "";
        const headLinks = `<span class="daily-batch-actions"><a href="#/suite/${encodeURIComponent(day.date)}">查看完整批次 →</a>${
          day.has_summary ? `<a href="/daily-reports/${encodeURIComponent(day.date)}/daily-summary.html" target="_blank" rel="noopener noreferrer">当日汇总对比 ↗</a>` : ""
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
  renderBatches();
}
