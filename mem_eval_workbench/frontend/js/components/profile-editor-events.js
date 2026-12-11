// Event handlers, live resolution, pack toggling, and save workflow for SystemProfile editor.
import { api } from "../core/api.js";
import { notify } from "../core/dom.js";
import { state, triggerRoute } from "../core/state.js";
import { nativeCanvasGraph } from "./native-canvas.js";
import { flattenProfile, requiredPacks } from "./profile-editor-forms.js";

export function bindProfileEditorRuntime(ctx) {
  const {
    host, save, alertEl, nameForm, editName, canvas, graph, built,
    agent, isEdit, subject, record, plan, native, missingNative, decided,
    errors, invalidNative, nativeFields, specs, optionPacks, nativeOnly, sdkAssembly,
    node, owner, storageTarget, mcpField, initial, current, currentName,
    getState, setState, indexNativeFields, discardFields, projection,
    putError, requiredErrors, showErrors, flag, locate,
  } = ctx;

  function lock(value) {
    setState({ busy: value });
    host.inert = value;
    nameForm.inert = value;
    editName.disabled = value;
    save.disabled = value || canvas.hasMissing();
  }

  async function resolveCanvas(candidate) {
    const s = getState();
    const [res, text] = await Promise.all([
      api("/api/canonical-profile/resolve", candidate),
      api("/api/system-profiles/text", {
        profile: { subject_id: subject, method: candidate, native_config: s.nativeDoc, source_method: s.sourceMethod },
      }),
    ]);
    if (!current()) return;
    const nextCanonical = res.canonical;
    const nextEffective = flattenProfile(res.resolved, "", {}, specs);
    const nextNativeDoc = text.profile.native_config;
    const nextSourceMethod = structuredClone(nextCanonical);
    const nextNativeGraph = nativeCanvasGraph(nextNativeDoc, {}, sdkAssembly);
    setState({
      canonical: nextCanonical,
      effective: nextEffective,
      nativeDoc: nextNativeDoc,
      sourceMethod: nextSourceMethod,
      nativeGraph: nextNativeGraph,
    });
    const declared = new Set(nextNativeGraph.nodes.map((n) => n.id));
    const removed = [...nativeOnly].filter((id) => !declared.has(id) && !node(id)?.sdkUnit);
    for (const id of removed) nativeOnly.delete(id);
    graph.nodes = graph.nodes.filter((n) => !removed.includes(n.id));
    const added = nextNativeGraph.nodes.filter((n) => !node(n.id));
    for (const n of added) nativeOnly.add(n.id);
    graph.nodes.push(...added);
    built.assembleEdges(nextNativeDoc, nextNativeGraph);
    indexNativeFields(nextNativeGraph);
    canvas.updateNativeUnits(added, removed);
    canvas.project(projection(res), nextCanonical.engine);
    return res;
  }

  async function changeCompiledFields(changes) {
    const candidate = structuredClone(getState().canonical);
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
      if (!(await resolveCanvas(candidate))) return;
      for (const [path, id] of invalidNative) {
        if (!nativeFields.get(id)?.some((f) => f.parts.join(".") === path)) invalidNative.delete(path);
      }
      flag();
    } catch (error) {
      if (current()) {
        canvas.project(projection(initial), candidate.engine);
        putError(owner(changes.keys().next().value), error.message);
        showErrors();
      }
    } finally {
      lock(false);
    }
  }

  async function applyChoice(key, value) {
    const candidate = structuredClone(getState().canonical);
    candidate.engine = canvas.currentEngine();
    const pack = optionPacks.find((p) => p.id === key);
    const nextPacks = new Set(candidate.feature_packs);
    const remove = (id) => {
      nextPacks.delete(id);
      for (const path of Object.keys(optionPacks.find((p) => p.id === id).patch)) delete candidate.overrides[path];
    };
    remove(key);
    if (value === "on") {
      for (const c of pack.conflicts) if (nextPacks.has(c)) remove(c);
      for (const pre of pack.requires) { remove(pre); nextPacks.add(pre); }
      nextPacks.add(key);
    } else {
      for (const p of optionPacks) if (p.requires.includes(key) && nextPacks.has(p.id)) remove(p.id);
    }
    candidate.feature_packs = [...nextPacks];
    lock(true);
    try {
      if (!(await resolveCanvas(candidate))) return;
      if (requiredPacks.includes(key)) decided.add(key);
      if (value === "on") canvas.select("pack:" + key, true);
      flag();
    } finally {
      lock(false);
    }
  }

  function draft() {
    const s = getState();
    const collected = canvas.collect();
    const payload = {
      name: currentName(),
      description: plan.description,
      subject_id: subject,
      cutoff: plan.cutoff,
      daily_routine: plan.daily_routine,
      preferred_model_profile_id: plan.model,
      method: agent ? { ...s.canonical, engine: collected.engine, access_mode: plan.access_mode } : { system_params: native },
      cutoffs: [...new Set([...plan.extraCutoffs, plan.cutoff])].sort((a, b) => a - b),
    };
    if (agent && s.nativeDoc) {
      const invalid = host.querySelector("[data-native-index]:invalid");
      if (invalid) throw Error(invalid.validationMessage);
      payload.native_config = s.nativeDoc;
      payload.source_method = s.sourceMethod;
    }
    return payload;
  }

  host.addEventListener("profilechange", flag);
  host.addEventListener("change", ({ target }) => {
    const key = target.hasAttribute("data-native-index")
      ? nativeFields.get(target.dataset.nativeNode)?.[Number(target.dataset.nativeIndex)]?.parts.join(".")
      : target.dataset.field;
    if (graph.edges.some((e) => e.reference === key) || target.hasAttribute("data-native-index")) canvas.refreshEdges();
  });
  host.addEventListener("input", ({ target }) => {
    if (!target.hasAttribute("data-native-index")) return;
    const f = nativeFields.get(target.dataset.nativeNode)[Number(target.dataset.nativeIndex)];
    let value = target.value;
    try {
      if (typeof f.value === "boolean") value = target.checked;
      else if (typeof f.value === "number") { value = target.valueAsNumber; if (!Number.isFinite(value)) throw Error("请输入有效数值"); }
      else if (Array.isArray(f.value) || f.value === null) value = JSON.parse(value);
      f.parts.slice(0, -1).reduce((v, k) => v[k], getState().nativeDoc)[f.parts.at(-1)] = f.value = value;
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
    if (key && !getState().busy) {
      if (storageTarget(key)) { await changeCompiledFields(new Map([[key, null]])); return; }
      const next = structuredClone(getState().canonical);
      delete next.overrides[key];
      lock(true);
      try {
        const result = await api("/api/canonical-profile/resolve", next);
        const eff = flattenProfile(result.resolved, "", {}, specs);
        setState({ canonical: result.canonical, effective: eff });
        const comp = key.endsWith(".target") && node(key.slice(0, -".target".length));
        if (comp) discardFields(comp.fields.filter((f) => f.targets && !f.targets.includes(eff[key] ?? key.split(".").reduce((v, k) => v?.[k], result.sdk_profile))));
        canvas.project(projection(result));
        flag();
      } catch (error) { putError(owner(key), error.message); showErrors(); }
      finally { lock(false); }
      return;
    }
    const add = event.target.closest("[data-add-cutoff]");
    const remove = event.target.closest("[data-drop-cutoff]");
    if (!add && !remove) return;
    const input = host.querySelector("[data-new-cutoff]");
    if (add) {
      const k = input.valueAsNumber;
      if (!Number.isInteger(k) || k < 1 || k > 200) { input.setCustomValidity("请输入 1 至 200 的整数"); input.reportValidity(); input.oninput = () => input.setCustomValidity(""); return; }
      if (k === plan.cutoff || plan.extraCutoffs.includes(k)) { input.setCustomValidity("此 Top K 已在评测档位中"); input.reportValidity(); input.oninput = () => input.setCustomValidity(""); return; }
      plan.extraCutoffs.push(k); plan.extraCutoffs.sort((a, b) => a - b);
    } else plan.extraCutoffs = plan.extraCutoffs.filter((k) => k !== Number(remove.dataset.dropCutoff));
    flag(); canvas.select("retriever.default"); host.querySelector(".plan-cutoffs").open = true;
  });
  alertEl.onclick = (e) => { const b = e.target.closest("[data-locate]"); if (b) locate(b.dataset.locate); };
  host.addEventListener("input", (event) => {
    const el = event.target; const key = el.dataset.plan;
    if (!key || el.tagName !== "INPUT") return;
    if (key.startsWith("native-")) native[key.slice(7)] = el.value === "" ? null : Number(el.value);
    else plan[key] = key === "cutoff" ? el.valueAsNumber : el.value;
    flag();
  });
  host.addEventListener("change", async (event) => {
    const el = event.target; const key = el.dataset.plan;
    if (key === "cutoff" && plan.extraCutoffs.includes(plan.cutoff)) {
      plan.extraCutoffs = plan.extraCutoffs.filter((k) => k !== plan.cutoff);
      host.querySelector(`[data-drop-cutoff="${plan.cutoff}"]`)?.remove();
      host.querySelector(".plan-cutoffs summary").textContent = `附加评测档位（${plan.extraCutoffs.length}）`;
    }
    if (!key || el.tagName !== "SELECT" || getState().busy) return;
    try {
      if (key.startsWith("pack-")) {
        const pack = key.slice(5);
        if (!el.value) { decided.delete(pack); canvas.refresh(); flag(); return; }
        await applyChoice(pack, el.value); return;
      }
      if (key.startsWith("native-")) {
        const param = key.slice(7);
        if (!el.value) missingNative.add(param); else { missingNative.delete(param); native[param] = el.value === "on"; }
      } else plan[key] = key === "daily_routine" ? el.value === "on" : el.value;
      flag();
      if (key === "model") canvas.select("llm.default");
      if (key === "access_mode") {
        getState().canonical.access_mode = plan.access_mode;
        if (plan.access_mode !== "mcp") discardFields(node("engine").fields.filter((f) => mcpField(f.key)));
        canvas.project(projection(initial));
      }
    } catch (error) {
      if (key.startsWith("pack-")) canvas.refresh();
      putError(key.startsWith("pack-") ? "pack:" + key.slice(5) : "globals", error.message);
      showErrors();
    }
  });
  save.onclick = async () => {
    if (getState().busy) return;
    requiredErrors(); showErrors();
    if (errors.size) { locate(errors.values().next().value); return; }
    lock(true);
    try {
      const payload = draft();
      if (isEdit) payload.expected_updated = record.updated;
      if (isEdit && record.daily_routine && plan.daily_routine) {
        for (const k of ["routine_config_group", "routine_target_id", "routine_order"]) payload[k] = record[k];
      }
      const saved = await api(isEdit ? "/api/system-profiles/" + encodeURIComponent(record.id) : "/api/system-profiles", payload);
      if (!current()) return;
      setState({ dirty: false });
      state.activeFormDirtyCheck = null;
      try { localStorage.setItem("mem_eval.profile.saved", JSON.stringify([saved.id, Date.now()])); } catch { /* ignore */ }
      notify("已保存记忆方案");
      if (isEdit) await triggerRoute();
      else location.replace("#/profile-edit/" + encodeURIComponent(saved.id));
    } catch (error) {
      const match = graph.nodes.find((n) => n.fields.some((f) => error.message.includes(f.key)));
      const fallback = error.message.includes("preferred_model_profile_id") ? "llm.default" : agent ? "globals" : "native";
      putError(error.component || match?.id || fallback, (match ? match.label + " · " : "") + error.message);
      showErrors();
    } finally { lock(false); }
  };

  return { draft, changeCompiledFields };
}
