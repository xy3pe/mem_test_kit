import assert from "node:assert/strict";
import test from "node:test";
import {
  canvasAssembly,
  canvasBlankTap,
  canvasConnections,
  canvasNodeDrop,
  canvasOverview,
  canvasRoute,
  canvasSidebarSize,
} from "../../../../mem_eval_workbench/frontend/js/components/canvas-layout.js";
import {
  nativeCanvasEdges,
  nativeCanvasGraph,
} from "../../../../mem_eval_workbench/frontend/js/components/native-canvas.js";

const edge = (source, dest) => ({ source, dest });

test("a native named dependency replaces the catalogue default and retains its activation condition", () => {
  const doc = { retriever: { default: { params: { reranker: "research" } } }, reranker: { default: {}, research: {} } };
  const catalog = [
    { source: "retriever.default", dest: "reranker.default", label: "精排器实例", when: { "globals.rerank_enabled": true } },
  ];
  const edges = nativeCanvasEdges(catalog, nativeCanvasGraph(doc).edges);
  assert.equal(edges.length, 1);
  assert.equal(edges[0].dest, "reranker.research");
  assert.equal(edges[0].when["globals.rerank_enabled"], true);
  assert.equal(edges[0].reference, "retriever.default.params.reranker");
});

test("sidebars keep separate preferences, clamp to the current viewport and leave space for the graph", () => {
  const width = (side, space, preferred) => canvasSidebarSize(side, space, preferred).width;
  assert.equal(width("library", 1600), 160);
  assert.equal(width("inspector", 1600), 325);
  assert.equal(width("library", 1600, 310), 310);
  assert.equal(width("inspector", 1600, 490), 490);
  assert.equal(width("library", 1000, 10), 128);
  assert.equal(width("inspector", 1000, 10), 210);
  assert.ok(921 - width("library", 921, 3000) - width("inspector", 921, 3000) - 20 >= 300);
});

test("overview preserves each reachable node and folds shared dependencies and shortcuts", () => {
  const a = edge("engine", "writer");
  const b = edge("writer", "storage");
  const c = edge("engine", "storage");
  const d = edge("engine", "reader");
  const e = edge("reader", "storage");
  const nodes = ["engine", "writer", "reader", "storage"];
  const graph = canvasOverview(nodes, [a, b, c, d, e]);
  assert.deepEqual(new Set(graph.primary), new Set([a, b, d]));
  assert.deepEqual(Array.from(graph.extra.get("reader")), [e]);
  assert.deepEqual(Array.from(graph.extra.get("engine")), [c]);
  assert.ok(graph.positions.storage.x > graph.positions.writer.x);
  assert.ok(graph.positions.reader.y !== graph.positions.writer.y);
  assert.deepEqual(new Set(canvasOverview(nodes, [a, c, d]).primary), new Set([a, c, d]));
});

test("parallel dependencies get separate anchors and nearby vertical neighbors use facing sides", () => {
  const boxes = { a: { x: 30, y: 30 }, b: { x: 32, y: 180 }, c: { x: 240, y: 10 }, d: { x: 240, y: 95 } };
  const [vertical, upper, lower] = canvasConnections([edge("a", "b"), edge("a", "c"), edge("a", "d")], boxes);
  assert.equal(vertical.start.dy, 1);
  assert.equal(vertical.end.dy, -1);
  assert.equal(upper.start.dx, 1);
  assert.ok(upper.start.y < lower.start.y);
});

test("horizontal routes are straight in clear space and round their detour past a blocking card", () => {
  const boxes = { a: { x: 35, y: 50 }, b: { x: 620, y: 50 } };
  const [line] = canvasConnections([edge("a", "b")], boxes);
  const direct = canvasRoute(line, boxes, []);
  assert.match(direct, /^M[^CLQ]+L[^CLQ]+$/);
  boxes.block = { x: 305, y: 50 };
  const segments = [];
  const around = canvasRoute(line, boxes, segments);
  assert.match(around, /Q/);
  assert.ok(segments.some(([p1, p2]) => Math.min(p1.x, p2.x) <= 305 && Math.max(p1.x, p2.x) >= 471));
  for (const [p1, p2] of segments) {
    assert.ok(
      Math.max(p1.x, p2.x) < 305 ||
        Math.min(p1.x, p2.x) > 471 ||
        Math.max(p1.y, p2.y) < 50 ||
        Math.min(p1.y, p2.y) > 114,
      "wire crosses the blocking card",
    );
  }
});

test("wide terminal fans fit in two columns without card collisions or invented edges", () => {
  const leaves = ["llm", "embedding", "kv", "vector", "fulltext"];
  const edges = leaves.map((id) => edge("builder", id));
  const graph = canvasOverview(["builder", ...leaves], edges);
  const columns = new Map();
  for (const id of leaves) {
    const { x, y } = graph.positions[id];
    assert.ok(x > graph.positions.builder.x);
    if (!columns.has(x)) columns.set(x, []);
    columns.get(x).push(y);
  }
  assert.equal(columns.size, 2);
  for (const rows of columns.values()) {
    rows.sort((a, b) => a - b);
    assert.ok(rows.slice(1).every((row, i) => row - rows[i] >= 64));
  }
  assert.deepEqual(new Set(graph.primary), new Set(edges));
});

test("only reachable or explicitly placed units appear on the canvas as dependencies change", () => {
  const nodes = ["engine", "writer", "schema", "schemaVector", "index", "shared", "builtin"].map((id) => ({
    id,
    builtin: id === "builtin",
  }));
  const edges = [
    edge("engine", "writer"),
    edge("writer", "builtin"),
    edge("builtin", "shared"),
    edge("schema", "index"),
  ];
  const assemble = (links, removed = new Set(), placed = new Set()) =>
    canvasAssembly(nodes, links, removed, placed, false);
  const initial = assemble(edges);
  assert.deepEqual(new Set(initial.visible), new Set(["engine", "writer", "shared"]));
  assert.deepEqual(Array.from(initial.orphans), []);
  assert.deepEqual(Array.from(initial.missing), []);
  const staged = assemble(edges, new Set(), new Set(["schema"]));
  assert.deepEqual(Array.from(staged.orphans), ["schema"]);
  assert.ok(!staged.visible.has("index"));
  const restored = assemble([...edges, edge("writer", "schema")]);
  assert.ok(restored.visible.has("schema") && restored.visible.has("index"));
  assert.ok(!restored.visible.has("schemaVector"));
  assert.deepEqual(Array.from(assemble(edges, new Set(["writer", "schema"])).missing), ["writer"]);
});

test("only a completed tap on the canvas background returns to overview", () => {
  const press = { x: 20, y: 30, moved: false };
  const release = { type: "pointerup", clientX: 22, clientY: 30 };
  assert.equal(canvasBlankTap(press, release), true);
  for (const gesture of [{ id: "engine" }, { unit: "writer" }, { moved: true }]) {
    assert.equal(canvasBlankTap({ ...press, ...gesture }, release), false);
  }
  assert.equal(canvasBlankTap(press, { ...release, type: "pointercancel" }), false);
  assert.equal(canvasBlankTap(press, { ...release, clientX: 80 }), false);
});

test("returning a card to the plugin library removes only orphans and only at the release target", () => {
  const item = {};
  const library = { contains: (node) => node === item || node === library };
  const grid = {};
  const port = { contains: (node) => node === grid || node === port };
  const destination = (id, hit) => canvasNodeDrop(id, hit, port, library, ["schema"]);
  assert.equal(destination("schema", library), "dismiss");
  assert.equal(destination("schema", item), "dismiss");
  assert.equal(destination("writer", item), "cancel");
  assert.equal(destination("schema", grid), "place");
  assert.equal(destination("writer", port), "place");
  assert.equal(destination("schema", null), "cancel");
});
