// Canvas shell markup, left component library renderer, and linked-field write helpers.
import { escapeHTML } from "../core/format.js";
import { flowStageLabel, implLabel } from "./canvas-inspector.js";

export const STAGE_NAMES = ["写入与构建", "查询与检索", "模型服务", "存储后端", "基础组件"];
const STAGE_COLORS = ["write", "query", "model", "store"];

export const flowTone = (n) => STAGE_COLORS[STAGE_NAMES.indexOf(n.stage)] || "core";

export function canvasButtonHtml(action, label, title = label) {
  return `<button type="button" data-action="${action}" aria-label="${escapeHTML(title)}" title="${escapeHTML(title)}">${escapeHTML(label)}</button>`;
}

export function renderCanvasShellHtml(panelId, { readonly, planCanvas, extension }) {
  const libraryLabel = extension.properties ? "组件库" : "插件库";
  const splitter = (side, label) =>
    `<div class="flow-splitter" role="separator" tabindex="0" aria-orientation="vertical" data-sidebar="${side}" aria-label="调整${label}宽度" title="拖动或按左右方向键调整${label}宽度"></div>`;
  const btn = canvasButtonHtml;
  return `<div class="flow-top"><div><h2>${extension.properties ? "方案流程画布" : "插件流程画布"}</h2><p>${readonly ? "点击节点查看任务归档的配置参数。" : planCanvas ? "在左侧选择组件，沿箭头查看依赖，点击节点配置参数。" : "拖入插件组装流程，点击节点配置参数。"}</p></div>
    <div class="flow-tools">${readonly ? "" : btn("orphans", "移除游离单元")}${readonly || extension.engineEditable === false ? "" : btn("empty", "空白拼装")}${extension.properties ? "" : btn("globals", "全局设置")}${btn("layout", "自动布局")}${btn("wide", "展开画布")}
      <div class="flow-missing" hidden><div role="status"><strong></strong><span></span></div>${readonly ? "" : btn("complete", "补齐必需插件")}</div></div></div>
    <div class="flow-shell"><aside id="${panelId}-library" class="flow-library" aria-label="${libraryLabel}"><h3>${libraryLabel}</h3>
    <input type="search" aria-label="搜索组件或实现" placeholder="搜索组件、实现或功能"><div class="flow-selection-actions"></div><div class="flow-items"></div></aside>
    ${splitter("library", libraryLabel)}
    <div class="flow-work"><div class="flow-bar"><strong>主流程</strong>
      <div class="flow-views" role="group" aria-label="连线视图">${btn("overview", "流程总览")}${btn("all", "全部连线")}</div>
      <span class="flow-key"></span>
      <label><input type="checkbox" data-builtins> 内置依赖</label>
      <div class="flow-zoom">${btn("out", "−", "缩小画布")}<output aria-label="缩放比例"></output>${btn("in", "＋", "放大画布")}${btn("fit", "适应")}</div></div>
    <div class="flow-port" tabindex="0" role="region" aria-label="主流程画布"><div class="flow-space"><div class="flow-world">
      <svg class="flow-wires" aria-hidden="true"><defs>${["normal", "incoming", "outgoing", "read", "write"]
        .map((st) => `<marker id="flow-tip-${st}" class="${st}" viewBox="0 0 10 10" refX="10" refY="5" markerWidth="4" markerHeight="4" orient="auto"><path d="M0 0 L10 5 L0 10 Z"/></marker>`)
        .join("")}</defs><g></g></svg>
      <div class="flow-cards"></div></div></div></div><div class="flow-foot"><span class="flow-count"></span><span>点击空白处返回总览 · 拖动平移 · Ctrl / ⌘ + 滚轮缩放</span></div></div>
    ${splitter("inspector", "节点配置")}<aside id="${panelId}-inspector" class="flow-inspector" aria-label="节点配置" hidden></aside></div><div class="flow-feedback" role="status"></div>`;
}

export function renderCanvasLibrary({
  shelf, search, nodes, fields, engines, engine, assembly, unplaced,
  readonly, planCanvas, extension, codeName, optional, get, libState,
}) {
  const esc = escapeHTML;
  const query = search.value.trim().toLowerCase();
  if (!libState.filtering) {
    const features = shelf.querySelector("[data-features]");
    if (features) libState.featuresOpen = features.open;
    for (const d of shelf.querySelectorAll("details[data-stage]")) {
      if (d.open) libState.openStages.add(d.dataset.stage);
      else libState.openStages.delete(d.dataset.stage);
    }
    for (const d of shelf.querySelectorAll("details[data-section]")) {
      if (d.open) libState.closedSections.delete(d.dataset.section);
      else libState.closedSections.add(d.dataset.section);
    }
  }
  libState.filtering = Boolean(query);
  const stages = STAGE_NAMES.map((stage) => {
    const sections = new Map();
    for (const n of nodes.values()) {
      if (n.feature) continue;
      const libraryStage = n.stage === "主流程" ? "基础组件" : n.stage;
      if (libraryStage !== stage) continue;
      const code = codeName(n);
      const isOptional = optional(n);
      const inheritedTarget = n.target && extension.managedField?.(n.target);
      const engineChoice = planCanvas && n.id === "engine" && extension.engineEditable;
      const hasImplementations =
        engineChoice || (n.target && (!n.fixed || planCanvas) && fields.get(n.target)?.choices && !inheritedTarget);
      const settingsOnly = !hasImplementations && ((n.fixed && !n.advanced && !n.gate) || n.stage === "主流程" || inheritedTarget);
      const special = !hasImplementations && isOptional;
      const section = special ? "专项" : n.label;
      const options = engineChoice ? Object.keys(engines) : hasImplementations ? Object.keys(fields.get(n.target).choices) : [""];
      for (const value of options) {
        const label = engineChoice ? engines[value].label : implLabel(value);
        if (![flowStageLabel(stage), stage, section, n.label, n.catalogLabel, n.id, code, value, label, isOptional ? "可选" : ""].join(" ").toLowerCase().includes(query)) continue;
        const used = assembly.visible.has(n.id) && (engineChoice ? value === engine : !hasImplementations || get(n.target) === value);
        const status = settingsOnly ? "" : used ? "已装入" : readonly ? "未装入" : "可装入";
        const action = readonly || (settingsOnly && !unplaced.has(n.id)) ? "data-related" : "data-unit";
        const unavailable = readonly && (!assembly.visible.has(n.id) || (hasImplementations && !used));
        if (!sections.has(section)) sections.set(section, { code: hasImplementations ? code : "", items: [] });
        const title = special ? `<strong>${esc(n.label)}</strong>` : `<code>${esc(label || code)}</code>`;
        sections.get(section).items.push(`<button type="button" class="flow-item ${flowTone(n)}" ${unavailable ? "disabled" : ""} ${action}="${esc(n.id)}" ${hasImplementations ? `aria-pressed="${used}"` : ""} ${value ? `data-impl="${esc(value)}"` : ""}
          aria-label="${esc([n.label, label || code, isOptional && "可选", status].filter(Boolean).join(" "))}">
          <span class="flow-item-title"><i class="flow-dot" aria-hidden="true"></i>${title}${isOptional ? '<span class="flow-optional" title="按需配置，启用相关功能时需配齐其依赖">可选</span>' : ""}
          ${status ? `<b title="${status}" aria-label="${status}">${used ? "✓" : readonly ? "−" : "＋"}</b>` : ""}</span>
          ${special ? `<code>${esc(code)}</code>` : ""}</button>`);
      }
    }
    const groups = [...sections]
      .sort(([a], [b]) => Number(a === "专项") - Number(b === "专项"))
      .map(([name, { code, items }]) => {
        const key = stage + "/" + name;
        return `<details data-section="${esc(key)}" ${query || !libState.closedSections.has(key) ? "open" : ""}><summary>${esc(name)}${code ? ` <code>${esc(code)}</code>` : ""}</summary>${items.join("")}</details>`;
      })
      .join("");
    return groups ? `<details data-stage="${stage}" ${query || libState.openStages.has(stage) ? "open" : ""}><summary>${flowStageLabel(stage)}</summary>${groups}</details>` : "";
  }).join("");
  const featureRows = extension.libraryFeatures?.(query);
  const features = featureRows ? `<details data-features ${libState.featuresOpen || query ? "open" : ""}><summary>特色功能</summary>${featureRows}</details>` : "";
  shelf.innerHTML = features + stages || "<p>没有匹配的组件或实现</p>";
}

export function applyLinkedFieldWrite(key, value, { get, set, changed }) {
  set(key, value);
  let note = "";
  const needSchema = (key === "globals.schema_enabled" || key === "globals.schema_temporal_enabled") && value;
  if (needSchema) {
    set("globals.schema_enabled", true);
    set("extractor.default.target", "entity_schema");
    set("evolver.default.target", "schema_orchestrating");
    note = "已配套启用实体 Schema 抽取器和演进器。";
  } else if (
    (key === "extractor.default.target" && value !== "entity_schema") ||
    (key === "evolver.default.target" && value !== "schema_orchestrating") ||
    (key === "globals.schema_enabled" && !value)
  ) {
    if (get("globals.schema_enabled") || get("globals.schema_temporal_enabled")) note = "已同步关闭实体 Schema 和时序检索。";
    set("globals.schema_enabled", false);
    set("globals.schema_temporal_enabled", false);
    set("globals.schema_temporal_force_enabled", false);
  } else if (key === "globals.schema_temporal_enabled" && !value) {
    set("globals.schema_temporal_force_enabled", false);
  } else if (["globals.embedder_dim", "vector_store.default.params.dim", "vector_store.schema_entities.params.dim"].includes(key)) {
    set("globals.embedder_dim", value);
    set("vector_store.default.params.dim", value);
    set("vector_store.schema_entities.params.dim", value);
    note = "已同步更新 Embedding 与向量库维度。";
  } else if (["fulltext_store.default.params.hosts", "fulltext_store.schema_entities.params.hosts", "entity_store.default.params.hosts"].includes(key)) {
    set("fulltext_store.default.params.hosts", value);
    set("fulltext_store.schema_entities.params.hosts", value);
    set("entity_store.default.params.hosts", value);
    note = "已同步同类 Elasticsearch 服务地址。";
  } else if (["vector_store.default.params.uri", "vector_store.schema_entities.params.uri"].includes(key)) {
    set("vector_store.default.params.uri", value);
    set("vector_store.schema_entities.params.uri", value);
    note = "已同步同类 Milvus 服务地址。";
  }
  changed();
  return note;
}
