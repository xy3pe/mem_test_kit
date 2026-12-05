"use strict";

function sampleLabel(sample, presets) {
  return typeof sample === "string"
    ? presets[sample].label
    : sample.view === "dimension"
      ? "自选样本 · 按测试维度"
      : "自选样本 · 按数据集";
}

function mountSampleEditor(panel, settings, initial) {
  const presets = settings.samples,
    capacity = presets.full.quotas;
  const usingPreset = typeof initial === "string";
  let quotas = structuredClone(
    usingPreset ? presets[initial].quotas : initial.quotas,
  );
  let view = usingPreset ? "dataset" : initial.view;
  const cells = Object.entries(capacity).flatMap(([dataset, row]) =>
    Object.entries(row).map(([dimension, count]) => ({
      dataset,
      dimension,
      count,
    })),
  );
  const selected = ({ dataset, dimension }) =>
    quotas[dataset]?.[dimension] ?? 0;
  function matchedPreset() {
    return Object.keys(presets).find((key) =>
      cells.every(
        (cell) =>
          selected(cell) ===
          (presets[key].quotas[cell.dataset]?.[cell.dimension] ?? 0),
      ),
    );
  }

  panel.innerHTML = `<div class="rowhead"><h2>评测样本配置</h2><output aria-live="polite"></output></div>
    <div class="sample-toolbar">
      <div class="sample-views" role="group" aria-label="样本选择方式">
        <button type="button" data-view="dataset">按数据集</button>
        <button type="button" data-view="dimension">按测试维度</button>
      </div>
      <div class="sample-actions"><span></span>
        ${presets.mini ? '<button type="button" data-preset="mini" title="4 数据集 × 2 题最小冒烟集">8 题冒烟</button>' : ""}
        ${presets.extended ? '<button type="button" data-preset="extended" title="422 题日评标准同题池">422 题日评池</button>' : ""}
        <button type="button" data-all="true">全选</button><button type="button" data-all="false">清空</button></div>
    </div>
    <div class="sample-list"></div>`;
  const list = panel.querySelector(".sample-list");
  const groups = new Map();
  const labels = () =>
    view === "dataset" ? settings.dataset_labels : settings.family_labels;
  function buildList() {
    groups.clear();
    for (const cell of cells) {
      const key = cell[view];
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(cell);
    }
    panel.querySelector(".sample-actions > span").textContent =
      view === "dataset"
        ? `${groups.size} 个数据集`
        : `${groups.size} 个测试维度`;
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
      label.querySelector("small").textContent = partial
        ? `${n} / ${total} 题（部分）`
        : `${n} / ${total} 题`;
      input.setAttribute("aria-description", `已选 ${n} 题，共 ${total} 题`);
    }
    const total = cells.reduce((sum, cell) => sum + selected(cell), 0);
    panel.querySelector("output").textContent =
      `已选 ${total} / ${presets.full.count} 题`;
    panel
      .querySelectorAll("[data-view]")
      .forEach((b) =>
        b.setAttribute("aria-pressed", String(b.dataset.view === view)),
      );
    panel.querySelector('[data-all="false"]').disabled = total === 0;
    panel.querySelector('[data-all="true"]').disabled =
      total === presets.full.count;
  }
  list.onchange = (ev) => {
    const input = ev.target;
    for (const cell of groups.get(input.dataset.group)) {
      if (input.checked) {
        (quotas[cell.dataset] ??= {})[cell.dimension] = cell.count;
      } else if (quotas[cell.dataset]) {
        delete quotas[cell.dataset][cell.dimension];
        if (!Object.keys(quotas[cell.dataset]).length)
          delete quotas[cell.dataset];
      }
    }
    sync();
  };
  panel.querySelectorAll("[data-view]").forEach(
    (b) =>
      (b.onclick = () => {
        view = b.dataset.view;
        buildList();
      }),
  );
  panel.querySelectorAll("[data-preset]").forEach(
    (b) =>
      (b.onclick = () => {
        const key = b.dataset.preset;
        if (presets[key]) {
          quotas = structuredClone(presets[key].quotas);
          sync();
          panel.dispatchEvent(new Event("change", { bubbles: true }));
        }
      }),
  );
  panel.querySelectorAll("[data-all]").forEach(
    (b) =>
      (b.onclick = () => {
        quotas = b.dataset.all === "true" ? structuredClone(capacity) : {};
        sync();
        panel.dispatchEvent(new Event("change", { bubbles: true }));
      }),
  );
  buildList();
  return () => {
    if (!Object.keys(quotas).length) {
      list.querySelector("input").focus();
      throw Error("请至少选择一组评测样本");
    }
    const key = matchedPreset();
    return key || { view, quotas: structuredClone(quotas) };
  };
}
