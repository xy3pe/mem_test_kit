// Native namespaces and named references are shared by editable and archived canvases.
function nativeCanvasGraph(doc, labels = {}) {
  const items = new Map();
  const edges = [];
  const stages = {
    llm:"模型服务", embedder:"模型服务", reranker:"查询与检索", retriever:"查询与检索",
    recaller:"查询与检索", query_parser:"查询与检索", fuser:"查询与检索", tokenizer:"查询与检索",
    evolver:"写入与构建", extractor:"写入与构建", constructor:"写入与构建", classifier:"写入与构建"
  };
  const special = new Set(["globals", "prompts"]);
  const nodeId = key => key === "engine.default" ? "engine" : key;
  function add(id, ns, value, path) {
    const label = Object.hasOwn(labels, id) ? labels[id] :
      ({engine:"记忆引擎", globals:"全局设置", prompts:"提示词"})[id] || id;
    items.set(id, {id, codeName:id === "engine" ? "engine.default" : id, label,
      stage:stages[ns] || (ns.endsWith("_store") ? "存储后端" : "基础组件"),
      fixed:true, fields:[], value, path});
  }
  add("engine", "engine", doc.engine?.default || {});
  for (const [ns, instances] of Object.entries(doc)) {
    if (special.has(ns)) add(ns, ns, instances);
    else if (instances && typeof instances === "object" && !Array.isArray(instances))
      for (const [name, spec] of Object.entries(instances)) add(nodeId(ns + "." + name), ns, spec, [ns,name]);
  }
  for (const item of items.values()) {
    for (const [key, ref] of Object.entries(item.value?.params || {})) {
      if (typeof ref !== "string") continue;
      const namespace = key === "index_builder" ? "constructor" : key.endsWith("_llm") ? "llm" : key;
      const dest = nodeId(namespace + "." + ref);
      if (dest !== item.id && items.has(dest))
        edges.push({source:item.id, dest, label:key, when:{}});
    }
  }
  if (items.has("globals")) edges.push({source:"engine", dest:"globals", label:"全局设置", when:{}});
  return {nodes:[...items.values()], edges};
}
