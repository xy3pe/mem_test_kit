// Inspector field controls, record editing, and inspector drawer renderer for Plugin Canvas.
import { escapeHTML, opt } from "../core/format.js";

export const flowStageLabel = (stage) => ({ "写入与构建": "写入", "查询与检索": "检索" })[stage] || stage;

export function flowSwitch(attrs, checked) {
  return `<span class="memory-switch"><input type="checkbox" role="switch" ${attrs} ${checked ? "checked" : ""}><span aria-hidden="true"></span></span>`;
}

export const implLabel = (value) =>
  value === "${AML_LLM_PROVIDER:-openai}" ? "openai · 环境默认" : value;

const esc = escapeHTML;

export function renderCanvasControl(f, n, { get, extension }) {
  const managed = extension.managedField?.(f.key);
  const value = managed ? managed.value : get(f.key);
  const disabled = Boolean(managed) || (f.targets && !f.targets.includes(get(n.target || n.id + ".target")));
  if (f.type === "records") {
    const rows = f.index
      ? Object.entries(value || {}).map(([key, row]) => ({
          ...(f.scalar ? { [f.scalar]: row } : row),
          [f.index]: key,
        }))
      : value || [];
    const controls = rows
      .map((row, i) => {
        const cells = Object.entries(f.columns)
          .map(([key, [label, kind]]) => {
            const v = key.split(".").reduce((o, k) => o?.[k], row);
            const attrs = `data-column="${esc(key)}" aria-label="${esc(label)}"`;
            let widget;
            if (kind === "boolean") widget = `<input type="checkbox" ${attrs} ${v ? "checked" : ""}>`;
            else if (Array.isArray(kind)) widget = `<select ${attrs}>${kind.map((k) => opt(k, k, v)).join("")}</select>`;
            else if (kind === "decisions") {
              widget = `<select multiple ${attrs}>${["add", "update", "supersede", "noop"].map((s) => `<option ${(v || []).includes(s) ? "selected" : ""}>${s}</option>`).join("")}</select>`;
            } else {
              const numKind = ["integer", "probability", "temperature"].includes(kind);
              const rangeAttr = ["probability", "temperature"].includes(kind)
                ? `min="0" max="${kind === "temperature" ? 2 : 1}" step="0.01"`
                : "";
              widget = `<input ${attrs} type="${numKind ? "number" : "text"}" ${rangeAttr} value="${esc(kind === "strings" ? (v || []).join("，") : v ?? "")}" ${kind === "strings" ? 'placeholder="多项用逗号分隔"' : ""}>`;
            }
            return `<label>${esc(label)}${widget}</label>`;
          })
          .join("");
        return `<fieldset data-row="${i}">${cells}<button type="button" data-remove-row>删除此行</button></fieldset>`;
      })
      .join("");
    return `<div class="flow-records" data-records="${esc(f.key)}"><strong>${esc(f.label)}</strong>${controls}<button type="button" data-add-row>添加一行</button></div>`;
  }
  const attrs = `data-field="${esc(f.key)}" aria-label="${esc(f.label)}" ${disabled ? "disabled" : ""}`;
  let input;
  if (f.type === "boolean") {
    input = flowSwitch(attrs, value);
  } else if (f.choices) {
    const choices = Object.entries(f.choices);
    input =
      managed || choices.length === 1
        ? `<input readonly ${attrs} value="${esc(value)}">`
        : `<select ${attrs}>${choices.map(([v, name]) => opt(v, implLabel(name), value)).join("")}</select>`;
  } else {
    const numeric = ["integer", "number"].includes(f.type);
    const numAttrs = numeric
      ? `step="${f.type === "integer" ? 1 : "any"}" ${f.min != null ? 'min="' + f.min + '"' : ""} ${f.max != null ? 'max="' + f.max + '"' : ""}`
      : "";
    input = `<input ${attrs} type="${numeric ? "number" : "text"}" ${numAttrs} value="${esc(value ?? (f.type === "nullable_integer" ? "null" : ""))}" autocomplete="off">`;
  }
  const hint = managed?.help || (disabled ? "适用于 " + f.targets.join(" / ") : f.help);
  return `<label class="flow-field ${f.type === "boolean" ? "toggle" : ""}" title="${esc(hint)}"><strong>${esc(f.label)}</strong>${input}<small>${esc(hint)}</small></label>`;
}

export function renderCanvasInspector(ctx) {
  const {
    panel, inspector, selected, nodes, engines, engine, assembly, builtins,
    readonly, planCanvas, extension, codeName, active, requiredUnit, get, buttons,
  } = ctx;
  inspector.hidden = !selected;
  panel.classList.toggle("with-inspector", Boolean(selected));
  const actions = panel.querySelector(".flow-selection-actions");
  actions.replaceChildren();
  if (!selected) {
    inspector.replaceChildren();
    return;
  }
  const n = nodes.get(selected);
  const target = n.target ? get(n.target) : get(n.id + ".target");
  const applicable = (f) =>
    extension.inContext?.(f.key) !== false &&
    (!f.targets || f.targets.includes(target)) &&
    (!planCanvas || ((!n.target || f.key !== n.target) && (!n.gate || f.key !== n.gate)));
  const groups = new Map();
  for (const f of n.fields) {
    if (extension.visibleField?.(f.key) === false) continue;
    if (!applicable(f)) continue;
    if (!groups.has(f.section)) groups.set(f.section, []);
    groups.get(f.section).push(f);
  }
  const order = ["插件实现", "接入主流程", "实例参数", "检索参数", "时序检索", "流程设置", "共享默认值", "依赖实例"];
  let sections = order
    .filter((s) => groups.has(s))
    .map(
      (s, i) =>
        `<details ${i < 2 || s === "实例参数" ? "open" : ""}><summary>${esc(s)}</summary>${groups
          .get(s)
          .map((f) => renderCanvasControl(f, n, { get, extension }))
          .join("")}</details>`,
    )
    .join("");
  if (!planCanvas && n.id === "engine" && extension.engineEditable !== false) {
    sections =
      `<label class="flow-field"><strong>记忆引擎</strong><select data-engine aria-label="记忆引擎">${Object.entries(engines)
        .map(([k, v]) => opt(k, v.label, engine))
        .join("")}</select><small>${esc(engines[engine].description)}</small></label>` + sections;
  }
  sections = (extension.properties?.(n.id, applicable) || "") + sections;
  const orphan = assembly.orphans.includes(n.id);
  const links = (planCanvas ? [] : assembly.links)
    .filter((e) => e.source === n.id || e.dest === n.id)
    .sort((a, b) => Number(a.source === n.id) - Number(b.source === n.id));
  const relations = links
    .map((e) => {
      const outgoing = e.source === n.id;
      const other = nodes.get(outgoing ? e.dest : e.source);
      const hidden = other.builtin && !builtins ? " <small>内置 · 点击显示</small>" : "";
      return `<button type="button" data-related="${esc(other.id)}" title="${esc(e.label)}"><span class="flow-swatch ${outgoing ? "outgoing" : "incoming"}">${outgoing ? "依赖项" : "调用方"}</span>${esc(other.label)}${hidden}</button>`;
    })
    .join("");
  let placement = "";
  if (!readonly && orphan) placement = buttons("dismiss", "移除此游离单元");
  else if (
    !readonly &&
    !n.feature &&
    assembly.visible.has(n.id) &&
    (n.target || n.gate || n.advanced || requiredUnit(n)) &&
    active(n)
  ) {
    placement = buttons("remove", "从主流程移除");
  }
  if (!readonly && requiredUnit(n) && n.gate) placement += buttons("disable", "关闭功能");
  if (planCanvas && !readonly && n.target && extension.configured?.(n.target)) {
    placement += `<button type="button" data-inherit="${esc(n.target)}">恢复默认实现</button>`;
  }
  if (planCanvas && placement) actions.innerHTML = `<strong>${esc(n.label)}</strong>${placement}`;
  const source = extension.assemblySource?.(n.id);
  inspector.innerHTML = `<header><div><small>${esc(n.feature ? "特色功能" : flowStageLabel(n.stage))}${source ? " · " + esc(source) : ""}</small><h3>${esc(n.label)}</h3><code>${esc(codeName(n))}</code>${planCanvas && target ? ` · <span class="flow-implementation">${esc(implLabel(target))}</span>` : ""}</div>${buttons("close", "×", "关闭节点配置")}</header>
    <div class="flow-properties">${n.detail ? `<p>${esc(n.detail)}</p>` : ""}${n.builtin ? "<p>此依赖由 SDK 或评测装配提供。</p>" : ""}${relations ? `<details class="flow-relations" open><summary>直接关联 · ${links.length}</summary>${relations}</details>` : ""}${sections || (planCanvas && !n.detail ? "<p>此单元没有独立配置项。</p>" : "")}${planCanvas ? "" : placement}</div>`;
  if (readonly) {
    for (const ctrl of inspector.querySelectorAll("input, select, textarea, [data-add-row], [data-remove-row]")) {
      ctrl.disabled = true;
    }
  }
}

export function editCanvasRecord(input, { fields, get, set, extension, changed, inspect, feedback }) {
  const root = input.closest("[data-records]");
  const f = fields.get(root.dataset.records);
  const data = structuredClone(get(f.key) || f.default);
  const index = Number(input.closest("[data-row]")?.dataset.row);
  const id = f.index ? Object.keys(data)[index] : index;
  if (input.hasAttribute("data-add-row")) {
    if (f.index) {
      const choices = f.columns[f.index][1];
      let key;
      if (Array.isArray(choices)) {
        key = choices.find((choice) => !Object.hasOwn(data, choice));
        if (!key) {
          feedback("所有选项均已添加");
          return;
        }
      } else {
        let seq = 1;
        while (Object.hasOwn(data, "item_" + seq)) seq++;
        key = "item_" + seq;
      }
      data[key] = f.scalar ? (f.columns[f.scalar][1] === "decisions" ? ["add"] : "0.5") : {};
    } else {
      data.push({});
    }
  } else if (input.hasAttribute("data-remove-row")) {
    if (f.index) delete data[id];
    else data.splice(index, 1);
  } else {
    const key = input.dataset.column;
    const kind = f.columns[key][1];
    const v =
      kind === "boolean"
        ? input.checked
        : ["integer", "temperature"].includes(kind)
          ? input.valueAsNumber
          : kind === "decisions"
            ? Array.from(input.selectedOptions, (o) => o.value)
            : kind === "strings"
              ? input.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
              : input.value;
    if (key === f.index) {
      if (id === v) return;
      if (!/^[\p{L}\w.-]{1,100}$/u.test(v) || ["__proto__", "prototype", "constructor"].includes(v) || Object.hasOwn(data, v)) {
        input.value = id;
        feedback("名称无效或已被使用");
        return;
      }
      data[v] = data[id];
      delete data[id];
    } else if (f.scalar === key) {
      data[id] = v;
    } else {
      const path = key.split(".");
      const last = path.pop();
      const target = path.reduce((o, k) => (o[k] ??= {}), data[id]);
      if (input.value === "" && (input.type === "number" || f.key === "engine.default.params.mode_evolvers")) {
        delete target[last];
      } else {
        target[last] = v;
      }
    }
  }
  set(f.key, data);
  if (input.hasAttribute("data-remove-row") && Object.keys(data).length === 0) {
    extension.resetField?.(f.key);
  }
  changed();
  if (!input.dataset.column || input.dataset.column === f.index) inspect();
}
