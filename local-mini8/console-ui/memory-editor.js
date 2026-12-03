"use strict";

function mountMemoryEditor(panel, settings, cfg) {
  const fields = new Map();
  const branches = [];

  function renderField(spec, gate = false) {
    const { key, type, label, help, choices } = spec;
    fields.set(key, spec);
    const value = key.includes(".")
      ? (cfg.overrides[key] ?? spec.default)
      : cfg[key];
    const descId = "memory-help-" + fields.size;
    const attr = `data-memory-key="${escapeHTML(key)}" aria-label="${escapeHTML(label)}" aria-describedby="${descId}"`;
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
      : `<input ${attr} type="number" min="${spec.min}" max="${spec.max}" step="${type === "integer" ? "1" : "any"}" value="${escapeHTML(value)}" placeholder="${spec.default}">`;
    return `<label class="map-field map-value" title="${escapeHTML(help)}"><strong>${escapeHTML(label)}</strong>${input}${helpText}</label>`;
  }

  function disclosure(label, id, open) {
    return `<button type="button" class="map-disclosure" aria-controls="${id}" aria-expanded="${open}">${escapeHTML(label)}<i aria-hidden="true"></i></button>`;
  }

  function renderBranch(node, depth, open) {
    const index = branches.push(node) - 1;
    const id = "memory-children-" + index;
    const expandable = node.fields.length || node.children.length;
    const title = expandable
      ? disclosure(node.title, id, open)
      : `<strong>${escapeHTML(node.title)}</strong>`;
    const gate = node.gate ? renderField(node.gate, true) : "";
    const leaves = node.fields.length
      ? `<li class="map-item"><div class="map-fields">${node.fields.map((spec) => renderField(spec)).join("")}</div></li>`
      : "";
    const children = node.children
      .map((child, i) => renderBranch(child, depth + 1, depth === 0 && i === 0))
      .join("");
    return `<li class="map-item ${depth === 0 ? "map-domain" : ""}" data-branch="${index}">
      <div class="map-node ${gate ? "map-gate" : ""}">${title}${gate}<span class="map-condition"></span></div>
      ${expandable ? `<ul class="map-group" id="${id}" ${open ? "" : "hidden"}>${leaves}${children}</ul>` : ""}
    </li>`;
  }

  const tree = settings.memory_tree
    .map((node) => renderBranch(node, 0, true))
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
          ${disclosure("记忆引擎", "memory-domains", true)}
          <div class="engine-options" role="radiogroup" aria-label="记忆引擎">${engines}</div>
          <p class="engine-help" aria-live="polite"></p>
        </div>
        <ul class="map-group" id="memory-domains">${tree}</ul>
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
    if (spec.type === "enum") return el.value;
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
            "适用于" +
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
    document.getElementById(button.getAttribute("aria-controls")).hidden =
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
    collect(config) {
      for (const [key, spec] of fields) {
        const value = read(key);
        if (!key.includes(".")) config[key] = value;
        else if (value !== spec.default || cfg.overrides[key] === value)
          config.overrides[key] = value;
      }
    },
  };
}
