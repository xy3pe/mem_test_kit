// Interactive Plugin / SystemProfile Flow Canvas component.
import { escapeHTML } from "../core/format.js";
import {
  editCanvasRecord,
  flowStageLabel,
  flowSwitch,
  implLabel,
  renderCanvasInspector,
} from "./canvas-inspector.js";
import { bindCanvasInteractions } from "./canvas-interactions.js";
import {
  canvasAssembly,
  canvasConnections,
  canvasOverview,
  canvasRoute,
  flowCardHeight,
  flowCardWidth,
  mountCanvasSplitters,
} from "./canvas-layout.js";
import {
  applyLinkedFieldWrite,
  canvasButtonHtml,
  flowTone,
  renderCanvasLibrary,
  renderCanvasShellHtml,
} from "./canvas-library.js";

export { flowStageLabel, flowSwitch };

export const flowCodeNames = {
  engine: "engine.default",
  temporal: "globals.schema_temporal_enabled",
  document: "markdown_store.default",
  hierarchy: "hierarchy_composer.default",
  routing: "router.default",
  lifecycle: "LifecycleManager",
  experience: "globals.experience",
  continuity: "continuity.default",
  privacy: "privacy.default",
  domain: "store_manager.default",
  filesystem: "fs_store.default",
  video: "normalizer.default.params.routes.video",
};

const DISPLAY_NAMES = {
  routing: { label: "空间归属路由" },
  experience: { label: "经验整理", detail: "配置经验整理、技能生成和发布。" },
  document: { label: "文档存储", detail: "配置文档写入、变更监听和画像整理。" },
  "fulltext_store.default": {
    label: "记忆全文索引",
    detail: "索引构建器把记忆正文写到这个 Elasticsearch 索引，供关键词检索召回记忆。",
  },
  "fulltext_store.schema_entities": {
    label: "Schema 实体全文索引",
    detail: "Schema 演进器把实体名称等可搜索文本写到同一 Elasticsearch 服务的独立索引，供时序检索召回实体。",
  },
};

export function mountPluginCanvas(panel, catalog, engines, initial, initialEngine, sourceId, copy, extension = {}) {
  const esc = escapeHTML;
  const readonly = Boolean(extension.readonly);
  const planCanvas = Boolean(extension.properties);
  const nodes = new Map(catalog.nodes.map((n) => [n.id, { ...n, catalogLabel: n.label, ...DISPLAY_NAMES[n.id] }]));
  const codeName = (n) => n.codeName || flowCodeNames[n.id] || n.id;
  const baseUnits = canvasAssembly(
    catalog.nodes.filter((n) => !n.advanced && !n.gate && !n.feature),
    catalog.edges.filter((e) => !Object.keys(e.when).length),
    new Set(), new Set(), true,
  ).visible;
  const fields = new Map(catalog.nodes.flatMap((n) => n.fields.map((f) => [f.key, f])));
  let profile = structuredClone(initial);
  let engine = initialEngine;
  let selected = null;
  let inspectDetached = false;
  let viewId = copy ? "new" : sourceId || "new";
  let zoom = 0.9;
  let positions = {};
  let builtins = false;
  const unplaced = new Set();
  const staged = new Set(extension.present || []);
  const pad = 36;
  let assembly;
  let overview;
  let visibleEdges;
  let defaultMode = "overview";
  let drag = null;
  let suppressClick = false;
  const clamp = (v, low, high) => Math.min(high, Math.max(low, v));
  const storageKey = (id) => "mem_eval.plugin-canvas.v1." + id;

  function saveView(id = viewId) {
    if (readonly) return;
    viewId = id;
    try { localStorage.setItem(storageKey(id), JSON.stringify({ positions, zoom, builtins, staged: [...staged] })); } catch { /* ignore */ }
  }
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey(sourceId || viewId)) || "{}");
    for (const [id, posVal] of Object.entries(saved.positions || {})) {
      if (nodes.has(id) && Number.isFinite(posVal?.x) && Number.isFinite(posVal.y)) {
        positions[id] = { x: clamp(posVal.x, 0, 9000), y: clamp(posVal.y, 0, 9000) };
      }
    }
    if (Number.isFinite(saved.zoom)) zoom = clamp(saved.zoom, 0.25, 2);
    builtins = saved.builtins === true;
    if (!copy && sourceId && Array.isArray(saved.staged)) {
      for (const id of saved.staged) if (nodes.has(id)) staged.add(id);
    }
  } catch { /* ignore */ }

  const get = (key) => key.split(".").reduce((obj, part) => obj?.[part], profile);
  function set(key, value) {
    const parts = key.split(".");
    const last = parts.pop();
    parts.reduce((obj, part) => (obj[part] ??= {}), profile)[last] = value;
    extension.onField?.(key, value, profile);
  }
  const optional = (n) =>
    extension.assemblyValue && !n.feature && !n.gate
      ? !assembly.required.has(n.id)
      : n.id !== "globals" && (!baseUnits.has(n.id) || n.id === "secondary_scorer.default");
  const active = (n) => !unplaced.has(n.id) && (!n.gate || get(n.gate));
  const requiredUnit = (n) => extension.assemblyValue && assembly.required.has(n.id) && !n.feature && n.id !== "engine";
  const pos = (id) => (drag?.id === id && drag.preview) || positions[id] || overview.positions[id];
  const implementation = (n) => {
    const summary = extension.summary?.(n.id);
    if (summary != null) return summary;
    if (n.id === "engine") return engines[engine].label;
    if (n.target) return implLabel(get(n.target));
    if (n.builtin) return n.id.split(".").at(-1);
    return n.id === "temporal" ? "schema_temporal" : "";
  };

  panel.innerHTML = renderCanvasShellHtml(panel.id, { readonly, planCanvas, extension });
  const q = (sel) => panel.querySelector(sel);
  mountCanvasSplitters(q(".flow-shell"));
  const port = q(".flow-port");
  const world = q(".flow-world");
  const space = q(".flow-space");
  const cards = q(".flow-cards");
  const wires = q(".flow-wires g");
  const inspector = q(".flow-inspector");
  const libraryPanel = q(".flow-library");
  const shelf = q(".flow-items");
  const search = q("input[type=search]");
  const missingNotice = q(".flow-missing");
  const builtinCheck = q("[data-builtins]");
  builtinCheck.checked = builtins;
  let worldWidth;
  let worldHeight;
  const feedback = (message) => { q(".flow-feedback").textContent = message; };
  const changed = () => panel.dispatchEvent(new Event("profilechange", { bubbles: true }));
  const libState = { openStages: new Set([extension.properties ? "基础组件" : "写入与构建"]), closedSections: new Set(), filtering: false, featuresOpen: false };

  const library = () => renderCanvasLibrary({
    shelf, search, nodes, fields, engines, engine, assembly, unplaced,
    readonly, planCanvas, extension, codeName, optional, get, libState,
  });
  const focused = () => selected && (selected !== "globals" || nodes.get(selected).fixed);
  const inspect = () => renderCanvasInspector({
    panel, inspector, selected, nodes, engines, engine, assembly, builtins,
    readonly, planCanvas, extension, codeName, active, requiredUnit, get, buttons: canvasButtonHtml,
  });

  function renderCards(updateInspector = true) {
    const expanded = new Set(
      [...nodes.values()]
        .filter((n) => n.advanced && (staged.has(n.id) || (n.gate && get(n.gate)) || n.fields.some((f) => extension.configured?.(f.key) && (!extension.assemblyValue || get(f.key) !== f.default))))
        .map((n) => n.id),
    );
    for (const id of expanded) for (const edge of catalog.edges) if (edge.dest === id && nodes.get(edge.source)?.advanced) expanded.add(edge.source);
    const enabled = [...nodes.values()].filter(
      (n) => (!n.feature || extension.featureEnabled(n.feature)) && (n.id !== "globals" || n.fixed) && (!n.gate || get(n.gate)) && (!n.advanced || expanded.has(n.id)),
    );
    const edges = catalog.edges
      .filter((e) => Object.entries(e.when).every(([key, expected]) => {
        const value = extension.assemblyValue ? extension.assemblyValue(key, get) : get(key);
        return Array.isArray(expected) ? expected.includes(value) : value === expected;
      }))
      .map((e) => {
        const name = e.reference && extension.dependencyName?.(e.reference);
        if (typeof name !== "string" || !name) return e;
        const id = e.namespace + "." + name;
        return { ...e, dest: extension.resolveId?.(id) || id };
      });
    const placed = new Set([...staged].filter((id) => !nodes.get(id)?.sdkUnit && !extension.autoPlaced?.(id)));
    assembly = canvasAssembly(enabled, edges, unplaced, placed, builtins);
    const ids = assembly.visible;
    if (focused() && !ids.has(selected) && !inspectDetached) selected = null;
    visibleEdges = assembly.links.filter((e) => ids.has(e.source) && ids.has(e.dest));
    overview = canvasOverview([...ids], visibleEdges);
    const neighbors = new Set(visibleEdges.filter((e) => e.source === selected || e.dest === selected).flatMap((e) => [e.source, e.dest]));
    cards.innerHTML = [...ids]
      .map((id) => {
        const n = nodes.get(id);
        const folded = !focused() && defaultMode === "overview" ? overview.extra.get(n.id) : [];
        const details = folded.map((e) => nodes.get(e.dest).label).join("、");
        const badge = assembly.orphans.includes(id)
          ? '<span class="flow-extra flow-orphan" title="拖回插件库可从画布移除">游离</span>'
          : folded.length ? `<span class="flow-extra" title="另有依赖：${esc(details)}">＋${folded.length}</span>` : "";
        const st = n.id === selected ? "is-selected" : focused() && !neighbors.has(n.id) ? "is-unrelated" : "";
        return `<button type="button" data-node="${esc(n.id)}" class="flow-card ${flowTone(n)} ${st}" aria-label="配置${esc(n.label)}" aria-pressed="${n.id === selected}">
          <span class="flow-card-stage" title="${esc(flowStageLabel(n.stage))} · ${esc(codeName(n))}"><i class="flow-dot"></i><code>${esc(codeName(n))}</code>${badge}</span><strong>${esc(n.label)}</strong><small>${esc(implementation(n) || flowStageLabel(n.stage))}</small>
        </button>`;
      })
      .join("");
    const mode = focused() ? "focus" : defaultMode;
    for (const action of ["overview", "all"]) q(`[data-action="${action}"]`).setAttribute("aria-pressed", String(action === mode));
    q(".flow-key").innerHTML =
      mode === "focus"
        ? '<span class="flow-swatch incoming">调用方</span> → <strong>' + esc(nodes.get(selected).label) + '</strong> → <span class="flow-swatch outgoing">依赖项</span>'
        : mode === "overview" ? "箭头指向依赖 · ＋表示已收起的引用" : "箭头指向依赖";
    if (mode !== "focus" && visibleEdges.some((e) => e.access)) {
      q(".flow-key").innerHTML += ' <span class="flow-swatch write">写入存储</span> <span class="flow-swatch read">检索读存储</span>';
    }
    const remove = q('[data-action="orphans"]');
    if (remove) {
      remove.hidden = !assembly.orphans.length;
      remove.textContent = "移除游离单元（" + assembly.orphans.length + "）";
      remove.setAttribute("aria-label", remove.textContent);
      remove.title = "移除画布上未接入记忆引擎的单元";
    }
    missingNotice.hidden = !assembly.missing.length;
    missingNotice.querySelector("strong").textContent = "缺失必要组件（" + assembly.missing.length + "）";
    missingNotice.querySelector("span").textContent = assembly.missing.map((id) => nodes.get(id).label + "（" + codeName(nodes.get(id)) + "）").join("、");
    extension.onMissing?.(assembly.missing);
    if (updateInspector || !selected) inspect();
    draw();
  }

  function draw(reroute = true) {
    worldWidth = pad; worldHeight = pad;
    const boxes = {};
    for (const card of cards.children) {
      const id = card.dataset.node;
      const p = pos(id);
      boxes[id] = p;
      card.style.transform = `translate(${p.x}px,${p.y}px)`;
      worldWidth = Math.max(worldWidth, p.x + flowCardWidth + pad);
      worldHeight = Math.max(worldHeight, p.y + flowCardHeight + pad);
    }
    const edges = focused()
      ? visibleEdges.filter((e) => e.source === selected || e.dest === selected)
      : defaultMode === "all" ? visibleEdges : overview.primary;
    if (reroute) {
      const tracks = [];
      wires.innerHTML = canvasConnections(edges, boxes)
        .map((connection) => {
          const { source, dest, label } = connection.edge;
          const st = !focused() ? connection.edge.access || "normal" : source === selected ? "outgoing" : "incoming";
          const path = canvasRoute(connection, boxes, tracks);
          return `<g class="wire-pair" data-peer="${esc(source === selected ? dest : source)}"><path class="wire-gap" d="${path}"/>
            <path class="${st}" data-from="${esc(source)}" data-to="${esc(dest)}" d="${path}" marker-end="url(#flow-tip-${st})"><title>${esc(nodes.get(source).label + " → " + nodes.get(dest).label + " · " + label)}</title></path></g>`;
        })
        .join("");
    }
    world.style.setProperty("--flow-zoom", zoom);
    world.style.width = worldWidth + "px";
    world.style.height = worldHeight + "px";
    world.style.transform = `scale(${zoom})`;
    space.style.width = Math.ceil(worldWidth * zoom) + "px";
    space.style.height = Math.ceil(worldHeight * zoom) + "px";
    q(".flow-zoom output").textContent = Math.round(zoom * 100) + "%";
    q(".flow-count").textContent = cards.childElementCount + " 个节点 · " + edges.length + " / " + visibleEdges.length + " 条依赖";
  }

  function select(id, center = false, allowDetached = false) {
    inspectDetached = allowDetached; selected = id; renderCards();
    if (center && id && overview.positions[id]) {
      const p = pos(id);
      port.scrollTo({ left: (p.x + flowCardWidth / 2) * zoom - port.clientWidth / 2, top: (p.y + flowCardHeight / 2) * zoom - port.clientHeight / 2 });
    }
  }
  const write = (key, value) => applyLinkedFieldWrite(key, value, { get, set, changed });

  function install(id, impl, point) {
    const n = nodes.get(id);
    unplaced.delete(id); staged.add(id);
    let note = "";
    if (id === "engine" && impl && Object.hasOwn(engines, impl)) {
      if (engine !== impl) { engine = impl; extension.onEngine?.(engine, profile); changed(); }
    } else if (n.target && impl && impl !== get(n.target)) note = write(n.target, impl);
    if (n.gate && !active(n)) note += write(n.gate, true);
    if (point) positions[id] = point;
    saveView(); select(id, !point, Boolean(n.sdkUnit)); library();
    feedback(n.label + (!assembly.visible.has(id) ? "将在对应流程启用后装入。" : assembly.orphans.includes(id) ? "已放入画布，等待流程引用。" : "已装入主流程。") + note);
  }

  function scale(next, clientX, clientY) {
    const rect = port.getBoundingClientRect();
    const x = clientX == null ? port.clientWidth / 2 : clientX - rect.left;
    const y = clientY == null ? port.clientHeight / 2 : clientY - rect.top;
    const ratio = clamp(next, 0.25, 2) / zoom;
    const left = (port.scrollLeft + x) * ratio - x;
    const top = (port.scrollTop + y) * ratio - y;
    zoom = clamp(next, 0.25, 2);
    draw(false); port.scrollTo(left, top); saveView();
  }
  const fit = () => { scale(Math.min(1.4, (port.clientWidth - 4) / worldWidth, (port.clientHeight - 4) / worldHeight)); port.scrollTo(0, 0); };
  function dismissOrphans(ids) {
    for (const id of ids) staged.delete(id);
    renderCards(); library(); saveView();
    feedback("已从画布移除 " + ids.length + " 个游离单元。");
  }

  panel.addEventListener("click", (event) => {
    if (suppressClick) { event.preventDefault(); return; }
    const button = event.target.closest("button");
    if (!button) return;
    const { action, node, unit, impl, related } = button.dataset;
    if (node) { select(node); return; }
    if (unit && !readonly) { install(unit, impl); return; }
    if (related) {
      if (!readonly && nodes.get(related).advanced) staged.add(related);
      if (nodes.get(related).builtin) { builtins = builtinCheck.checked = true; saveView(); }
      select(related, true, readonly || Boolean(nodes.get(related).sdkUnit));
      return;
    }
    if (action === "overview" || action === "all") { defaultMode = action; select(null); }
    if (action === "globals") select(nodes.has("globals") ? "globals" : "engine");
    if (action === "close") select(null);
    if (action === "orphans" || action === "dismiss") dismissOrphans(assembly.orphans.filter((id) => action === "orphans" || id === selected));
    if (action === "in" || action === "out") scale(zoom * (action === "in" ? 1.2 : 1 / 1.2));
    if (action === "fit") fit();
    if (action === "empty") {
      staged.clear();
      for (const n of nodes.values()) { if (n.gate) write(n.gate, false); else if (n.target || n.sdkUnit) unplaced.add(n.id); }
      port.scrollTo(0, 0); select(null); library(); saveView();
      feedback("从左侧拖入插件。装齐必需插件后可保存或导出。");
    }
    if (action === "complete") { for (const id of assembly.missing) unplaced.delete(id); changed(); renderCards(); library(); feedback("必需插件已按当前配置装入。"); }
    if (action === "layout") { positions = {}; draw(); fit(); feedback("已按流程依赖重新排列。"); }
    if (action === "wide") {
      const wide = panel.classList.toggle("flow-wide");
      button.textContent = wide ? "收起画布" : "展开画布";
      button.setAttribute("aria-label", button.textContent); button.title = button.textContent;
    }
    if (action === "disable") { const n = nodes.get(selected); staged.delete(n.id); unplaced.delete(n.id); write(n.gate, false); select(null); library(); saveView(); }
    if (action === "remove") {
      const n = nodes.get(selected); staged.delete(n.id);
      if (requiredUnit(n)) { unplaced.add(n.id); changed(); }
      else if (n.advanced) {
        for (const f of n.fields) {
          const parts = f.key.split("."); const last = parts.pop();
          parts.reduce((obj, part) => (obj[part] ??= {}), profile)[last] = structuredClone(f.default);
          extension.resetField?.(f.key);
        }
        if (n.gate) write(n.gate, false); else changed();
      } else if (n.gate) write(n.gate, false);
      else { unplaced.add(n.id); changed(); }
      select(null); library(); saveView();
      feedback(assembly.missing.includes(n.id) ? "请补齐" + n.label + "后保存方案。" : n.label + (n.advanced ? "已恢复默认配置。" : "已从流程移除。"));
    }
  });

  const trace = (peer) => {
    for (const pair of wires.children) pair.classList.toggle("is-muted", Boolean(peer) && pair.dataset.peer !== peer);
    for (const card of cards.children) card.classList.toggle("is-traced", card.dataset.node === peer);
  };
  for (const type of ["pointerover", "focusin", "pointerout", "focusout"]) {
    inspector.addEventListener(type, (e) => {
      if (!e.target.closest("[data-related]")) return;
      const peer = (type.endsWith("out") ? e.relatedTarget : e.target)?.closest?.("[data-related]")?.dataset.related;
      trace(assembly.visible.has(peer) ? peer : null);
    });
  }
  search.oninput = library;
  builtinCheck.onchange = () => { builtins = builtinCheck.checked; if (!builtins && nodes.get(selected)?.builtin) select(null); else renderCards(); saveView(); };
  function edit(input) {
    const f = fields.get(input.dataset.field);
    let value = input.value;
    if (f.type === "boolean") value = input.checked;
    if (["integer", "number", "temperature", "nullable_integer"].includes(f.type)) {
      if (f.type === "nullable_integer" && (value === "null" || value === "")) value = null;
      else if (value.trim() && Number.isFinite(Number(value))) value = Number(value);
    }
    return write(f.key, value);
  }
  const recordDeps = { fields, get, set, extension, changed, inspect, feedback };
  inspector.addEventListener("click", ({ target }) => { if (!readonly && target.matches("[data-add-row], [data-remove-row]")) editCanvasRecord(target, recordDeps); });
  inspector.oninput = ({ target }) => { if (!readonly && target.matches("input[data-field]:not([type=checkbox])")) { const note = edit(target); if (note) feedback(note); } };
  inspector.onchange = ({ target }) => {
    if (readonly) return;
    if (target.matches("[data-column]")) { editCanvasRecord(target, recordDeps); return; }
    if (target.matches("[data-engine]")) { engine = target.value; changed(); select("engine"); return; }
    if (!target.matches("select[data-field], input[type=checkbox][data-field]")) return;
    const focusField = target.dataset.field;
    const detailsState = new Map([...inspector.querySelectorAll("details")].map((d) => [(d.querySelector("summary")?.textContent || "").trim(), d.open]));
    const note = edit(target);
    if (!active(nodes.get(selected))) selected = null;
    renderCards(); library(); feedback(note);
    for (const d of inspector.querySelectorAll("details")) { const k = (d.querySelector("summary")?.textContent || "").trim(); if (detailsState.has(k)) d.open = detailsState.get(k); }
    if (focusField) inspector.querySelector(`[data-field="${CSS.escape(focusField)}"]`)?.focus({ preventScroll: true });
  };

  bindCanvasInteractions({
    panel, port, libraryPanel, nodes, readonly,
    getState: () => ({ assembly, zoom, positions, selected, defaultMode, setDefaultMode: (m) => { defaultMode = m; } }),
    setDrag: (d) => { drag = d; }, setSuppressClick: (v) => { suppressClick = v; },
    pos, draw, scale, select, install, dismissOrphans, saveView, feedback,
  });
  renderCards(); library();
  return {
    select, refreshEdges: () => renderCards(false), refresh() { renderCards(); library(); },
    locateFeature(key) { search.value = ""; library(); const g = shelf.querySelector("[data-features]"); if (g) { g.open = true; g.querySelector(`[data-plan="pack-${CSS.escape(key)}"]`)?.focus(); } },
    currentEngine: () => engine,
    updateNativeUnits(added, removed) {
      for (const id of removed) { nodes.delete(id); staged.delete(id); unplaced.delete(id); if (selected === id) selected = null; }
      for (const n of added) { nodes.set(n.id, { ...n, catalogLabel: n.label, ...DISPLAY_NAMES[n.id] }); if (!n.sdkUnit) staged.add(n.id); }
    },
    project(value, nextEngine = engine) { profile = structuredClone(value); engine = nextEngine; renderCards(); library(); },
    apply(value) { profile = structuredClone(value); unplaced.clear(); staged.clear(); if (selected && !active(nodes.get(selected))) selected = null; renderCards(); library(); feedback(""); },
    hasMissing: () => assembly.missing.length > 0,
    collect() {
      if (assembly.missing.length) { const e = Error("请先装入必需插件：" + assembly.missing.map((id) => nodes.get(id).label).join("、")); e.component = assembly.missing[0]; throw e; }
      return { engine, profile: structuredClone(profile) };
    },
    saveView,
  };
}
