// Native namespaces and named references shared by editable and archived canvases.

export const sdkCanvasAliases = {
  "engine.default": "engine",
  "store_manager.default": "domain",
  "lifecycle.default": "lifecycle",
  "markdown_store.default": "document",
  "privacy.default": "privacy",
  "hierarchy_composer.default": "hierarchy",
};

export const sdkCanvasId = (name) =>
  Object.hasOwn(sdkCanvasAliases, name) ? sdkCanvasAliases[name] : name;

export function nativeCanvasGraph(doc, labels = {}, sdkAssembly = false) {
  const items = new Map();
  const edges = [];
  const stages = {
    llm: "模型服务",
    embedder: "模型服务",
    reranker: "查询与检索",
    retriever: "查询与检索",
    recaller: "查询与检索",
    query_parser: "查询与检索",
    fuser: "查询与检索",
    tokenizer: "查询与检索",
    evolver: "写入与构建",
    extractor: "写入与构建",
    constructor: "写入与构建",
    classifier: "写入与构建",
  };
  const special = new Set(["globals", "prompts"]);
  const nodeId = (key) => (sdkAssembly ? sdkCanvasId(key) : key === "engine.default" ? "engine" : key);

  function add(id, ns, value, path) {
    const label = Object.hasOwn(labels, id)
      ? labels[id]
      : ({ engine: "记忆引擎", globals: "全局设置", prompts: "提示词" })[id] || id;
    items.set(id, {
      id,
      codeName: path?.join(".") || (id === "engine" ? "engine.default" : id),
      label,
      stage: stages[ns] || (ns.endsWith("_store") ? "存储后端" : "基础组件"),
      fixed: true,
      fields: [],
      value,
      path,
    });
  }

  add("engine", "engine", doc.engine?.default || {});
  for (const [ns, instances] of Object.entries(doc)) {
    if (special.has(ns)) add(ns, ns, instances);
    else if (instances && typeof instances === "object" && !Array.isArray(instances)) {
      for (const [name, spec] of Object.entries(instances)) {
        add(nodeId(ns + "." + name), ns, spec, [ns, name]);
      }
    }
  }

  for (const item of items.values()) {
    const params = item.value?.params || {};
    function reference(key, name, namespace, path) {
      if (typeof name !== "string" || !name) return;
      const dest = nodeId(namespace + "." + name);
      if (dest !== item.id) {
        edges.push({
          source: item.id,
          dest,
          label: key,
          when: {},
          namespace,
          reference: [...(item.path || [item.id]), "params", ...path, key].join("."),
        });
      }
    }
    const namespaceFor = (key) =>
      key === "index_builder" ? "constructor" : key.endsWith("_llm") ? "llm" : key;
    for (const [key, name] of Object.entries(params)) {
      const namespace = namespaceFor(key);
      if (Object.hasOwn(doc, namespace)) reference(key, name, namespace, []);
    }
    if (!sdkAssembly) continue;
    if (item.path?.[0] === "pipeline") {
      for (const [route, profile] of Object.entries(params.profiles || {})) {
        for (const key of ["index_builder", "evolver", "retriever", "classifier"]) {
          reference(key, profile?.[key], namespaceFor(key), ["profiles", route]);
        }
      }
    }
    if (item.path?.[0] === "normalizer") {
      for (const [route, config] of Object.entries(params.routes || {})) {
        for (const [key, ns] of [["asr_port", "asr"], ["llm_port", "llm"], ["vlm_port", "llm"]]) {
          reference(key, config?.params?.[key], ns, ["routes", route, "params"]);
        }
      }
    }
  }
  if (items.has("globals")) edges.push({ source: "engine", dest: "globals", label: "全局设置", when: {} });
  return { nodes: [...items.values()], edges };
}

export function nativeCanvasEdges(catalogue, native) {
  const edges = [...catalogue];
  for (const ref of native) {
    const index = edges.findIndex(
      (e) =>
        e.source === ref.source &&
        !e.reference &&
        (e.dest === ref.dest ||
          (ref.namespace &&
            e.dest.split(".")[0] === ref.namespace &&
            (ref.label === ref.namespace || ref.label === "index_builder"))),
    );
    if (index < 0) edges.push(ref);
    else edges[index] = { ...ref, label: edges[index].label, when: edges[index].when };
  }
  return edges;
}

export function addSdkAssembly(graph, nativeGraph) {
  const write = "写入与构建";
  const read = "查询与检索";
  const store = "存储后端";
  const base = "基础组件";
  const model = "模型服务";
  const ids = new Map(graph.nodes.map((n) => [n.id, n]));
  function unit(code, label, stage, target) {
    const id = sdkCanvasId(code);
    let n = ids.get(id);
    if (!n) {
      n = { id, fields: [], fixed: true };
      graph.nodes.push(n);
      ids.set(id, n);
    }
    Object.assign(n, { codeName: code, label, stage, sdkUnit: true, sdkDefault: target, builtin: false, advanced: false });
    return id;
  }
  const nativePath = (id) => Object.keys(sdkCanvasAliases).find((code) => sdkCanvasAliases[code] === id) || id;
  function link(source, dest, label, when = {}, reference) {
    graph.edges = graph.edges.filter(
      (e) => !(e.source === source && (e.dest === dest || (reference && reference === e.reference))),
    );
    graph.edges.push({
      source,
      dest,
      label,
      when,
      ...(reference && { reference, namespace: nativePath(dest).split(".")[0] }),
    });
  }
  function dep(source, dest, label, when, role = nativePath(dest).split(".")[0]) {
    link(source, dest, label, when, nativePath(source) + ".params." + role);
  }
  function drop(source, dest) {
    graph.edges = graph.edges.filter((e) => e.source !== source || e.dest !== dest);
  }

  unit("ingestor.default", "消息摄取器", write, "simple");
  unit("normalizer.default", "消息归一化器", write, "passthrough");
  unit("abstractor.default", "摘要器", write, "concat");
  unit("scheduler.default", "调度器", base, "in_process");
  unit("executor.default", "执行器", base, "thread_pool");
  unit("job_factory.default", "任务工厂", base, "default");
  unit("policy.default", "策略管理器", base, "dict");
  unit("lifecycle.default", "生命周期", write, "kv");
  unit("store_manager.default", "检索数据面", store, "composite");
  unit("discloser.default", "结果展开器", read, "truncating");
  for (const id of ["ingestor.default", "scheduler.default", "executor.default", "job_factory.default", "lifecycle"]) {
    dep("engine", id, ids.get(id).label);
  }
  link("engine", "policy.default", "引擎策略");
  dep("lifecycle", "policy.default", "生命周期策略");
  dep("ingestor.default", "normalizer.default", "归一化输入");
  dep("evolver.default", "abstractor.default", "生成摘要");
  dep("retriever.default", "discloser.default", "展开结果");
  dep("retriever.default", "domain", "读取数据面");
  if (ids.has("classifier.default")) link("engine", "classifier.default", "分类输入消息");
  drop("evolver.default", "message_store.default");
  dep("evolver.default", "kv_store.default", "保存原始消息", {}, "message_store");
  dep("retriever.default", "secondary_scorer.default", "次级排序", { "retriever.default.params.secondary_rank_enabled": true });

  const builder = "constructor.default";
  const domainParams = "store_manager.default.params.domain_stores.default.";
  const regular = { "$domain.write_document": false };
  const documentMode = { "$domain.write_document": true };
  drop("retriever.default", "kv_store.default");
  link("domain", "kv_store.default", "回读记忆本体", regular, domainParams + "kv_store");
  dep(builder, "chunker.default", "切分向量索引文本", { $builder: ["hybrid", "vector"] });
  dep(builder, "embedder.default", "构建索引向量", { $builder: ["hybrid", "vector"] });
  dep(builder, "kv_store.default", "保存记忆本体", { $builder: ["hybrid", "forward", "vector"] });
  dep(builder, "fulltext_store.default", "写入全文索引", { $builder: ["hybrid", "fulltext"] });
  dep(builder, "vector_store.default", "写入向量索引", { $builder: ["hybrid", "vector"] });
  dep(builder, "entity_store.default", "写入实体索引", { $builder: ["hybrid", "entity"], "globals.entity_enabled": true });
  drop("domain", "graph_store.default");
  unit("graph_store.default", "图存储", store, "memory");

  const recallPorts = new Map();
  function recall(name, label, port, condition) {
    const id = unit("recaller." + name, label, read, name);
    link("domain", id, label, condition, domainParams + name + "_recaller");
    recallPorts.set(name, port);
  }
  recall("keyword", "关键词召回器", "fulltext_store.default", regular);
  recall("vector", "向量召回器", "vector_store.default", { ...regular, "$domain.vector_enabled": true });
  recall("graph", "图关系召回器", "graph_store.default", { "$domain.graph_enabled": true });
  for (const layer of ["l0", "l1"]) {
    for (const [kind, ns, label, builders] of [
      ["keyword", "fulltext_store", "全文", ["hybrid", "fulltext"]],
      ["vector", "vector_store", "向量", ["hybrid", "vector"]],
    ]) {
      const port = unit(ns + ".layers_" + layer, layer.toUpperCase() + " " + label + "存储", store, "memory");
      link(builder, port, "写入分层索引", { $builder: builders, "$builder.layers_index_enabled": true });
      recall(kind + "_" + layer, layer.toUpperCase() + " " + label + "召回器", port, {
        ...regular,
        "$domain.layers_index_enabled": true,
        ...(kind === "vector" && { "$domain.vector_enabled": true }),
      });
    }
  }
  unit("shadow_index.default", "文档影子索引", store, "sqlite");
  recall("shadow", "文档召回器", "shadow_index.default", documentMode);
  const recallTargets = new Map([...recallPorts.keys()].map((target) => ["recaller." + target, target]));
  for (const n of nativeGraph.nodes.filter((item) => item.path?.[0] === "recaller")) {
    const target = typeof n.value === "string" ? n.value : n.value?.target;
    if (target) recallTargets.set(n.id, target);
  }
  for (const [id, target] of recallTargets) {
    const port = recallPorts.get(target);
    if (!port) continue;
    dep(id, port, "读取" + ids.get(port).label);
    if (target === "keyword") dep(id, "entity_store.default", "读取实体关联", { "globals.entity_enabled": true });
  }
  unit("markdown_store.default", "文档存储", store, "local");
  ids.get("document").gate = "globals.write_document";
  drop("engine", "document");
  link(builder, "document", "写入 Markdown 文档", { $builder: "document" });
  link(builder, "shadow_index.default", "写入文档影子索引", { $builder: "document" });
  dep("shadow_index.default", "tokenizer.default", "全文分词");
  dep("shadow_index.default", "embedder.default", "文档向量化", { "globals.vector_enabled": true });

  unit("privacy_store.private", "隐私存储", store, "encrypted");
  unit("cryptography.privacy", "隐私加密器", base, "local");
  unit("key_provider.privacy", "隐私密钥提供器", base, "local");
  dep("privacy", "privacy_store.private", "保存隐私数据");
  dep("privacy_store.private", "cryptography.privacy", "加密数据");
  dep("cryptography.privacy", "key_provider.privacy", "获取密钥");

  const pipeline = unit("pipeline.default", "流程路由器", base, "metadata");
  link("experience", pipeline, "经验流程");
  link("video", pipeline, "视频流程");
  for (const [id, label, stage] of [
    ["evolver.experience", "经验演进器", write], ["retriever.experience", "经验检索器", read],
    ["extractor.experience", "经验抽取器", write], ["appraiser.experience", "经验评价器", write],
    ["curator.experience", "经验整理器", write], ["abstractor.skill", "技能摘要器", write],
    ["dedup.experience", "经验去重器", write], ["evolver.video", "视频演进器", write],
    ["extractor.video", "视频抽取器", write], ["retriever.multimodal", "多模态检索器", read],
    ["asr.video", "视频语音识别", model], ["llm.video_text", "视频文本模型", model],
    ["llm.video_vision", "视频视觉模型", model],
  ]) unit(id, label, stage);

  for (const edge of graph.edges) {
    if (!/^(?:\w+_store\.|shadow_index\.|document$)/.test(edge.dest)) continue;
    if (/^(?:constructor|evolver)\./.test(edge.source)) edge.access = "write";
    if (/^(?:domain$|temporal$|recaller\.|retriever\.)/.test(edge.source)) edge.access = "read";
  }
}

export function sdkCanvasValue(key, get) {
  if (key === "$builder") return get("globals.write_document") ? "document" : get("constructor.default.target");
  if (key.startsWith("$domain.") || key.startsWith("$builder.")) {
    const [scope, name] = key.split(".");
    const prefix = scope === "$domain" ? "store_manager.default.params.domain_stores.default." : "constructor.default.params.";
    return get(prefix + name) ?? get("globals." + name) ?? name !== "write_document";
  }
  return get(key);
}
