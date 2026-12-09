"use strict";

const flowCardWidth = 166, flowCardHeight = 64;

// Pick the deepest caller for each shared dependency. A direct shortcut is
// therefore folded whenever its intermediate caller is already on the canvas.
function canvasOverview(ids, edges) {
  const outgoing = new Map(ids.map(id => [id, []]));
  const incoming = new Map(ids.map(id => [id, 0]));
  const depth = new Map(ids.map(id => [id, 0]));
  const parent = new Map(), extra = new Map(ids.map(id => [id, []]));
  for (const edge of edges) {
    outgoing.get(edge.source).push(edge);
    incoming.set(edge.dest, incoming.get(edge.dest) + 1);
  }
  const queue = ids.filter(id => incoming.get(id) === 0);
  for (const id of queue) {
    for (const {dest} of outgoing.get(id)) {
      depth.set(dest, Math.max(depth.get(dest), depth.get(id) + 1));
      incoming.set(dest, incoming.get(dest) - 1);
      if (!incoming.get(dest)) queue.push(dest);
    }
  }
  for (const e of edges) {
    if (incoming.get(e.dest)) continue; // Keep cyclic references in the detailed view.
    if (!parent.has(e.dest) || depth.get(e.source) > depth.get(parent.get(e.dest).source))
      parent.set(e.dest, e);
  }
  const primary = edges.filter(e => parent.get(e.dest) === e || e.access);
  const children = new Map(ids.map(id => [id, []]));
  for (const e of edges) {
    if (parent.get(e.dest) === e) children.get(e.source).push(e.dest);
    else if (!e.access) extra.get(e.source).push(e);
  }

  // Pack sibling subtrees only as far apart as their occupied columns require.
  function forest(roots) {
    if (roots.length >= 4 && roots.every(id => !children.get(id).length)) {
      // Leave a clear gap between the two near leaves. Shared services can
      // fan out through it into a second column on a wide screen.
      const last = roots.length - 1, span = Math.max(2, last - 1.5);
      return roots.map((id, i) => {
        if (i === 0 || i === last) return {id, column:0, row:i ? span : 0};
        return {id, column:1, row:span/2 + i - last/2};
      });
    }
    const points = [], bottom = [];
    for (const id of roots) {
      const branch = forest(children.get(id));
      const rootRow = branch.length ? (branch[0].row + branch.filter(p => p.column === 0).at(-1).row) / 2 : 0;
      const tree = [{id, column:0, row:rootRow}, ...branch.map(p => ({...p, column:p.column+1}))];
      const shift = Math.max(0, ...tree.map(p => (bottom[p.column] ?? -1) + 1 - p.row));
      for (const p of tree) {
        p.row += shift;
        bottom[p.column] = Math.max(bottom[p.column] ?? 0, p.row);
        points.push(p);
      }
    }
    return points;
  }
  const positions = {};
  for (const {id, column, row} of forest(ids.filter(id => !parent.has(id))))
    positions[id] = {x:36 + column * 282, y:32 + row * 88};
  return {primary, extra, positions};
}

// Give each incident wire its own port, ordered by the position of the peer.
function canvasConnections(edges, boxes) {
  const sides = new Map();
  function port(id, peer, dx, dy, gap) {
    const box = boxes[id], other = boxes[peer];
    const point = {x:box.x + flowCardWidth/2 + dx*(flowCardWidth/2+gap),
      y:box.y + flowCardHeight/2 + dy*(flowCardHeight/2+gap), dx, dy};
    const key = [id, dx, dy].join(" ");
    if (!sides.has(key)) sides.set(key, []);
    sides.get(key).push({point, order:dx ? other.y : other.x});
    return point;
  }
  const connections = edges.map(edge => {
    const a = boxes[edge.source], b = boxes[edge.dest];
    const vertical = Math.abs(b.x-a.x) < flowCardWidth+14 && Math.abs(b.y-a.y) >= flowCardHeight+8;
    const dx = vertical ? 0 : Math.sign(b.x-a.x) || 1, dy = vertical ? Math.sign(b.y-a.y) : 0;
    return {edge, start:port(edge.source, edge.dest, dx, dy, 1), end:port(edge.dest, edge.source, -dx, -dy, 3)};
  });
  for (const ports of sides.values()) {
    ports.sort((a,b) => a.order-b.order);
    ports.forEach(({point}, i) => {
      const step = Math.min(12, ((point.dx ? flowCardHeight : flowCardWidth)-18)/Math.max(1, ports.length-1));
      point[point.dx ? "y" : "x"] += (i-(ports.length-1)/2)*step;
    });
  }
  return connections;
}

function canvasRoute({edge, start, end}, boxes, used) {
  const fmt = p => Math.round(p.x*10)/10 + "," + Math.round(p.y*10)/10;
  const distance = (a,b) => Math.hypot(b.x-a.x,b.y-a.y);
  const step = (p,d) => ({x:p.x+p.dx*d, y:p.y+p.dy*d});
  const lerp = (a,b,t) => ({x:a.x+(b.x-a.x)*t, y:a.y+(b.y-a.y)*t});
  const rectangles = Object.entries(boxes).map(([id,p]) => ({id, l:p.x-5, r:p.x+flowCardWidth+5,
    t:p.y-5, b:p.y+flowCardHeight+5}));
  const others = rectangles.filter(r => r.id !== edge.source && r.id !== edge.dest);
  function intersects(a,b,r) {
    let low = 0, high = 1;
    for (const [axis,min,max] of [["x",r.l,r.r],["y",r.t,r.b]]) {
      const delta = b[axis]-a[axis];
      if (!delta) { if (a[axis] < min || a[axis] > max) return false; }
      else {
        const lo = (min-a[axis])/delta, hi = (max-a[axis])/delta;
        low = Math.max(low,Math.min(lo,hi)); high = Math.min(high,Math.max(lo,hi));
      }
    }
    return low <= high;
  }
  const segments = points => points.slice(1).map((b,i) => [points[i],b]);
  function register(points) {
    for (const [a,b] of segments(points)) {
      if (distance(a,b) > 2) used.push([a,b]);
    }
  }
  const aligned = start.dx ? start.y === end.y : start.x === end.x;
  const ahead = (end.x-start.x)*start.dx + (end.y-start.y)*start.dy;
  if (ahead > 0 && aligned && !others.some(r => intersects(start,end,r)) && !trackCost(start,end)) {
    register([start,end]); return 'M'+fmt(start)+' L'+fmt(end);
  }
  if (ahead > 0 && !aligned) {
    const arm = Math.min(145, ahead*.5);
    const a = step(start,arm), b = step(end,arm);
    const samples = Array.from({length:21}, (_,i) => {
      const t = i/20;
      return lerp(lerp(lerp(start,a,t),lerp(a,b,t),t),lerp(lerp(a,b,t),lerp(b,end,t),t),t);
    });
    if (!segments(samples).some(([p,q]) => others.some(r => intersects(p,q,r)))) {
      register(samples); return 'M'+fmt(start)+' C'+fmt(a)+' '+fmt(b)+' '+fmt(end);
    }
  }

  const from = step(start,12), to = step(end,12);
  const xs = new Set([from.x,to.x]), ys = new Set([from.y,to.y]);
  // Parallel bypasses can use distinct tracks instead of painting over each other.
  for (const r of rectangles) for (const gap of [8,18]) {
    xs.add(Math.max(1,r.l-gap)); xs.add(r.r+gap);
    ys.add(Math.max(1,r.t-gap)); ys.add(r.b+gap);
  }
  const col = [...xs].sort((a,b) => a-b), row = [...ys].sort((a,b) => a-b);
  function trackCost(a,b) {
    const horizontal = a.y === b.y, axis = horizontal ? "x" : "y", cross = horizontal ? "y" : "x";
    const lo = Math.min(a[axis],b[axis]), hi = Math.max(a[axis],b[axis]);
    let cost = 0;
    for (const [p,q] of used) {
      if (Math.abs(p[cross]-a[cross]) < 5 && Math.abs(q[cross]-a[cross]) < 5) {
        cost += 4 * Math.max(0,Math.min(hi,Math.max(p[axis],q[axis]))-Math.max(lo,Math.min(p[axis],q[axis])));
      }
    }
    return cost;
  }
  const stubs = [start,from,to,end];
  let best = null, bestCost = Infinity;
  function consider(points) {
    let cost = 0;
    for (const [a,b] of segments(points)) {
      if (a.x === b.x && a.y === b.y) continue;
      if (rectangles.some(r => intersects(a,b,r))) return;
      cost += distance(a,b) + trackCost(a,b);
    }
    if (cost < bestCost) { bestCost = cost; best = points; }
  }
  for (const y of row) consider([from,{x:from.x,y},{x:to.x,y},to]);
  for (const x of col) consider([from,{x,y:from.y},{x,y:to.y},to]);

  // Staggered obstacles may require more than two turns. Search their gutter
  // intersections, keeping the heading so equal-length paths prefer fewer bends.
  if (!best) {
    const colOf = x => col.indexOf(x), rowOf = y => row.indexOf(y);
    const queue = [], costs = new Map();
    function enqueue(i,j,heading,parent,cost) {
      const key = [i,j,heading].join("/");
      if (cost >= (costs.get(key) ?? Infinity)) return;
      costs.set(key,cost);
      const p = {x:col[i], y:row[j]}, rank = cost+Math.abs(to.x-p.x)+Math.abs(to.y-p.y);
      let k = queue.length;
      while (k && queue[k-1].rank < rank) k--;
      queue.splice(k,0,{i,j,p,heading,parent,cost,key,rank});
    }
    enqueue(colOf(from.x),rowOf(from.y),start.dx ? "x" : "y",null,0);
    while (queue.length) {
      const current = queue.pop(), {i,j,p,heading,cost} = current;
      if (cost !== costs.get(current.key)) continue;
      if (p.x === to.x && p.y === to.y) {
        best = [];
        for (let item=current; item; item=item.parent) best.unshift(item.p);
        break;
      }
      for (const [di,dj] of [[1,0],[-1,0],[0,1],[0,-1]]) {
        const x = col[i+di], y = row[j+dj], next = {x,y};
        if (x === undefined || y === undefined || rectangles.some(r => intersects(p,next,r))) continue;
        const axis = di ? "x" : "y";
        enqueue(i+di,j+dj,axis,current,cost+distance(p,next)+(axis === heading ? 0 : 18)+trackCost(p,next));
      }
    }
  }
  const points = [];
  for (const p of best ? [start,...best,end] : stubs) {
    const a = points.at(-2), b = points.at(-1);
    if (b && p.x === b.x && p.y === b.y) continue;
    if (a && ((a.x===b.x && b.x===p.x) || (a.y===b.y && b.y===p.y))) points.pop();
    points.push(p);
  }
  register(points);
  let path = 'M'+fmt(start);
  for (let i=1; i<points.length-1; i++) {
    const a = points[i-1], b = points[i], c = points[i+1];
    const before = distance(a,b), after = distance(b,c), radius = Math.min(8,before/2,after/2);
    path += ' L'+fmt(lerp(b,a,radius/before))+' Q'+fmt(b)+' '+fmt(lerp(b,c,radius/after));
  }
  return path+' L'+fmt(end);
}

// Use the full enabled dependency graph, including built-ins and folded edges.
// Removal from the diagram must not make a required dependency look optional.
function canvasAssembly(enabled, edges, unplaced, staged, builtins) {
  const ids = new Set(enabled.map(n => n.id));
  const configured = edges.filter(e => ids.has(e.source) && ids.has(e.dest));
  function fromEngine(links) {
    const dependencies = new Map();
    for (const {source, dest} of links) {
      if (!dependencies.has(source)) dependencies.set(source, []);
      dependencies.get(source).push(dest);
    }
    const reached = new Set(["engine"]);
    for (const id of reached) {
      for (const dest of dependencies.get(id) || []) reached.add(dest);
    }
    return reached;
  }
  const placed = configured.filter(e => !unplaced.has(e.source) && !unplaced.has(e.dest));
  const connected = fromEngine(placed);
  const required = unplaced.size ? fromEngine(configured) : connected;
  const missing = [...unplaced].filter(id => required.has(id));
  const present = id => !unplaced.has(id) && (connected.has(id) || staged.has(id));
  const links = placed.filter(e => present(e.source) && present(e.dest));
  const referenced = new Set(links.map(e => e.dest));
  const visible = new Set(enabled.filter(n => present(n.id) && (!n.builtin || (builtins && referenced.has(n.id)))).map(n => n.id));
  const orphans = [...visible].filter(id => !connected.has(id));
  return {visible, links, orphans, missing, required};
}

const flowDragThreshold = 5;
function canvasNodeDrop(id, hit, port, libraryPanel, orphans) {
  if (libraryPanel.contains(hit) && orphans.includes(id)) return "dismiss";
  return port.contains(hit) ? "place" : "cancel";
}

function canvasBlankTap(press, release) {
  return release.type === "pointerup" && !press.moved && !press.id && !press.unit &&
    Math.hypot(release.clientX - press.x, release.clientY - press.y) < flowDragThreshold;
}

function canvasSidebarSize(side, available, preferred) {
  const left = side === "library", min = left ? 128 : 210;
  const max = Math.max(min, Math.min(left ? 540 : 760, Math.floor(available * (left ? .28 : .37))));
  const initial = left ? 160 : Math.max(235, Math.min(325, available * .21));
  const width = Math.round(Math.min(max, Math.max(min, Number.isFinite(preferred) ? preferred : initial)));
  return {min, max, width};
}

function mountCanvasSplitters(shell) {
  for (const handle of shell.querySelectorAll("[data-sidebar]")) {
    const side = handle.dataset.sidebar, direction = side === "library" ? 1 : -1;
    handle.setAttribute("aria-controls", shell.querySelector(".flow-" + side).id);
    const key = "mem2.plugin-canvas.width." + side;
    let preferred, gesture;
    try { preferred = JSON.parse(localStorage.getItem(key)); } catch {}
    function render() {
      const {min, max, width} = canvasSidebarSize(side, shell.clientWidth, preferred);
      shell.style.setProperty("--flow-" + side + "-width", width + "px");
      handle.setAttribute("aria-valuemin", min);
      handle.setAttribute("aria-valuemax", max);
      handle.setAttribute("aria-valuenow", width);
      handle.setAttribute("aria-valuetext", width + " 像素");
      return width;
    }
    function change(value) {
      preferred = canvasSidebarSize(side, shell.clientWidth, value).width;
      render();
    }
    function persist() {
      try { localStorage.setItem(key, JSON.stringify(preferred)); } catch {}
    }
    handle.addEventListener("pointerdown", e => {
      if (e.button !== 0 || !e.isPrimary || gesture) return;
      gesture = {id:e.pointerId, x:e.clientX, width:render(), previous:preferred};
      handle.setPointerCapture(e.pointerId);
    });
    handle.addEventListener("pointermove", e => {
      if (gesture?.id === e.pointerId) change(gesture.width + direction * (e.clientX - gesture.x));
    });
    handle.addEventListener("pointerup", e => {
      if (gesture?.id !== e.pointerId) return;
      if (e.clientX !== gesture.x) {
        change(gesture.width + direction * (e.clientX - gesture.x));
        persist();
      } else {
        preferred = gesture.previous;
        render();
      }
      gesture = null;
    });
    handle.addEventListener("lostpointercapture", () => {
      if (!gesture) return;
      preferred = gesture.previous;
      gesture = null;
      render();
    });
    handle.addEventListener("keydown", e => {
      const {width, min, max} = canvasSidebarSize(side, shell.clientWidth, preferred);
      const sizes = {ArrowLeft:width - direction * 16, ArrowRight:width + direction * 16, Home:min, End:max};
      if (!Object.hasOwn(sizes, e.key)) return;
      e.preventDefault();
      change(sizes[e.key]);
      persist();
    });
    render();
    new ResizeObserver(render).observe(shell);
  }
}

const flowStageLabel = stage => ({"写入与构建": "写入", "查询与检索": "检索"})[stage] || stage;

function flowSwitch(attrs, checked) {
  return `<span class="memory-switch"><input type="checkbox" role="switch" ${attrs} ${checked ? "checked" : ""}><span aria-hidden="true"></span></span>`;
}

// Composite editor units use the native instance, type or configuration key they configure.
const flowCodeNames = {
  engine: "engine.default", temporal: "globals.schema_temporal_enabled",
  document: "markdown_store.default", hierarchy: "hierarchy_composer.default",
  routing: "router.default", lifecycle: "LifecycleManager", experience: "globals.experience",
  continuity: "continuity.default", privacy: "privacy.default", domain: "store_manager.default",
  filesystem: "fs_store.default", video: "normalizer.default.params.routes.video",
};

function mountPluginCanvas(panel, catalog, engines, initial, initialEngine, sourceId, copy, extension = {}) {
  const esc = escapeHTML;
  const readonly = Boolean(extension.readonly);
  const planCanvas = Boolean(extension.properties);
  const displayNames = {
    routing: {label: "空间归属路由"},
    experience: {label: "经验整理", detail: "配置经验整理、技能生成和发布。"},
    document: {label: "文档存储", detail: "配置文档写入、变更监听和画像整理。"},
    "fulltext_store.default": {label:"记忆全文索引", detail:"索引构建器把记忆正文写到这个 Elasticsearch 索引，供关键词检索召回记忆。"},
    "fulltext_store.schema_entities": {label:"Schema 实体全文索引", detail:"Schema 演进器把实体名称等可搜索文本写到同一 Elasticsearch 服务的独立索引，供时序检索召回实体。"}
  };
  const nodes = new Map(catalog.nodes.map(n => [n.id, {...n, catalogLabel: n.label, ...displayNames[n.id]}]));
  const codeName = n => n.codeName || flowCodeNames[n.id] || n.id;
  // Only unconditional paths from the engine belong to the base flow. A feature's
  // own dependencies can still become mandatory when that feature is enabled.
  const baseUnits = canvasAssembly(catalog.nodes.filter(n => !n.advanced && !n.gate && !n.feature),
    catalog.edges.filter(e => !Object.keys(e.when).length), new Set(), new Set(), true).visible;
  // The named secondary scorer is used only with secondary_rank_enabled. The
  // legacy YAML editor exposes globals separately from its dependency graph.
  const optional = n => extension.assemblyValue && !n.feature && !n.gate ? !assembly.required.has(n.id) :
    n.id !== "globals" && (!baseUnits.has(n.id) || n.id === "secondary_scorer.default");
  const fields = new Map(catalog.nodes.flatMap(n => n.fields.map(f => [f.key, f])));
  let profile = structuredClone(initial), engine = initialEngine, selected = null, inspectDetached = false;
  let viewId = copy ? "new" : sourceId || "new", zoom = 0.9, positions = {}, builtins = false;
  const unplaced = new Set(), staged = new Set(extension.present || []);
  const width = flowCardWidth, height = flowCardHeight, pad = 36;
  let assembly, overview, visibleEdges, defaultMode = "overview";
  let drag = null, suppressClick = false, dragFrame = 0;
  const stageNames = ["写入与构建", "查询与检索", "模型服务", "存储后端", "基础组件"];
  const colors = ["write", "query", "model", "store"];
  const tone = n => colors[stageNames.indexOf(n.stage)] || "core";
  const buttons = (action, label, title = label) =>
    `<button type="button" data-action="${action}" aria-label="${esc(title)}" title="${esc(title)}">${esc(label)}</button>`;
  const clamp = (v, low, high) => Math.min(high, Math.max(low, v));
  const storageKey = id => "mem2.plugin-canvas.v1." + id;
  function saveView(id = viewId) {
    if (readonly) return;
    viewId = id;
    try { localStorage.setItem(storageKey(id), JSON.stringify({positions, zoom, builtins, staged:[...staged]})); } catch {}
  }
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey(sourceId || viewId)) || "{}");
    for (const [id, pos] of Object.entries(saved.positions || {})) {
      if (nodes.has(id) && Number.isFinite(pos?.x) && Number.isFinite(pos.y)) {
        positions[id] = {x: clamp(pos.x, 0, 9000), y: clamp(pos.y, 0, 9000)};
      }
    }
    if (Number.isFinite(saved.zoom)) zoom = clamp(saved.zoom, 0.25, 2);
    builtins = saved.builtins === true;
    if (!copy && sourceId && Array.isArray(saved.staged)) {
      for (const id of saved.staged) if (nodes.has(id)) staged.add(id);
    }
  } catch {}

  const get = key => key.split(".").reduce((obj, part) => obj?.[part], profile);
  function set(key, value) {
    const parts = key.split("."), last = parts.pop();
    parts.reduce((obj, part) => (obj[part] ??= {}), profile)[last] = value;
    extension.onField?.(key, value, profile);
  }
  const active = n => !unplaced.has(n.id) && (!n.gate || get(n.gate));
  const requiredUnit = n => extension.assemblyValue && assembly.required.has(n.id) &&
    !n.feature && n.id !== "engine";
  const pos = id => (drag?.id === id && drag.preview) || positions[id] || overview.positions[id];
  const implLabel = value => value === "${AML_LLM_PROVIDER:-openai}" ? "openai · 环境默认" : value;
  function implementation(n) {
    const summary = extension.summary?.(n.id);
    if (summary != null) return summary;
    if (n.id === "engine") return engines[engine].label;
    if (n.target) return implLabel(get(n.target));
    if (n.builtin) return n.id.split(".").at(-1);
    return n.id === "temporal" ? "schema_temporal" : "";
  }
  const libraryLabel = extension.properties ? "组件库" : "插件库";
  const splitter = (side, label) => `<div class="flow-splitter" role="separator" tabindex="0" aria-orientation="vertical"
    data-sidebar="${side}" aria-label="调整${label}宽度" title="拖动或按左右方向键调整${label}宽度"></div>`;
  panel.innerHTML = `<div class="flow-top"><div><h2>${extension.properties ? "方案流程画布" : "插件流程画布"}</h2><p>${readonly ? "点击节点查看任务归档的配置参数。" : planCanvas ? "在左侧选择组件，沿箭头查看依赖，点击节点配置参数。" : "拖入插件组装流程，点击节点配置参数。"}</p></div>
    <div class="flow-tools">${readonly ? "" : buttons("orphans", "移除游离单元")}${readonly || extension.engineEditable === false ? "" : buttons("empty", "空白拼装")}${extension.properties ? "" : buttons("globals", "全局设置")}${buttons("layout", "自动布局")}${buttons("wide", "展开画布")}
      <div class="flow-missing" hidden><div role="status"><strong></strong><span></span></div>${readonly ? "" : buttons("complete", "补齐必需插件")}</div></div></div>
    <div class="flow-shell"><aside id="${panel.id}-library" class="flow-library" aria-label="${libraryLabel}"><h3>${libraryLabel}</h3>
    <input type="search" aria-label="搜索组件或实现" placeholder="搜索组件、实现或功能"><div class="flow-selection-actions"></div><div class="flow-items"></div></aside>
    ${splitter("library", libraryLabel)}
    <div class="flow-work"><div class="flow-bar"><strong>主流程</strong>
      <div class="flow-views" role="group" aria-label="连线视图">${buttons("overview", "流程总览")}${buttons("all", "全部连线")}</div>
      <span class="flow-key"></span>
      <label><input type="checkbox" data-builtins> 内置依赖</label>
      <div class="flow-zoom">${buttons("out", "−", "缩小画布")}<output aria-label="缩放比例"></output>${buttons("in", "＋", "放大画布")}${buttons("fit", "适应")}</div></div>
    <div class="flow-port" tabindex="0" role="region" aria-label="主流程画布"><div class="flow-space"><div class="flow-world">
      <svg class="flow-wires" aria-hidden="true"><defs>${["normal", "incoming", "outgoing", "read", "write"].map(state =>
        `<marker id="flow-tip-${state}" class="${state}" viewBox="0 0 10 10" refX="10" refY="5" markerWidth="4" markerHeight="4" orient="auto"><path d="M0 0 L10 5 L0 10 Z"/></marker>`
      ).join("")}</defs><g></g></svg>
      <div class="flow-cards"></div></div></div></div><div class="flow-foot"><span class="flow-count"></span><span>点击空白处返回总览 · 拖动平移 · Ctrl / ⌘ + 滚轮缩放</span></div></div>
    ${splitter("inspector", "节点配置")}<aside id="${panel.id}-inspector" class="flow-inspector" aria-label="节点配置" hidden></aside></div><div class="flow-feedback" role="status"></div>`;
  const q = sel => panel.querySelector(sel);
  mountCanvasSplitters(q(".flow-shell"));
  const port = q(".flow-port"), world = q(".flow-world"), space = q(".flow-space");
  const cards = q(".flow-cards"), wires = q(".flow-wires g"), inspector = q(".flow-inspector");
  const libraryPanel = q(".flow-library"), shelf = q(".flow-items"), search = q("input[type=search]");
  const missingNotice = q(".flow-missing");
  const builtinCheck = q("[data-builtins]");
  builtinCheck.checked = builtins;
  let worldWidth, worldHeight;
  const feedback = message => { q(".flow-feedback").textContent = message; };
  const changed = () => panel.dispatchEvent(new Event("profilechange", {bubbles: true}));
  const openStages = new Set([extension.properties ? "基础组件" : "写入与构建"]);
  const closedSections = new Set();
  let filtering = false, featuresOpen = false;
  function library() {
    const query = search.value.trim().toLowerCase();
    if (!filtering) {
      const features = shelf.querySelector("[data-features]");
      if (features) featuresOpen = features.open;
      for (const d of shelf.querySelectorAll("details[data-stage]"))
        if (d.open) openStages.add(d.dataset.stage); else openStages.delete(d.dataset.stage);
      for (const d of shelf.querySelectorAll("details[data-section]"))
        if (d.open) closedSections.delete(d.dataset.section); else closedSections.add(d.dataset.section);
    }
    filtering = Boolean(query);
    const stages = stageNames.map(stage => {
      const sections = new Map();
      for (const n of nodes.values()) {
        if (n.feature) continue;
        const libraryStage = n.stage === "主流程" ? "基础组件" : n.stage;
        if (libraryStage !== stage) continue;
        const code = codeName(n);
        const isOptional = optional(n);
        const inheritedTarget = n.target && extension.managedField?.(n.target);
        const engineChoice = planCanvas && n.id === "engine" && extension.engineEditable;
        const hasImplementations = engineChoice || (n.target && (!n.fixed || planCanvas) && fields.get(n.target)?.choices && !inheritedTarget);
        const settingsOnly = !hasImplementations && ((n.fixed && !n.advanced && !n.gate) || n.stage === "主流程" || inheritedTarget);
        const special = !hasImplementations && isOptional;
        const section = special ? "专项" : n.label;
        const options = engineChoice ? Object.keys(engines) : hasImplementations ? Object.keys(fields.get(n.target).choices) : [""];
        for (const value of options) {
          const label = engineChoice ? engines[value].label : implLabel(value);
          if (![flowStageLabel(stage), stage, section, n.label, n.catalogLabel, n.id, code, value, label, isOptional ? "可选" : ""]
            .join(" ").toLowerCase().includes(query)) continue;
          const used = assembly.visible.has(n.id) && (engineChoice ? value === engine : !hasImplementations || get(n.target) === value);
          const status = settingsOnly ? "" : used ? "已装入" : readonly ? "未装入" : "可装入";
          const action = readonly || (settingsOnly && !unplaced.has(n.id)) ? "data-related" : "data-unit";
          const unavailable = readonly && (!assembly.visible.has(n.id) || (hasImplementations && !used));
          if (!sections.has(section)) sections.set(section, {code: hasImplementations ? code : "", items: []});
          const title = special ? `<strong>${esc(n.label)}</strong>` : `<code>${esc(label || code)}</code>`;
          sections.get(section).items.push(`<button type="button" class="flow-item ${tone(n)}" ${unavailable ? "disabled" : ""} ${action}="${esc(n.id)}" ${hasImplementations ? `aria-pressed="${used}"` : ""} ${value ? `data-impl="${esc(value)}"` : ""}
            aria-label="${esc([n.label, label || code, isOptional && "可选", status].filter(Boolean).join(" "))}">
            <span class="flow-item-title"><i class="flow-dot" aria-hidden="true"></i>${title}${isOptional ? '<span class="flow-optional" title="按需配置，启用相关功能时需配齐其依赖">可选</span>' : ""}
            ${status ? `<b title="${status}" aria-label="${status}">${used ? "✓" : readonly ? "−" : "＋"}</b>` : ""}</span>
            ${special ? `<code>${esc(code)}</code>` : ""}</button>`);
        }
      }
      const groups = [...sections].sort(([a], [b]) => Number(a === "专项") - Number(b === "专项")).map(([name, {code, items}]) => {
        const key = stage + "/" + name;
        return `<details data-section="${esc(key)}" ${query || !closedSections.has(key) ? "open" : ""}><summary>${esc(name)}${code ? ` <code>${esc(code)}</code>` : ""}</summary>${items.join("")}</details>`;
      }).join("");
      return groups ? `<details data-stage="${stage}" ${query || openStages.has(stage) ? "open" : ""}><summary>${flowStageLabel(stage)}</summary>${groups}</details>` : "";
    }).join("");
    const featureRows = extension.libraryFeatures?.(query);
    const features = featureRows ? `<details data-features ${featuresOpen || query ? "open" : ""}><summary>特色功能</summary>${featureRows}</details>` : "";
    shelf.innerHTML = features + stages || "<p>没有匹配的组件或实现</p>";
  }
  function focused() { return selected && (selected !== "globals" || nodes.get(selected).fixed); }
  function renderCards(updateInspector = true) {
    const expanded = new Set([...nodes.values()].filter(n => n.advanced &&
      (staged.has(n.id) || (n.gate && get(n.gate)) || n.fields.some(f => extension.configured?.(f.key) &&
        (!extension.assemblyValue || get(f.key) !== f.default)))).map(n => n.id));
    for (const id of expanded) {
      for (const edge of catalog.edges) if (edge.dest === id && nodes.get(edge.source)?.advanced) expanded.add(edge.source);
    }
    const enabled = [...nodes.values()].filter(n => (!n.feature || extension.featureEnabled(n.feature)) &&
      (n.id !== "globals" || n.fixed) && (!n.gate || get(n.gate))
      && (!n.advanced || expanded.has(n.id)));
    const edges = catalog.edges.filter(e => Object.entries(e.when).every(([key,expected]) => {
      const value = extension.assemblyValue ? extension.assemblyValue(key, get) : get(key);
      return Array.isArray(expected) ? expected.includes(value) : value === expected;
    })).map(e => {
      const name = e.reference && extension.dependencyName?.(e.reference);
      if (typeof name !== "string" || !name) return e;
      const id = e.namespace + "." + name;
      return {...e, dest:extension.resolveId?.(id) || id};
    });
    const placed = new Set([...staged].filter(id => !nodes.get(id)?.sdkUnit && !extension.autoPlaced?.(id)));
    assembly = canvasAssembly(enabled, edges, unplaced, placed, builtins);
    const ids = assembly.visible;
    if (focused() && !ids.has(selected) && !inspectDetached) selected = null;
    visibleEdges = assembly.links.filter(e => ids.has(e.source) && ids.has(e.dest));
    overview = canvasOverview([...ids], visibleEdges);
    const neighbors = new Set(visibleEdges.filter(e => e.source === selected || e.dest === selected)
      .flatMap(e => [e.source,e.dest]));
    cards.innerHTML = [...ids].map(id => {
      const n = nodes.get(id);
      const folded = !focused() && defaultMode === "overview" ? overview.extra.get(n.id) : [];
      const details = folded.map(e => nodes.get(e.dest).label).join("、");
      const badge = assembly.orphans.includes(id) ? '<span class="flow-extra flow-orphan" title="拖回插件库可从画布移除">游离</span>' :
        folded.length ? `<span class="flow-extra" title="另有依赖：${esc(details)}">＋${folded.length}</span>` : "";
      const state = n.id === selected ? "is-selected" : focused() && !neighbors.has(n.id) ? "is-unrelated" : "";
      return `<button type="button" data-node="${esc(n.id)}" class="flow-card ${tone(n)} ${state}" aria-label="配置${esc(n.label)}" aria-pressed="${n.id === selected}">
        <span class="flow-card-stage" title="${esc(flowStageLabel(n.stage))} · ${esc(codeName(n))}"><i class="flow-dot"></i><code>${esc(codeName(n))}</code>${badge}</span><strong>${esc(n.label)}</strong><small>${esc(implementation(n) || flowStageLabel(n.stage))}</small>
      </button>`;
    }).join("");
    const mode = focused() ? "focus" : defaultMode;
    for (const action of ["overview", "all"])
      q('[data-action="'+action+'"]').setAttribute("aria-pressed", String(action === mode));
    q(".flow-key").innerHTML = mode === "focus" ?
      '<span class="flow-swatch incoming">调用方</span> → <strong>'+esc(nodes.get(selected).label)+'</strong> → <span class="flow-swatch outgoing">依赖项</span>' :
      mode === "overview" ? "箭头指向依赖 · ＋表示已收起的引用" : "箭头指向依赖";
    if (mode !== "focus" && visibleEdges.some(e => e.access))
      q(".flow-key").innerHTML += ' <span class="flow-swatch write">写入存储</span> <span class="flow-swatch read">检索读存储</span>';
    const remove = q('[data-action="orphans"]');
    if (remove) {
      remove.hidden = !assembly.orphans.length;
      remove.textContent = "移除游离单元（" + assembly.orphans.length + "）";
      remove.setAttribute("aria-label", remove.textContent);
      remove.title = "移除画布上未接入记忆引擎的单元";
    }
    missingNotice.hidden = !assembly.missing.length;
    missingNotice.querySelector("strong").textContent = "缺失必要组件（" + assembly.missing.length + "）";
    missingNotice.querySelector("span").textContent = assembly.missing.map(id => nodes.get(id).label + "（" + codeName(nodes.get(id)) + "）").join("、");
    extension.onMissing?.(assembly.missing);
    if (updateInspector || !selected) inspect();
    draw();
  }
  function draw(reroute = true) {
    worldWidth = pad; worldHeight = pad;
    const boxes = {};
    for (const card of cards.children) {
      const id = card.dataset.node, p = pos(id);
      boxes[id] = p;
      card.style.transform = `translate(${p.x}px,${p.y}px)`;
      worldWidth = Math.max(worldWidth, p.x + width + pad);
      worldHeight = Math.max(worldHeight, p.y + height + pad);
    }
    const edges = focused() ? visibleEdges.filter(e => e.source === selected || e.dest === selected) :
      defaultMode === "all" ? visibleEdges : overview.primary;
    if (reroute) {
      const tracks = [];
      wires.innerHTML = canvasConnections(edges,boxes).map(connection => {
        const {source,dest,label} = connection.edge;
        const state = !focused() ? connection.edge.access || "normal" : source === selected ? "outgoing" : "incoming";
        const path = canvasRoute(connection,boxes,tracks);
        return `<g class="wire-pair" data-peer="${esc(source === selected ? dest : source)}"><path class="wire-gap" d="${path}"/>
          <path class="${state}" data-from="${esc(source)}" data-to="${esc(dest)}" d="${path}" marker-end="url(#flow-tip-${state})"><title>${esc(nodes.get(source).label + " → " + nodes.get(dest).label + " · " + label)}</title></path></g>`;
      }).join("");
    }
    world.style.setProperty("--flow-zoom", zoom);
    world.style.width = worldWidth + "px"; world.style.height = worldHeight + "px";
    world.style.transform = `scale(${zoom})`;
    space.style.width = Math.ceil(worldWidth * zoom) + "px"; space.style.height = Math.ceil(worldHeight * zoom) + "px";
    q(".flow-zoom output").textContent = Math.round(zoom * 100) + "%";
    q(".flow-count").textContent = cards.childElementCount + " 个节点 · " + edges.length + " / " + visibleEdges.length + " 条依赖";
  }
  function control(f, n) {
    const managed = extension.managedField?.(f.key);
    const value = managed ? managed.value : get(f.key);
    const disabled = !!managed || (f.targets && !f.targets.includes(get(n.target || n.id + ".target")));
    if (f.type === "records") {
      const rows = f.index ? Object.entries(value || {}).map(([key, row]) =>
        ({...(f.scalar ? {[f.scalar]: row} : row), [f.index]: key})) : value || [];
      const controls = rows.map((row, i) => {
        const cells = Object.entries(f.columns).map(([key, [label, kind]]) => {
          const v = key.split(".").reduce((o, k) => o?.[k], row);
          const attrs = `data-column="${esc(key)}" aria-label="${esc(label)}"`;
          let widget;
          if (kind === "boolean") widget = `<input type="checkbox" ${attrs} ${v ? "checked" : ""}>`;
          else if (Array.isArray(kind)) widget = `<select ${attrs}>${kind.map(k => opt(k,k,v)).join("")}</select>`;
          else if (kind === "decisions") widget = `<select multiple ${attrs}>${["add","update","supersede","noop"].map(s => `<option ${(v || []).includes(s) ? "selected" : ""}>${s}</option>`).join("")}</select>`;
          else widget = `<input ${attrs} type="${["integer","probability","temperature"].includes(kind) ? "number" : "text"}" ${["probability","temperature"].includes(kind) ? `min="0" max="${kind === "temperature" ? 2 : 1}" step="0.01"` : ""} value="${esc(kind === "strings" ? (v || []).join("，") : v ?? "")}" ${kind === "strings" ? 'placeholder="多项用逗号分隔"' : ""}>`;
          return `<label>${esc(label)}${widget}</label>`;
        }).join("");
        return `<fieldset data-row="${i}">${cells}<button type="button" data-remove-row>删除此行</button></fieldset>`;
      }).join("");
      return `<div class="flow-records" data-records="${esc(f.key)}"><strong>${esc(f.label)}</strong>${controls}<button type="button" data-add-row>添加一行</button></div>`;
    }
    const attrs = `data-field="${esc(f.key)}" aria-label="${esc(f.label)}" ${disabled ? "disabled" : ""}`;
    let input;
    if (f.type === "boolean") input = flowSwitch(attrs, value);
    else if (f.choices) {
      const choices = Object.entries(f.choices);
      input = managed || choices.length === 1 ? `<input readonly ${attrs} value="${esc(value)}">` :
        `<select ${attrs}>${choices.map(([v, name]) => opt(v, implLabel(name), value)).join("")}</select>`;
    } else {
      const numeric = ["integer", "number"].includes(f.type);
      input = `<input ${attrs} type="${numeric ? "number" : "text"}" ${numeric ? `step="${f.type === "integer" ? 1 : "any"}" ${f.min != null ? 'min="' + f.min + '"' : ""} ${f.max != null ? 'max="' + f.max + '"' : ""}` : ""} value="${esc(value ?? (f.type === "nullable_integer" ? "null" : ""))}" autocomplete="off">`;
    }
    const hint = managed?.help || (disabled ? "适用于 " + f.targets.join(" / ") : f.help);
    return `<label class="flow-field ${f.type === "boolean" ? "toggle" : ""}" title="${esc(hint)}"><strong>${esc(f.label)}</strong>${input}<small>${esc(hint)}</small></label>`;
  }
  function inspect() {
    inspector.hidden = !selected;
    panel.classList.toggle("with-inspector", !!selected);
    const actions = q(".flow-selection-actions");
    actions.replaceChildren();
    if (!selected) { inspector.replaceChildren(); return; }
    const n = nodes.get(selected);
    const target = n.target ? get(n.target) : get(n.id + ".target");
    const applicable = f => extension.inContext?.(f.key) !== false && (!f.targets || f.targets.includes(target)) &&
      (!planCanvas || ((!n.target || f.key !== n.target) && (!n.gate || f.key !== n.gate)));
    const groups = new Map();
    for (const f of n.fields) {
      if (extension.visibleField?.(f.key) === false) continue;
      if (!applicable(f)) continue;
      if (!groups.has(f.section)) groups.set(f.section, []);
      groups.get(f.section).push(f);
    }
    const order = ["插件实现", "接入主流程", "实例参数", "检索参数", "时序检索", "流程设置", "共享默认值", "依赖实例"];
    let sections = order.filter(s => groups.has(s)).map((s, i) =>
      `<details ${i < 2 || s === "实例参数" ? "open" : ""}><summary>${esc(s)}</summary>${groups.get(s).map(f => control(f, n)).join("")}</details>`).join("");
    if (!planCanvas && n.id === "engine" && extension.engineEditable !== false) sections = `<label class="flow-field"><strong>记忆引擎</strong><select data-engine aria-label="记忆引擎">${Object.entries(engines).map(([k, v]) => opt(k, v.label, engine)).join("")}</select><small>${esc(engines[engine].description)}</small></label>` + sections;
    sections = (extension.properties?.(n.id, applicable) || "") + sections;
    const orphan = assembly.orphans.includes(n.id);
    const links = (planCanvas ? [] : assembly.links).filter(e => e.source === n.id || e.dest === n.id)
      .sort((a,b) => Number(a.source === n.id) - Number(b.source === n.id));
    const relations = links.map(e => {
      const outgoing = e.source === n.id, other = nodes.get(outgoing ? e.dest : e.source);
      const hidden = other.builtin && !builtins ? ' <small>内置 · 点击显示</small>' : '';
      return `<button type="button" data-related="${esc(other.id)}" title="${esc(e.label)}"><span class="flow-swatch ${outgoing ? "outgoing" : "incoming"}">${outgoing ? "依赖项" : "调用方"}</span>${esc(other.label)}${hidden}</button>`;
    }).join("");
    let placement = "";
    if (!readonly && orphan) placement = buttons("dismiss", "移除此游离单元");
    else if (!readonly && !n.feature && assembly.visible.has(n.id) &&
      (n.target || n.gate || n.advanced || requiredUnit(n)) && active(n)) placement = buttons("remove", "从主流程移除");
    if (!readonly && requiredUnit(n) && n.gate) placement += buttons("disable", "关闭功能");
    if (planCanvas && !readonly && n.target && extension.configured?.(n.target))
      placement += `<button type="button" data-inherit="${esc(n.target)}">恢复默认实现</button>`;
    if (planCanvas && placement) actions.innerHTML = `<strong>${esc(n.label)}</strong>${placement}`;
    const source = extension.assemblySource?.(n.id);
    inspector.innerHTML = `<header><div><small>${esc(n.feature ? "特色功能" : flowStageLabel(n.stage))}${source ? " · " + esc(source) : ""}</small><h3>${esc(n.label)}</h3><code>${esc(codeName(n))}</code>${planCanvas && target ? ` · <span class="flow-implementation">${esc(implLabel(target))}</span>` : ""}</div>${buttons("close", "×", "关闭节点配置")}</header>
      <div class="flow-properties">${n.detail ? `<p>${esc(n.detail)}</p>` : ""}${n.builtin ? "<p>此依赖由 SDK 或评测装配提供。</p>" : ""}${relations ? `<details class="flow-relations" open><summary>直接关联 · ${links.length}</summary>${relations}</details>` : ""}${sections || (planCanvas && !n.detail ? "<p>此单元没有独立配置项。</p>" : "")}${planCanvas ? "" : placement}</div>`;
    if (readonly) {
      for (const control of inspector.querySelectorAll("input, select, textarea, [data-add-row], [data-remove-row]"))
        control.disabled = true;
    }
  }
  function select(id, center = false, allowDetached = false) {
    inspectDetached = allowDetached;
    selected = id;
    renderCards();
    if (center && id && overview.positions[id]) {
      const p = pos(id);
      port.scrollTo({left: (p.x + width/2)*zoom - port.clientWidth/2, top: (p.y + height/2)*zoom - port.clientHeight/2});
    }
  }
  // Apply SDK constraints at assembly time, in the same profile used for export and save.
  function write(key, value) {
    set(key, value);
    let note = "";
    const needSchema = (key === "globals.schema_enabled" || key === "globals.schema_temporal_enabled") && value;
    if (needSchema) {
      set("globals.schema_enabled", true);
      set("extractor.default.target", "entity_schema");
      set("evolver.default.target", "schema_orchestrating");
      note = "已配套启用实体 Schema 抽取器和演进器。";
    } else if ((key === "extractor.default.target" && value !== "entity_schema")
      || (key === "evolver.default.target" && value !== "schema_orchestrating")
      || (key === "globals.schema_enabled" && !value)) {
      if (get("globals.schema_enabled") || get("globals.schema_temporal_enabled")) note = "已同步关闭实体 Schema 和时序检索。";
      set("globals.schema_enabled", false);
      set("globals.schema_temporal_enabled", false);
      set("globals.schema_temporal_force_enabled", false);
    } else if (key === "globals.schema_temporal_enabled" && !value) {
      set("globals.schema_temporal_force_enabled", false);
    } else if (key === "globals.embedder_dim" || key === "vector_store.default.params.dim" || key === "vector_store.schema_entities.params.dim") {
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
  function install(id, impl, point) {
    const n = nodes.get(id);
    unplaced.delete(id);
    staged.add(id);
    let note = "";
    if (id === "engine" && impl && Object.hasOwn(engines, impl)) {
      if (engine !== impl) { engine = impl; extension.onEngine?.(engine, profile); changed(); }
    }
    else if (n.target && impl && impl !== get(n.target)) note = write(n.target, impl);
    if (n.gate && !active(n)) note += write(n.gate, true);
    if (point) positions[id] = point;
    saveView();
    select(id, !point, !!n.sdkUnit); library();
    feedback(n.label + (!assembly.visible.has(id) ? "将在对应流程启用后装入。" :
      assembly.orphans.includes(id) ? "已放入画布，等待流程引用。" : "已装入主流程。") + note);
  }
  function scale(next, clientX, clientY) {
    const rect = port.getBoundingClientRect();
    const x = clientX == null ? port.clientWidth/2 : clientX - rect.left;
    const y = clientY == null ? port.clientHeight/2 : clientY - rect.top;
    const ratio = clamp(next, 0.25, 2) / zoom;
    const left = (port.scrollLeft + x) * ratio - x, top = (port.scrollTop + y) * ratio - y;
    zoom = clamp(next, 0.25, 2); draw(false); port.scrollTo(left, top); saveView();
  }
  function fit() {
    scale(Math.min(1.4, (port.clientWidth - 4)/worldWidth, (port.clientHeight - 4)/worldHeight));
    port.scrollTo(0, 0);
  }
  function dismissOrphans(ids) {
    for (const id of ids) staged.delete(id);
    renderCards(); library(); saveView();
    feedback("已从画布移除 " + ids.length + " 个游离单元。");
  }
  panel.addEventListener("click", event => {
    if (suppressClick) { event.preventDefault(); return; }
    const button = event.target.closest("button");
    if (!button) return;
    const {action, node, unit, impl, related} = button.dataset;
    if (node) { select(node); return; }
    if (unit && !readonly) { install(unit, impl); return; }
    if (related) {
      if (!readonly && nodes.get(related).advanced) staged.add(related);
      if (nodes.get(related).builtin) { builtins = builtinCheck.checked = true; saveView(); }
      select(related, true, readonly || !!nodes.get(related).sdkUnit); return;
    }
    if (action === "overview" || action === "all") { defaultMode = action; select(null); }
    if (action === "globals") select(nodes.has("globals") ? "globals" : "engine");
    if (action === "close") select(null);
    if (action === "orphans" || action === "dismiss") {
      const ids = assembly.orphans.filter(id => action === "orphans" || id === selected);
      dismissOrphans(ids);
    }
    if (action === "in" || action === "out") scale(zoom * (action === "in" ? 1.2 : 1/1.2));
    if (action === "fit") fit();
    if (action === "empty") {
      staged.clear();
      for (const n of nodes.values()) {
        if (n.gate) write(n.gate, false);
        else if (n.target || n.sdkUnit) unplaced.add(n.id);
      }
      port.scrollTo(0,0); select(null); library(); saveView();
      feedback("从左侧拖入插件。装齐必需插件后可保存或导出。");
    }
    if (action === "complete") {
      for (const id of assembly.missing) unplaced.delete(id);
      changed();
      renderCards(); library(); feedback("必需插件已按当前配置装入。");
    }
    if (action === "layout") { positions = {}; draw(); fit(); feedback("已按流程依赖重新排列。"); }
    if (action === "wide") {
      const wide = panel.classList.toggle("flow-wide");
      button.textContent = wide ? "收起画布" : "展开画布";
      button.setAttribute("aria-label", button.textContent);
      button.title = button.textContent;
    }
    if (action === "disable") {
      const n = nodes.get(selected);
      staged.delete(n.id);
      unplaced.delete(n.id);
      write(n.gate, false);
      select(null); library(); saveView();
    }
    if (action === "remove") {
      const n = nodes.get(selected);
      staged.delete(n.id);
      if (requiredUnit(n)) {
        unplaced.add(n.id);
        changed();
      } else if (n.advanced) {
        for (const f of n.fields) {
          const parts = f.key.split("."), last = parts.pop();
          parts.reduce((obj, part) => obj[part] ??= {}, profile)[last] = structuredClone(f.default);
          extension.resetField?.(f.key);
        }
        if (n.gate) write(n.gate, false);
        else changed();
      } else if (n.gate) write(n.gate, false);
      else { unplaced.add(n.id); changed(); }
      select(null); library(); saveView();
      feedback(assembly.missing.includes(n.id) ? "请补齐" + n.label + "后保存方案。" :
        n.label + (n.advanced ? "已恢复默认配置。" : "已从流程移除。"));
    }
  });
  function trace(peer) {
    for (const pair of wires.children) pair.classList.toggle("is-muted", !!peer && pair.dataset.peer !== peer);
    for (const card of cards.children) card.classList.toggle("is-traced", card.dataset.node === peer);
  }
  for (const type of ["pointerover","focusin","pointerout","focusout"]) {
    inspector.addEventListener(type, e => {
      if (!e.target.closest("[data-related]")) return;
      const element = type.endsWith("out") ? e.relatedTarget : e.target;
      const peer = element?.closest?.("[data-related]")?.dataset.related;
      trace(assembly.visible.has(peer) ? peer : null);
    });
  }
  search.oninput = library;
  builtinCheck.onchange = () => {
    builtins = builtinCheck.checked;
    if (!builtins && nodes.get(selected)?.builtin) select(null); else renderCards();
    saveView();
  };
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
  function editRecord(input) {
    const root = input.closest("[data-records]");
    const f = fields.get(root.dataset.records);
    const data = structuredClone(get(f.key) || f.default);
    const index = Number(input.closest("[data-row]")?.dataset.row);
    const id = f.index ? Object.keys(data)[index] : index;
    if (input.hasAttribute("data-add-row")) {
      if (f.index) {
        const choices = f.columns[f.index][1];
        let key;
        if (Array.isArray(choices)) {
          key = choices.find(choice => !Object.hasOwn(data, choice));
          if (!key) { feedback("所有选项均已添加"); return; }
        } else {
          let seq = 1;
          while (Object.hasOwn(data, "item_" + seq)) seq++;
          key = "item_" + seq;
        }
        data[key] = f.scalar ? (f.columns[f.scalar][1] === "decisions" ? ["add"] : "0.5") : {};
      } else data.push({});
    } else if (input.hasAttribute("data-remove-row")) {
      if (f.index) delete data[id]; else data.splice(index, 1);
    } else {
      const key = input.dataset.column, kind = f.columns[key][1];
      const v = kind === "boolean" ? input.checked : ["integer", "temperature"].includes(kind) ? input.valueAsNumber :
        kind === "decisions" ? Array.from(input.selectedOptions, opt => opt.value) :
        kind === "strings" ? input.value.split(/[,，]/).map(s => s.trim()).filter(Boolean) : input.value;
      if (key === f.index) {
        if (id === v) return;
        if (!/^[\p{L}\w.-]{1,100}$/u.test(v) || ["__proto__", "prototype", "constructor"].includes(v) || Object.hasOwn(data, v)) {
          input.value = id;
          feedback("名称无效或已被使用");
          return;
        }
        data[v] = data[id]; delete data[id];
      } else if (f.scalar === key) {
        data[id] = v;
      } else {
        const path = key.split("."), last = path.pop();
        const target = path.reduce((o, k) => o[k] ??= {}, data[id]);
        if (input.value === "" && (input.type === "number" || f.key === "engine.default.params.mode_evolvers")) delete target[last];
        else target[last] = v;
      }
    }
    set(f.key, data);
    if (input.hasAttribute("data-remove-row") && Object.keys(data).length === 0)
      extension.resetField?.(f.key);
    changed();
    if (!input.dataset.column || input.dataset.column === f.index) inspect();
  }
  inspector.addEventListener("click", ({target}) => {
    if (!readonly && target.matches("[data-add-row], [data-remove-row]")) editRecord(target);
  });
  inspector.oninput = ({target}) => {
    if (readonly) return;
    if (target.matches("input[data-field]:not([type=checkbox])")) {
      const note = edit(target);
      if (note) feedback(note);
    }
  };
  inspector.onchange = ({target}) => {
    if (readonly) return;
    if (target.matches("[data-column]")) { editRecord(target); return; }
    if (target.matches("[data-engine]")) { engine = target.value; changed(); select("engine"); return; }
    if (!target.matches("select[data-field], input[type=checkbox][data-field]")) return;
    const focusField = target.dataset.field;
    const detailsState = new Map(
      [...inspector.querySelectorAll("details")].map((d) => [
        (d.querySelector("summary")?.textContent || "").trim(),
        d.open,
      ]),
    );
    const note = edit(target);
    if (!active(nodes.get(selected))) selected = null;
    renderCards(); library(); feedback(note);
    for (const d of inspector.querySelectorAll("details")) {
      const key = (d.querySelector("summary")?.textContent || "").trim();
      if (detailsState.has(key)) d.open = detailsState.get(key);
    }
    if (focusField) {
      const nextTarget = inspector.querySelector(`[data-field="${CSS.escape(focusField)}"]`);
      if (nextTarget) nextTarget.focus({ preventScroll: true });
    }
  };
  port.addEventListener("wheel", e => {
    if (!e.ctrlKey && !e.metaKey) return;
    e.preventDefault();
    scale(zoom * Math.exp(-clamp(e.deltaY, -140, 140) * 0.008), e.clientX, e.clientY);
  }, {passive:false});
  panel.addEventListener("keydown", e => {
    if (e.key === "Escape") {
      if (panel.classList.contains("flow-wide")) q('[data-action="wide"]').click();
      else select(null);
    }
    const node = e.target.closest("[data-node]");
    const step = {ArrowLeft: [-12,0], ArrowRight: [12,0], ArrowUp: [0,-12], ArrowDown: [0,12]}[e.key];
    if (!readonly && node && step && e.altKey) {
      e.preventDefault(); const id = node.dataset.node, p = pos(id);
      positions[id] = {x: clamp(p.x + step[0], 0, 9000), y: clamp(p.y + step[1], 0, 9000)};
      draw(); saveView();
    }
  });
  function nodeDrop(id, e) {
    // Pointer capture delivers events to the original card even over the library.
    return canvasNodeDrop(id, document.elementFromPoint(e.clientX, e.clientY), port, libraryPanel, assembly.orphans);
  }
  function draggedPosition(d, e) {
    return {x: clamp(d.origin.x + (e.clientX - d.x + port.scrollLeft - d.left)/zoom, 0, 9000),
      y: clamp(d.origin.y + (e.clientY - d.y + port.scrollTop - d.top)/zoom, 0, 9000)};
  }
  panel.addEventListener("pointerdown", e => {
    if (drag || e.button !== 0 || !e.isPrimary) return;
    const item = e.target.closest("[data-unit], [data-node]");
    if (readonly && item) return;
    if (!item && !port.contains(e.target)) return;
    if (!item && e.target === port && (e.offsetX >= port.clientWidth || e.offsetY >= port.clientHeight)) return;
    const id = item?.dataset.node;
    drag = {pointer: e.pointerId, capture: item || port, unit: item?.dataset.unit, impl: item?.dataset.impl, id,
      x: e.clientX, y: e.clientY, left: port.scrollLeft, top: port.scrollTop, origin: id && pos(id), moved: false};
    drag.capture.setPointerCapture(e.pointerId);
  });
  panel.addEventListener("pointermove", e => {
    if (!drag || drag.pointer !== e.pointerId) return;
    const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
    if (!drag.moved && Math.hypot(dx,dy) < flowDragThreshold) return;
    drag.moved = true;
    if (drag.unit) {
      port.classList.add("accept-drop");
      if (!drag.ghost) {
        drag.ghost = document.createElement("div"); drag.ghost.className = "flow-ghost";
        drag.ghost.textContent = [nodes.get(drag.unit).label, implLabel(drag.impl)].filter(Boolean).join(" · ");
        panel.append(drag.ghost);
      }
      drag.ghost.style.left = (e.clientX+12)+"px"; drag.ghost.style.top = (e.clientY+12)+"px";
    } else if (drag.id) {
      if (assembly.orphans.includes(drag.id)) {
        libraryPanel.classList.add("can-return");
        libraryPanel.classList.toggle("return-hover", nodeDrop(drag.id, e) === "dismiss");
      }
      drag.preview = draggedPosition(drag, e);
      if (!dragFrame) dragFrame = requestAnimationFrame(() => { dragFrame = 0; draw(); });
    } else port.scrollTo(drag.left-dx, drag.top-dy);
  });
  function finish(e) {
    if (!drag || drag.pointer !== e.pointerId) return;
    const d = drag; drag = null;
    if (dragFrame) { cancelAnimationFrame(dragFrame); dragFrame = 0; }
    d.ghost?.remove(); port.classList.remove("accept-drop");
    libraryPanel.classList.remove("can-return", "return-hover");
    if (canvasBlankTap(d, e) && (selected || defaultMode !== "overview")) {
      defaultMode = "overview"; select(null);
    }
    if (!d.moved) return;
    suppressClick = true; setTimeout(() => { suppressClick = false; }, 0);
    if (e.type !== "pointerup") {
      if (d.id) draw();
      return;
    }
    if (d.id) {
      const destination = nodeDrop(d.id, e);
      if (destination === "dismiss") { dismissOrphans([d.id]); return; }
      if (destination === "place") { positions[d.id] = draggedPosition(d, e); saveView(); }
      draw(); return;
    }
    if (d.unit) {
      const r = port.getBoundingClientRect();
      if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) return;
      const hit = document.elementFromPoint(e.clientX,e.clientY)?.closest("[data-node]");
      if (hit && hit.dataset.node !== d.unit) {
        feedback("此位置属于" + nodes.get(hit.dataset.node).label + "。请拖到画布空白处或同类节点。"); return;
      }
      const point = hit ? pos(d.unit) : {x: clamp((e.clientX-r.left+port.scrollLeft)/zoom-width/2, 0, 9000),
        y: clamp((e.clientY-r.top+port.scrollTop)/zoom-height/2, 0, 9000)};
      install(d.unit, d.impl, point);
    }
  }
  panel.addEventListener("pointerup", finish);
  panel.addEventListener("pointercancel", finish);
  panel.addEventListener("lostpointercapture", finish);
  renderCards(); library();
  return {
    select,
    refreshEdges: () => renderCards(false),
    refresh() { renderCards(); library(); },
    locateFeature(key) {
      search.value = "";
      library();
      const group = shelf.querySelector("[data-features]");
      if (!group) return;
      group.open = true;
      group.querySelector(`[data-plan="pack-${CSS.escape(key)}"]`)?.focus();
    },
    currentEngine: () => engine,
    updateNativeUnits(added, removed) {
      for (const id of removed) {
        nodes.delete(id);
        staged.delete(id);
        unplaced.delete(id);
        if (selected === id) selected = null;
      }
      for (const n of added) {
        nodes.set(n.id, {...n, catalogLabel:n.label, ...displayNames[n.id]});
        if (!n.sdkUnit) staged.add(n.id);
      }
    },
    project(value, nextEngine = engine) {
      profile = structuredClone(value); engine = nextEngine; renderCards(); library();
    },
    apply(value) {
      profile = structuredClone(value);
      unplaced.clear();
      staged.clear();
      if (selected && !active(nodes.get(selected))) selected = null;
      renderCards(); library(); feedback("");
    },
    hasMissing() { return assembly.missing.length > 0; },
    collect() {
      if (assembly.missing.length) {
        const error = Error("请先装入必需插件：" + assembly.missing.map(id => nodes.get(id).label).join("、"));
        error.component = assembly.missing[0];
        throw error;
      }
      return {engine, profile: structuredClone(profile)};
    },
    saveView
  };
}
