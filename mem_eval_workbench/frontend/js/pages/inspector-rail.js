// Task picker popover, left rail (questions / stores), and context strip for Memory Inspector.
import { el } from "../core/dom.js";
import { escapeHTML } from "../core/format.js";
import { fmtBatchHeader, parseReportIndexQuery, SAMPLE_PAGE_SIZE } from "./inspector-helpers.js";

function statusBadgeCls(status) {
  if (status === "running") return "is-live";
  if (status === "succeeded") return "is-pass";
  if (status === "failed" || status === "interrupted") return "is-fail";
  return "";
}

export function initTaskPicker({ dom, taskEntries, entryById, onSelectTask }) {
  const { taskSel, taskTrigger, taskPopover, taskSearch, taskFilters, taskList } = dom;
  let taskPopFilter = "all";

  function renderTaskTrigger() {
    const cur = entryById.get(taskSel.value) || taskEntries[0];
    if (!cur) return;
    const summaryParts = [cur.timeTxt, cur.metricTxt, cur.id !== "mcp" ? `#${cur.id.slice(0, 8)}` : ""].filter(Boolean);
    taskTrigger.title = `${cur.name} · ${cur.kind} · ${cur.metaLine}`;
    taskTrigger.innerHTML = `<span class="mi-tt-main">
      <strong class="mi-tt-name">${escapeHTML(cur.name)}</strong>
      <span class="mi-tt-kind">${escapeHTML(cur.kind)}</span>
      ${cur.statusLabel ? `<span class="mi-badge ${statusBadgeCls(cur.status)}">${escapeHTML(cur.statusLabel)}</span>` : ""}
      ${summaryParts.length ? `<span class="mi-tt-meta">${escapeHTML(summaryParts.join(" · "))}</span>` : ""}
    </span><span class="mi-tt-caret" aria-hidden="true">▾</span>`;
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
    const groups = [];
    const groupMap = new Map();
    for (const t of filtered) {
      const gKey = t.id === "mcp" ? "__mcp__" : t.daily_batch_id ? `batch:${t.daily_batch_id}` : "__single__";
      if (!groupMap.has(gKey)) {
        const gLabel =
          gKey === "__mcp__" ? "实时运行时" : gKey === "__single__" ? "单任务评测" : `${t.kind} · ${fmtBatchHeader(t.daily_batch_id)}`;
        const grp = { key: gKey, label: gLabel, items: [] };
        groupMap.set(gKey, grp);
        groups.push(grp);
      }
      groupMap.get(gKey).items.push(t);
    }
    const curId = taskSel.value;
    taskList.innerHTML = groups
      .map(
        (g) => `<div class="mi-task-group">
          <div class="mi-task-group-head">${escapeHTML(g.label)}</div>
          ${g.items
            .map((t) => {
              const selected = t.id === curId;
              return `<button type="button" role="option" class="mi-task-opt${selected ? " is-selected" : ""}" data-task-opt="${escapeHTML(t.id)}" aria-selected="${selected}">
                <div class="mi-task-opt-top">
                  <strong>${escapeHTML(t.name)}</strong>
                  <span class="mi-task-opt-right">
                    ${t.metricTxt ? `<span class="mi-task-opt-metric">${escapeHTML(t.metricTxt)}</span>` : ""}
                    ${t.statusLabel ? `<span class="mi-badge ${statusBadgeCls(t.status)}">${escapeHTML(t.statusLabel)}</span>` : ""}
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
    if (ev.key === "Escape") { setTaskPopoverOpen(false); taskTrigger.focus(); }
  };
  taskFilters.onclick = (ev) => {
    const b = ev.target.closest("button[data-tf]");
    if (!b) return;
    taskPopFilter = b.dataset.tf;
    taskFilters.querySelectorAll("button[data-tf]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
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
      onSelectTask();
    }
  };
  return { setTaskPopoverOpen, renderTaskTrigger };
}

export function renderContextStrip(ctx, missingQuestion = null) {
  const { dom, st, focusQuestionInCurrentStore } = ctx;
  const { contextStrip } = dom;
  if (!contextStrip) return;
  if (missingQuestion) {
    contextStrip.hidden = false;
    contextStrip.replaceChildren(
      el("span", `报告第 ${missingQuestion.index} 题`, "mi-badge is-fail"),
      el("strong", "该对话样本没有记忆快照"),
      el("span", missingQuestion.history_id ? `对话 ID ${missingQuestion.history_id}` : "", "muted"),
    );
    return;
  }
  const store = st.allStores.find((s) => s.id === st.activeStoreId);
  if (!store) { contextStrip.hidden = true; return; }
  contextStrip.hidden = false;
  const details = el("details", "", "mi-ctx-details");
  const previous = contextStrip.querySelector("details");
  details.dataset.store = store.id;
  details.open = previous?.dataset.store === store.id && previous.open;
  details.append(el("summary", "样本详情"), el("span", "对话 ID "), el("code", store.name, "mi-ctx-hid"));
  if (store.report_index_range) details.append(el("span", `报告题号 ${store.report_index_range}`));
  contextStrip.replaceChildren(
    el("span", `数据集 ${store.dataset_label || store.dataset || "未分类"}`, "mi-badge"),
    el("strong", `对话样本 ${store.sample ?? "—"}`),
    el("span", `· ${store.unit_count ?? "—"} 条记忆`, "muted"),
    el("span", store.question_count ? `· 关联 ${store.question_count} 题` : "· 暂无关联题目", "mi-ctx-map"),
  );
  if (store.question_count > 1) {
    const fIdxs = store.failed_indices || [];
    if (fIdxs.length) {
      contextStrip.append(el("span", "错题", "muted"));
      for (const fIdx of fIdxs.slice(0, 8)) {
        const fq = (st.sampleQuestions?.items || []).find((q) => q.index === fIdx) ||
          st.allQuestionsIndex.find((q) => q.index === fIdx && q.store_id === store.id);
        const chip = el("button", `#${fIdx}`, "mi-ctx-qchip" + (fq && fq.query_id === st.activeQueryId ? " is-active" : ""));
        chip.type = "button";
        chip.disabled = !fq;
        chip.title = `报告第 ${fIdx} 题`;
        if (fq && fq.query_id === st.activeQueryId) chip.setAttribute("aria-current", "true");
        chip.onclick = () => { if (fq) focusQuestionInCurrentStore(fq.query_id); };
        contextStrip.append(chip);
      }
      if (fIdxs.length > 8) contextStrip.append(el("span", `另有 ${fIdxs.length - 8} 道错题`, "muted"));
    } else {
      contextStrip.append(el("span", "全部通过", "mi-badge is-pass"));
    }
  } else if (store.question_count === 1) {
    const failed = store.failed_count > 0 || store.failed_indices?.length;
    contextStrip.append(el("span", store.sample_diagnosis || (failed ? "未通过" : "已通过"),
      "mi-badge " + (failed ? "is-fail" : "is-pass")));
  }
  contextStrip.append(details);
}

export function renderRailDatasetOptions(ctx) {
  const { dom, st } = ctx;
  const prev = dom.railDataset.value || "";
  const isQ = st.railMode === "questions" && st.allQuestionsIndex.length > 0;
  const totalLabel = isQ ? `全部数据集 (${st.allQuestionsIndex.length} 题)` : `全部数据集 (${st.allStores.length} 样本)`;
  dom.railDataset.innerHTML =
    `<option value="">${escapeHTML(totalLabel)}</option>` +
    st.allDatasets
      .map((d) => {
        const detail = isQ
          ? `${d.question_count} 题${d.failed_count ? ` · ${d.failed_count} 错` : ""}`
          : `${d.store_count} 样本${d.failed_store_count ? ` · ${d.failed_store_count} 含错` : ""}`;
        return `<option value="${escapeHTML(d.dataset)}">${escapeHTML(d.dataset_label)} (${escapeHTML(detail)})</option>`;
      })
      .join("");
  if (prev && [...dom.railDataset.options].some((o) => o.value === prev)) dom.railDataset.value = prev;
}

export function renderRail(ctx) {
  const { dom, st } = ctx;
  dom.railTotal.textContent = String(st.allStores.length);
  dom.railQTotal.textContent = String(st.allQuestionsIndex.length);
  dom.railModeEl.querySelectorAll("[data-rail-mode]").forEach((b) => {
    b.setAttribute("aria-selected", String(b.dataset.railMode === st.railMode));
    if (b.dataset.railMode === "questions") b.disabled = st.allQuestionsIndex.length === 0;
  });

  const isQ = st.railMode === "questions" && st.allQuestionsIndex.length > 0;
  const failedCount = isQ
    ? st.allQuestionsIndex.filter((q) => q.failed).length
    : st.allStores.filter((s) => s.failed_count > 0).length;
  dom.railFailedBadge.textContent = String(failedCount);
  dom.railFailedBadge.classList.toggle("is-zero", failedCount === 0);
  dom.railFailedOnly.disabled = failedCount === 0;

  const rawKw = (dom.railSearch.value || "").trim();
  const kw = rawKw.toLowerCase();
  const idxNum = parseReportIndexQuery(rawKw);
  const ds = dom.railDataset.value || "";
  const onlyFailed = dom.railFailedOnly.checked;

  const items = isQ
    ? st.allQuestionsIndex.filter((q) => {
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
      })
    : st.allStores.filter((s) => {
        if (onlyFailed && !(s.failed_count > 0)) return false;
        if (ds && s.dataset !== ds) return false;
        if (kw) {
          if (idxNum !== null) {
            const matchIdx = Array.isArray(s.report_indices) && s.report_indices.includes(idxNum);
            if (matchIdx || s.sample === idxNum) return true;
            if (rawKw.startsWith("#")) return false;
          }
          const extra = st.storeQuestionsBlob.get(s.id) || "";
          const hay = `${s.name} ${s.dataset || ""} ${s.dataset_label || ""} #${s.sample ?? ""} ${s.report_index_range || ""} ${s.sample_question || ""} ${s.sample_query_id || ""} ${s.sample_diagnosis || ""} ${extra}`.toLowerCase();
          if (!hay.includes(kw)) return false;
        }
        return true;
      });

  if (!items.length) {
    const runningEntry = ctx.entryById?.get(dom.taskSel.value);
    const isRunning = runningEntry?.status === "running" || runningEntry?.status === "queued";
    const emptyText = isRunning ? "任务运行中，对话样本完成历史构建后会自动出现。" : "该任务尚无已落盘的记忆快照。";
    dom.railList.innerHTML = `<div class="mi-empty-rail">${(isQ ? st.allQuestionsIndex.length : st.allStores.length) ? "当前筛选条件下无匹配项，可清空关键词或关闭「仅错题」。" : emptyText}</div>`;
    dom.railPager.hidden = true;
    return;
  }

  const totalPages = Math.max(1, Math.ceil(items.length / SAMPLE_PAGE_SIZE));
  if (st.railPage >= totalPages) st.railPage = totalPages - 1;
  if (st.railPage < 0) st.railPage = 0;
  const start = st.railPage * SAMPLE_PAGE_SIZE;
  const slice = items.slice(start, start + SAMPLE_PAGE_SIZE);

  dom.railList.innerHTML = isQ
    ? slice
        .map((q) => {
          const active = q.query_id === st.activeQueryId && (q.store_id === st.activeStoreId || !q.has_snapshot);
          const statusPill = q.passed ? '<span class="mi-pill-pass">✓ 通过</span>' : `<span class="mi-pill-fail">✗ ${escapeHTML(q.diagnosis_label || "未通过")}</span>`;
          const metaText = q.has_snapshot ? `${escapeHTML(q.dataset_label || q.dataset)} · 样本 ${q.sample}` : `${escapeHTML(q.dataset_label || q.dataset)} · 无快照`;
          return `<button type="button" class="mi-sample-item${active ? " is-active" : ""}" data-store-id="${escapeHTML(q.store_id || "")}" data-query-id="${escapeHTML(q.query_id)}" data-q-index="${q.index}" title="${escapeHTML(q.query_id)}">
            <div class="mi-sample-row1"><strong class="mi-qidx">#${q.index}</strong>${statusPill}</div>
            <div class="mi-sample-q-1" title="${escapeHTML(q.question)}">${escapeHTML(q.question || "（无题干）")}</div>
            <div class="mi-sample-row2"><span class="mi-sample-stat">${metaText}</span></div>
          </button>`;
        })
        .join("")
    : slice
        .map((s) => {
          const active = s.id === st.activeStoreId;
          const dsLabel = s.dataset_label || s.dataset || "未分类";
          const statusPill = s.question_count > 0
            ? s.failed_count > 0 ? `<span class="mi-pill-fail">${s.failed_count} 错 / ${s.question_count} 题</span>` : `<span class="mi-pill-pass">全过 (${s.question_count})</span>`
            : '<span class="mi-pill-muted">无题</span>';
          const failedIdxTxt = s.failed_indices?.length
            ? ` · 错题 ${s.failed_indices.slice(0, 4).map((i) => "#" + i).join(" ")}${s.failed_indices.length > 4 ? "…" : ""}` : "";
          return `<button type="button" class="mi-sample-item${active ? " is-active" : ""}" data-store-id="${escapeHTML(s.id)}">
            <div class="mi-sample-row1"><span class="mi-sample-ds">${escapeHTML(dsLabel)}</span><span class="mi-sample-num">样本 ${s.sample}</span>${statusPill}</div>
            <div class="mi-sample-row2"><span class="mi-range-chip">${escapeHTML(s.report_index_range ? `报告题号 ${s.report_index_range}` : "无报告题号")}</span><span class="mi-sample-stat">${s.unit_count} 条记忆</span></div>
            <div class="mi-sample-q" title="${escapeHTML(s.name + failedIdxTxt)}">${escapeHTML(s.name + failedIdxTxt)}</div>
          </button>`;
        })
        .join("");

  const end = start + slice.length;
  dom.railPager.hidden = items.length <= SAMPLE_PAGE_SIZE;
  dom.railPager.innerHTML =
    `<span class="muted">${start + 1}–${end} / ${items.length}</span>` +
    `<div class="mi-pager-btns"><button type="button" data-rail-page="${st.railPage - 1}" ${st.railPage === 0 ? "disabled" : ""} aria-label="上一页">‹</button>` +
    `<span>${st.railPage + 1}/${totalPages}</span>` +
    `<button type="button" data-rail-page="${st.railPage + 1}" ${st.railPage + 1 >= totalPages ? "disabled" : ""} aria-label="下一页">›</button></div>`;
}
