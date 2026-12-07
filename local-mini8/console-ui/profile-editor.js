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
  schema_temporal: "extractor.default",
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

async function profileEditorPage(gen, page, id, params, defaultsP) {
  const isEdit = page === "profile-edit";
  const isNew = page === "profile-new";
  const newSubject = isNew ? (params.get("subject") || "agent_memory") : "";
  const eagerResolveP =
    isNew && newSubject === "agent_memory"
      ? api("/api/canonical-profile/resolve", {})
      : null;
  const [, record, models, cat, eagerInitial] = await Promise.all([
    defaultsP || getDefaults(),
    isNew ? null : api("/api/system-profiles/" + encodeURIComponent(id)),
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
  let canonical = initial?.canonical;
  const modelsById = new Map(models.profiles.map((m) => [m.id, m]));
  const plan = {
    name: record ? record.name + (isEdit ? "" : "（副本）") : "",
    description: record?.description || "",
    cutoff: record?.cutoff ?? 50,
    extraCutoffs: (record?.cutoffs || []).filter((k) => k !== record.cutoff),
    daily_routine: isEdit && record.daily_routine,
    model: record?.preferred_model_profile_id || "",
    access_mode: canonical?.access_mode || "sdk",
  };
  const native = { ...(method?.system_params || subjectInfo.config.system_params) };
  const decided = new Set(record ? requiredPacks : []);
  const errors = new Map();
  let dirty = !isEdit,
    busy = false,
    canvas;
  const title = isEdit ? "编辑记忆方案" : page === "profile-copy" ? "复制记忆方案" : "新建记忆方案";
  main.innerHTML = `<div class="head"><div>
    <div class="profile-title" id="profile-title-display"><h1></h1><button type="button" id="edit-profile-name">编辑名称</button></div>
    <form class="profile-title" id="profile-name-form" hidden>
      <input aria-label="方案名称" placeholder="输入方案名称" maxlength="160" required>
      <button type="submit">完成</button><button type="button" id="cancel-profile-name">取消</button>
    </form><small>${title} · ${escapeHTML(subjectInfo.label)}</small></div>
    <div class="actions"><button type="button" id="close-profile">关闭方案页</button><button type="button" class="primary" id="save-profile">保存方案</button></div></div>
    <div id="plan-errors" class="plan-errors" role="alert" hidden></div><section id="cp-canvas-host"></section>`;
  const host = main.querySelector("#cp-canvas-host"),
    save = main.querySelector("#save-profile");
  const alert = main.querySelector("#plan-errors");
  const nameDisplay = main.querySelector("#profile-title-display");
  const nameForm = main.querySelector("#profile-name-form");
  const nameInput = nameForm.querySelector("input");
  const editName = main.querySelector("#edit-profile-name");
  const currentName = () => (nameForm.hidden ? plan.name : nameInput.value).trim();
  activeFormDirtyCheck = () => dirty || currentName() !== plan.name.trim();
  function displayName() {
    nameDisplay.querySelector("h1").textContent = plan.name || "未命名方案";
    document.title = (plan.name || title) + " · " + subjectInfo.label;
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
  displayName();
  main.querySelector("#close-profile").onclick = () => {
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
      baseNode("llm.default", "模型预设", "preferred_model_profile_id"),
    );
  const node = (id) => graph.nodes.find((n) => n.id === id);
  const edge = (source, dest, label) => graph.edges.push({ source, dest, label, when: {} });
  edge("engine", "globals", "全局设置");
  edge("globals", "llm.default", "模型预设");
  if (!agent) {
    edge("engine", "native", "原生参数");
    edge("engine", "retriever.default", "检索深度");
  } else {
    Object.assign(node("globals"), { fixed: true, stage: "基础组件" });
  }
  const specs = cat.sut_schema?.parameters || {};
  const optionPacks = cat.feature_packs || [];
  const packKeys = new Set(
    requiredPacks.map((key) => Object.keys(optionPacks.find((p) => p.id === key).patch)[0]),
  );
  const missingNative = new Set();
  if (!record && !agent)
    for (const [key, field] of Object.entries(subjectInfo.fields))
      if (field.length === 1) missingNative.add(key);
  const owner = (key) => {
    if (specs[key]?.owner && node(specs[key].owner)) return specs[key].owner;
    if (key.startsWith("globals.dedup_")) return "dedup.default";
    if (key === "globals.importance_category_prompt_enabled") return "extractor.default";
    if (key === "classifier.default.target") return "evolver.default";
    const prefix = key.split(".").slice(0, 2).join(".");
    return node(prefix) && !node(prefix).builtin ? prefix : "globals";
  };
  // The method catalog excludes model credentials and transport. Model selection uses its own persisted profile.
  if (agent) {
    const existingKeys = new Set();
    for (const n of graph.nodes) {
      n.fields = n.fields.filter((f) => specs[f.key] && !packKeys.has(f.key));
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
  }
  const names = (id) => node(id)?.label || id;
  const field = (label, control) =>
    `<label class="flow-field"><strong>${escapeHTML(label)}</strong>${control}</label>`;
  const select = (key, choices, value) =>
    `<select data-plan="${key}">${choices.map(([v, l]) => opt(v, l, value)).join("")}</select>`;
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
  function projection(res) {
    const doc = structuredClone(res.sdk_profile);
    for (const [key, spec] of Object.entries(specs)) {
      if (spec.default !== undefined && key.split(".").reduce((v, k) => v?.[k], doc) === undefined)
        setProfileField(doc, key, spec.default);
    }
    for (const [key, value] of Object.entries(effective)) setProfileField(doc, key, value);
    return doc;
  }
  function properties(id) {
    let html = "";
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
            ["off", "关闭"],
            ["on", "开启"],
          ],
          plan.daily_routine ? "on" : "off",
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
        <div>${plan.extraCutoffs.map((k) => `<button type="button" data-drop-cutoff="${k}" aria-label="移除 Top ${k}">Top ${k} ×</button>`).join("")}</div>
        <label>附加 Top K<input type="number" min="1" max="200" data-new-cutoff></label>
        <button type="button" data-add-cutoff>添加档位</button></details>`;
    }
    if (id === "engine" && agent)
      html += field(
        "接入方式",
        select(
          "access_mode",
          [
            ["sdk", "SDK 进程内"],
            ["mcp", "MCP 独立服务"],
          ],
          plan.access_mode,
        ),
      );
    if (id === "llm.default") {
      html += field(
        "模型预设",
        select("model", [["", "跟随默认预设"], ...models.profiles.map((m) => [m.id, m.name])], plan.model),
      );
      const model =
        modelsById.get(plan.model) || models.profiles.find((m) => m.is_default) || models.profiles[0];
      html +=
        '<dl class="plan-roles">' +
        [
          ["construction_llm", "写入 LLM"],
          ["qa_llm", "问答 LLM"],
          ["judge_llm", "判分 LLM"],
          ["embedding", "Embedding"],
          ["reranker", "精排"],
        ]
          .map(
            ([key, label]) => `<dt>${label}</dt><dd>${escapeHTML(model?.roles[key]?.model || "关闭")}</dd>`,
          )
          .join("") +
        '</dl><a href="#/configs?tab=models" target="_blank" rel="noopener">管理模型预设 ↗</a>';
      if (agent) html += '<p class="flow-note">评测在启动时冻结模型配置。当前使用的 evaluation_llm 适配器不支持 Agent Memory 托管模型热更新。</p>';
    }
    if (id === "native")
      for (const [key, [label, min, max]] of Object.entries(subjectInfo.fields)) {
        html += field(
          label + (min == null ? "（必选）" : ""),
          min == null
            ? select("native-" + key, yesNo, missingNative.has(key) ? "" : native[key] ? "on" : "off")
            : `<input type="number" data-plan="native-${key}" min="${min}" max="${max}" value="${escapeHTML(native[key])}">`,
        );
      }
    for (const p of optionPacks.filter((p) => agent && packOwners[p.id] === id)) {
      const required = requiredPacks.includes(p.id);
      html += field(
        p.label + (required ? "（必选）" : ""),
        select(
          "pack-" + p.id,
          required ? yesNo : yesNo.slice(1),
          required && !decided.has(p.id) ? "" : shown(p.id) ? "on" : "off",
        ),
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
    if (!currentName()) putError("name", "请填写方案名称");
    if (!(Number.isInteger(plan.cutoff) && plan.cutoff >= 1 && plan.cutoff <= 200))
      putError("retriever.default", "检索器 · 主评 Top K 必须为 1 至 200 的整数");
    if (agent)
      for (const key of requiredPacks) {
        if (!decided.has(key))
          putError(
            packOwners[key],
            names(packOwners[key]) + " · 请选择" + optionPacks.find((p) => p.id === key).label + "是否开启",
          );
      }
    if (!agent)
      for (const key of missingNative)
        putError("native", "原生参数 · 请选择" + subjectInfo.fields[key][0] + "是否开启");
  }
  function flag() {
    dirty = true;
    if (!alert.hidden) {
      requiredErrors();
      showErrors();
    }
  }
  const opts = {
    engineEditable: agent,
    configured: (key) => Object.hasOwn(canonical?.overrides || {}, key),
    visibleField: (key) => !key.startsWith("globals.evaluation_mcp_") || plan.access_mode === "mcp",
    resetField(key) {
      if (!agent) return;
      delete canonical.overrides[key];
      delete effective[key];
    },
    properties,
    summary(id) {
      if (id === "llm.default") return modelsById.get(plan.model)?.name || "跟随默认预设";
      if (id === "native") return subjectInfo.label;
    },
    onField(key, value) {
      if (!agent) return;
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
    record?.id || "plan-" + subject,
    page !== "profile-edit",
    opts,
  );
  if (!record) {
    requiredErrors();
    showErrors();
  }
  host.addEventListener("profilechange", flag);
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
    else canvas.select(id, true);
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
    save.disabled = value;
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
      const res = await api("/api/canonical-profile/resolve", candidate);
      if (gen !== generation) return;
      canonical = res.canonical;
      effective = flattenProfile(res.resolved, "", {}, specs);
      if (requiredPacks.includes(key)) decided.add(key);
      canvas.project(projection(res), canonical.engine);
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
      if (key === "access_mode") canvas.select("engine");
    } catch (error) {
      putError(packOwners[key.slice(5)] || "globals", error.message);
      showErrors();
    }
  });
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
      payload.cutoffs = [...new Set([...plan.extraCutoffs, plan.cutoff])].sort((a, b) => a - b);
      if (isEdit) payload.expected_updated = record.updated;
      if (isEdit && record.daily_routine && plan.daily_routine)
        for (const key of ["routine_config_group", "routine_target_id", "routine_order"])
          payload[key] = record[key];
      const saved = await api(
        isEdit ? "/api/system-profiles/" + encodeURIComponent(record.id) : "/api/system-profiles",
        payload,
      );
      if (gen !== generation) return;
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
      putError(match?.id || (agent ? "globals" : "native"), (match ? match.label + " · " : "") + error.message);
      showErrors();
    } finally {
      lock(false);
    }
  };
}
