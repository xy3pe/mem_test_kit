// Profile graph construction, native field indexing, inspector property panels, and validation.
import { escapeHTML, opt } from "../core/format.js";
import { flowSwitch } from "./canvas-inspector.js";
import { addSdkAssembly, nativeCanvasEdges, nativeCanvasGraph, sdkCanvasId } from "./native-canvas.js";

export const packOwners = {
  write_infer: "evolver.default",
  hybrid_recall: "constructor.default",
  query_rewrite: "query_parser.default",
  schema_temporal: "evolver.default",
  entity_recall: "constructor.default",
  layered_index: "constructor.default",
  api_rerank: "retriever.default",
  overlap_rerank: "retriever.default",
};

export const requiredPacks = ["write_infer", "hybrid_recall", "query_rewrite"];

export function flattenProfile(tree, prefix = "", out = {}, specs = {}) {
  for (const [key, value] of Object.entries(tree)) {
    const path = prefix ? prefix + "." + key : key;
    if (value && typeof value === "object" && !Array.isArray(value) && specs[path]?.type !== "records") {
      flattenProfile(value, path, out, specs);
    } else {
      out[path] = value;
    }
  }
  return out;
}

export function setProfileField(tree, path, value) {
  const parts = path.split(".");
  const last = parts.pop();
  const parent = parts.reduce((obj, key) => {
    if (!Object.hasOwn(obj, key)) obj[key] = {};
    return obj[key];
  }, tree);
  parent[last] = value;
}

export function buildProfileGraph({ agent, subject, subjectInfo, cat, initial, nativeDoc, snapshot }) {
  const graph = agent ? structuredClone(cat.sdk_canvas) : { nodes: [], edges: [] };
  const baseNode = (id, label, codeName) => ({ id, label, codeName, stage: "基础组件", fields: [], fixed: true });
  if (!agent) {
    graph.nodes.push(
      baseNode("engine", subjectInfo.label, subject),
      baseNode("globals", "全局设置", "SystemProfile"),
      baseNode("native", "原生参数", "method.system_params"),
      { ...baseNode("retriever.default", "检索器", "cutoff"), stage: "查询与检索" },
      baseNode("llm.default", "LLM", "preferred_model_profile_id"),
    );
  }
  const node = (id) => graph.nodes.find((n) => n.id === id);
  const sdkAssembly = agent && !snapshot?.partial;
  let nativeGraph = nativeDoc ? nativeCanvasGraph(nativeDoc, {}, sdkAssembly) : { nodes: [], edges: [] };
  const additional = nativeGraph.nodes.filter((n) => !node(n.id));
  const nativeOnly = new Set(additional.map((n) => n.id));
  graph.nodes.push(...additional);
  const edge = (source, dest, label) => graph.edges.push({ source, dest, label, when: {} });
  edge("engine", "globals", "全局设置");
  edge("globals", "llm.default", "模型预设");
  if (!agent) {
    edge("engine", "native", "原生参数");
    edge("engine", "retriever.default", "检索深度");
  } else {
    Object.assign(node("globals"), { fixed: true, stage: "基础组件" });
    for (const [id, gate] of Object.entries({
      privacy: "globals.privacy_enabled",
      hierarchy: "globals.policies.hierarchy_enabled",
      experience: "globals.evaluation_experience_workflow",
      video: "globals.evaluation_video_workflow",
    })) {
      if (node(id)) node(id).gate = gate;
    }
  }
  const specs = cat.sut_schema?.parameters || {};
  const optionPacks = cat.feature_packs || [];
  const packs = agent
    ? optionPacks.filter((p) => !snapshot?.partial || Object.keys(p.patch).some((k) => snapshot.known.includes(k)))
    : [];
  for (const p of packs) {
    const id = "pack:" + p.id;
    const parent = packOwners[p.id];
    graph.nodes.push({ ...baseNode(id, p.label, p.id), feature: p.id, stage: node(parent).stage, detail: p.description });
    edge(parent, id, p.label);
    for (const dep of p.requires) if (packs.some((other) => other.id === dep)) edge(id, "pack:" + dep, "需要该功能");
    for (const path of Object.keys(p.patch).filter((k) => k.endsWith(".target"))) {
      const impl = path.slice(0, -7);
      if (impl !== parent && node(impl)) edge(id, impl, p.patch[path]);
    }
  }
  const catalogEdges = graph.edges;
  let boundNative = new Set();
  function assembleEdges(docRef, nGraph) {
    graph.edges = nativeCanvasEdges(catalogEdges, nGraph.edges);
    if (sdkAssembly) {
      addSdkAssembly(graph, nGraph);
      boundNative = new Set(
        graph.edges
          .filter((e) => e.source === "domain" || e.source.startsWith("recaller."))
          .map((e) => {
            const name = e.reference?.split(".").reduce((v, k) => v?.[k], docRef);
            return typeof name === "string" && name ? sdkCanvasId(e.namespace + "." + name) : e.dest;
          }),
      );
    }
  }
  assembleEdges(nativeDoc, nativeGraph);

  const catalogOwners = new Map(graph.nodes.flatMap((n) => n.fields.map((f) => [f.key, n.id])));
  const packKeys = new Set(
    packs.filter((p) => Object.keys(p.patch).length === 1 || requiredPacks.includes(p.id)).map((p) => Object.keys(p.patch)[0]),
  );
  const owner = (key) => {
    const prefix = key.split(".").slice(0, 2).join(".");
    if (node(prefix)?.sdkUnit && key.startsWith(prefix + ".")) return prefix;
    if (specs[key]?.owner && node(specs[key].owner)) return specs[key].owner;
    if (key.startsWith("globals.dedup_")) return "dedup.default";
    if (key === "globals.importance_category_prompt_enabled") return "extractor.default";
    if (catalogOwners.has(key)) return catalogOwners.get(key);
    if (/^globals\.(?:llm|construction_llm|query_rewrite_llm|qa_llm|judge_llm)_/.test(key)) return "llm.default";
    if (/^globals\.(?:embedder|embedding)_/.test(key)) return "embedder.default";
    if (key.startsWith("globals.reranker_")) return "reranker.default";
    if (key === "classifier.default.target" && !node("classifier.default")) return "evolver.default";
    return node(prefix) && !node(prefix).builtin ? prefix : "globals";
  };
  if (agent) {
    const existingKeys = new Set();
    for (const n of graph.nodes) {
      n.fields = n.fields.filter((f) => specs[f.key] && !packKeys.has(f.key) && owner(f.key) === n.id);
      for (const f of n.fields) existingKeys.add(f.key);
    }
    const resolvedFields = flattenProfile(initial.resolved, "", {}, specs);
    for (const key of new Set([...Object.keys(specs), ...Object.keys(resolvedFields)])) {
      if (existingKeys.has(key) || packKeys.has(key)) continue;
      const def = resolvedFields[key] ?? specs[key]?.default;
      const spec = specs[key] || {
        key,
        label: key,
        type: typeof def === "number" ? "number" : typeof def === "boolean" ? "boolean" : "text",
      };
      const field = { ...spec, key, section: "实例参数" };
      if (key === "classifier.default.target") {
        Object.assign(field, { label: "记忆分类器", choices: { llm: "LLM 分类", keyword: "关键词分类" } });
      }
      node(owner(key)).fields.push(field);
    }
    for (const n of graph.nodes) {
      const impl = n.fields.find((f) => f.key === n.id + ".target" && f.choices);
      if (impl) n.target = impl.key;
    }
  }
  return {
    graph, node, sdkAssembly, nativeGraph, additional, nativeOnly, specs,
    optionPacks, packs, catalogOwners, packKeys, owner, assembleEdges,
    getBoundNative: () => boundNative,
  };
}

export function renderProfileProperties(id, applicable, ctx) {
  const {
    node, nativeFields, controls, canonical, plan, snapshot, record, agent,
    models, modelsById, effective, native, missingNative, subjectInfo,
  } = ctx;
  const fieldHtml = (label, control, toggle = false) =>
    `<label class="flow-field${toggle ? " toggle" : ""}"><strong>${escapeHTML(label)}</strong>${control}</label>`;
  const selectHtml = (key, choices, value, required = false) =>
    `<select data-plan="${key}"${required ? " required" : ""}>${choices.map(([v, l]) => opt(v, l, value)).join("")}</select>`;
  const yesNo = [["", "请选择"], ["on", "开启"], ["off", "关闭"]];

  let html = "";
  const extra = (nativeFields.get(id) || [])
    .map((f, i) => ({ f, i }))
    .filter(({ f }) => {
      const key = f.parts.join(".");
      return key !== node(id)?.target && applicable(controls.get(key) || { key });
    });
  if (extra.length) {
    html +=
      "<details open><summary>原生配置</summary>" +
      extra
        .map(({ f, i }) => {
          const complex = Array.isArray(f.value) || f.value === null;
          const attr = `data-native-node="${escapeHTML(id)}" data-native-index="${i}"`;
          if (typeof f.value === "boolean") return fieldHtml(f.parts.at(-1), flowSwitch(attr, f.value), true);
          const input = `<input ${attr} type="${typeof f.value === "number" ? "number" : "text"}" step="any" value="${escapeHTML(complex ? JSON.stringify(f.value) : f.value)}">`;
          return fieldHtml(f.parts.at(-1), input);
        })
        .join("") +
      "</details>";
  }
  const explicit = (node(id)?.fields || []).filter(
    (f) => f.key !== node(id).target && applicable(f) && Object.hasOwn(canonical?.overrides || {}, f.key),
  );
  if (!snapshot && explicit.length) {
    html +=
      `<details><summary>恢复继承（${explicit.length}）</summary>` +
      explicit.map((f) => `<button type="button" data-inherit="${escapeHTML(f.key)}">${escapeHTML(f.label)}</button>`).join("") +
      "</details>";
  }
  if (id === "globals") {
    html += fieldHtml("说明", `<input data-plan="description" maxlength="400" value="${escapeHTML(plan.description)}">`);
    html += fieldHtml(
      "加入定时评测",
      selectHtml(
        "daily_routine",
        [...(snapshot && record.daily_routine == null ? [["", "未归档"]] : []), ["off", "关闭"], ["on", "开启"]],
        snapshot && record.daily_routine == null ? "" : plan.daily_routine ? "on" : "off",
      ) + "<small>开启时加入日评和周评。可在任务管理的「定时评测」中分别调整目标。</small>",
    );
  }
  if (id === "retriever.default") {
    html += fieldHtml(
      "主评检索深度 Top K",
      `<input data-plan="cutoff" type="number" min="1" max="200" value="${Number.isFinite(plan.cutoff) ? plan.cutoff : ""}">
      <small>报告主分数使用前 K 条检索结果，独立单任务只评这一档。</small>`,
    );
    html += `<details class="plan-cutoffs"><summary>附加评测档位（${plan.extraCutoffs.length}）</summary>
      <p>日评和多方案对比按最大的 K 检索一次，各档分别取前 K 条结果作答、评分。</p>
      <div>${plan.extraCutoffs.map((k) => (snapshot ? `<span>Top ${k}</span> ` : `<button type="button" data-drop-cutoff="${k}" aria-label="移除 Top ${k}">Top ${k} ×</button>`)).join("")}</div>
      ${snapshot ? "" : '<label>附加 Top K<input type="number" min="1" max="200" data-new-cutoff></label><button type="button" data-add-cutoff>添加档位</button>'}</details>`;
  }
  if (id === "engine" && agent) {
    html += fieldHtml(
      "接入方式",
      selectHtml(
        "access_mode",
        [...(snapshot && !snapshot.access_mode ? [["", "未归档"]] : []), ["sdk", "SDK 进程内"], ["mcp", "MCP 独立服务"]],
        snapshot ? snapshot.access_mode || "" : plan.access_mode,
      ),
    );
  }
  if (id === "llm.default") {
    const model = modelsById.get(plan.model);
    html += fieldHtml(
      snapshot ? "模型预设" : "模型预设（必选）",
      selectHtml(
        "model",
        [["", snapshot ? "未归档" : "请选择模型预设"], ...models.profiles.map((m) => [m.id, m.name + (m.is_default && !snapshot ? "（默认）" : "")])],
        model?.id || "",
        !snapshot,
      ),
    );
    if (!snapshot) html += '<a href="#/configs?tab=models" target="_blank" rel="noopener">管理模型预设 ↗</a>';
  }
  const roles = {
    "llm.default": [["memory_llm", "写入 LLM"], ["qa_llm", "问答 LLM"], ["judge_llm", "判分 LLM"]],
    "embedder.default": [["embedding", "Embedding"]],
    "reranker.default": [["reranker", "精排"]],
  }[id];
  const model = modelsById.get(plan.model);
  if (model && roles && (id !== "reranker.default" || effective["reranker.default.target"] === "api")) {
    html +=
      '<dl class="plan-roles">' +
      roles.map(([key, label]) => `<dt>${label}</dt><dd>${escapeHTML(model.roles[key]?.model || (snapshot ? "未归档" : "关闭"))}</dd>`).join("") +
      "</dl>";
  }
  if (id === "native") {
    for (const [key, [label, min, max]] of Object.entries(subjectInfo.fields)) {
      if (snapshot && !Object.hasOwn(native, key)) continue;
      html += fieldHtml(
        label + (min == null ? "（必选）" : ""),
        min == null
          ? selectHtml("native-" + key, yesNo, missingNative.has(key) ? "" : native[key] ? "on" : "off")
          : `<input type="number" data-plan="native-${key}" min="${min}" max="${max}" value="${escapeHTML(native[key])}">`,
      );
    }
  }
  return html;
}
