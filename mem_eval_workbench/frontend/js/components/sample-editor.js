// Grouped sample quota selector and targeted query_id picker.
import { api } from "../core/api.js";
import { escapeHTML } from "../core/format.js";
import { state } from "../core/state.js";

export function sampleLabel(sample, presets) {
  if (typeof sample === "string") return presets?.[sample]?.label || sample;
  if (sample && typeof sample === "object") {
    if (sample.kind === "targeted") {
      const cnt = Array.isArray(sample.query_ids) ? sample.query_ids.length : 0;
      return cnt ? `定向复测题单（${cnt} 题）` : "定向复测题单";
    }
    return sample.view === "dimension" ? "自选样本 · 按测试维度" : "自选样本 · 按数据集";
  }
  return "默认样本";
}

export function parseTargetedIds(text) {
  return [...new Set(String(text || "").split(/[\s,，;；、|]+/u).filter(Boolean))];
}

export function mountTargetedPicker(panel, settings, initialIds, onChange) {
  panel.innerHTML = `<div class="target-picker">
    <button type="button" class="target-trigger" aria-expanded="false">选择题目 <span></span><i aria-hidden="true">▾</i></button>
    <div class="target-menu" hidden>
      <input type="search" aria-label="搜索题目" placeholder="搜索题干、ID、数据集或维度，也可粘贴 ID 列表" autocomplete="off">
      <div class="target-results" role="group" aria-label="匹配题目"></div>
      <button type="button" class="target-add-list" hidden></button>
    </div>
  </div>
  <div class="target-picked" aria-label="已选题目"></div>
  <details class="target-bulk"><summary>编辑 ID 列表</summary>
    <label>题目 ID 列表<textarea class="wb-textarea" rows="3" spellcheck="false" placeholder="用换行、空格、逗号、分号或竖线分隔"></textarea></label>
  </details>`;
  const picker = panel.querySelector(".target-picker");
  const trigger = picker.querySelector("button");
  const menu = picker.querySelector(".target-menu");
  const search = menu.querySelector("input");
  const addList = menu.querySelector(".target-add-list");
  const results = menu.querySelector(".target-results");
  const picked = panel.querySelector(".target-picked");
  const bulk = panel.querySelector("textarea");
  let selected = new Set(initialIds);
  let catalog;
  let loading = false;
  let catalogMessage = "";

  function syncSelection(fromText = false) {
    if (!fromText) bulk.value = [...selected].join("\n");
    trigger.querySelector("span").textContent = `已选 ${selected.size} 题`;
    picked.innerHTML = Array.from(
      selected,
      (id) => `<button type="button" data-remove="${escapeHTML(id)}" aria-label="移除 ${escapeHTML(id)}">${escapeHTML(id)} <span aria-hidden="true">×</span></button>`,
    ).join("");
    for (const item of results.querySelectorAll("input")) item.checked = selected.has(item.value);
  }
  function setIds(ids, fromText = false) {
    selected = new Set(ids);
    syncSelection(fromText);
    onChange?.();
  }
  function renderResults() {
    const terms = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const matches = (catalog || []).filter((q) => terms.every((term) => q.searchText.includes(term)));
    const inputIds = parseTargetedIds(search.value);
    addList.hidden = inputIds.length < 2 || !inputIds.every((id) => /^[A-Za-z0-9][A-Za-z0-9._:/#-]*$/.test(id));
    addList.textContent = `将输入的 ${inputIds.length} 个 ID 加入题单`;
    results.innerHTML = matches
      .map(
        (q) => `<label class="target-option">
      <input type="checkbox" value="${escapeHTML(q.query_id)}" ${selected.has(q.query_id) ? "checked" : ""}>
      <span><strong>${escapeHTML(q.question || q.query_id)}</strong>
        <small>${escapeHTML([q.query_id, q.source, q.family].filter(Boolean).join(" · "))}</small></span></label>`,
      )
      .join("");
    if (!matches.length) results.textContent = loading ? "正在读取题库…" : catalogMessage || "没有匹配的题目";
    results.scrollTop = 0;
  }
  async function openMenu() {
    menu.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
    search.focus();
    if (catalog || loading) {
      picker.scrollIntoView({ block: "nearest" });
      return;
    }
    loading = true;
    renderResults();
    try {
      const data = await api("/api/eval-sets/questions");
      if (data.catalog_available) {
        catalog = data.questions.map((q) => {
          const source = settings.dataset_labels[q.source_id] || q.source_id;
          const family = settings.family_labels[q.canonical_family] || q.canonical_family;
          const searchText = [q.query_id, q.question, q.source_id, source, q.canonical_family, family].join(" ").toLowerCase();
          return { ...q, source, family, searchText };
        });
        catalogMessage = catalog.length ? "" : "题库为空，可在 ID 列表中输入题目";
      } else {
        catalogMessage = "题库不可用，可在 ID 列表中输入题目";
      }
    } catch {
      catalogMessage = "读取题库失败，可重新展开重试或输入 ID";
    } finally {
      loading = false;
      renderResults();
      if (document.activeElement === search) picker.scrollIntoView({ block: "nearest" });
    }
  }
  function closeMenu() {
    menu.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
  }
  trigger.onclick = () => (menu.hidden ? openMenu() : closeMenu());
  search.oninput = renderResults;
  search.onpaste = (event) => {
    const pasted = event.clipboardData?.getData("text/plain");
    if (!pasted || !/[\r\n]/.test(pasted)) return;
    event.preventDefault();
    search.setRangeText(pasted.replace(/[\r\n]+/g, " "), search.selectionStart, search.selectionEnd, "end");
    renderResults();
  };
  addList.onclick = () => {
    setIds([...selected, ...parseTargetedIds(search.value)]);
    search.focus();
    search.value = "";
    renderResults();
  };
  picker.onkeydown = (event) => {
    if (event.isComposing) return;
    if (event.key === "Escape" && !menu.hidden) {
      event.preventDefault();
      closeMenu();
      trigger.focus();
    } else if (event.target === search && (event.key === "ArrowDown" || event.key === "Enter")) {
      event.preventDefault();
      (results.querySelector("input") || menu.querySelector(".target-add-list:not([hidden])"))?.focus();
    } else if (event.key === "Enter" && event.target.matches('input[type="checkbox"]')) {
      event.preventDefault();
      event.target.click();
    }
  };
  picker.onfocusout = (event) => {
    if (!picker.contains(event.relatedTarget)) closeMenu();
  };
  document.addEventListener(
    "pointerdown",
    (event) => {
      if (!menu.hidden && !picker.contains(event.target)) closeMenu();
    },
    { signal: state.routeAbort?.signal },
  );
  results.onchange = (event) => {
    const id = event.target.value;
    if (event.target.checked) selected.add(id);
    else selected.delete(id);
    syncSelection();
    onChange?.();
  };
  picked.onclick = (event) => {
    const chip = event.target.closest("[data-remove]");
    if (chip) {
      selected.delete(chip.dataset.remove);
      syncSelection();
      onChange?.();
      trigger.focus();
    }
  };
  bulk.oninput = () => setIds(parseTargetedIds(bulk.value), true);
  bulk.onblur = () => { bulk.value = [...selected].join("\n"); };
  syncSelection();
  return { ids: () => [...selected], setIds };
}

export function mountSampleEditor(
  panel,
  settings,
  initial,
  { output, targetedPanel, startTargeted = false, presetKeys = ["mini", "extended"], onChange } = {},
) {
  const presets = settings.samples;
  const capacity = presets.full.quotas;
  if (initial && typeof initial === "object" && initial.kind === "targeted") {
    panel.innerHTML = '<div class="rowhead"><h2>评测样本配置（定向复测题单）</h2></div><div class="sample-targeted"></div>';
    const picker = mountTargetedPicker(panel.querySelector(".sample-targeted"), settings, initial.query_ids || [], () =>
      panel.dispatchEvent(new Event("change", { bubbles: true })),
    );
    return () => {
      const ids = picker.ids();
      if (!ids.length) throw new Error("定向题单至少需要 1 个 query_id");
      return { ...initial, query_ids: ids };
    };
  }
  // The weekly corpus has its own selection key, outside the daily quota matrix.
  const locomo = "locomo_refined_full";
  const useLocomo = initial === locomo && presets[locomo];
  const usingPreset = typeof initial === "string";
  const fallbackKey = usingPreset && !useLocomo && Object.hasOwn(presets, initial) ? initial : "mini";
  let quotas = structuredClone(usingPreset || !initial?.quotas ? presets[fallbackKey].quotas : initial.quotas);
  let view = startTargeted ? "targeted" : useLocomo ? locomo : initial?.view || "dataset";
  const cells = Object.entries(capacity).flatMap(([dataset, row]) =>
    Object.entries(row).map(([dimension, count]) => ({ dataset, dimension, count })),
  );
  const selected = ({ dataset, dimension }) => quotas[dataset]?.[dimension] ?? 0;
  function matchedPreset() {
    return Object.keys(presets).find((key) => key !== locomo &&
      cells.every((cell) => selected(cell) === (presets[key].quotas[cell.dataset]?.[cell.dimension] ?? 0)),
    );
  }
  const presetLabels = { one: "中文单题", mini: "冒烟", daily: "标准日评", extended: "扩展日评" };
  panel.innerHTML = `${output ? "" : '<div class="rowhead"><h2>评测样本配置</h2><output aria-live="polite"></output></div>'}
    <div class="sample-toolbar">
      <div class="sample-views" role="group" aria-label="样本选择方式">
        <button type="button" data-view="dataset">按数据集</button>
        <button type="button" data-view="dimension">按测试维度</button>
        ${presets[locomo] ? `<button type="button" data-view="${locomo}">LoCoMo 全量 · ${presets[locomo].count} 题</button>` : ""}
        ${targetedPanel ? '<button type="button" data-view="targeted">定向题单</button>' : ""}
      </div>
      <div class="sample-actions"><span></span>
        ${presetKeys
          .filter((key) => key !== locomo && presets[key])
          .map(
            (key) => `<button type="button" data-preset="${escapeHTML(key)}" title="${escapeHTML(presets[key].label)}">${escapeHTML(presetLabels[key] || presets[key].label)} · ${presets[key].count} 题</button>`,
          )
          .join("")}
        <button type="button" data-all="true">全选</button><button type="button" data-all="false">清空</button></div>
    </div>
    <p class="sample-locomo" hidden>使用 LoCoMo Refined 全量题集，包含 10 段完整对话。本次为自定义评测，不计入周评。</p>
    <div class="sample-list"></div>`;
  const list = panel.querySelector(".sample-list");
  const actions = panel.querySelector(".sample-actions");
  const counter = output || panel.querySelector("output");
  const groups = new Map();
  const labels = () => (view === "dataset" ? settings.dataset_labels : settings.family_labels);
  function buildList() {
    if (view === "targeted" || view === locomo) { sync(); return; }
    groups.clear();
    for (const cell of cells) {
      const key = cell[view];
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(cell);
    }
    panel.querySelector(".sample-actions > span").textContent =
      view === "dataset" ? `${groups.size} 个数据集` : `${groups.size} 个测试维度`;
    list.innerHTML = Array.from(
      groups,
      ([key]) =>
        `<label class="sample-row"><strong>${escapeHTML(labels()[key] || key)}</strong><small></small>
        <span class="memory-switch"><input type="checkbox" role="switch" data-group="${escapeHTML(key)}" aria-label="${escapeHTML(labels()[key] || key)}"><span aria-hidden="true"></span></span></label>`,
    ).join("");
    sync();
  }
  function sync() {
    for (const input of list.querySelectorAll("input")) {
      const row = groups.get(input.dataset.group);
      const total = row.reduce((sum, c) => sum + c.count, 0);
      const n = row.reduce((sum, c) => sum + selected(c), 0);
      const partial = n > 0 && n < total;
      input.checked = n > 0;
      input.indeterminate = partial;
      const label = input.closest("label");
      label.classList.toggle("is-partial", partial);
      label.querySelector("small").textContent = partial ? `${n} / ${total} 题（部分）` : `${n} / ${total} 题`;
      input.setAttribute("aria-description", `已选 ${n} 题，共 ${total} 题`);
    }
    const fixed = view === locomo;
    const total = fixed ? presets[locomo].count : cells.reduce((sum, cell) => sum + selected(cell), 0);
    panel.querySelector(".sample-locomo").hidden = !fixed;
    const targeted = view === "targeted";
    counter.hidden = targeted;
    list.hidden = actions.hidden = targeted || fixed;
    if (targetedPanel) targetedPanel.hidden = !targeted;
    counter.textContent = fixed ? `已选 ${total} 题` : `已选 ${total} / ${presets.full.count} 题`;
    const preset = fixed ? locomo : matchedPreset();
    for (const button of actions.querySelectorAll("[data-preset]")) {
      button.setAttribute("aria-pressed", String(button.dataset.preset === preset));
    }
    panel.querySelectorAll("[data-view]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === view)));
    panel.querySelector('[data-all="false"]').disabled = total === 0;
    panel.querySelector('[data-all="true"]').disabled = total === presets.full.count;
    onChange?.({ view, count: total, preset });
  }
  list.onchange = (ev) => {
    const input = ev.target;
    for (const cell of groups.get(input.dataset.group)) {
      if (input.checked) {
        (quotas[cell.dataset] ??= {})[cell.dimension] = cell.count;
      } else if (quotas[cell.dataset]) {
        delete quotas[cell.dataset][cell.dimension];
        if (!Object.keys(quotas[cell.dataset]).length) delete quotas[cell.dataset];
      }
    }
    sync();
  };
  panel.querySelectorAll("[data-view]").forEach((b) => { b.onclick = () => { view = b.dataset.view; buildList(); }; });
  panel.querySelectorAll("[data-preset]").forEach((b) => {
    b.onclick = () => {
      const key = b.dataset.preset;
      if (presets[key]) {
        quotas = structuredClone(presets[key].quotas);
        sync();
        panel.dispatchEvent(new Event("change", { bubbles: true }));
      }
    };
  });
  panel.querySelectorAll("[data-all]").forEach((b) => {
    b.onclick = () => {
      quotas = b.dataset.all === "true" ? structuredClone(capacity) : {};
      sync();
      panel.dispatchEvent(new Event("change", { bubbles: true }));
    };
  });
  buildList();
  return () => {
    if (view === locomo) return locomo;
    if (!Object.keys(quotas).length) {
      list.querySelector("input")?.focus();
      throw Error("请至少选择一组评测样本");
    }
    const key = matchedPreset();
    return key || { view, quotas: structuredClone(quotas) };
  };
}
