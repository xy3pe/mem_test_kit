"use strict";

function mountMemoryEditor(panel, settings, cfg) {
  const fields = new Map();
  const branches = [];
  let explicitOverrides = cfg.overrides;

  function renderField(spec, gate = false) {
    const { key, type, label, help, choices } = spec;
    fields.set(key, spec);
    const value = key.includes(".")
      ? (cfg.overrides[key] ?? spec.default)
      : cfg[key];
    const descId = panel.id + "-help-" + fields.size;
    const attr = `id="${descId}-input" data-memory-key="${escapeHTML(key)}" aria-label="${escapeHTML(label)}" aria-describedby="${descId}"`;
    const helpText = `<small id="${descId}">${escapeHTML(help)}</small>`;
    if (type === "boolean") {
      const toggle = `<label class="memory-switch"><input type="checkbox" role="switch" ${attr} ${value ? "checked" : ""}><span aria-hidden="true"></span></label>`;
      return gate
        ? toggle + helpText
        : `<div class="map-field"><strong>${escapeHTML(label)}</strong>${toggle}${helpText}</div>`;
    }
    const input = choices
      ? `<select ${attr}>${Object.entries(choices)
          .map(([v, text]) => opt(v, text, value))
          .join("")}</select>`
      : ["text", "temperature", "nullable_integer"].includes(type)
        ? `<input ${attr} type="text" value="${escapeHTML(value ?? "null")}" autocomplete="off">`
        : `<input ${attr} type="number" min="${spec.min}" max="${spec.max}" step="${type === "integer" ? "1" : "any"}" value="${escapeHTML(value)}" placeholder="${spec.default}">`;
    return `<div class="map-field map-value" title="${escapeHTML(help)}"><label class="field-label" for="${descId}-input">${escapeHTML(label)}</label>${input}${helpText}</div>`;
  }

  function disclosure(label, id, open) {
    return `<button type="button" class="map-disclosure" aria-controls="${id}" aria-expanded="${open}">${escapeHTML(label)}<i aria-hidden="true"></i></button>`;
  }

  function dailyScope(key) {
    if (key === "classifier" || key.endsWith(".target")) return "流程插件";
    if (key.startsWith("globals.")) return "全局配置";
    if (!key.includes(".")) return "评测与请求参数";
    const owners = {retriever: "检索器", extractor: "抽取器", evolver: "演进器", query_parser: "查询解析器",
      recaller: "召回器", fuser: "融合器", secondary_scorer: "次级排序器"};
    return "插件参数 · " + (owners[key.split(".")[0]] || key.split(".")[0]);
  }

  function renderBranch(node, depth, open) {
    const index = branches.push(node) - 1;
    const id = panel.id + "-children-" + index;
    const expandable = node.fields.length || node.children.length;
    const title = expandable
      ? disclosure(node.title, id, open)
      : `<strong>${escapeHTML(node.title)}</strong>`;
    const gate = node.gate ? renderField(node.gate, true) : "";
    const scopes = new Map();
    for (const spec of node.fields) {
      const scope = dailyScope(spec.key);
      if (!scopes.has(scope)) scopes.set(scope, []);
      scopes.get(scope).push(spec);
    }
    const leaves = [...scopes].map(([scope, specs]) =>
      `<li class="map-item"><div class="map-fields"><div class="map-group-heading">${escapeHTML(scope)}</div>${specs.map((spec) => renderField(spec)).join("")}</div></li>`
    ).join("");
    const children = node.children
      .map((child, i) => renderBranch(child, depth + 1, depth === 0 && i === 0))
      .join("");
    return `<li class="map-item ${depth === 0 ? "map-domain" : ""}" data-branch="${index}">
      <div class="map-node ${gate ? "map-gate" : ""}">${gate ? `<small class="node-scope">${escapeHTML(dailyScope(node.gate.key))}</small>` : ""}${title}${gate}<span class="map-condition"></span></div>
      ${expandable ? `<ul class="map-group" id="${id}" ${open ? "" : "hidden"}>${leaves}${children}</ul>` : ""}
    </li>`;
  }

  const tree = settings.memory_tree
    .map((node, i) => renderBranch(node, 0, i === 0))
    .join("");
  const engines = Object.entries(settings.memory_engines)
    .map(
      ([id, spec]) =>
        `<label class="engine-choice"><input type="radio" name="engine" required value="${escapeHTML(id)}"${id === cfg.engine ? " checked" : ""}><span>${escapeHTML(spec.label)}</span></label>`,
    )
    .join("");
  panel.innerHTML = `<div class="rowhead"><div class="map-title"><h2>Agent Memory 配置</h2><span>${Object.keys(settings.memory_engines).length} 种引擎 · ${fields.size} 项对话参数</span></div><button type="button" class="tree-expand">全部展开</button></div>
    <div class="map-viewport" tabindex="0" role="region" aria-label="Agent Memory 配置思维导图">
      <div class="map-canvas"><div class="map-item map-root">
        <div class="map-node engine-root">
          ${disclosure("记忆引擎", panel.id + "-domains", true)}
          <div class="engine-options" role="radiogroup" aria-label="记忆引擎">${engines}</div>
          <p class="engine-help" aria-live="polite"></p>
        </div>
        <ul class="map-group" id="${panel.id}-domains">${tree}</ul>
      </div></div>
    </div>
    <details class="feature-notes"><summary>其他记忆特性与接入条件</summary><dl>${settings.memory_features.map(([title, description]) => `<div><dt>${escapeHTML(title)}</dt><dd>${escapeHTML(description)}</dd></div>`).join("")}</dl></details>`;

  const inputs = new Map(
    Array.from(panel.querySelectorAll("[data-memory-key]"), (el) => [
      el.dataset.memoryKey,
      el,
    ]),
  );
  const containers = Array.from(panel.querySelectorAll("[data-branch]"));
  const expand = panel.querySelector(".tree-expand");
  const engineOptions = panel.querySelector(".engine-options");
  const engineHelp = panel.querySelector(".engine-help");
  engineHelp.textContent = settings.memory_engines[cfg.engine].description;
  engineOptions.onchange = (event) => {
    engineHelp.textContent =
      settings.memory_engines[event.target.value].description;
  };
  const toggles = Array.from(panel.querySelectorAll(".map-disclosure"));
  function read(key) {
    const el = inputs.get(key),
      spec = fields.get(key);
    if (spec.type === "boolean") return el.checked;
    if (spec.type === "enum" || spec.type === "text") return el.value;
    if (spec.type === "temperature" || spec.type === "nullable_integer") {
      const raw = el.value.trim();
      if (spec.type === "nullable_integer" && (raw === "null" || !raw)) return null;
      return raw && Number.isFinite(Number(raw)) ? Number(raw) : raw;
    }
    return el.value === "" ? spec.default : el.valueAsNumber;
  }
  function refresh() {
    for (const container of containers) {
      const node = branches[Number(container.dataset.branch)];
      const parent = container.parentElement.closest("[data-branch]");
      let reason = parent?.dataset.blocked || "";
      if (!reason && node.when) {
        const [key, allowed] = node.when;
        if (!allowed.includes(read(key)))
          reason =
            "适用于 " +
            allowed.map((v) => fields.get(key).choices[v]).join(" / ");
      }
      if (node.gate) inputs.get(node.gate.key).disabled = Boolean(reason);
      container.querySelector(
        ":scope > .map-node > .map-condition",
      ).textContent = reason;
      container.classList.toggle("inactive", Boolean(reason));
      const blocked =
        reason ||
        (node.gate && !read(node.gate.key) ? "需开启" + node.gate.label : "");
      container.dataset.blocked = blocked;
      for (const spec of node.fields)
        inputs.get(spec.key).disabled = Boolean(blocked);
    }
  }

  function setOpen(button, open) {
    button.setAttribute("aria-expanded", String(open));
    panel.querySelector("#" + button.getAttribute("aria-controls")).hidden =
      !open;
  }
  function updateExpand() {
    expand.textContent = toggles.every(
      (btn) => btn.getAttribute("aria-expanded") === "true",
    )
      ? "全部收起"
      : "全部展开";
  }
  function reveal(el) {
    for (
      let group = el?.closest(".map-group");
      group;
      group = group.parentElement.closest(".map-group")
    ) {
      const button = group.parentElement.querySelector(
        ":scope > .map-node > .map-disclosure",
      );
      setOpen(button, true);
    }
    updateExpand();
  }
  for (const button of toggles) {
    button.onclick = () => {
      setOpen(button, button.getAttribute("aria-expanded") !== "true");
      updateExpand();
    };
  }
  expand.onclick = () => {
    const open = toggles.some(
      (btn) => btn.getAttribute("aria-expanded") !== "true",
    );
    toggles.forEach((btn) => setOpen(btn, open));
    updateExpand();
  };
  panel.addEventListener("change", refresh);
  panel.addEventListener("invalid", (ev) => reveal(ev.target), true);
  refresh();
  return {
    fields,
    collect() {
      const config = {
        engine: engineOptions.querySelector(":checked").value,
        overrides: Object.create(null),
      };
      for (const [key, spec] of fields) {
        const value = read(key);
        if (inputs.get(key).validity.badInput) throw Error(spec.label + " 需要有效数值");
        if (!key.includes(".")) config[key] = value;
        else if (value !== spec.default || explicitOverrides[key] === value)
          config.overrides[key] = value;
      }
      return config;
    },
    apply(config) {
      explicitOverrides = config.overrides;
      engineOptions.querySelectorAll("input").forEach((el) => {
        el.checked = el.value === config.engine;
      });
      engineHelp.textContent = settings.memory_engines[config.engine].description;
      for (const [key, spec] of fields) {
        const value = key.includes(".") ? (config.overrides[key] ?? spec.default) : config[key];
        const el = inputs.get(key);
        if (spec.type === "boolean") el.checked = value;
        else el.value = value ?? "null";
      }
      refresh();
    },
  };
}

function mountMemoryConfig(form, settings, cfg) {
  const tree = mountMemoryEditor(form.querySelector("#memory-editor"), settings, cfg);
  const kv = form.querySelector("#kv");
  const text = form.querySelector("#memory-text");
  const status = form.querySelector("#memory-text-status");
  const pendingMessage = "纯文本配置尚未应用，请先点击“文本转图形”。";
  const parameters = new Map([...tree.fields].filter(([key]) => key.includes(".")));
  form.querySelector("#known-parameters").innerHTML = [...parameters.values()]
    .map((spec) => opt(spec.key, spec.label, "")).join("");

  let lastText;
  function feedback(message, error = false) {
    status.textContent = message;
    status.classList.toggle("formerror", error);
    text.setAttribute("aria-invalid", String(error && text.value !== lastText));
  }
  function graphChanged() {
    feedback(text.value === lastText ? "图形配置已修改，可重新生成文本。" : "文本和图形均已修改，请选择转换方向。");
  }
  function addRow(key = "", value = "") {
    const row = document.createElement("div");
    row.className = "kv";
    row.innerHTML = '<input aria-label="参数键" list="known-parameters" required placeholder="输入或选择参数路径"><input aria-label="参数值" type="text" required placeholder="数值、布尔或枚举"><button type="button">移除</button>';
    const [name, input] = row.querySelectorAll("input");
    name.value = key;
    input.value = key ? JSON.stringify(value) : "";
    row.querySelector("button").onclick = () => {
      row.remove();
      graphChanged();
      form.dispatchEvent(new Event("input", { bubbles: true }));
    };
    kv.append(row);
    return name;
  }
  function showCustom(overrides) {
    kv.replaceChildren();
    for (const [key, value] of Object.entries(overrides)) {
      if (!parameters.has(key)) addRow(key, value);
    }
  }
  function collect() {
    const config = tree.collect();
    for (const row of kv.children) {
      const [name, input] = row.querySelectorAll("input");
      const key = name.value.trim(), raw = input.value.trim();
      if (!key || !raw) throw Error("请补全自定义参数的键和值。");
      if (Object.hasOwn(config.overrides, key)) throw Error("参数重复：" + key);
      try {
        config.overrides[key] = JSON.parse(raw);
      } catch {
        config.overrides[key] = raw;
      }
    }
    return config;
  }
  function writeText(config) {
    const { engine, overrides } = config;
    const controls = Object.fromEntries([...tree.fields.keys()]
      .filter((key) => !parameters.has(key)).map((key) => [key, config[key]]));
    const defaults = Object.fromEntries([...parameters]
      .filter(([key]) => !Object.hasOwn(overrides, key))
      .map(([key, spec]) => [key, spec.default]));
    lastText = JSON.stringify({ engine, ...controls, overrides, defaults }, null, 2);
    text.value = lastText;
    const formError = form.querySelector("[role=alert]");
    if (formError.textContent === pendingMessage) formError.textContent = "";
  }
  function parseText() {
    let doc;
    try {
      doc = JSON.parse(text.value);
    } catch (err) {
      throw Error("JSON 格式错误：" + err.message);
    }
    const isObject = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
    if (!isObject(doc) || !isObject(doc.overrides))
      throw Error("配置和 overrides 均须为 JSON 对象。");
    const { defaults = {}, ...config } = doc;
    if (!isObject(defaults)) throw Error("defaults 须为 JSON 对象。");
    for (const key of Object.keys(config)) {
      if (key !== "engine" && key !== "overrides" && !(tree.fields.has(key) && !parameters.has(key)))
        throw Error("未知的 Agent Memory 配置字段：" + key);
    }
    for (const [key, value] of Object.entries(defaults)) {
      const spec = parameters.get(key);
      if (!spec) throw Error("未知的默认参数：" + key);
      if (value === spec.default) continue;
      if (Object.hasOwn(config.overrides, key)) throw Error("参数重复：" + key);
      config.overrides[key] = value;
    }
    return config;
  }

  showCustom(cfg.overrides);
  writeText(collect());
  form.querySelector("#add-kv").onclick = () => {
    addRow().focus();
    graphChanged();
    form.dispatchEvent(new Event("input", { bubbles: true }));
  };
  form.addEventListener("input", (event) => {
    if (event.target === text) {
      feedback(text.value === lastText ? "" : "文本已修改，点击“文本转图形”应用。");
    } else if (event.target.closest("#memory-editor, #kv")) graphChanged();
  });
  for (const button of form.querySelectorAll("[data-memory-action]")) {
    button.onclick = async () => {
      const apply = button.dataset.memoryAction === "apply";
      form.inert = true;
      try {
        const config = await api("/api/memory-config/validate", apply ? parseText() : collect());
        if (apply) {
          tree.apply(config);
          showCustom(config.overrides);
        }
        writeText(config);
        feedback(apply ? "文本已应用到图形配置。" : "已从图形配置生成文本。");
      } catch (err) {
        feedback(err.message, true);
      } finally {
        form.inert = false;
        if (form.isConnected) button.focus({ preventScroll: true });
      }
    };
  }
  return () => {
    if (text.value !== lastText) {
      text.closest("details")?.setAttribute("open", "");
      feedback(pendingMessage);
      text.focus();
      throw Error(pendingMessage);
    }
    return collect();
  };
}

function mountMemoryModes(form, settings, cfg, sdkYaml, sourceId, copy, forceMode = null) {
  const access = form.querySelector("#memory-access");
  access.value = cfg.access_mode || "sdk";
  const showAccess = () => {
    form.querySelector("#memory-access-path").textContent = access.value === "mcp"
      ? "评测客户端 → MCP（Streamable HTTP）→ 独立 Agent Memory 服务 → 下方插件流程"
      : "评测进程 → Agent Memory SDK → 下方插件流程";
  };
  access.onchange = showAccess;
  showAccess();
  const daily = mountMemoryConfig(form, settings, cfg);
  const mode = form.querySelector("#memory-mode");
  const dailyFields = form.querySelector("#daily-fields");
  const sdkFields = form.querySelector("#sdk-fields");
  const catalog = settings.sdk_profile;
  const box = form.querySelector("#sdk-text");
  const status = form.querySelector("#sdk-status");
  let lastText, canvas;
  function showText(value) {
    box.value = lastText = value;
    box.removeAttribute("aria-invalid");
  }
  function render() {
    const sdk = mode.value === "sdk";
    dailyFields.disabled = dailyFields.hidden = sdk;
    sdkFields.disabled = sdkFields.hidden = !sdk;
    if (!sdk || canvas) return;
    canvas = mountPluginCanvas(form.querySelector("#sdk-editor"), catalog, settings.memory_engines,
      cfg.sdk_profile || catalog.example, cfg.engine, sourceId, copy);
    const accessPanel = access.closest("section");
    accessPanel.className = "flow-access";
    form.querySelector(".flow-top").after(accessPanel);
    showText(cfg.sdk_profile ? sdkYaml : catalog.yaml);
  }
  const requested = new URLSearchParams(location.hash.split("?")[1]).get("profile");
  mode.value = forceMode || (sourceId ? (cfg.sdk_profile ? "sdk" : "daily") : (requested === "sdk" ? "sdk" : "daily"));
  mode.onchange = render;
  render();
  box.oninput = () => {
    status.textContent = box.value === lastText ? "" : "YAML 已修改，点击“YAML 转画布”应用。";
    box.removeAttribute("aria-invalid");
  };
  form.querySelector("#sdk-editor").addEventListener("profilechange", () => {
    status.textContent = "画布配置已修改，可重新生成 YAML。";
  });
  async function convert(apply) {
    form.inert = true;
    try {
      const input = apply ? {yaml: box.value} : {profile: canvas.collect().profile};
      const result = await api("/api/memory-profile/convert", input);
      if (apply) canvas.apply(result.profile);
      showText(result.yaml);
      status.textContent = apply ? "YAML 已应用到流程画布。" : "已从流程画布生成 YAML。";
    } catch (err) {
      status.textContent = err.message;
      if (apply) box.setAttribute("aria-invalid", "true");
    } finally {
      form.inert = false;
    }
  }
  form.querySelector("#sdk-export").onclick = () => convert(false);
  form.querySelector("#sdk-apply").onclick = () => convert(true);
  const collect = () => {
    if (mode.value !== "sdk") return {...daily(), access_mode: "sdk", sdk_profile: null};
    if (box.value !== lastText) {
      box.closest("details")?.setAttribute("open", "");
      box.focus();
      throw Error("请先将修改后的 YAML 应用到流程画布。");
    }
    const {engine, profile} = canvas.collect();
    return {sdk_profile: profile, access_mode: access.value, engine, overrides: {}, cutoff: Number(form.elements["sdk-cutoff"].value),
      infer: profile.globals.schema_enabled || cfg.infer, rewrite: profile.query_parser.default.params.rewrite_enabled};
  };
  collect.saveView = (id) => canvas?.saveView(id);
  return collect;
}
