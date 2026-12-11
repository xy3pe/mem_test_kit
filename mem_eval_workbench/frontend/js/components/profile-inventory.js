// Source-code feature inventory modal body for SystemProfile editor.
import { api } from "../core/api.js";
import { escapeHTML } from "../core/format.js";

export function showFeatureInventory(host, catalog, graph, locate, loadSource = true) {
  const inventory = catalog.feature_inventory;
  const nodes = new Map(graph.nodes.map((n) => [n.id, n]));
  const ownerFor = (key) => graph.nodes.find((n) => n.fields.some((f) => f.key === key));
  const rows = inventory.features.map(([name, code, status, owner], i) => ({
    type: "特性",
    id: String(i + 1),
    name,
    code,
    status,
    owner,
    detail: inventory.limitations?.[i + 1],
  }));
  for (const [name, code] of inventory.operations) {
    rows.push({ type: "公共 API", name, code, status: "请求操作" });
  }
  for (const [ns, [name, ...targets]] of Object.entries(inventory.implementations)) {
    const key = ns + ".default.target";
    const choices = catalog.sut_schema.parameters[key]?.choices || {};
    const owner = ownerFor(key)?.id;
    for (const target of targets) {
      const engine = ns === "engine" && Object.hasOwn(catalog.engines, target);
      const selectable = engine || (ns !== "llm" && owner && Object.hasOwn(choices, target));
      rows.push({
        type: "原生实现",
        name,
        code: ns + "." + target,
        status: selectable ? "可选择" : ns === "llm" ? "评测使用 evaluation_llm" : "无独立选择器",
        owner: engine ? "engine" : owner,
      });
    }
  }
  for (const [code, field] of Object.entries(catalog.sut_schema.parameters)) {
    const pack = catalog.feature_packs.find((p) => Object.hasOwn(p.patch, code));
    const owner = ownerFor(code)?.id || (pack && nodes.has("pack:" + pack.id) ? "pack:" + pack.id : field.owner);
    rows.push({ type: "参数", name: field.label || code, code, status: "方案参数", owner });
  }
  host.innerHTML =
    '<div class="inventory-filters"><input type="search" aria-label="查找源码功能" placeholder="搜索功能或英文名"><select aria-label="查看类别"></select><small></small></div><div class="inventory-rows"></div>';
  const search = host.querySelector("input");
  const group = host.querySelector("select");
  const kinds = ["特性", "原生实现", "公共 API", "参数", "源码读参"];
  let sourceStatus = "";
  group.replaceChildren(...["全部", ...kinds].map((v) => new Option(v, v)));
  group.value = "特性";
  function render() {
    const query = search.value.trim().toLowerCase();
    const filtered = rows.filter(
      (r) =>
        (group.value === "全部" || r.type === group.value) &&
        (!query || [r.id, r.name, r.code, r.status, r.detail].join(" ").toLowerCase().includes(query)),
    );
    host.querySelector("small").textContent =
      filtered.length + " 项 · 清单 " + inventory.revision.slice(0, 12) + sourceStatus;
    host.querySelector(".inventory-rows").innerHTML =
      filtered
        .map((r) => {
          const owner = nodes.get(r.owner);
          const action = owner
            ? `<button type="button" data-owner="${escapeHTML(owner.id)}">${escapeHTML(owner.label)}</button>`
            : "";
          return (
            `<div><span>${escapeHTML(r.type + (r.id ? " " + r.id : ""))}</span>` +
            `<strong>${escapeHTML(r.name)}<code>${escapeHTML(r.code)}</code>${r.detail ? `<small>${escapeHTML(r.detail)}</small>` : ""}</strong>` +
            `<span>${escapeHTML(r.status)}</span>${action}</div>`
          );
        })
        .join("") ||
      (!loadSource && group.value === "源码读参" ? "此任务未归档源码读参索引" : "没有匹配项");
  }
  host.querySelector(".inventory-rows").onclick = (event) => {
    const button = event.target.closest("[data-owner]");
    if (button) locate(button.dataset.owner);
  };
  search.oninput = group.onchange = render;
  render();
  const output = host.querySelector("small");
  if (!loadSource) return;
  api("/api/canonical-profile/source-fields")
    .then(({ parameters, revision }) => {
      if (!output.isConnected) return;
      const byLeaf = new Map();
      for (const [key, spec] of Object.entries(catalog.sut_schema.parameters)) {
        const leaf = key.split(".").pop();
        const matches = byLeaf.get(leaf) || [];
        matches.push(ownerFor(key)?.id || spec.owner);
        byLeaf.set(leaf, matches);
      }
      for (const [key, sources] of Object.entries(parameters)) {
        const matches = byLeaf.get(key) || [];
        rows.push({
          type: "源码读参",
          name: key,
          code: sources.join(" · "),
          status: matches.length ? "存在同名参数" : "无同名控件",
          owner: matches.length === 1 ? matches[0] : "",
        });
      }
      if (revision !== inventory.revision) sourceStatus = " · 当前源码 " + revision.slice(0, 12);
      render();
    })
    .catch((error) => {
      if (output.isConnected) {
        sourceStatus = " · 源码读参加载失败：" + error.message;
        render();
      }
    });
}
