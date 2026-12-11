// Pure layout, routing, assembly, drop-target, and sidebar sizing algorithms for Plugin Canvas.

export const flowCardWidth = 166;
export const flowCardHeight = 64;
export const flowDragThreshold = 5;

// Pick the deepest caller for each shared dependency. A direct shortcut is
// therefore folded whenever its intermediate caller is already on the canvas.
export function canvasOverview(ids, edges) {
  const outgoing = new Map(ids.map((id) => [id, []]));
  const incoming = new Map(ids.map((id) => [id, 0]));
  const depth = new Map(ids.map((id) => [id, 0]));
  const parent = new Map();
  const extra = new Map(ids.map((id) => [id, []]));
  for (const edge of edges) {
    outgoing.get(edge.source).push(edge);
    incoming.set(edge.dest, incoming.get(edge.dest) + 1);
  }
  const queue = ids.filter((id) => incoming.get(id) === 0);
  for (const id of queue) {
    for (const { dest } of outgoing.get(id)) {
      depth.set(dest, Math.max(depth.get(dest), depth.get(id) + 1));
      incoming.set(dest, incoming.get(dest) - 1);
      if (!incoming.get(dest)) queue.push(dest);
    }
  }
  for (const e of edges) {
    if (incoming.get(e.dest)) continue;
    if (!parent.has(e.dest) || depth.get(e.source) > depth.get(parent.get(e.dest).source)) {
      parent.set(e.dest, e);
    }
  }
  const primary = edges.filter((e) => parent.get(e.dest) === e || e.access);
  const children = new Map(ids.map((id) => [id, []]));
  for (const e of edges) {
    if (parent.get(e.dest) === e) children.get(e.source).push(e.dest);
    else if (!e.access) extra.get(e.source).push(e);
  }

  function forest(roots) {
    if (roots.length >= 4 && roots.every((id) => !children.get(id).length)) {
      const last = roots.length - 1;
      const span = Math.max(2, last - 1.5);
      return roots.map((id, i) => {
        if (i === 0 || i === last) return { id, column: 0, row: i ? span : 0 };
        return { id, column: 1, row: span / 2 + i - last / 2 };
      });
    }
    const points = [];
    const bottom = [];
    for (const id of roots) {
      const branch = forest(children.get(id));
      const rootRow = branch.length
        ? (branch[0].row + branch.filter((p) => p.column === 0).at(-1).row) / 2
        : 0;
      const tree = [
        { id, column: 0, row: rootRow },
        ...branch.map((p) => ({ ...p, column: p.column + 1 })),
      ];
      const shift = Math.max(0, ...tree.map((p) => (bottom[p.column] ?? -1) + 1 - p.row));
      for (const p of tree) {
        p.row += shift;
        bottom[p.column] = Math.max(bottom[p.column] ?? 0, p.row);
        points.push(p);
      }
    }
    return points;
  }

  const positions = {};
  for (const { id, column, row } of forest(ids.filter((id) => !parent.has(id)))) {
    positions[id] = { x: 36 + column * 282, y: 32 + row * 88 };
  }
  return { primary, extra, positions };
}

export function canvasConnections(edges, boxes) {
  const sides = new Map();
  function port(id, peer, dx, dy, gap) {
    const box = boxes[id];
    const other = boxes[peer];
    const point = {
      x: box.x + flowCardWidth / 2 + dx * (flowCardWidth / 2 + gap),
      y: box.y + flowCardHeight / 2 + dy * (flowCardHeight / 2 + gap),
      dx,
      dy,
    };
    const key = [id, dx, dy].join(" ");
    if (!sides.has(key)) sides.set(key, []);
    sides.get(key).push({ point, order: dx ? other.y : other.x });
    return point;
  }
  const connections = edges.map((edge) => {
    const a = boxes[edge.source];
    const b = boxes[edge.dest];
    const vertical = Math.abs(b.x - a.x) < flowCardWidth + 14 && Math.abs(b.y - a.y) >= flowCardHeight + 8;
    const dx = vertical ? 0 : Math.sign(b.x - a.x) || 1;
    const dy = vertical ? Math.sign(b.y - a.y) : 0;
    return {
      edge,
      start: port(edge.source, edge.dest, dx, dy, 1),
      end: port(edge.dest, edge.source, -dx, -dy, 3),
    };
  });
  for (const ports of sides.values()) {
    ports.sort((a, b) => a.order - b.order);
    ports.forEach(({ point }, i) => {
      const step = Math.min(
        12,
        ((point.dx ? flowCardHeight : flowCardWidth) - 18) / Math.max(1, ports.length - 1),
      );
      point[point.dx ? "y" : "x"] += (i - (ports.length - 1) / 2) * step;
    });
  }
  return connections;
}

export function canvasRoute({ edge, start, end }, boxes, used) {
  const fmt = (p) => Math.round(p.x * 10) / 10 + "," + Math.round(p.y * 10) / 10;
  const distance = (a, b) => Math.hypot(b.x - a.x, b.y - a.y);
  const step = (p, d) => ({ x: p.x + p.dx * d, y: p.y + p.dy * d });
  const lerp = (a, b, t) => ({ x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t });
  const rectangles = Object.entries(boxes).map(([id, p]) => ({
    id,
    l: p.x - 5,
    r: p.x + flowCardWidth + 5,
    t: p.y - 5,
    b: p.y + flowCardHeight + 5,
  }));
  const others = rectangles.filter((r) => r.id !== edge.source && r.id !== edge.dest);
  function intersects(a, b, r) {
    let low = 0;
    let high = 1;
    for (const [axis, min, max] of [["x", r.l, r.r], ["y", r.t, r.b]]) {
      const delta = b[axis] - a[axis];
      if (!delta) {
        if (a[axis] < min || a[axis] > max) return false;
      } else {
        const lo = (min - a[axis]) / delta;
        const hi = (max - a[axis]) / delta;
        low = Math.max(low, Math.min(lo, hi));
        high = Math.min(high, Math.max(lo, hi));
      }
    }
    return low <= high;
  }
  const segments = (points) => points.slice(1).map((b, i) => [points[i], b]);
  function register(points) {
    for (const [a, b] of segments(points)) {
      if (distance(a, b) > 2) used.push([a, b]);
    }
  }
  function trackCost(a, b) {
    const horizontal = a.y === b.y;
    const axis = horizontal ? "x" : "y";
    const cross = horizontal ? "y" : "x";
    const lo = Math.min(a[axis], b[axis]);
    const hi = Math.max(a[axis], b[axis]);
    let cost = 0;
    for (const [p, q] of used) {
      if (Math.abs(p[cross] - a[cross]) < 5 && Math.abs(q[cross] - a[cross]) < 5) {
        cost += 4 * Math.max(0, Math.min(hi, Math.max(p[axis], q[axis])) - Math.max(lo, Math.min(p[axis], q[axis])));
      }
    }
    return cost;
  }

  const aligned = start.dx ? start.y === end.y : start.x === end.x;
  const ahead = (end.x - start.x) * start.dx + (end.y - start.y) * start.dy;
  if (ahead > 0 && aligned && !others.some((r) => intersects(start, end, r)) && !trackCost(start, end)) {
    register([start, end]);
    return "M" + fmt(start) + " L" + fmt(end);
  }
  if (ahead > 0 && !aligned) {
    const arm = Math.min(145, ahead * 0.5);
    const a = step(start, arm);
    const b = step(end, arm);
    const samples = Array.from({ length: 21 }, (_, i) => {
      const t = i / 20;
      return lerp(lerp(lerp(start, a, t), lerp(a, b, t), t), lerp(lerp(a, b, t), lerp(b, end, t), t), t);
    });
    if (!segments(samples).some(([p, q]) => others.some((r) => intersects(p, q, r)))) {
      register(samples);
      return "M" + fmt(start) + " C" + fmt(a) + " " + fmt(b) + " " + fmt(end);
    }
  }

  const from = step(start, 12);
  const to = step(end, 12);
  const xs = new Set([from.x, to.x]);
  const ys = new Set([from.y, to.y]);
  for (const r of rectangles) {
    for (const gap of [8, 18]) {
      xs.add(Math.max(1, r.l - gap));
      xs.add(r.r + gap);
      ys.add(Math.max(1, r.t - gap));
      ys.add(r.b + gap);
    }
  }
  const col = [...xs].sort((a, b) => a - b);
  const row = [...ys].sort((a, b) => a - b);
  const stubs = [start, from, to, end];
  let best = null;
  let bestCost = Infinity;
  function consider(points) {
    let cost = 0;
    for (const [a, b] of segments(points)) {
      if (a.x === b.x && a.y === b.y) continue;
      if (rectangles.some((r) => intersects(a, b, r))) return;
      cost += distance(a, b) + trackCost(a, b);
    }
    if (cost < bestCost) {
      bestCost = cost;
      best = points;
    }
  }
  for (const y of row) consider([from, { x: from.x, y }, { x: to.x, y }, to]);
  for (const x of col) consider([from, { x, y: from.y }, { x, y: to.y }, to]);

  if (!best) {
    const colOf = (x) => col.indexOf(x);
    const rowOf = (y) => row.indexOf(y);
    const queue = [];
    const costs = new Map();
    function enqueue(i, j, heading, parent, cost) {
      const key = [i, j, heading].join("/");
      if (cost >= (costs.get(key) ?? Infinity)) return;
      costs.set(key, cost);
      const p = { x: col[i], y: row[j] };
      const rank = cost + Math.abs(to.x - p.x) + Math.abs(to.y - p.y);
      let k = queue.length;
      while (k && queue[k - 1].rank < rank) k--;
      queue.splice(k, 0, { i, j, p, heading, parent, cost, key, rank });
    }
    enqueue(colOf(from.x), rowOf(from.y), start.dx ? "x" : "y", null, 0);
    while (queue.length) {
      const current = queue.pop();
      const { i, j, p, heading, cost } = current;
      if (cost !== costs.get(current.key)) continue;
      if (p.x === to.x && p.y === to.y) {
        best = [];
        for (let item = current; item; item = item.parent) best.unshift(item.p);
        break;
      }
      for (const [di, dj] of [[1, 0], [-1, 0], [0, 1], [0, -1]]) {
        const x = col[i + di];
        const y = row[j + dj];
        const next = { x, y };
        if (x === undefined || y === undefined || rectangles.some((r) => intersects(p, next, r))) continue;
        const axis = di ? "x" : "y";
        enqueue(i + di, j + dj, axis, current, cost + distance(p, next) + (axis === heading ? 0 : 18) + trackCost(p, next));
      }
    }
  }
  const points = [];
  for (const p of best ? [start, ...best, end] : stubs) {
    const a = points.at(-2);
    const b = points.at(-1);
    if (b && p.x === b.x && p.y === b.y) continue;
    if (a && ((a.x === b.x && b.x === p.x) || (a.y === b.y && b.y === p.y))) points.pop();
    points.push(p);
  }
  register(points);
  let path = "M" + fmt(start);
  for (let i = 1; i < points.length - 1; i++) {
    const a = points[i - 1];
    const b = points[i];
    const c = points[i + 1];
    const before = distance(a, b);
    const after = distance(b, c);
    const radius = Math.min(8, before / 2, after / 2);
    path += " L" + fmt(lerp(b, a, radius / before)) + " Q" + fmt(b) + " " + fmt(lerp(b, c, radius / after));
  }
  return path + " L" + fmt(end);
}

export function canvasAssembly(enabled, edges, unplaced, staged, builtins) {
  const ids = new Set(enabled.map((n) => n.id));
  const configured = edges.filter((e) => ids.has(e.source) && ids.has(e.dest));
  function fromEngine(links) {
    const dependencies = new Map();
    for (const { source, dest } of links) {
      if (!dependencies.has(source)) dependencies.set(source, []);
      dependencies.get(source).push(dest);
    }
    const reached = new Set(["engine"]);
    for (const id of reached) {
      for (const dest of dependencies.get(id) || []) reached.add(dest);
    }
    return reached;
  }
  const placed = configured.filter((e) => !unplaced.has(e.source) && !unplaced.has(e.dest));
  const connected = fromEngine(placed);
  const required = unplaced.size ? fromEngine(configured) : connected;
  const missing = [...unplaced].filter((id) => required.has(id));
  const present = (id) => !unplaced.has(id) && (connected.has(id) || staged.has(id));
  const links = placed.filter((e) => present(e.source) && present(e.dest));
  const referenced = new Set(links.map((e) => e.dest));
  const visible = new Set(
    enabled.filter((n) => present(n.id) && (!n.builtin || (builtins && referenced.has(n.id)))).map((n) => n.id),
  );
  const orphans = [...visible].filter((id) => !connected.has(id));
  return { visible, links, orphans, missing, required };
}

export function canvasNodeDrop(id, hit, port, libraryPanel, orphans) {
  if (libraryPanel.contains(hit) && orphans.includes(id)) return "dismiss";
  return port.contains(hit) ? "place" : "cancel";
}

export function canvasBlankTap(press, release) {
  return (
    release.type === "pointerup" &&
    !press.moved &&
    !press.id &&
    !press.unit &&
    Math.hypot(release.clientX - press.x, release.clientY - press.y) < flowDragThreshold
  );
}

export function canvasSidebarSize(side, available, preferred) {
  const left = side === "library";
  const min = left ? 128 : 210;
  const max = Math.max(min, Math.min(left ? 540 : 760, Math.floor(available * (left ? 0.28 : 0.37))));
  const initial = left ? 160 : Math.max(235, Math.min(325, available * 0.21));
  const width = Math.round(Math.min(max, Math.max(min, Number.isFinite(preferred) ? preferred : initial)));
  return { min, max, width };
}

export function mountCanvasSplitters(shell) {
  for (const handle of shell.querySelectorAll("[data-sidebar]")) {
    const side = handle.dataset.sidebar;
    const direction = side === "library" ? 1 : -1;
    handle.setAttribute("aria-controls", shell.querySelector(".flow-" + side).id);
    const key = "mem_eval.plugin-canvas.width." + side;
    let preferred;
    let gesture;
    try { preferred = JSON.parse(localStorage.getItem(key)); } catch { /* ignore */ }
    function render() {
      const { min, max, width } = canvasSidebarSize(side, shell.clientWidth, preferred);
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
      try { localStorage.setItem(key, JSON.stringify(preferred)); } catch { /* ignore */ }
    }
    handle.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || !e.isPrimary || gesture) return;
      gesture = { id: e.pointerId, x: e.clientX, width: render(), previous: preferred };
      handle.setPointerCapture(e.pointerId);
    });
    handle.addEventListener("pointermove", (e) => {
      if (gesture?.id === e.pointerId) change(gesture.width + direction * (e.clientX - gesture.x));
    });
    handle.addEventListener("pointerup", (e) => {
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
    handle.addEventListener("keydown", (e) => {
      const { width, min, max } = canvasSidebarSize(side, shell.clientWidth, preferred);
      const sizes = { ArrowLeft: width - direction * 16, ArrowRight: width + direction * 16, Home: min, End: max };
      if (!Object.hasOwn(sizes, e.key)) return;
      e.preventDefault();
      change(sizes[e.key]);
      persist();
    });
    render();
    new ResizeObserver(render).observe(shell);
  }
}
