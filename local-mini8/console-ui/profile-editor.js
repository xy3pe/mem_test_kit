"use strict";

async function profileDiffPage(gen, params) {
  const a = params.get("a"),
    b = params.get("b");
  if (!a || !b || a === b) throw Error("请选择两份不同的记忆方案");
  const diff = await api("/api/system-profiles/diff?" + new URLSearchParams({ a, b }));
  if (gen !== generation) return;
  const rows = diff.yaml_rows;
  const changes = rows.filter((r) => r.kind !== "equal");
  document.title = "方案 YAML 对比 · Agent Memory";
  main.innerHTML =
    header(
      "方案 YAML 对比",
      changes.length ? `共 ${changes.length} 行有差异` : "两份方案的 YAML 完全相同",
      btn("#/configs", "配置列表"),
    ) +
    `<section class="panel yaml-comparison">
    <div class="rowhead"><h2>配置文件</h2><label><input type="checkbox" id="changes-only"> 仅看差异</label></div>
    <div class="yaml-scroll" tabindex="0" aria-label="左右 YAML 逐行对比"><table class="yaml-code"><colgroup><col class="num"><col><col class="num"><col></colgroup><thead><tr>
    <th colspan="2">左侧 · ${escapeHTML(diff.base_label)}</th><th colspan="2">右侧 · ${escapeHTML(diff.head_label)}</th>
    </tr></thead><tbody></tbody></table></div></section>`;
  const cell = (line, side, mark) =>
    `<td class="line-number ${side}">${line?.[0] ?? ""}</td><td class="line-text ${side}"><span aria-hidden="true">${line ? mark : ""}</span><code>${escapeHTML(line?.[1] || "")}</code></td>`;
  const render = () => {
    const only = main.querySelector("#changes-only").checked;
    main.querySelector("tbody").innerHTML =
      (only ? changes : rows)
        .map(
          (r) =>
            `<tr class="diff-${r.kind}">${cell(r.left, "left", r.kind === "equal" ? "" : "−")}${cell(r.right, "right", r.kind === "equal" ? "" : "+")}</tr>`,
        )
        .join("") || '<tr><td colspan="4">没有差异行</td></tr>';
  };
  render();
  main.querySelector("#changes-only").onchange = render;
}

const packOwners = {
  write_infer: "evolver.default",
  hybrid_recall: "constructor.default",
  query_rewrite: "query_parser.default",
  schema_temporal: "evolver.default",
  entity_recall: "constructor.default",
  layered_index: "constructor.default",
  api_rerank: "retriever.default",
  overlap_rerank: "retriever.default",
};
const requiredPacks = ["write_infer", "hybrid_recall", "query_rewrite"];

function flattenProfile(tree, prefix = "", out = {}, specs = {}) {
  for (const [key, value] of Object.entries(tree)) {
    const path = prefix ? prefix + "." + key : key;
    if (value && typeof value === "object" && !Array.isArray(value) && specs[path]?.type !== "records")
      flattenProfile(value, path, out, specs);
    else out[path] = value;
  }
  return out;
}

function setProfileField(tree, path, value) {
  const parts = path.split(".");
  const last = parts.pop();
  const parent = parts.reduce((obj, key) => {
    if (!Object.hasOwn(obj, key)) obj[key] = {};
    return obj[key];
  }, tree);
  parent[last] = value;
}

async function profileEditorPage(gen, page, id, params, defaultsP, imported = null) {
  const isNew = page === "profile-new";
  const newSubject = isNew ? (params.get("subject") || "agent_memory") : "";
  const eagerResolveP =
    isNew && !imported && newSubject === "agent_memory"
      ? api("/api/canonical-profile/resolve", {})
      : null;
  const [, record, models, cat, eagerInitial] = await Promise.all([
    defaultsP || getDefaults(),
    imported || (isNew ? null : api("/api/system-profiles/" + encodeURIComponent(id))),
    api("/api/model-profiles"),
    typeof getCanonicalCatalog === "function" ? getCanonicalCatalog() : api("/api/canonical-profile/catalog"),
    eagerResolveP,
  ]);
  if (gen !== generation) return;
  const subject = record?.subject_id || params.get("subject") || "agent_memory";
  const subjectInfo = settings.subjects[subject];
  if (!subjectInfo) throw Error("未知的测试对象");
  const agent = subject === "agent_memory";
  const method = record?.method;
  const initial =
    eagerInitial ||
    (agent &&
      (await api(
        "/api/canonical-profile/resolve",
        method && !method.base_preset ? { legacy_method: method } : method || {},
      )));
  if (gen !== generation) return;
  const canonical = initial?.canonical;
  const nativeDoc = agent ? structuredClone(record?.native_config || (await api("/api/system-profiles/text", {
    profile: {subject_id: subject, method: canonical},
  })).profile.native_config) : null;
  if (gen !== generation) return;
  mountProfileDetail({main, subject, subjectInfo, record, models, cat, initial, nativeDoc, page, imported,
    reload: data => profileEditorPage(gen, page, id, params, defaultsP, data), current: () => gen === generation});
}

function mountProfileDetail({main, subject, subjectInfo, record, models, cat, initial, nativeDoc,
  page, imported, snapshot, reload, current}) {
  const agent = subject === "agent_memory";
  const isEdit = page === "profile-edit";
  let canonical = initial?.canonical;
  let sourceMethod = record?.source_method || structuredClone(canonical);
  const method = record?.method;
  const modelsById = new Map(models.profiles.map((m) => [m.id, m]));
  const plan = {
    name: record ? record.name + (isEdit || imported || snapshot ? "" : "（副本）") : "",
    description: record?.description || "",
    cutoff: record?.cutoff ?? 50,
    extraCutoffs: (record?.cutoffs || []).filter((k) => k !== record.cutoff),
    daily_routine: Boolean((isEdit || imported || snapshot) && record?.daily_routine),
    model: record?.preferred_model_profile_id || "",
    access_mode: canonical?.access_mode || "sdk",
  };
  const native = { ...(method?.system_params || subjectInfo.config.system_params) };
  const decided = new Set(record ? requiredPacks : []);
  const errors = new Map();
  let dirty = !isEdit || Boolean(imported),
    busy = false,
    canvas;
  const title = snapshot ? "任务配置快照 · 只读" : isEdit ? "编辑记忆方案" : page === "profile-copy" ? "复制记忆方案" : "新建记忆方案";
  main.innerHTML = `<div class="head"><div>
    <div class="profile-title" id="profile-title-display"><h1></h1>${snapshot ? '<span class="badge">只读快照</span>' : '<button type="button" id="edit-profile-name">编辑名称</button>'}</div>
    ${snapshot ? "" : `<form class="profile-title" id="profile-name-form" hidden>
      <input aria-label="方案名称" placeholder="输入方案名称" maxlength="160" required>
      <button type="submit">完成</button><button type="button" id="cancel-profile-name">取消</button>
    </form>`}<small>${title} · ${escapeHTML(subjectInfo.label)}${snapshot ? " · " + escapeHTML(snapshot.caption) : ""}</small></div>
    <div class="actions">${agent ? '<button type="button" id="feature-index">功能清单</button>' : ""}<button type="button" id="profile-text">查看纯文本</button><button type="button" id="close-profile">关闭方案页</button>${snapshot ? "" : '<button type="button" class="primary" id="save-profile">保存方案</button>'}</div></div>
    <div id="plan-errors" class="plan-errors" role="alert" hidden></div><section id="cp-canvas-host"></section>
    <dialog class="profile-dialog" id="plan-dialog" aria-labelledby="plan-dialog-title"><div class="rowhead"><h2 id="plan-dialog-title"></h2><button type="button" data-close>关闭</button></div><div data-content></div></dialog>`;
  main.classList.toggle("snapshot-detail", Boolean(snapshot));
  const host = main.querySelector("#cp-canvas-host"),
    save = main.querySelector("#save-profile");
  const alert = main.querySelector("#plan-errors");
  const nameDisplay = main.querySelector("#profile-title-display");
  const nameForm = main.querySelector("#profile-name-form");
  const nameInput = nameForm?.querySelector("input");
  const editName = main.querySelector("#edit-profile-name");
  const currentName = () => (!nameForm || nameForm.hidden ? plan.name : nameInput.value).trim();
  let pendingText = false;
  if (!snapshot) activeFormDirtyCheck = () => dirty || pendingText || currentName() !== plan.name.trim();
  function displayName() {
    nameDisplay.querySelector("h1").textContent = plan.name || "未命名方案";
    document.title = (plan.name || title) + (snapshot ? " · 只读快照" : "") + " · " + subjectInfo.label;
  }
  function startNaming() {
    if (nameForm.hidden) nameInput.value = plan.name;
    nameDisplay.hidden = true;
    nameForm.hidden = false;
    nameInput.focus();
    nameInput.select();
  }
  function finishNaming(apply) {
    const name = currentName();
    if (apply && !name) {
      nameInput.setCustomValidity("请填写方案名称");
      nameInput.reportValidity();
      return;
    }
    if (apply && plan.name !== name) {
      plan.name = name;
      dirty = true;
    }
    nameInput.setCustomValidity("");
    nameForm.hidden = true;
    nameDisplay.hidden = false;
    displayName();
    if (!alert.hidden) {
      requiredErrors();
      showErrors();
    }
    editName.focus();
  }
  if (!snapshot) {
    editName.onclick = startNaming;
    nameInput.oninput = () => {
      nameInput.setCustomValidity("");
      if (!alert.hidden) {
        requiredErrors();
        showErrors();
      }
    };
    nameForm.onsubmit = (event) => {
      event.preventDefault();
      finishNaming(true);
    };
    nameForm.onkeydown = (event) => {
      if (event.key === "Escape") finishNaming(false);
    };
    main.querySelector("#cancel-profile-name").onclick = () => finishNaming(false);
  }
  displayName();
  main.querySelector("#close-profile").onclick = () => {
    if (snapshot) {
      window.close();
      if (!window.closed) location.replace("daily_eval_report.html#s2");
      return;
    }
    if (activeFormDirtyCheck?.() && !window.confirm("方案尚未保存，确认放弃修改并关闭此页？")) return;
    dirty = false;
    activeFormDirtyCheck = null;
    window.close();
    if (!window.closed) location.replace("#/configs");
  };
  const graph = agent ? structuredClone(cat.sdk_canvas) : { nodes: [], edges: [] };
  const baseNode = (id, label, codeName) => ({ id, label, codeName, stage: "基础组件", fields: [], fixed: true });
  if (!agent)
    graph.nodes.push(
      baseNode("engine", subjectInfo.label, subject),
      baseNode("globals", "全局设置", "SystemProfile"),
      baseNode("native", "原生参数", "method.system_params"),
      { ...baseNode("retriever.default", "检索器", "cutoff"), stage: "查询与检索" },
      baseNode("llm.default", "LLM", "preferred_model_profile_id"),
    );
  const node = (id) => graph.nodes.find((n) => n.id === id);
  const sdkAssembly = agent && !snapshot?.partial;
  let nativeGraph = nativeDoc ? nativeCanvasGraph(nativeDoc, {}, sdkAssembly) : {nodes:[], edges:[]};
  const additional = nativeGraph.nodes.filter(n => !node(n.id));
  const nativeOnly = new Set(additional.map(n => n.id));
  graph.nodes.push(...additional);
  const edge = (source, dest, label) => graph.edges.push({ source, dest, label, when: {} });
  edge("engine", "globals", "全局设置");
  edge("globals", "llm.default", "模型预设");
  if (!agent) {
    edge("engine", "native", "原生参数");
    edge("engine", "retriever.default", "检索深度");
  } else {
    Object.assign(node("globals"), { fixed: true, stage: "基础组件" });
    for (const [id, gate] of Object.entries({privacy: "globals.privacy_enabled",
      hierarchy: "globals.policies.hierarchy_enabled", experience: "globals.evaluation_experience_workflow",
      video: "globals.evaluation_video_workflow"})) {
      if (node(id)) node(id).gate = gate;
    }
  }
  const specs = cat.sut_schema?.parameters || {};
  const optionPacks = cat.feature_packs || [];
  const packs = agent ? optionPacks.filter(p => !snapshot?.partial || Object.keys(p.patch).some(k => snapshot.known.includes(k))) : [];
  for (const p of packs) {
    const id = "pack:" + p.id, parent = packOwners[p.id];
    graph.nodes.push({...baseNode(id, p.label, p.id), feature: p.id, stage: node(parent).stage, detail: p.description});
    edge(parent, id, p.label);
    for (const dep of p.requires) if (packs.some(other => other.id === dep)) edge(id, "pack:" + dep, "需要该功能");
    for (const path of Object.keys(p.patch).filter(k => k.endsWith(".target"))) {
      const impl = path.slice(0, -7);
      if (impl !== parent && node(impl)) edge(id, impl, p.patch[path]);
    }
  }
  const catalogEdges = graph.edges;
  let boundNative = new Set();
  function assembleEdges() {
    graph.edges = nativeCanvasEdges(catalogEdges, nativeGraph.edges);
    if (sdkAssembly) {
      addSdkAssembly(graph, nativeGraph);
      boundNative = new Set(graph.edges.filter(e => e.source === "domain" || e.source.startsWith("recaller.")).map(e => {
        const name = e.reference?.split(".").reduce((v,k) => v?.[k], nativeDoc);
        return typeof name === "string" && name ? sdkCanvasId(e.namespace + "." + name) : e.dest;
      }));
    }
  }
  assembleEdges();
  const catalogOwners = new Map(graph.nodes.flatMap(n => n.fields.map(f => [f.key, n.id])));
  const packKeys = new Set(packs.filter(p => Object.keys(p.patch).length === 1 || requiredPacks.includes(p.id))
    .map(p => Object.keys(p.patch)[0]));
  const missingNative = new Set();
  if (!record && !agent)
    for (const [key, field] of Object.entries(subjectInfo.fields))
      if (field.length === 1) missingNative.add(key);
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
  // The method catalog excludes model credentials and transport. Model selection uses its own persisted profile.
  if (agent) {
    const existingKeys = new Set();
    for (const n of graph.nodes) {
      n.fields = n.fields.filter(f => specs[f.key] && !packKeys.has(f.key) && owner(f.key) === n.id);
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
      if (key === "classifier.default.target")
        Object.assign(field, { label: "记忆分类器", choices: { llm: "LLM 分类", keyword: "关键词分类" } });
      node(owner(key)).fields.push(field);
    }
    for (const n of graph.nodes) {
      const impl = n.fields.find(f => f.key === n.id + ".target" && f.choices);
      if (impl) n.target = impl.key;
    }
  }
  const names = (id) => node(id)?.label || id;
  const field = (label, control, toggle = false) =>
    `<label class="flow-field${toggle ? " toggle" : ""}"><strong>${escapeHTML(label)}</strong>${control}</label>`;
  const select = (key, choices, value, required = false) =>
    `<select data-plan="${key}"${required ? " required" : ""}>${choices.map(([v, l]) => opt(v, l, value)).join("")}</select>`;
  const yesNo = [
    ["", "请选择"],
    ["on", "开启"],
    ["off", "关闭"],
  ];
  const shown = (key) => {
    const p = optionPacks.find((p) => p.id === key);
    if (key === "schema_temporal") return effective["globals.schema_temporal_enabled"] === true;
    if (requiredPacks.includes(key)) return effective[Object.keys(p.patch)[0]] === true;
    return Object.entries(p.patch).every(([k, v]) => effective[k] === v);
  };
  let effective = agent ? flattenProfile(initial.resolved, "", {}, specs) : {};
  const nativeFields = new Map();
  const invalidNative = new Map();
  const controls = new Map(graph.nodes.flatMap(n => n.fields.map(f => [f.key, f])));
  const storeParams = graph.store_param_targets || {};
  const storageTarget = key => key.endsWith(".target") && Object.hasOwn(storeParams, key.split(".")[0]);
  const compiledSwitches = new Set(["globals.write_document", "globals.privacy_enabled",
    "globals.evaluation_experience_workflow", "globals.evaluation_video_workflow", "globals.policies.hierarchy_enabled"]);
  const pendingChanges = new Map();
  function addNativeFields(value, parts, id) {
    const path = parts.join(".");
    const control = controls.get(path);
    const [ns, name, section, param] = parts;
    const targets = section === "params" && storeParams[ns]?.[param];
    if (targets && !targets.includes(nativeDoc[ns]?.[name]?.target)) return;
    const registered = control?.choices && Object.hasOwn(control.choices, value);
    if (path === "engine.default.target" || packKeys.has(path) || control &&
        (typeof value !== "string" || value === effective[path] || registered && path !== "llm.default.target" ||
         path === "evolver.default.target" && value === "orchestrating")) return;
    if (value && typeof value === "object" && !Array.isArray(value)) {
      for (const [key, child] of Object.entries(value)) addNativeFields(child, [...parts, key], id);
    } else {
      const fieldOwner = id === "globals" || controls.has(path) || catalogOwners.has(path) || specs[path]?.owner ? owner(path) : id;
      if (!nativeFields.has(fieldOwner)) nativeFields.set(fieldOwner, []);
      nativeFields.get(fieldOwner).push({parts, value});
    }
  }
  function indexNativeFields(documentGraph) {
    nativeFields.clear();
    for (const n of documentGraph.nodes) {
      const parts = n.id === "globals" || n.id === "prompts" ? [n.id] :
        n.id === "engine" ? ["engine", "default"] : n.path;
      const value = parts?.reduce((v, k) => v?.[k], nativeDoc);
      if (value !== undefined) addNativeFields(value, parts, n.id);
    }
  }
  indexNativeFields(nativeGraph);
  const cloudFields = new Set(["message_type_key", "default_message_type", "default_pipeline_name"]
    .map(key => "engine.default.params." + key));
  const mcpField = key => key.startsWith("globals.evaluation_mcp_");
  const inContext = key => (!snapshot?.partial || snapshot.known.includes(key)) &&
    (!cloudFields.has(key) || (canvas?.currentEngine() || canonical?.engine) === "cloud") &&
    (!mcpField(key) || plan.access_mode === "mcp");
  function discardFields(fields, profile) {
    if (!fields.length) return;
    for (const f of fields) {
      delete canonical.overrides[f.key];
      delete effective[f.key];
      if (profile) setProfileField(profile, f.key, structuredClone(f.default));
      const parts = f.key.split(".");
      const leaf = parts.pop();
      const parent = parts.reduce((v,k) => v?.[k], nativeDoc);
      if (parent && typeof parent === "object") delete parent[leaf];
      invalidNative.delete(f.key);
    }
    indexNativeFields(nativeGraph);
  }
  function projection(res) {
    const doc = structuredClone(res.sdk_profile);
    for (const [key, spec] of Object.entries(specs)) {
      if (spec.default !== undefined && key.split(".").reduce((v, k) => v?.[k], doc) === undefined)
        setProfileField(doc, key, spec.default);
    }
    for (const [key, value] of Object.entries(effective)) setProfileField(doc, key, value);
    return doc;
  }
  function properties(id, applicable) {
    let html = "";
    const extra = (nativeFields.get(id) || []).map((f, i) => ({f, i})).filter(({f}) => {
      const key = f.parts.join(".");
      return key !== node(id)?.target && applicable(controls.get(key) || {key});
    });
    if (extra.length) html += "<details open><summary>原生配置</summary>" + extra.map(({f, i}) => {
      const complex = Array.isArray(f.value) || f.value === null;
      const attr = `data-native-node="${escapeHTML(id)}" data-native-index="${i}"`;
      if (typeof f.value === "boolean") return field(f.parts.at(-1), flowSwitch(attr, f.value), true);
      const input = `<input ${attr} type="${typeof f.value === "number" ? "number" : "text"}" step="any" value="${escapeHTML(complex ? JSON.stringify(f.value) : f.value)}">`;
      return field(f.parts.at(-1), input);
    }).join("") + "</details>";
    const explicit = (node(id)?.fields || []).filter(f => f.key !== node(id).target && applicable(f) && Object.hasOwn(canonical?.overrides || {}, f.key));
    if (!snapshot && explicit.length)
      html += '<details><summary>恢复继承（' + explicit.length + '）</summary>' + explicit.map(f =>
        `<button type="button" data-inherit="${escapeHTML(f.key)}">${escapeHTML(f.label)}</button>`).join("") + '</details>';
    if (id === "globals") {
      html += field(
        "说明",
        `<input data-plan="description" maxlength="400" value="${escapeHTML(plan.description)}">`,
      );
      html += field(
        "加入每日例行",
        select(
          "daily_routine",
          [
            ...(snapshot && record.daily_routine == null ? [["", "未归档"]] : []),
            ["off", "关闭"],
            ["on", "开启"],
          ],
          snapshot && record.daily_routine == null ? "" : plan.daily_routine ? "on" : "off",
        ),
      );
    }
    if (id === "retriever.default") {
      html += field(
        "主评检索深度 Top K",
        `<input data-plan="cutoff" type="number" min="1" max="200" value="${Number.isFinite(plan.cutoff) ? plan.cutoff : ""}">
        <small>报告主分数使用前 K 条检索结果，独立单任务只评这一档。</small>`,
      );
      html += `<details class="plan-cutoffs"><summary>附加评测档位（${plan.extraCutoffs.length}）</summary>
        <p>日评和多方案对比按最大的 K 检索一次，各档分别取前 K 条结果作答、评分。</p>
        <div>${plan.extraCutoffs.map((k) => snapshot ? `<span>Top ${k}</span> ` : `<button type="button" data-drop-cutoff="${k}" aria-label="移除 Top ${k}">Top ${k} ×</button>`).join("")}</div>
        ${snapshot ? "" : '<label>附加 Top K<input type="number" min="1" max="200" data-new-cutoff></label><button type="button" data-add-cutoff>添加档位</button>'}</details>`;
    }
    if (id === "engine" && agent)
      html += field(
        "接入方式",
        select(
          "access_mode",
          [
            ...(snapshot && !snapshot.access_mode ? [["", "未归档"]] : []),
            ["sdk", "SDK 进程内"],
            ["mcp", "MCP 独立服务"],
          ],
          snapshot ? snapshot.access_mode || "" : plan.access_mode,
        ),
      );
    if (id === "llm.default") {
      const model = modelsById.get(plan.model);
      html += field(
        snapshot ? "模型预设" : "模型预设（必选）",
        select("model", [["", snapshot ? "未归档" : "请选择模型预设"], ...models.profiles.map((m) =>
          [m.id, m.name + (m.is_default && !snapshot ? "（默认）" : "")])], model?.id || "", !snapshot),
      );
      if (!snapshot) html += '<a href="#/configs?tab=models" target="_blank" rel="noopener">管理模型预设 ↗</a>';
    }
    const roles = {"llm.default": [["construction_llm", "写入 LLM"], ["qa_llm", "问答 LLM"], ["judge_llm", "判分 LLM"]],
      "embedder.default": [["embedding", "Embedding"]], "reranker.default": [["reranker", "精排"]]}[id];
    const model = modelsById.get(plan.model);
    if (model && roles && (id !== "reranker.default" || effective["reranker.default.target"] === "api"))
      html += '<dl class="plan-roles">' + roles.map(([key, label]) =>
        `<dt>${label}</dt><dd>${escapeHTML(model.roles[key]?.model || (snapshot ? "未归档" : "关闭"))}</dd>`).join("") + '</dl>';
    if (id === "native")
      for (const [key, [label, min, max]] of Object.entries(subjectInfo.fields)) {
        if (snapshot && !Object.hasOwn(native, key)) continue;
        html += field(
          label + (min == null ? "（必选）" : ""),
          min == null
            ? select("native-" + key, yesNo, missingNative.has(key) ? "" : native[key] ? "on" : "off")
            : `<input type="number" data-plan="native-${key}" min="${min}" max="${max}" value="${escapeHTML(native[key])}">`,
        );
      }
    return html;
  }
  function putError(id, text) {
    errors.set(text, id);
  }
  function showErrors() {
    alert.hidden = !errors.size;
    alert.innerHTML = [...errors]
      .map(([msg, id]) => `<button type="button" data-locate="${escapeHTML(id)}">${escapeHTML(msg)}</button>`)
      .join("");
  }
  function requiredErrors() {
    errors.clear();
    for (const [key, id] of invalidNative) putError(id, key + " · 请输入有效的原生参数值");
    if (!currentName()) putError("name", "请填写方案名称");
    if (!modelsById.has(plan.model))
      putError("llm.default", plan.model ? "LLM · 已绑定的模型预设不存在，请重新选择" : "LLM · 请选择模型预设");
    if (!(Number.isInteger(plan.cutoff) && plan.cutoff >= 1 && plan.cutoff <= 200))
      putError("retriever.default", "检索器 · 主评 Top K 必须为 1 至 200 的整数");
    if (agent)
      for (const key of requiredPacks) {
        if (!decided.has(key))
          putError(
            "pack:" + key,
            names(packOwners[key]) + " · 请选择" + optionPacks.find((p) => p.id === key).label + "是否开启",
          );
      }
    if (!agent)
      for (const key of missingNative)
        putError("native", "原生参数 · 请选择" + subjectInfo.fields[key][0] + "是否开启");
  }
  function flag() {
    dirty = true;
    requiredErrors();
    showErrors();
  }
  const opts = {
    readonly: Boolean(snapshot),
    engineEditable: agent,
    present: additional.filter(n => !n.sdkUnit).map(n => n.id),
    assemblyValue: sdkAssembly ? (key, get) => sdkCanvasValue(key, path => {
      const raw = path.split(".").reduce((v,k) => v?.[k], nativeDoc);
      if (path === "constructor.default.target") {
        const instance = nativeDoc.constructor?.default;
        return canonical.overrides[path] ?? (typeof instance === "string" ? instance : raw) ?? get(path);
      }
      return get(path) ?? raw;
    }) : undefined,
    resolveId: sdkAssembly ? sdkCanvasId : undefined,
    autoPlaced: id => nativeOnly.has(id) && boundNative.has(id),
    assemblySource(id) {
      if (sdkAssembly && node(id)?.sdkUnit)
        return nativeGraph.nodes.some(n => n.id === id) ? "原生 YAML 已声明" : "继承 SDK 默认装配";
    },
    onMissing(ids) {
      if (save) save.disabled = busy || ids.length > 0;
    },
    dependencyName(key) {
      if (Object.hasOwn(canonical?.overrides || {}, key) && canonical.overrides[key] !== sourceMethod?.overrides?.[key])
        return canonical.overrides[key];
      return key.split(".").reduce((v,k) => v?.[k], nativeDoc);
    },
    featureEnabled: shown,
    libraryFeatures(query) {
      return packs.filter(p => [p.label, p.id, "特色功能"].join(" ").toLowerCase().includes(query)).map(p => {
        const required = requiredPacks.includes(p.id);
        const value = required && !decided.has(p.id) ? "" : shown(p.id) ? "on" : "off";
        return `<label class="flow-feature"><span><strong>${escapeHTML(p.label)}${required && !snapshot ? "（必选）" : ""}</strong>
        <code>${escapeHTML(p.id)}</code></span><select data-plan="pack-${p.id}" ${snapshot ? "disabled" : ""}>
          ${(required ? yesNo : yesNo.slice(1)).map(([v,l]) => opt(v,l,value)).join("")}</select></label>`;
      }).join("");
    },
    configured: (key) => Object.hasOwn(canonical?.overrides || {}, key),
    inContext,
    visibleField: key => ![...nativeFields.values()].some(fields => fields.some(f => f.parts.join(".") === key)),
    onEngine(engine, profile) {
      canonical.engine = engine;
      if (engine !== "cloud") discardFields(node("engine").fields.filter(f => cloudFields.has(f.key)), profile);
    },
    managedField(key) {
      if (!agent || Object.hasOwn(canonical.overrides, key)) return;
      const model = modelsById.get(plan.model);
      if (key === "llm.default.target")
        return {value: "evaluation_llm", help: "评测通过此适配器调用所选模型。"};
      if (key === "llm.default.params.reasoning_effort")
        return {value: model?.roles.construction_llm?.reasoning_effort || "", help: "继承模型预设的推理强度。"};
      if (/^vector_store\.(default|schema_entities)\.params\.dim$/.test(key))
        return {value: model?.roles.embedding?.dimensions, help: "继承模型预设的 Embedding 维度。"};
      if (key === "reranker.default.params.reranker_dialect" && model?.roles.reranker?.enabled)
        return {value: model.roles.reranker.dialect, help: "继承模型预设的外部精排协议。"};
    },
    resetField(key) {
      if (!agent) return;
      delete canonical.overrides[key];
      delete effective[key];
    },
    properties,
    summary(id) {
      if (id.startsWith("pack:")) {
        const key = id.slice(5);
        return requiredPacks.includes(key) && !decided.has(key) ? "已启用 · 待确认" : "特色功能";
      }
      if (snapshot?.partial && agent && id !== "globals") {
        const path = id === "engine" ? "engine.default.target" : id + ".target";
        if (!snapshot.known.includes(path)) return "实现未归档";
      }
      if (id === "llm.default") return modelsById.get(plan.model)?.name || (snapshot ? "未归档" : "请选择模型预设");
      if (sdkAssembly && id === "constructor.default" && effective["globals.write_document"]) return "document";
      if (sdkAssembly && id === "normalizer.default" && effective["globals.evaluation_video_workflow"]) return "routing";
      if (sdkAssembly && id === "scheduler.default" && effective["globals.evaluation_experience_workflow"]) return "async_timer";
      const spec = nativeGraph.nodes.find(n => n.id === id)?.value;
      if (spec && id !== "engine" && !node(id)?.target)
        return typeof spec === "string" ? spec : spec.target;
      if (node(id)?.sdkUnit && !node(id).target) return node(id).sdkDefault;
      if (id === "native") return subjectInfo.label;
    },
    onField(key, value, profile) {
      if (!agent || !(Object.hasOwn(specs, key) || Object.hasOwn(effective, key))) return;
      if (storageTarget(key) || compiledSwitches.has(key)) {
        if (value !== effective[key] || pendingChanges.has(key)) {
          if (!pendingChanges.size) queueMicrotask(() => {
            const changes = new Map(pendingChanges);
            pendingChanges.clear();
            changeCompiledFields(changes);
          });
          pendingChanges.set(key, value);
        }
        return;
      }
      if (key.endsWith(".target") && value !== effective[key]) {
        const component = node(key.slice(0, -".target".length));
        if (component) discardFields(component.fields.filter(f => f.targets && !f.targets.includes(value)), profile);
      }
      if (typeof value === "string" && value.startsWith("${")) {
        delete canonical.overrides[key];
        delete effective[key];
        return;
      }
      canonical.overrides[key] = value;
      effective[key] = value;
    },
  };
  canvas = mountPluginCanvas(
    host,
    graph,
    agent ? cat.engines : { native: { label: subjectInfo.label } },
    agent ? projection(initial) : {},
    agent ? canonical.engine : "native",
    snapshot ? "snapshot-" + snapshot.identity : record?.id || "plan-" + subject,
    page !== "profile-edit",
    opts,
  );
  if (!snapshot) {
    requiredErrors();
    showErrors();
  }
  const dialog = main.querySelector("#plan-dialog");
  const content = dialog.querySelector("[data-content]");
  const closeDialog = () => {
    if (pendingText && !window.confirm("放弃尚未载入画布的 YAML 修改？")) return;
    pendingText = false;
    dialog.close();
  };
  dialog.querySelector("[data-close]").onclick = closeDialog;
  dialog.oncancel = (event) => { event.preventDefault(); closeDialog(); };
  if (agent) main.querySelector("#feature-index").onclick = () => {
    dialog.querySelector("h2").textContent = "源码功能清单";
    showFeatureInventory(content, cat, graph, (id) => { dialog.close(); locate(id); }, !snapshot);
    dialog.showModal();
  };
  main.querySelector("#profile-text").onclick = async () => {
    if (busy) return;
    dialog.querySelector("h2").textContent = snapshot?.partial ? "历史报告 · 部分配置 YAML"
      : agent ? "Agent Memory 原生 YAML" : "原生参数 YAML";
    content.innerHTML = `<label>配置文件<textarea aria-label="原生 YAML" rows="20" spellcheck="false" ${snapshot ? "readonly" : ""}></textarea></label>
      <p data-error role="alert"></p><div class="actions">
      ${snapshot ? "" : '<label>打开文件 <input type="file" accept=".yml,.yaml"></label>'}
      <button data-copy>复制</button><button data-download>下载 .yml</button>
      ${snapshot ? "" : '<button data-import class="primary">载入画布</button>'}</div>
      ${snapshot?.partial ? '<details><summary>查看归档摘要</summary><pre class="archive-summary"></pre></details>' : ""}`;
    const box = content.querySelector("textarea");
    const info = content.querySelector("[data-error]");
    const apply = content.querySelector("[data-import]");
    const file = content.querySelector("input[type=file]");
    dialog.showModal();
    content.querySelector("[data-copy]").onclick = async () => {
      try { await navigator.clipboard.writeText(box.value); info.textContent = "已复制原生 YAML"; }
      catch { box.select(); info.textContent = "请复制选中的 YAML。"; }
    };
    content.querySelector("[data-download]").onclick = () => {
      const url = URL.createObjectURL(new Blob([box.value], {type: "text/yaml"}));
      const a = document.createElement("a");
      a.href = url; a.download = (plan.name || subject) + (snapshot?.partial ? "-partial.yml" : ".yml"); a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    };
    if (snapshot) {
      box.value = snapshot.yaml;
      if (snapshot.partial) content.querySelector(".archive-summary").textContent = JSON.stringify(snapshot.summary, null, 2);
      return;
    }
    box.disabled = file.disabled = apply.disabled = true;
    try {
      box.value = (await api("/api/system-profiles/text", {profile: draft()})).yaml;
    } catch (err) { info.textContent = err.message; }
    box.disabled = file.disabled = apply.disabled = false;
    box.oninput = () => { pendingText = true; };
    file.onchange = async () => {
      if (!file.files.length) return;
      if (file.files[0].size > 524288) { info.textContent = "YAML 超过 512 KiB"; return; }
      box.value = await file.files[0].text();
      pendingText = true;
    };
    apply.onclick = async () => {
      apply.disabled = true;
      try {
        const {profile} = await api("/api/system-profiles/text", {yaml: box.value, subject, access_mode: plan.access_mode});
        if (!dialog.open || !current()) return;
        const data = {...record, ...plan, ...profile, name: currentName(),
          cutoffs: [...new Set([plan.cutoff, ...plan.extraCutoffs])], preferred_model_profile_id: plan.model};
        pendingText = false;
        await reload(data);
      } catch (err) { info.textContent = err.message; }
      finally { apply.disabled = false; }
    };
  };
  if (snapshot) return;
  host.addEventListener("profilechange", flag);
  host.addEventListener("change", ({target}) => {
    const key = target.hasAttribute("data-native-index")
      ? nativeFields.get(target.dataset.nativeNode)?.[Number(target.dataset.nativeIndex)]?.parts.join(".")
      : target.dataset.field;
    if (graph.edges.some(e => e.reference === key) || target.hasAttribute("data-native-index")) canvas.refreshEdges();
  });
  host.addEventListener("input", ({target}) => {
    if (!target.hasAttribute("data-native-index")) return;
    const f = nativeFields.get(target.dataset.nativeNode)[Number(target.dataset.nativeIndex)];
    let value = target.value;
    try {
      if (typeof f.value === "boolean") value = target.checked;
      else if (typeof f.value === "number") {
        value = target.valueAsNumber;
        if (!Number.isFinite(value)) throw Error("请输入有效数值");
      } else if (Array.isArray(f.value) || f.value === null) value = JSON.parse(value);
      const parent = f.parts.slice(0,-1).reduce((v, k) => v[k], nativeDoc);
      parent[f.parts.at(-1)] = f.value = value;
      invalidNative.delete(f.parts.join("."));
      target.setCustomValidity("");
    } catch (error) {
      invalidNative.set(f.parts.join("."), target.dataset.nativeNode);
      target.setCustomValidity(error.message);
    }
    flag();
  });
  host.addEventListener("click", async (event) => {
    const key = event.target.closest("[data-inherit]")?.dataset.inherit;
    if (!key || busy) return;
    if (storageTarget(key)) {
      await changeCompiledFields(new Map([[key, null]]));
      return;
    }
    const next = structuredClone(canonical);
    delete next.overrides[key];
    lock(true);
    try {
      const result = await api("/api/canonical-profile/resolve", next);
      canonical = result.canonical;
      effective = flattenProfile(result.resolved, "", {}, specs);
      const component = key.endsWith(".target") && node(key.slice(0, -".target".length));
      if (component) {
        const target = effective[key] ?? key.split(".").reduce((v,k) => v?.[k], result.sdk_profile);
        discardFields(component.fields.filter(f => f.targets && !f.targets.includes(target)));
      }
      canvas.project(projection(result));
      flag();
    } catch (error) {
      putError(owner(key), error.message); showErrors();
    } finally { lock(false); }
  });
  host.addEventListener("click", (event) => {
    const add = event.target.closest("[data-add-cutoff]");
    const remove = event.target.closest("[data-drop-cutoff]");
    if (!add && !remove) return;
    const input = host.querySelector("[data-new-cutoff]");
    if (add) {
      const k = input.valueAsNumber;
      if (!Number.isInteger(k) || k < 1 || k > 200) {
        input.setCustomValidity("请输入 1 至 200 的整数");
        input.reportValidity();
        input.oninput = () => input.setCustomValidity("");
        return;
      }
      if (k === plan.cutoff || plan.extraCutoffs.includes(k)) {
        input.setCustomValidity("此 Top K 已在评测档位中");
        input.reportValidity();
        input.oninput = () => input.setCustomValidity("");
        return;
      }
      plan.extraCutoffs.push(k);
      plan.extraCutoffs.sort((a, b) => a - b);
    } else {
      plan.extraCutoffs = plan.extraCutoffs.filter((k) => k !== Number(remove.dataset.dropCutoff));
    }
    flag();
    canvas.select("retriever.default");
    host.querySelector(".plan-cutoffs").open = true;
  });
  function locate(id) {
    if (id === "name") startNaming();
    else if (id.startsWith("pack:")) canvas.locateFeature(id.slice(5));
    else canvas.select(id, true, true);
  }
  alert.onclick = (e) => {
    const button = e.target.closest("[data-locate]");
    if (button) locate(button.dataset.locate);
  };
  function lock(value) {
    busy = value;
    host.inert = value;
    nameForm.inert = value;
    editName.disabled = value;
    save.disabled = value || canvas.hasMissing();
  }
  // Some switches install whole named workflows. Project their actual compiled YAML
  // through the same graph builder used when opening the saved file.
  async function resolveCanvas(candidate) {
    const [res, text] = await Promise.all([
      api("/api/canonical-profile/resolve", candidate),
      api("/api/system-profiles/text", {profile: {subject_id:subject, method:candidate,
        native_config:nativeDoc, source_method:sourceMethod}}),
    ]);
    if (!current()) return;
    canonical = res.canonical;
    effective = flattenProfile(res.resolved, "", {}, specs);
    nativeDoc = text.profile.native_config;
    sourceMethod = structuredClone(canonical);
    nativeGraph = nativeCanvasGraph(nativeDoc, {}, sdkAssembly);
    const declared = new Set(nativeGraph.nodes.map(n => n.id));
    const removed = [...nativeOnly].filter(id => !declared.has(id) && !node(id)?.sdkUnit);
    for (const id of removed) nativeOnly.delete(id);
    graph.nodes = graph.nodes.filter(n => !removed.includes(n.id));
    const added = nativeGraph.nodes.filter(n => !node(n.id));
    for (const n of added) nativeOnly.add(n.id);
    graph.nodes.push(...added);
    assembleEdges();
    indexNativeFields(nativeGraph);
    canvas.updateNativeUnits(added, removed);
    canvas.project(projection(res), canonical.engine);
    return res;
  }
  async function changeCompiledFields(changes) {
    const candidate = structuredClone(canonical);
    candidate.engine = canvas.currentEngine();
    for (const [key, value] of changes) {
      if (value === null) delete candidate.overrides[key];
      else candidate.overrides[key] = value;
      if (storageTarget(key)) {
        const [ns, name] = key.split(".");
        const target = value ?? graph.example[ns][name].target;
        for (const f of node(owner(key)).fields) {
          if (f.targets && !f.targets.includes(target)) delete candidate.overrides[f.key];
        }
      }
    }
    lock(true);
    try {
      if (!await resolveCanvas(candidate)) return;
      for (const [path, id] of invalidNative) {
        if (!nativeFields.get(id)?.some(f => f.parts.join(".") === path)) invalidNative.delete(path);
      }
      flag();
    } catch (error) {
      if (current()) {
        canvas.project(projection(initial), candidate.engine);
        putError(owner(changes.keys().next().value), error.message);
        showErrors();
      }
    } finally { lock(false); }
  }
  async function applyChoice(key, value) {
    const candidate = structuredClone(canonical);
    candidate.engine = canvas.currentEngine();
    const pack = optionPacks.find((p) => p.id === key);
    const packs = new Set(candidate.feature_packs);
    const remove = (id) => {
      packs.delete(id);
      for (const path of Object.keys(optionPacks.find((p) => p.id === id).patch))
        delete candidate.overrides[path];
    };
    remove(key);
    if (value === "on") {
      for (const conflict of pack.conflicts) if (packs.has(conflict)) remove(conflict);
      for (const pre of pack.requires) {
        remove(pre);
        packs.add(pre);
      }
      packs.add(key);
    } else {
      for (const p of optionPacks) if (p.requires.includes(key) && packs.has(p.id)) remove(p.id);
    }
    candidate.feature_packs = [...packs];
    lock(true);
    try {
      if (!await resolveCanvas(candidate)) return;
      if (requiredPacks.includes(key)) decided.add(key);
      if (value === "on") canvas.select("pack:" + key, true);
      flag();
    } finally {
      lock(false);
    }
  }
  host.addEventListener("input", (event) => {
    const el = event.target,
      key = el.dataset.plan;
    if (!key || el.tagName !== "INPUT") return;
    if (key.startsWith("native-")) native[key.slice(7)] = el.value === "" ? null : Number(el.value);
    else plan[key] = key === "cutoff" ? el.valueAsNumber : el.value;
    flag();
  });
  host.addEventListener("change", async (event) => {
    const el = event.target,
      key = el.dataset.plan;
    if (key === "cutoff" && plan.extraCutoffs.includes(plan.cutoff)) {
      plan.extraCutoffs = plan.extraCutoffs.filter((k) => k !== plan.cutoff);
      const chip = host.querySelector(`[data-drop-cutoff="${plan.cutoff}"]`);
      chip?.remove();
      host.querySelector(".plan-cutoffs summary").textContent = `附加评测档位（${plan.extraCutoffs.length}）`;
    }
    if (!key || el.tagName !== "SELECT" || busy) return;
    try {
      if (key.startsWith("pack-")) {
        const pack = key.slice(5);
        if (!el.value) {
          decided.delete(pack);
          canvas.refresh();
          flag();
          return;
        }
        await applyChoice(pack, el.value);
        return;
      }
      if (key.startsWith("native-")) {
        const param = key.slice(7);
        if (!el.value) missingNative.add(param);
        else {
          missingNative.delete(param);
          native[param] = el.value === "on";
        }
      } else plan[key] = key === "daily_routine" ? el.value === "on" : el.value;
      flag();
      if (key === "model") canvas.select("llm.default");
      if (key === "access_mode") {
        canonical.access_mode = plan.access_mode;
        if (plan.access_mode !== "mcp") discardFields(node("engine").fields.filter(f => mcpField(f.key)));
        canvas.project(projection(initial));
      }
    } catch (error) {
      if (key.startsWith("pack-")) canvas.refresh();
      putError(key.startsWith("pack-") ? "pack:" + key.slice(5) : "globals", error.message);
      showErrors();
    }
  });
  function draft() {
      const collected = canvas.collect();
      const payload = {
        name: currentName(),
        description: plan.description,
        subject_id: subject,
        cutoff: plan.cutoff,
        daily_routine: plan.daily_routine,
        preferred_model_profile_id: plan.model,
        method: agent
          ? { ...canonical, engine: collected.engine, access_mode: plan.access_mode }
          : { system_params: native },
      };
      if (agent && nativeDoc) {
        const invalid = host.querySelector("[data-native-index]:invalid");
        if (invalid) throw Error(invalid.validationMessage);
        payload.native_config = nativeDoc;
        payload.source_method = sourceMethod;
      }
      payload.cutoffs = [...new Set([...plan.extraCutoffs, plan.cutoff])].sort((a, b) => a - b);
      return payload;
  }
  save.onclick = async () => {
    if (busy) return;
    requiredErrors();
    showErrors();
    if (errors.size) {
      locate(errors.values().next().value);
      return;
    }
    lock(true);
    try {
      const payload = draft();
      if (isEdit) payload.expected_updated = record.updated;
      if (isEdit && record.daily_routine && plan.daily_routine)
        for (const key of ["routine_config_group", "routine_target_id", "routine_order"])
          payload[key] = record[key];
      const saved = await api(
        isEdit ? "/api/system-profiles/" + encodeURIComponent(record.id) : "/api/system-profiles",
        payload,
      );
      if (!current()) return;
      dirty = false;
      activeFormDirtyCheck = null;
      try {
        localStorage.setItem("mem2.profile.saved", JSON.stringify([saved.id, Date.now()]));
      } catch {}
      notify("已保存记忆方案");
      if (isEdit) await route();
      else location.replace("#/profile-edit/" + encodeURIComponent(saved.id));
    } catch (error) {
      const match = graph.nodes.find((n) => n.fields.some((f) => error.message.includes(f.key)));
      const fallback = error.message.includes("preferred_model_profile_id") ? "llm.default" : agent ? "globals" : "native";
      putError(error.component || match?.id || fallback, (match ? match.label + " · " : "") + error.message);
      showErrors();
    } finally {
      lock(false);
    }
  };
}

function showFeatureInventory(host, catalog, graph, locate, loadSource = true) {
  const inventory = catalog.feature_inventory;
  const nodes = new Map(graph.nodes.map(n => [n.id, n]));
  const ownerFor = key => graph.nodes.find(n => n.fields.some(f => f.key === key));
  const rows = inventory.features.map(([name, code, status, owner], i) => ({
    type: "特性", id: String(i + 1), name, code, status, owner,
    detail: inventory.limitations?.[i + 1],
  }));
  for (const [name, code] of inventory.operations)
    rows.push({type: "公共 API", name, code, status: "请求操作"});
  for (const [ns, [name, ...targets]] of Object.entries(inventory.implementations)) {
    const key = ns + ".default.target";
    const choices = catalog.sut_schema.parameters[key]?.choices || {};
    const owner = ownerFor(key)?.id;
    for (const target of targets) {
      const engine = ns === "engine" && Object.hasOwn(catalog.engines, target);
      const selectable = engine || (ns !== "llm" && owner && Object.hasOwn(choices, target));
      rows.push({type: "原生实现", name, code: ns + "." + target,
        status: selectable ? "可选择" : ns === "llm" ? "评测使用 evaluation_llm" : "无独立选择器", owner: engine ? "engine" : owner});
    }
  }
  for (const [code, field] of Object.entries(catalog.sut_schema.parameters)) {
    const pack = catalog.feature_packs.find(p => Object.hasOwn(p.patch, code));
    const owner = ownerFor(code)?.id || (pack && nodes.has("pack:" + pack.id) ? "pack:" + pack.id : field.owner);
    rows.push({type: "参数", name: field.label || code, code, status: "方案参数", owner});
  }
  host.innerHTML = '<div class="inventory-filters"><input type="search" aria-label="查找源码功能" placeholder="搜索功能或英文名"><select aria-label="查看类别"></select><small></small></div><div class="inventory-rows"></div>';
  const search = host.querySelector('input');
  const group = host.querySelector('select');
  const kinds = ["特性", "原生实现", "公共 API", "参数", "源码读参"];
  let sourceStatus = "";
  group.replaceChildren(...["全部", ...kinds].map(v => new Option(v, v)));
  group.value = "特性";
  function render() {
    const query = search.value.trim().toLowerCase();
    const filtered = rows.filter(r => (group.value === "全部" || r.type === group.value) &&
      (!query || [r.id, r.name, r.code, r.status, r.detail].join(" ").toLowerCase().includes(query)));
    host.querySelector("small").textContent = filtered.length + " 项 · 清单 " + inventory.revision.slice(0, 12) + sourceStatus;
    host.querySelector(".inventory-rows").innerHTML = filtered.map(r => {
      const owner = nodes.get(r.owner);
      const action = owner ? '<button type="button" data-owner="' + escapeHTML(owner.id) + '">' + escapeHTML(owner.label) + '</button>' : "";
      return '<div><span>' + escapeHTML(r.type + (r.id ? " " + r.id : "")) + '</span><strong>' + escapeHTML(r.name) +
        '<code>' + escapeHTML(r.code) + '</code>' + (r.detail ? '<small>' + escapeHTML(r.detail) + '</small>' : '') +
        '</strong><span>' + escapeHTML(r.status) + '</span>' + action + '</div>';
    }).join("") || (!loadSource && group.value === "源码读参" ? "此任务未归档源码读参索引" : "没有匹配项");
  }
  host.querySelector(".inventory-rows").onclick = event => {
    const button = event.target.closest("[data-owner]");
    if (button) locate(button.dataset.owner);
  };
  search.oninput = group.onchange = render;
  render();
  const output = host.querySelector("small");
  if (!loadSource) return;
  api("/api/canonical-profile/source-fields").then(({parameters, revision}) => {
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
      rows.push({type: "源码读参", name: key, code: sources.join(" · "),
        status: matches.length ? "存在同名参数" : "无同名控件",
        owner: matches.length === 1 ? matches[0] : ""});
    }
    if (revision !== inventory.revision) sourceStatus = " · 当前源码 " + revision.slice(0, 12);
    render();
  }).catch(error => {
    if (output.isConnected) { sourceStatus = " · 源码读参加载失败：" + error.message; render(); }
  });
}
