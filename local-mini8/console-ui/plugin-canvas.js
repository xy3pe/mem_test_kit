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
  const primary = edges.filter(e => parent.get(e.dest) === e);
  const children = new Map(ids.map(id => [id, []]));
  for (const e of edges) {
    if (parent.get(e.dest) === e) children.get(e.source).push(e.dest);
    else extra.get(e.source).push(e);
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
function canvasAssembly(enabled, edges, unplaced, dismissed, builtins) {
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
  const present = id => !unplaced.has(id) && (!dismissed.has(id) || connected.has(id));
  const links = placed.filter(e => present(e.source) && present(e.dest));
  const referenced = new Set(links.map(e => e.dest));
  const visible = new Set(enabled.filter(n => present(n.id) && (!n.builtin || (builtins && referenced.has(n.id)))).map(n => n.id));
  const orphans = [...visible].filter(id => !connected.has(id));
  return {visible, links, orphans, missing};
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

function mountPluginCanvas(panel, catalog, engines, initial, initialEngine, sourceId, copy) {
  const esc = escapeHTML;
  const fulltextIndexes = {
    "fulltext_store.default": {label:"记忆全文索引", detail:"索引构建器把记忆正文写到这个 Elasticsearch 索引，供关键词检索召回记忆。"},
    "fulltext_store.schema_entities": {label:"Schema 实体全文索引", detail:"Schema 演进器把实体名称等可搜索文本写到同一 Elasticsearch 服务的独立索引，供时序检索召回实体。"}
  };
  const nodes = new Map(catalog.nodes.map(n => [n.id, {...n, ...fulltextIndexes[n.id]}]));
  const fields = new Map(catalog.nodes.flatMap(n => n.fields.map(f => [f.key, f])));
  let profile = structuredClone(initial), engine = initialEngine, selected = null;
  let viewId = copy ? "new" : sourceId || "new", zoom = 0.9, positions = {}, builtins = false;
  const unplaced = new Set(), dismissed = new Set();
  const width = flowCardWidth, height = flowCardHeight, pad = 36;
  let assembly, overview, visibleEdges, defaultMode = "overview";
  let drag = null, suppressClick = false, dragFrame = 0;
  const stageNames = ["写入与构建", "查询与检索", "模型服务", "存储后端"];
  const colors = ["write", "query", "model", "store"];
  const tone = n => colors[stageNames.indexOf(n.stage)] || "core";
  const buttons = (action, label, title = label) =>
    `<button type="button" data-action="${action}" aria-label="${esc(title)}" title="${esc(title)}">${esc(label)}</button>`;
  const clamp = (v, low, high) => Math.min(high, Math.max(low, v));
  const storageKey = id => "mem2.plugin-canvas.v1." + id;
  function saveView(id = viewId) {
    viewId = id;
    try { localStorage.setItem(storageKey(id), JSON.stringify({positions, zoom, builtins, dismissed:[...dismissed]})); } catch {}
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
    if (Array.isArray(saved.dismissed)) {
      for (const id of saved.dismissed) if (nodes.has(id)) dismissed.add(id);
    }
  } catch {}

  const get = key => key.split(".").reduce((obj, part) => obj[part], profile);
  function set(key, value) {
    const parts = key.split("."), last = parts.pop();
    parts.reduce((obj, part) => obj[part], profile)[last] = value;
  }
  const active = n => !unplaced.has(n.id) && (!n.gate || get(n.gate));
  const pos = id => (drag?.id === id && drag.preview) || positions[id] || overview.positions[id];
  const implLabel = value => value === "${AML_LLM_PROVIDER:-openai}" ? "openai · 环境默认" : value;
  function implementation(n) {
    if (n.id === "engine") return engines[engine].label;
    if (n.target) return implLabel(get(n.target));
    if (n.builtin) return n.id.split(".").at(-1);
    return n.id === "temporal" ? "schema_temporal" : "";
  }
  panel.innerHTML = `<div class="flow-top"><div><h2>插件流程画布</h2><p>拖入插件组装流程，点击节点配置参数。</p></div>
    <div class="flow-tools">${buttons("orphans", "移除游离单元")}${buttons("empty", "空白拼装")}${buttons("globals", "全局设置")}${buttons("layout", "自动布局")}${buttons("wide", "展开画布")}
      <div class="flow-missing" hidden><div role="status"><strong></strong><span></span></div>${buttons("complete", "补齐必需插件")}</div></div></div>
    <div class="flow-shell"><aside class="flow-library" aria-label="插件库"><h3>插件库</h3>
    <input type="search" aria-label="搜索插件" placeholder="搜索插件或实现"><div class="flow-items"></div></aside>
    <div class="flow-work"><div class="flow-bar"><strong>主流程</strong>
      <div class="flow-views" role="group" aria-label="连线视图">${buttons("overview", "流程总览")}${buttons("all", "全部连线")}</div>
      <span class="flow-key"></span>
      <label><input type="checkbox" data-builtins> 内置依赖</label>
      <div class="flow-zoom">${buttons("out", "−", "缩小画布")}<output aria-label="缩放比例"></output>${buttons("in", "＋", "放大画布")}${buttons("fit", "适应")}</div></div>
    <div class="flow-port" tabindex="0" role="region" aria-label="主流程画布"><div class="flow-space"><div class="flow-world">
      <svg class="flow-wires" aria-hidden="true"><defs>${["normal", "incoming", "outgoing"].map(state =>
        `<marker id="flow-tip-${state}" class="${state}" viewBox="0 0 10 10" refX="10" refY="5" markerWidth="4" markerHeight="4" orient="auto"><path d="M0 0 L10 5 L0 10 Z"/></marker>`
      ).join("")}</defs><g></g></svg>
      <div class="flow-cards"></div></div></div></div><div class="flow-foot"><span class="flow-count"></span><span>点击空白处返回总览 · 拖动平移 · Ctrl / ⌘ + 滚轮缩放</span></div></div>
    <aside class="flow-inspector" aria-label="节点配置" hidden></aside></div><div class="flow-feedback" role="status"></div>`;
  const q = sel => panel.querySelector(sel);
  const port = q(".flow-port"), world = q(".flow-world"), space = q(".flow-space");
  const cards = q(".flow-cards"), wires = q(".flow-wires g"), inspector = q(".flow-inspector");
  const libraryPanel = q(".flow-library"), shelf = q(".flow-items"), search = q("input[type=search]");
  const missingNotice = q(".flow-missing");
  const builtinCheck = q("[data-builtins]");
  builtinCheck.checked = builtins;
  let worldWidth, worldHeight;
  const feedback = message => { q(".flow-feedback").textContent = message; };
  const changed = () => panel.dispatchEvent(new Event("profilechange", {bubbles: true}));
  function library() {
    const query = search.value.trim().toLowerCase();
    const openGroups = new Set([...shelf.querySelectorAll("details[open]")].map(d => d.dataset.stage));
    if (!shelf.childElementCount) openGroups.add("写入与构建");
    const stages = stageNames.map(stage => {
      const items = [];
      for (const n of nodes.values()) {
        if (n.stage !== stage) continue;
        const options = n.target ? Object.keys(fields.get(n.target).choices) : [""];
        for (const value of options) {
          const label = implLabel(value) || "时序分支";
          if (!(n.label + n.id + label).toLowerCase().includes(query)) continue;
          const used = assembly.visible.has(n.id) && (!n.target || get(n.target) === value);
          items.push(`<button type="button" class="flow-item ${tone(n)}" data-unit="${esc(n.id)}" data-impl="${esc(value)}" aria-label="装入${esc(n.label)} ${esc(label)}">
            <i class="flow-dot"></i><span><strong>${esc(n.label)}</strong><small>${esc(label)}</small></span><b title="${used ? "已装入" : "可装入"}">${used ? "✓" : "＋"}</b></button>`);
        }
      }
      return items.length ? `<details data-stage="${stage}" ${query || openGroups.has(stage) ? "open" : ""}><summary>${stage}</summary>${items.join("")}</details>` : "";
    }).join("");
    shelf.innerHTML = stages || "<p>没有匹配的插件</p>";
  }
  function focused() { return selected && selected !== "globals"; }
  function renderCards() {
    const enabled = [...nodes.values()].filter(n => n.id !== "globals" && (!n.gate || get(n.gate)));
    const edges = catalog.edges.filter(e => Object.entries(e.when).every(([key,v]) => get(key) === v));
    assembly = canvasAssembly(enabled, edges, unplaced, dismissed, builtins);
    const ids = assembly.visible;
    if (focused() && !ids.has(selected)) selected = null;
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
        <span class="flow-card-stage"><i class="flow-dot"></i>${esc(n.stage)}${badge}</span><strong>${esc(n.label)}</strong><small>${esc(implementation(n))}</small>
      </button>`;
    }).join("");
    const mode = focused() ? "focus" : defaultMode;
    for (const action of ["overview", "all"])
      q('[data-action="'+action+'"]').setAttribute("aria-pressed", String(action === mode));
    q(".flow-key").innerHTML = mode === "focus" ?
      '<span class="flow-swatch incoming">调用方</span> → <strong>'+esc(nodes.get(selected).label)+'</strong> → <span class="flow-swatch outgoing">依赖项</span>' :
      mode === "overview" ? "箭头指向依赖 · ＋表示已收起的引用" : "箭头指向依赖";
    const remove = q('[data-action="orphans"]');
    remove.hidden = !assembly.orphans.length;
    remove.textContent = "移除游离单元（" + assembly.orphans.length + "）";
    remove.setAttribute("aria-label", remove.textContent);
    remove.title = "移除画布上未接入记忆引擎的单元";
    missingNotice.hidden = !assembly.missing.length;
    missingNotice.querySelector("strong").textContent = "缺失必要组件（" + assembly.missing.length + "）";
    missingNotice.querySelector("span").textContent = assembly.missing.map(id => nodes.get(id).label).join("、");
    inspect();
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
        const state = !focused() ? "normal" : source === selected ? "outgoing" : "incoming";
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
    const value = get(f.key), disabled = f.targets && !f.targets.includes(get(n.target));
    const attrs = `data-field="${esc(f.key)}" aria-label="${esc(f.label)}" ${disabled ? "disabled" : ""}`;
    let input;
    if (f.type === "boolean") input = `<span class="memory-switch"><input type="checkbox" role="switch" ${attrs} ${value ? "checked" : ""}><span aria-hidden="true"></span></span>`;
    else if (f.choices) {
      const choices = Object.entries(f.choices);
      input = choices.length === 1 ? `<input readonly ${attrs} value="${esc(value)}">` :
        `<select ${attrs}>${choices.map(([v, name]) => opt(v, implLabel(name), value)).join("")}</select>`;
    } else {
      const numeric = ["integer", "number"].includes(f.type);
      input = `<input ${attrs} type="${numeric ? "number" : "text"}" ${numeric ? `step="${f.type === "integer" ? 1 : "any"}" min="${f.min}" max="${f.max}"` : ""} value="${esc(value ?? "null")}" autocomplete="off">`;
    }
    const hint = disabled ? "适用于 " + f.targets.join(" / ") : f.help;
    return `<label class="flow-field ${f.type === "boolean" ? "toggle" : ""}" title="${esc(hint)}"><strong>${esc(f.label)}</strong>${input}<small>${esc(hint)}</small></label>`;
  }
  function inspect() {
    inspector.hidden = !selected;
    panel.classList.toggle("with-inspector", !!selected);
    if (!selected) { inspector.replaceChildren(); return; }
    const n = nodes.get(selected);
    const groups = new Map();
    for (const f of n.fields) {
      if (!groups.has(f.section)) groups.set(f.section, []);
      groups.get(f.section).push(f);
    }
    const order = ["插件实现", "接入主流程", "实例参数", "检索参数", "时序检索", "流程设置", "共享默认值", "依赖实例"];
    let sections = order.filter(s => groups.has(s)).map((s, i) =>
      `<details ${i < 2 || s === "实例参数" ? "open" : ""}><summary>${esc(s)}</summary>${groups.get(s).map(f => control(f, n)).join("")}</details>`).join("");
    if (n.id === "engine") sections = `<label class="flow-field"><strong>记忆引擎</strong><select data-engine aria-label="记忆引擎">${Object.entries(engines).map(([k, v]) => opt(k, v.label, engine)).join("")}</select><small>${esc(engines[engine].description)}</small></label>`;
    const orphan = assembly.orphans.includes(n.id);
    const links = assembly.links.filter(e => e.source === n.id || e.dest === n.id)
      .sort((a,b) => Number(a.source === n.id) - Number(b.source === n.id));
    const relations = links.map(e => {
      const outgoing = e.source === n.id, other = nodes.get(outgoing ? e.dest : e.source);
      const hidden = other.builtin && !builtins ? ' <small>内置 · 点击显示</small>' : '';
      return `<button type="button" data-related="${esc(other.id)}" title="${esc(e.label)}"><span class="flow-swatch ${outgoing ? "outgoing" : "incoming"}">${outgoing ? "依赖项" : "调用方"}</span>${esc(other.label)}${hidden}</button>`;
    }).join("");
    inspector.innerHTML = `<header><div><small>${esc(n.stage)}</small><h3>${esc(n.label)}</h3></div>${buttons("close", "×", "关闭节点配置")}</header>
      <div class="flow-properties">${orphan ? buttons("dismiss", "移除此游离单元") : ""}${n.detail ? `<p><code>${esc(n.id)}</code><br>${esc(n.detail)}</p>` : ""}${n.builtin ? "<p>此依赖由 SDK 或评测装配提供。</p>" : ""}${relations ? `<details class="flow-relations" open><summary>直接关联 · ${links.length}</summary>${relations}</details>` : ""}${sections}
      ${!orphan && (n.target || n.gate) && active(n) ? buttons("remove", "从主流程移除") : ""}</div>`;
  }
  function select(id, center = false) {
    selected = id;
    renderCards();
    if (center && id && id !== "globals") {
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
    const restored = dismissed.delete(id);
    let note = "";
    if (n.target) note = write(n.target, impl);
    if (n.gate && !active(n)) note += write(n.gate, true);
    if (point) positions[id] = point;
    if (point || restored) saveView();
    select(id, !point); library();
    feedback(n.label + "已装入主流程。" + note);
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
    for (const id of ids) dismissed.add(id);
    renderCards(); library(); saveView();
    feedback("已从画布移除 " + ids.length + " 个游离单元。");
  }
  panel.addEventListener("click", event => {
    if (suppressClick) { event.preventDefault(); return; }
    const button = event.target.closest("button");
    if (!button) return;
    const {action, node, unit, impl, related} = button.dataset;
    if (node) { select(node); return; }
    if (unit) { install(unit, impl); return; }
    if (related) {
      if (nodes.get(related).builtin) { builtins = builtinCheck.checked = true; saveView(); }
      select(related, true); return;
    }
    if (action === "overview" || action === "all") { defaultMode = action; select(null); }
    if (action === "globals") select("globals");
    if (action === "close") select(null);
    if (action === "orphans" || action === "dismiss") {
      const ids = assembly.orphans.filter(id => action === "orphans" || id === selected);
      dismissOrphans(ids);
    }
    if (action === "in" || action === "out") scale(zoom * (action === "in" ? 1.2 : 1/1.2));
    if (action === "fit") fit();
    if (action === "empty") {
      for (const n of nodes.values()) {
        if (n.gate) write(n.gate, false);
        else if (n.target) unplaced.add(n.id);
      }
      port.scrollTo(0,0); select(null); library();
      feedback("从左侧拖入插件。装齐必需插件后可保存或导出。");
    }
    if (action === "complete") {
      for (const id of assembly.missing) unplaced.delete(id);
      renderCards(); library(); feedback("必需插件已按当前配置装入。");
    }
    if (action === "layout") { positions = {}; draw(); fit(); feedback("已按流程依赖重新排列。"); }
    if (action === "wide") {
      const wide = panel.classList.toggle("flow-wide");
      button.textContent = wide ? "收起画布" : "展开画布";
      button.setAttribute("aria-label", button.textContent);
      button.title = button.textContent;
    }
    if (action === "remove") {
      const n = nodes.get(selected);
      if (n.gate) write(n.gate, false);
      else { unplaced.add(n.id); changed(); }
      select(null); library();
      feedback(n.label + "已从流程移除，实例参数已保留。");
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
  inspector.oninput = ({target}) => {
    if (target.matches("input[data-field]:not([type=checkbox])")) {
      const note = edit(target);
      if (note) feedback(note);
    }
  };
  inspector.onchange = ({target}) => {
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
    if (node && step && e.altKey) {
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
        drag.ghost.textContent = nodes.get(drag.unit).label + " · " + (implLabel(drag.impl) || "时序检索");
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
    apply(value) {
      profile = structuredClone(value);
      unplaced.clear();
      if (selected && !active(nodes.get(selected))) selected = null;
      renderCards(); library(); feedback("");
    },
    collect() {
      if (assembly.missing.length) throw Error("请先装入必需插件：" + assembly.missing.map(id => nodes.get(id).label).join("、"));
      return {engine, profile: structuredClone(profile)};
    },
    saveView
  };
}
