// Full-canvas SystemProfile Editor & Snapshot Viewer orchestrator.
import { api, getCanonicalCatalog, getDefaults } from "../core/api.js";
import { escapeHTML, opt } from "../core/format.js";
import { getMain, state } from "../core/state.js";
import { sdkCanvasId, sdkCanvasValue } from "./native-canvas.js";
import { mountPluginCanvas } from "./plugin-canvas.js";
import { openProfileTextDialog, profileDiffPage } from "./profile-editor-dialogs.js";
import { bindProfileEditorRuntime } from "./profile-editor-events.js";
import {
  buildProfileGraph,
  flattenProfile,
  packOwners,
  renderProfileProperties,
  requiredPacks,
  setProfileField,
} from "./profile-editor-forms.js";
import { showFeatureInventory } from "./profile-inventory.js";

export { profileDiffPage };

export async function profileEditorPage(gen, page, id, params, defaultsP, imported = null) {
  const main = getMain();
  const isNew = page === "profile-new";
  const newSubject = isNew ? params.get("subject") || "agent_memory" : "";
  const eagerResolveP = isNew && !imported && newSubject === "agent_memory" ? api("/api/canonical-profile/resolve", {}) : null;
  const [, record, models, cat, eagerInitial] = await Promise.all([
    defaultsP || getDefaults(),
    imported || (isNew ? null : api("/api/system-profiles/" + encodeURIComponent(id))),
    api("/api/model-profiles"),
    getCanonicalCatalog(),
    eagerResolveP,
  ]);
  if (gen !== state.generation) return;
  const subject = record?.subject_id || params.get("subject") || "agent_memory";
  const subjectInfo = state.settings.subjects[subject];
  if (!subjectInfo) throw Error("未知的测试对象");
  const agent = subject === "agent_memory";
  const method = record?.method;
  const initial =
    eagerInitial ||
    (agent &&
      (await api("/api/canonical-profile/resolve", method && !method.base_preset ? { legacy_method: method } : method || {})));
  if (gen !== state.generation) return;
  const canonical = initial?.canonical;
  const nativeDoc = agent
    ? structuredClone(
        record?.native_config ||
          (await api("/api/system-profiles/text", { profile: { subject_id: subject, method: canonical } })).profile.native_config,
      )
    : null;
  if (gen !== state.generation) return;
  mountProfileDetail({
    main, subject, subjectInfo, record, models, cat, initial, nativeDoc, page, imported,
    reload: (data) => profileEditorPage(gen, page, id, params, defaultsP, data),
    current: () => gen === state.generation,
  });
}

export function mountProfileDetail({
  main, subject, subjectInfo, record, models, cat, initial, nativeDoc: initNativeDoc,
  page, imported, snapshot, reload, current,
}) {
  const agent = subject === "agent_memory";
  const isEdit = page === "profile-edit";
  const method = record?.method;
  const modelsById = new Map(models.profiles.map((m) => [m.id, m]));
  const plan = {
    name: record ? record.name + (isEdit || imported || snapshot ? "" : "（副本）") : "",
    description: record?.description || "",
    cutoff: record?.cutoff ?? 50,
    extraCutoffs: (record?.cutoffs || []).filter((k) => k !== record.cutoff),
    daily_routine: Boolean((isEdit || imported || snapshot) && record?.daily_routine),
    model: record?.preferred_model_profile_id || "",
    access_mode: initial?.canonical?.access_mode || "sdk",
  };
  const native = { ...(method?.system_params || subjectInfo.config.system_params) };
  const decided = new Set(record ? requiredPacks : []);
  const errors = new Map();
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

  const host = main.querySelector("#cp-canvas-host");
  const save = main.querySelector("#save-profile");
  const alertEl = main.querySelector("#plan-errors");
  const nameDisplay = main.querySelector("#profile-title-display");
  const nameForm = main.querySelector("#profile-name-form");
  const nameInput = nameForm?.querySelector("input");
  const editName = main.querySelector("#edit-profile-name");
  const currentName = () => (!nameForm || nameForm.hidden ? plan.name : nameInput.value).trim();

  const built = buildProfileGraph({ agent, subject, subjectInfo, cat, initial, nativeDoc: initNativeDoc, snapshot });
  const { graph, node, sdkAssembly, additional, nativeOnly, specs, optionPacks, packs, catalogOwners, packKeys, owner } = built;
  const st = {
    canonical: initial?.canonical,
    nativeDoc: initNativeDoc,
    sourceMethod: record?.source_method || structuredClone(initial?.canonical),
    nativeGraph: built.nativeGraph,
    effective: agent ? flattenProfile(initial.resolved, "", {}, specs) : {},
    dirty: !isEdit || Boolean(imported),
    busy: false,
    pendingText: false,
  };
  let canvas;
  let runtime = null;

  if (!snapshot) state.activeFormDirtyCheck = () => st.dirty || st.pendingText || currentName() !== plan.name.trim();
  const displayName = () => {
    nameDisplay.querySelector("h1").textContent = plan.name || "未命名方案";
    document.title = (plan.name || title) + (snapshot ? " · 只读快照" : "") + " · " + subjectInfo.label;
  };
  const startNaming = () => {
    if (nameForm.hidden) nameInput.value = plan.name;
    nameDisplay.hidden = true; nameForm.hidden = false; nameInput.focus(); nameInput.select();
  };
  const finishNaming = (apply) => {
    const name = currentName();
    if (apply && !name) { nameInput.setCustomValidity("请填写方案名称"); nameInput.reportValidity(); return; }
    if (apply && plan.name !== name) { plan.name = name; st.dirty = true; }
    nameInput.setCustomValidity(""); nameForm.hidden = true; nameDisplay.hidden = false;
    displayName();
    if (!alertEl.hidden) { requiredErrors(); showErrors(); }
    editName.focus();
  };
  if (!snapshot) {
    editName.onclick = startNaming;
    nameInput.oninput = () => { nameInput.setCustomValidity(""); if (!alertEl.hidden) { requiredErrors(); showErrors(); } };
    nameForm.onsubmit = (ev) => { ev.preventDefault(); finishNaming(true); };
    nameForm.onkeydown = (ev) => { if (ev.key === "Escape") finishNaming(false); };
    main.querySelector("#cancel-profile-name").onclick = () => finishNaming(false);
  }
  displayName();
  main.querySelector("#close-profile").onclick = () => {
    if (snapshot) { window.close(); if (!window.closed) location.replace("daily_eval_report.html#s2"); return; }
    if (state.activeFormDirtyCheck?.() && !window.confirm("方案尚未保存，确认放弃修改并关闭此页？")) return;
    st.dirty = false; state.activeFormDirtyCheck = null;
    window.close();
    if (!window.closed) location.replace("#/configs");
  };

  const missingNative = new Set();
  if (!record && !agent) for (const [key, fld] of Object.entries(subjectInfo.fields)) if (fld.length === 1) missingNative.add(key);
  const names = (id) => node(id)?.label || id;
  const nativeFields = new Map();
  const invalidNative = new Map();
  const controls = new Map(graph.nodes.flatMap((n) => n.fields.map((f) => [f.key, f])));
  const storeParams = graph.store_param_targets || {};
  const storageTarget = (key) => key.endsWith(".target") && Object.hasOwn(storeParams, key.split(".")[0]);
  const compiledSwitches = new Set([
    "globals.write_document", "globals.privacy_enabled",
    "globals.evaluation_experience_workflow", "globals.evaluation_video_workflow",
    "globals.policies.hierarchy_enabled",
  ]);
  const pendingChanges = new Map();

  function addNativeFields(value, parts, id) {
    const path = parts.join(".");
    const control = controls.get(path);
    const [ns, name, section, param] = parts;
    const targets = section === "params" && storeParams[ns]?.[param];
    if (targets && !targets.includes(st.nativeDoc[ns]?.[name]?.target)) return;
    const registered = control?.choices && Object.hasOwn(control.choices, value);
    if (path === "engine.default.target" || packKeys.has(path) || (control && (typeof value !== "string" || value === st.effective[path] || (registered && path !== "llm.default.target") || (path === "evolver.default.target" && value === "orchestrating")))) return;
    if (value && typeof value === "object" && !Array.isArray(value)) {
      for (const [key, child] of Object.entries(value)) addNativeFields(child, [...parts, key], id);
    } else {
      const fieldOwner = id === "globals" || controls.has(path) || catalogOwners.has(path) || specs[path]?.owner ? owner(path) : id;
      if (!nativeFields.has(fieldOwner)) nativeFields.set(fieldOwner, []);
      nativeFields.get(fieldOwner).push({ parts, value });
    }
  }
  function indexNativeFields(documentGraph) {
    nativeFields.clear();
    for (const n of documentGraph.nodes) {
      const parts = n.id === "globals" || n.id === "prompts" ? [n.id] : n.id === "engine" ? ["engine", "default"] : n.path;
      const value = parts?.reduce((v, k) => v?.[k], st.nativeDoc);
      if (value !== undefined) addNativeFields(value, parts, n.id);
    }
  }
  indexNativeFields(st.nativeGraph);

  const cloudFields = new Set(["message_type_key", "default_message_type", "default_pipeline_name"].map((k) => "engine.default.params." + k));
  const mcpField = (key) => key.startsWith("globals.evaluation_mcp_");
  const inContext = (key) =>
    (!snapshot?.partial || snapshot.known.includes(key)) &&
    (!cloudFields.has(key) || (canvas?.currentEngine() || st.canonical?.engine) === "cloud") &&
    (!mcpField(key) || plan.access_mode === "mcp");
  const shown = (key) => {
    const p = optionPacks.find((x) => x.id === key);
    if (key === "schema_temporal") return st.effective["globals.schema_temporal_enabled"] === true;
    if (requiredPacks.includes(key)) return st.effective[Object.keys(p.patch)[0]] === true;
    return Object.entries(p.patch).every(([k, v]) => st.effective[k] === v);
  };
  function discardFields(flds, profile) {
    if (!flds.length) return;
    for (const f of flds) {
      delete st.canonical.overrides[f.key];
      delete st.effective[f.key];
      if (profile) setProfileField(profile, f.key, structuredClone(f.default));
      const parts = f.key.split(".");
      const leaf = parts.pop();
      const parent = parts.reduce((v, k) => v?.[k], st.nativeDoc);
      if (parent && typeof parent === "object") delete parent[leaf];
      invalidNative.delete(f.key);
    }
    indexNativeFields(st.nativeGraph);
  }
  function projection(res) {
    const doc = structuredClone(res.sdk_profile);
    for (const [key, spec] of Object.entries(specs)) {
      if (spec.default !== undefined && key.split(".").reduce((v, k) => v?.[k], doc) === undefined) setProfileField(doc, key, spec.default);
    }
    for (const [key, value] of Object.entries(st.effective)) setProfileField(doc, key, value);
    return doc;
  }

  const putError = (id, text) => errors.set(text, id);
  const showErrors = () => {
    alertEl.hidden = !errors.size;
    alertEl.innerHTML = [...errors].map(([msg, id]) => `<button type="button" data-locate="${escapeHTML(id)}">${escapeHTML(msg)}</button>`).join("");
  };
  function requiredErrors() {
    errors.clear();
    for (const [key, id] of invalidNative) putError(id, key + " · 请输入有效的原生参数值");
    if (!currentName()) putError("name", "请填写方案名称");
    if (!modelsById.has(plan.model)) putError("llm.default", plan.model ? "LLM · 已绑定的模型预设不存在，请重新选择" : "LLM · 请选择模型预设");
    if (!(Number.isInteger(plan.cutoff) && plan.cutoff >= 1 && plan.cutoff <= 200)) putError("retriever.default", "检索器 · 主评 Top K 必须为 1 至 200 的整数");
    if (agent) {
      for (const key of requiredPacks) if (!decided.has(key)) putError("pack:" + key, names(packOwners[key]) + " · 请选择" + optionPacks.find((p) => p.id === key).label + "是否开启");
    } else {
      for (const key of missingNative) putError("native", "原生参数 · 请选择" + subjectInfo.fields[key][0] + "是否开启");
    }
  }
  const flag = () => { st.dirty = true; requiredErrors(); showErrors(); };
  const yesNo = [["", "请选择"], ["on", "开启"], ["off", "关闭"]];

  const opts = {
    readonly: Boolean(snapshot),
    engineEditable: agent,
    present: additional.filter((n) => !n.sdkUnit).map((n) => n.id),
    assemblyValue: sdkAssembly
      ? (key, get) => sdkCanvasValue(key, (path) => {
          const raw = path.split(".").reduce((v, k) => v?.[k], st.nativeDoc);
          if (path === "constructor.default.target") {
            const inst = st.nativeDoc.constructor?.default;
            return st.canonical.overrides[path] ?? (typeof inst === "string" ? inst : raw) ?? get(path);
          }
          return get(path) ?? raw;
        })
      : undefined,
    resolveId: sdkAssembly ? sdkCanvasId : undefined,
    autoPlaced: (id) => nativeOnly.has(id) && built.getBoundNative().has(id),
    assemblySource: (id) => (sdkAssembly && node(id)?.sdkUnit ? (st.nativeGraph.nodes.some((n) => n.id === id) ? "原生 YAML 已声明" : "继承 SDK 默认装配") : undefined),
    onMissing: (ids) => { if (save) save.disabled = st.busy || ids.length > 0; },
    dependencyName: (key) => (Object.hasOwn(st.canonical?.overrides || {}, key) && st.canonical.overrides[key] !== st.sourceMethod?.overrides?.[key] ? st.canonical.overrides[key] : key.split(".").reduce((v, k) => v?.[k], st.nativeDoc)),
    featureEnabled: shown,
    libraryFeatures: (query) =>
      packs
        .filter((p) => [p.label, p.id, "特色功能"].join(" ").toLowerCase().includes(query))
        .map((p) => {
          const req = requiredPacks.includes(p.id);
          const value = req && !decided.has(p.id) ? "" : shown(p.id) ? "on" : "off";
          return `<label class="flow-feature"><span><strong>${escapeHTML(p.label)}${req && !snapshot ? "（必选）" : ""}</strong><code>${escapeHTML(p.id)}</code></span><select data-plan="pack-${p.id}" ${snapshot ? "disabled" : ""}>${(req ? yesNo : yesNo.slice(1)).map(([v, l]) => opt(v, l, value)).join("")}</select></label>`;
        })
        .join(""),
    configured: (key) => Object.hasOwn(st.canonical?.overrides || {}, key),
    inContext,
    visibleField: (key) => ![...nativeFields.values()].some((flds) => flds.some((f) => f.parts.join(".") === key)),
    onEngine: (engine, profile) => { st.canonical.engine = engine; if (engine !== "cloud") discardFields(node("engine").fields.filter((f) => cloudFields.has(f.key)), profile); },
    managedField: (key) => {
      if (!agent || Object.hasOwn(st.canonical.overrides, key)) return;
      const model = modelsById.get(plan.model);
      if (key === "llm.default.target") return { value: "evaluation_llm", help: "评测通过此适配器调用所选模型。" };
      if (key === "llm.default.params.reasoning_effort") return { value: model?.roles.construction_llm?.reasoning_effort || "", help: "继承模型预设的推理强度。" };
      if (/^vector_store\.(default|schema_entities)\.params\.dim$/.test(key)) return { value: model?.roles.embedding?.dimensions, help: "继承模型预设的 Embedding 维度。" };
      if (key === "reranker.default.params.reranker_dialect" && model?.roles.reranker?.enabled) return { value: model.roles.reranker.dialect, help: "继承模型预设的外部精排协议。" };
    },
    resetField: (key) => { if (!agent) return; delete st.canonical.overrides[key]; delete st.effective[key]; },
    properties: (id, applicable) => renderProfileProperties(id, applicable, {
      node, nativeFields, controls, canonical: st.canonical, plan, snapshot, record, agent,
      models, modelsById, effective: st.effective, native, missingNative, subjectInfo,
    }),
    summary: (id) => {
      if (id.startsWith("pack:")) { const k = id.slice(5); return requiredPacks.includes(k) && !decided.has(k) ? "已启用 · 待确认" : "特色功能"; }
      if (snapshot?.partial && agent && id !== "globals") { const p = id === "engine" ? "engine.default.target" : id + ".target"; if (!snapshot.known.includes(p)) return "实现未归档"; }
      if (id === "llm.default") return modelsById.get(plan.model)?.name || (snapshot ? "未归档" : "请选择模型预设");
      if (sdkAssembly && id === "constructor.default" && st.effective["globals.write_document"]) return "document";
      if (sdkAssembly && id === "normalizer.default" && st.effective["globals.evaluation_video_workflow"]) return "routing";
      if (sdkAssembly && id === "scheduler.default" && st.effective["globals.evaluation_experience_workflow"]) return "async_timer";
      const spec = st.nativeGraph.nodes.find((n) => n.id === id)?.value;
      if (spec && id !== "engine" && !node(id)?.target) return typeof spec === "string" ? spec : spec.target;
      if (node(id)?.sdkUnit && !node(id).target) return node(id).sdkDefault;
      if (id === "native") return subjectInfo.label;
    },
    onField: (key, value, profile) => {
      if (!agent || !(Object.hasOwn(specs, key) || Object.hasOwn(st.effective, key))) return;
      if (storageTarget(key) || compiledSwitches.has(key)) {
        if (value !== st.effective[key] || pendingChanges.has(key)) {
          if (!pendingChanges.size) queueMicrotask(() => { const ch = new Map(pendingChanges); pendingChanges.clear(); runtime?.changeCompiledFields(ch); });
          pendingChanges.set(key, value);
        }
        return;
      }
      if (key.endsWith(".target") && value !== st.effective[key]) {
        const comp = node(key.slice(0, -".target".length));
        if (comp) discardFields(comp.fields.filter((f) => f.targets && !f.targets.includes(value)), profile);
      }
      if (typeof value === "string" && value.startsWith("${")) { delete st.canonical.overrides[key]; delete st.effective[key]; return; }
      st.canonical.overrides[key] = value;
      st.effective[key] = value;
    },
  };

  canvas = mountPluginCanvas(
    host, graph, agent ? cat.engines : { native: { label: subjectInfo.label } },
    agent ? projection(initial) : {}, agent ? st.canonical.engine : "native",
    snapshot ? "snapshot-" + snapshot.identity : record?.id || "plan-" + subject, page !== "profile-edit", opts,
  );
  if (!snapshot) { requiredErrors(); showErrors(); }

  const dialog = main.querySelector("#plan-dialog");
  const content = dialog.querySelector("[data-content]");
  const closeDialog = () => {
    if (st.pendingText && !window.confirm("放弃尚未载入画布的 YAML 修改？")) return;
    st.pendingText = false; dialog.close();
  };
  dialog.querySelector("[data-close]").onclick = closeDialog;
  dialog.oncancel = (ev) => { ev.preventDefault(); closeDialog(); };
  const locate = (id) => {
    if (id === "name") startNaming();
    else if (id.startsWith("pack:")) canvas.locateFeature(id.slice(5));
    else canvas.select(id, true, true);
  };
  if (agent) {
    main.querySelector("#feature-index").onclick = () => {
      dialog.querySelector("h2").textContent = "源码功能清单";
      showFeatureInventory(content, cat, graph, (id) => { dialog.close(); locate(id); }, !snapshot);
      dialog.showModal();
    };
  }
  main.querySelector("#profile-text").onclick = () => {
    if (st.busy) return;
    openProfileTextDialog({
      dialog, content, snapshot, agent, subject, plan, record, currentName,
      draft: () => runtime.draft(), reload, current,
      setPendingText: (v) => { st.pendingText = v; },
    });
  };
  if (snapshot) return;

  runtime = bindProfileEditorRuntime({
    host, save, alertEl, nameForm, editName, canvas, graph, built,
    agent, isEdit, subject, record, plan, native, missingNative, decided,
    errors, invalidNative, nativeFields, specs, optionPacks, nativeOnly, sdkAssembly,
    node, owner, storageTarget, mcpField, initial, current, currentName,
    getState: () => st, setState: (patch) => Object.assign(st, patch),
    indexNativeFields, discardFields, projection, putError, requiredErrors, showErrors, flag, locate,
  });
}
